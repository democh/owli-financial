"""策略规则引擎：执行 DSL → 产出 facts / drawings / signal / narrative_context。

流程：
1. 通过 `state.get_or_create` 拿到 SymbolContext；如无数据自动 refresh。
2. 用 `build_variables` 组装表达式变量集，逐条求值 signals 与 drawings。
3. 命中的 signal 转成 emit 参数（供 Agent EmitSignalTool 或 REST 直接落图）。
4. drawings 支持 `hline` / `vline` / `trendline` / `zone` / `demand` / `supply`
   / `orderblock` / `fvg`，`at` 支持数值或表达式，`from_structure` 支持
   nearest_swing_low/high / latest_bos / latest_fvg / latest_ob。
5. facts 是给 LLM 的结构化事实卡：{signals: [...], drawings: [...], summary: {...}}
"""
from __future__ import annotations

import logging
import uuid
from typing import Any, Callable

from .. import state as market_state
from ..providers.base import detect_market, normalize_period
from .dsl import (
    Strategy,
    SafeEvaluator,
    build_variables,
    load_from_workspace,
)

logger = logging.getLogger(__name__)

# ── 锚点注册表 ──────────────────────────────────────────
# resolver(ctx) → (points, meta)
# ctx keys: anchor / structure / chanlun / trendlines / meikaierdu / patterns / last_ts / last_price

_AnchorCtx = dict[str, Any]
_ResolverFn = Callable[[_AnchorCtx], "tuple[list[dict[str, Any]] | None, dict[str, Any] | None]"]

_ANCHOR_REGISTRY: dict[str, _ResolverFn] = {}
_ANCHOR_PREFIX: dict[str, _ResolverFn] = {}  # startswith 匹配（如 longhuitou_）


def _register(*names: str) -> Callable:
    """注册精确匹配锚点 resolver。"""
    def deco(fn: _ResolverFn) -> _ResolverFn:
        for n in names:
            _ANCHOR_REGISTRY[n] = fn
        return fn
    return deco


def _register_prefix(*prefixes: str) -> Callable:
    """注册前缀匹配锚点 resolver（如 longhuitou_ 匹配 longhuitou_wave/pullback）。"""
    def deco(fn: _ResolverFn) -> _ResolverFn:
        for p in prefixes:
            _ANCHOR_PREFIX[p] = fn
        return fn
    return deco


# ── 趋势线 / 通道锚点 ──────────────────────────────────

