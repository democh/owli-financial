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
from typing import Any

from .. import state as market_state
from ..providers.base import detect_market, normalize_period
from .dsl import (
    Strategy,
    SafeEvaluator,
    build_variables,
    load_from_workspace,
)

logger = logging.getLogger(__name__)

_STRUCTURE_ANCHORS = {
    "nearest_swing_low": ("swingLows", "price", -1),
    "nearest_swing_high": ("swingHighs", "price", -1),
    "latest_bos": ("bos", "price", -1),
    "latest_choch": ("choch", "price", -1),
}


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


def _resolve_from_structure(
    anchor: str, structure: dict[str, Any], last_ts: int, last_price: float,
    chanlun: dict[str, Any] | None = None,
) -> tuple[list[dict[str, float]] | None, dict[str, Any] | None]:
    """返回 (points, meta) 用于生成 Drawing。points 为 [{ts, price}]，meta 用于 label 生成。"""
    if not structure and not chanlun:
        return None, None
    # 缠论锚点
    if chanlun and anchor == "latest_center":
        centers = chanlun.get("centers") or []
        if not centers:
            return None, None
        c = centers[-1]
        return [
            {"ts": int(c.get("start_ts", last_ts)), "price": float(c["top"])},
            {"ts": int(c.get("end_ts", last_ts)), "price": float(c["bottom"])},
        ], c
    if chanlun and anchor == "latest_buy_point":
        bps = chanlun.get("buy_points") or []
        if not bps:
            return None, None
        bp = bps[-1]
        return [{"ts": int(bp.get("ts", last_ts)), "price": float(bp.get("price", last_price))}], bp
    if chanlun and anchor == "latest_divergence":
        divs = chanlun.get("divergences") or []
        if not divs:
            return None, None
        dv = divs[-1]
        return [{"ts": int(dv.get("ts", last_ts)), "price": float(dv.get("price", last_price))}], dv
    if not structure:
        return None, None
    if anchor in ("nearest_swing_low", "nearest_swing_high"):
        key = "swingLows" if "low" in anchor else "swingHighs"
        items = structure.get(key) or []
        if not items:
            return None, None
        side = "low" if "low" in anchor else "high"
        if side == "low":
            candidates = [x for x in items if x["price"] < last_price]
        else:
            candidates = [x for x in items if x["price"] > last_price]
        pick = min(candidates, key=lambda x: abs(x["price"] - last_price)) if candidates else items[-1]
        return [{"ts": int(pick["ts"]), "price": float(pick["price"])}], pick
    if anchor in ("latest_bos", "latest_choch"):
        items = structure.get("bos" if anchor == "latest_bos" else "choch") or []
        if not items:
            return None, None
        it = items[-1]
        return [{"ts": int(it["ts"]), "price": float(it["price"])}], it
    if anchor in ("latest_ob", "latest_order_block"):
        items = structure.get("orderBlocks") or []
        if not items:
            return None, None
        it = items[-1]
        return [
            {"ts": int(it["from"]), "price": float(it["top"])},
            {"ts": int(it["to"]), "price": float(it["bottom"])},
        ], it
    if anchor == "latest_fvg":
        items = structure.get("fvg") or []
        if not items:
            return None, None
        it = items[-1]
        return [
            {"ts": int(it["from"]), "price": float(it["top"])},
            {"ts": int(it["to"]), "price": float(it["bottom"])},
        ], it
    return None, None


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
) -> dict[str, Any] | None:
    kind = str(getattr(rule, "kind", "")).strip()
    if not kind:
        return None
    label = getattr(rule, "label", "") or ""
    style = dict(getattr(rule, "style", {}) or {})

    # 1) 结构锚点
    anchor = getattr(rule, "from_structure", None)
    if anchor:
        points, meta = _resolve_from_structure(anchor, structure, last_ts, last_price, chanlun)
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
    drawings: list[dict[str, Any]] = []
    for idx, rule in enumerate(strategy.drawings or []):
        try:
            d = _build_drawing(idx, rule, evaluator, structure, last_ts, last_price, group_id, inputs, chanlun)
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