@_register("uptrend_line", "downtrend_line")
def _resolve_trendline(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    tl = ctx["trendlines"].get("uptrend" if ctx["anchor"] == "uptrend_line" else "downtrend")
    if not tl:
        return None, None
    end = tl.get("extend") or tl.get("p1")
    return [
        {"ts": int(tl["p0"]["ts"]), "price": float(tl["p0"]["price"])},
        {"ts": int(end["ts"]), "price": float(end["price"])},
    ], tl


@_register("channel_upper", "channel_lower")
def _resolve_channel(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    ch = ctx["trendlines"].get("channel")
    if not ch:
        return None, None
    seg = ch.get("upper" if ctx["anchor"] == "channel_upper" else "lower")
    if not seg:
        return None, None
    return [
        {"ts": int(seg["p0"]["ts"]), "price": float(seg["p0"]["price"])},
        {"ts": int(seg["p1"]["ts"]), "price": float(seg["p1"]["price"])},
    ], seg


# ── 梅开二度锚点 ──────────────────────────────────────

@_register("meikaierdu_wave1")
def _resolve_mk_wave1(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    w = ctx["meikaierdu"].get("wave1")
    if not w:
        return None, None
    return [
        {"ts": int(w["start_ts"]), "price": float(w["start_price"])},
        {"ts": int(w["peak_ts"]), "price": float(w["peak_price"])},
    ], w


@_register("meikaierdu_pullback")
def _resolve_mk_pullback(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    w = ctx["meikaierdu"].get("wave1")
    p = ctx["meikaierdu"].get("pullback")
    if not w or not p:
        return None, None
    return [
        {"ts": int(w["peak_ts"]), "price": float(w["peak_price"])},
        {"ts": int(p["low_ts"]), "price": float(p["low_price"])},
    ], p


# ── 战法形态锚点 ──────────────────────────────────────

@_register_prefix("longhuitou_")
def _resolve_longhuitou(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("longhuitou") or {}
    anchor = ctx["anchor"]
    if anchor == "longhuitou_wave":
        w = d.get("wave")
        if not w:
            return None, None
        return [
            {"ts": int(w["start_ts"]), "price": float(w["start_price"])},
            {"ts": int(w["peak_ts"]), "price": float(w["peak_price"])},
        ], w
    if anchor == "longhuitou_pullback":
        w, p = d.get("wave"), d.get("pullback")
        if not w or not p:
            return None, None
        return [
            {"ts": int(w["peak_ts"]), "price": float(w["peak_price"])},
            {"ts": int(p["low_ts"]), "price": float(p["low_price"])},
        ], p
    return None, None


@_register("laoyatou_ma60")
def _resolve_laoyatou(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("laoyatou") or {}
    if not d.get("ma60"):
        return None, None
    return [{"ts": ctx["last_ts"], "price": float(d["ma60"])}], d


@_register("vcp_pivot")
def _resolve_vcp(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("vcp") or {}
    if not d.get("pivot"):
        return None, None
    return [{"ts": int(d.get("pivot_ts") or ctx["last_ts"]), "price": float(d["pivot"])}], d


@_register("liangzhu_pillar")
def _resolve_liangzhu(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    p = (ctx["patterns"].get("liangzhu") or {}).get("pillar")
    if not p:
        return None, None
    return [
        {"ts": int(p["ts"]), "price": float(p["close"])},
        {"ts": ctx["last_ts"], "price": float(p["half"])},
    ], p


@_register_prefix("cuphandle_")
def _resolve_cuphandle(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("cuphandle") or {}
    anchor = ctx["anchor"]
    if anchor == "cuphandle_cup":
        c = d.get("cup")
        if not c:
            return None, None
        return [
            {"ts": int(c["left_ts"]), "price": float(c["left_price"])},
            {"ts": int(c["bottom_ts"]), "price": float(c["bottom_price"])},
        ], c
    if anchor == "cuphandle_handle":
        c, h = d.get("cup"), d.get("handle")
        if not c or not h:
            return None, None
        return [
            {"ts": int(c["right_ts"]), "price": float(c["right_price"])},
            {"ts": int(h["low_ts"]), "price": float(h["low_price"])},
        ], h
    return None, None


@_register_prefix("qixing_")
def _resolve_qixing(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("qixing") or {}
    anchor = ctx["anchor"]
    if anchor == "qixing_pole":
        p = d.get("pole")
        if not p:
            return None, None
        return [
            {"ts": int(p["start_ts"]), "price": float(p["start_price"])},
            {"ts": int(p["peak_ts"]), "price": float(p["peak_price"])},
        ], p
    if anchor == "qixing_flag":
        p, f = d.get("pole"), d.get("flag")
        if not p or not f:
            return None, None
        return [
            {"ts": int(p["peak_ts"]), "price": float(f["high"])},
            {"ts": ctx["last_ts"], "price": float(f["low"])},
        ], f
    return None, None


@_register("wyckoff_range")
def _resolve_wyckoff(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("wyckoff") or {}
    r = d.get("range")
    if not r:
        return None, None
    start_ts = int((d.get("spring") or {}).get("ts") or ctx["last_ts"])
    return [
        {"ts": start_ts, "price": float(r["resistance"])},
        {"ts": ctx["last_ts"], "price": float(r["support"])},
    ], r


@_register("harmonic_prz")
def _resolve_harmonic(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    d = ctx["patterns"].get("harmonic") or {}
    prz, pts = d.get("prz"), d.get("points")
    if not prz or not pts or "D" not in pts:
        return None, None
    d_ts = int(pts["D"]["ts"])
    return [
        {"ts": d_ts, "price": float(prz["high"])},
        {"ts": ctx["last_ts"], "price": float(prz["low"])},
    ], prz


# ── 缠论锚点 ──────────────────────────────────────────

@_register("latest_center")
def _resolve_center(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    centers = ctx["chanlun"].get("centers") or []
    if not centers:
        return None, None
    c = centers[-1]
    return [
        {"ts": int(c.get("start_ts", ctx["last_ts"])), "price": float(c["top"])},
        {"ts": int(c.get("end_ts", ctx["last_ts"])), "price": float(c["bottom"])},
    ], c


@_register("latest_buy_point")
def _resolve_buy_point(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    bps = ctx["chanlun"].get("buy_points") or []
    if not bps:
        return None, None
    bp = bps[-1]
    return [{"ts": int(bp.get("ts", ctx["last_ts"])), "price": float(bp.get("price", ctx["last_price"]))}], bp


@_register("latest_divergence")
def _resolve_divergence(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    divs = ctx["chanlun"].get("divergences") or []
    if not divs:
        return None, None
    dv = divs[-1]
    return [{"ts": int(dv.get("ts", ctx["last_ts"])), "price": float(dv.get("price", ctx["last_price"]))}], dv


# ── 结构锚点 ──────────────────────────────────────────

@_register("nearest_swing_low", "nearest_swing_high")
def _resolve_swing(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    side = "low" if "low" in ctx["anchor"] else "high"
    items = ctx["structure"].get("swingLows" if side == "low" else "swingHighs") or []
    if not items:
        return None, None
    lp = ctx["last_price"]
    candidates = [x for x in items if (x["price"] < lp if side == "low" else x["price"] > lp)]
    pick = min(candidates, key=lambda x: abs(x["price"] - lp)) if candidates else items[-1]
    return [{"ts": int(pick["ts"]), "price": float(pick["price"])}], pick


@_register("latest_bos", "latest_choch")
def _resolve_bos_choch(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    items = ctx["structure"].get("bos" if ctx["anchor"] == "latest_bos" else "choch") or []
    if not items:
        return None, None
    it = items[-1]
    return [{"ts": int(it["ts"]), "price": float(it["price"])}], it


@_register("latest_ob", "latest_order_block")
def _resolve_ob(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    items = ctx["structure"].get("orderBlocks") or []
    if not items:
        return None, None
    it = items[-1]
    return [
        {"ts": int(it["from"]), "price": float(it["top"])},
        {"ts": int(it["to"]), "price": float(it["bottom"])},
    ], it


@_register("latest_fvg")
def _resolve_fvg(ctx: _AnchorCtx) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    items = ctx["structure"].get("fvg") or []
    if not items:
        return None, None
    it = items[-1]
    return [
        {"ts": int(it["from"]), "price": float(it["top"])},
        {"ts": int(it["to"]), "price": float(it["bottom"])},
    ], it


# ── 主入口 ──────────────────────────────────────────

def _resolve_from_structure(
    anchor: str, structure: dict[str, Any], last_ts: int, last_price: float,
    chanlun: dict[str, Any] | None = None,
    trendlines: dict[str, Any] | None = None,
    meikaierdu: dict[str, Any] | None = None,
    patterns: dict[str, Any] | None = None,
) -> tuple[list[dict[str, float]] | None, dict[str, Any] | None]:
    """返回 (points, meta) 用于生成 Drawing。points 为 [{ts, price}]，meta 用于 label 生成。"""
    if not structure and not chanlun and not trendlines and not meikaierdu and not patterns:
        return None, None
    ctx: _AnchorCtx = {
        "anchor": anchor,
        "structure": structure or {},
        "chanlun": chanlun or {},
        "trendlines": trendlines or {},
        "meikaierdu": meikaierdu or {},
        "patterns": patterns or {},
        "last_ts": last_ts,
        "last_price": last_price,
    }
    # 1) 精确匹配
    resolver = _ANCHOR_REGISTRY.get(anchor)
    if resolver:
        return resolver(ctx)
    # 2) 前缀匹配（如 longhuitou_wave → longhuitou_）
    for prefix, fn in _ANCHOR_PREFIX.items():
        if anchor.startswith(prefix):
            return fn(ctx)
    return None, None


def _resolve_at(value: str | float | None, evaluator: SafeEvaluator) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(evaluator.eval(str(value)))
    except Exception as e:
        logger.debug(f"drawing.at 表达式失败 {value}: {e}")
        return None


def _build_drawing(
    idx: int,
    rule: Any,
    evaluator: SafeEvaluator,
    structure: dict[str, Any],
    last_ts: int,
    last_price: float,
    group_id: str,
    inputs: dict[str, Any],
    chanlun: dict[str, Any] | None = None,
    trendlines: dict[str, Any] | None = None,
    meikaierdu: dict[str, Any] | None = None,
    patterns: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    kind = str(getattr(rule, "kind", "")).strip()
    if not kind:
        return None
    label = getattr(rule, "label", "") or ""
    style = dict(getattr(rule, "style", {}) or {})

    # 1) 结构锚点
    anchor = getattr(rule, "from_structure", None)
    if anchor:
        points, meta = _resolve_from_structure(
            anchor, structure, last_ts, last_price, chanlun, trendlines, meikaierdu, patterns,
        )
        if not points:
            return None
        return {
            "id": f"strat-{group_id}-{idx}-{uuid.uuid4().hex[:6]}",
            "kind": kind,
            "points": points,
            "label": _format_label(label, inputs, meta),
            "style": style,
            "groupId": group_id,
        }

    # 2) 数值 / 表达式定义的价位
    at_val = _resolve_at(getattr(rule, "at", None), evaluator)
    to_val = _resolve_at(getattr(rule, "to", None), evaluator)
    if at_val is None:
        return None
    if kind in ("hline",):
        points = [{"ts": last_ts, "price": at_val}]
    elif kind in ("vline",):
        points = [{"ts": last_ts, "price": at_val}]
    elif to_val is not None:
        points = [{"ts": last_ts, "price": at_val}, {"ts": last_ts, "price": to_val}]
    else:
        points = [{"ts": last_ts, "price": at_val}]
    return {
        "id": f"strat-{group_id}-{idx}-{uuid.uuid4().hex[:6]}",
        "kind": kind,
        "points": points,
        "label": _format_label(label, inputs, None),
        "style": style,
        "groupId": group_id,
    }


def _format_label(template: str, inputs: dict[str, Any], meta: dict[str, Any] | None) -> str:
    if not template:
        return ""
    ctx = dict(inputs or {})
    if meta:
        ctx.update(meta)
    try:
        return template.format(**ctx)
    except Exception:
        return template


def _emit_from_rule(
    emit_spec: Any,
    evaluator: SafeEvaluator,
    last_price: float,
) -> dict[str, Any]:
    """解析 emit spec，把 str 类型的 entry/stop/target 表达式求值为数字。"""
    def _num(v: Any) -> float | None:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        try:
            return float(evaluator.eval(str(v)))
        except Exception:
            return None

    entry = _num(getattr(emit_spec, "entry", None)) or last_price
    stop = _num(getattr(emit_spec, "stop_loss", None))
    tps_raw = getattr(emit_spec, "take_profit", None) or []
    take_profit = [x for x in (_num(t) for t in tps_raw) if x is not None]
    return {
        "direction": getattr(emit_spec, "direction", "neutral"),
        "confidence": float(getattr(emit_spec, "confidence", 0.5)),
        "horizon": getattr(emit_spec, "horizon", "short"),
        "rationale_hint": getattr(emit_spec, "rationale_hint", ""),
        "entry": entry,
        "stop_loss": stop,
        "take_profit": take_profit,
    }


def _summary(indicators: dict[str, Any]) -> dict[str, Any]:
    """从 indicators 里挑出对 LLM 有用的关键字段。"""
    return {
        "ma": indicators.get("ma"),
        "rsi": indicators.get("rsi"),
        "macd": indicators.get("macd"),
        "boll": indicators.get("boll"),
        "atr": indicators.get("atr"),
        "kdj": indicators.get("kdj"),
        "cci": indicators.get("cci"),
        "patterns": (indicators.get("patterns") or [])[-6:],
        "structure": {
            k: (indicators.get("structure") or {}).get(k, [])[-3:]
            for k in ("bos", "choch", "orderBlocks", "fvg")
        },
    }


def load_and_run(
    workspace: str,
    symbol: str,
    period: str,
    strategy_name: str,
    params: dict[str, Any] | None = None,
    adjust: str = "qfq",
) -> dict[str, Any]:
    """workspace 内策略加载 + 执行的组合入口。"""
    strat = load_from_workspace(workspace, strategy_name)
    return run(symbol=symbol, period=period, strategy=strat, params=params, adjust=adjust)


def run(
    symbol: str,
    period: str,
    strategy: Strategy,
    params: dict[str, Any] | None = None,
    adjust: str = "qfq",
) -> dict[str, Any]:
    """执行策略并产出结果。不写事件也不落库，交由上层（tool / router）负责。"""
    market = detect_market(symbol)
    period_norm = normalize_period(period)
    ctx = market_state.get_or_create(symbol, market, period_norm, adjust=adjust)
    if not ctx.bars:
        try:
            ctx.refresh(force=False)
        except Exception as e:
            raise RuntimeError(f"数据拉取失败: {e}")

    if not ctx.bars:
        return {
            "success": False,
            "error": "无法拉取行情数据",
            "strategy": strategy.name,
        }

    inputs = {**(strategy.inputs or {}), **(params or {})}
    last = ctx.bars[-1]
    last_ts = int(last["ts"])
    last_price = float(last["close"])
    variables = build_variables(ctx.bars, ctx.indicators, inputs)
    evaluator = SafeEvaluator(variables)

    group_id = f"strategy:{strategy.name}"

    # 1) signals
    triggered_signals: list[dict[str, Any]] = []
    for rule in strategy.signals or []:
        try:
            hit = bool(evaluator.eval(rule.when))
        except Exception as e:
            logger.warning(f"策略 {strategy.name} signal 表达式失败: {e}")
            continue
        if hit:
            emit = _emit_from_rule(rule.emit, evaluator, last_price)
            triggered_signals.append({
                "when": rule.when,
                "emit": emit,
            })

    # 2) drawings
    structure = ctx.indicators.get("structure") or {}
    chanlun = ctx.indicators.get("chanlun") or {}
    trendlines = ctx.indicators.get("trendlines") or {}
    meikaierdu = ctx.indicators.get("meikaierdu") or {}
    patterns = {
        k: ctx.indicators.get(k) or {}
        for k in ("longhuitou", "laoyatou", "vcp", "liangzhu", "cuphandle", "qixing", "wyckoff", "harmonic")
    }
    drawings: list[dict[str, Any]] = []
    for idx, rule in enumerate(strategy.drawings or []):
        try:
            d = _build_drawing(
                idx, rule, evaluator, structure, last_ts, last_price,
                group_id, inputs, chanlun, trendlines, meikaierdu, patterns,
            )
            if d:
                drawings.append(d)
        except Exception as e:
            logger.debug(f"策略 {strategy.name} drawing[{idx}] 失败: {e}")

    facts = {
        "symbol": symbol,
        "period": period_norm,
        "strategy": strategy.name,
        "last": {"ts": last_ts, "close": last_price},
        "inputs": inputs,
        "signals": triggered_signals,
        "summary": _summary(ctx.indicators),
    }

    return {
        "success": True,
        "strategy": strategy.name,
        "groupId": group_id,
        "facts": facts,
        "drawings": drawings,
        "signal": triggered_signals[0]["emit"] if triggered_signals else None,
        "llm_hint": {
            "system_hint": strategy.llm.system_hint,
            "fields": list(strategy.llm.fields or []),
        },
        "narrative_context": {
            "facts": facts,
            "system_hint": strategy.llm.system_hint,
        },
    }


__all__ = ["run", "load_and_run"]
