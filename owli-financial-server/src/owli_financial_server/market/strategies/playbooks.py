"""划线剧本（playbook）：把一类分析动作一键批量转化为 Drawings。

playbook 是"参数化的 drawing 组合"，独立于 DSL 引擎，供 Agent 与前端一键调用。
支持：smc / levels / trend / fib / patterns。
"""
from __future__ import annotations

import uuid
from typing import Any

from .. import state as market_state
from ..providers.base import detect_market, normalize_period


PLAYBOOKS = {
    "smc": "SMC：绘制最近的 BOS / CHoCH / 供需区 / FVG",
    "levels": "关键位：主要支撑压力位横线 + 强度标记",
    "trend": "趋势：MA20/MA60 均线 + 自动趋势线/通道（无结果回退 swing 连线）",
    "fib": "斐波那契：近段最近波段回撤 0.236/0.382/0.5/0.618/0.786",
    "patterns": "形态：标注近期 K 线形态（吞没/锤子/十字星等）",
    "chanlun": "缠论：绘制中枢区间 + 一/二/三买卖点标记 + 近期笔段连线 + 大级别线段",
}

# 多根 K 线形态集合（zone 高亮），其余为单根形态（marker 点标记）
_MULTI_BAR_PATTERNS = {
    "CDL2CROWS", "CDL3BLACKCROWS", "CDL3INSIDE", "CDL3LINESTRIKE",
    "CDL3OUTSIDE", "CDL3STARSINSOUTH", "CDL3WHITESOLDIERS",
    "CDLABANDONEDBABY", "CDLBREAKAWAY", "CDLCONCEALBABYSWALL",
    "CDLCOUNTERATTACK", "CDLDARKCLOUDCOVER", "CDLENGULFING",
    "CDLEVENINGDOJISTAR", "CDLEVENINGSTAR", "CDLMORNINGDOJISTAR",
    "CDLMORNINGSTAR", "CDLHIKKAKE", "CDLIDENTICAL3CROWS",
    "CDLPIERCING", "CDLSTICKSANDWICH", "CDLTASUKIGAP",
    "CDLTRISTAR", "CDLUNIQUE3RIVER", "CDLXSIDEGAP3METHODS",
    "CDLUPSIDEGAP2CROWS", "CDLHARAMI", "CDLHARAMICROSS",
}

# 多根形态向前扩展 K 线数（用于 zone 区间计算）
_PATTERN_SPAN: dict[str, int] = {
    "CDL3BLACKCROWS": 3, "CDL3INSIDE": 3, "CDL3LINESTRIKE": 4,
    "CDL3OUTSIDE": 3, "CDL3STARSINSOUTH": 3, "CDL3WHITESOLDIERS": 3,
    "CDLABANDONEDBABY": 3, "CDLBREAKAWAY": 5, "CDLTRISTAR": 3,
    "CDLMORNINGSTAR": 3, "CDLEVENINGSTAR": 3, "CDLMORNINGDOJISTAR": 3,
    "CDLEVENINGDOJISTAR": 3, "CDLIDENTICAL3CROWS": 3,
    "CDLUNIQUE3RIVER": 3, "CDLXSIDEGAP3METHODS": 3,
}


def list_playbooks() -> dict[str, str]:
    return dict(PLAYBOOKS)


def _gid(name: str) -> str:
    return f"playbook:{name}"


def _mk_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def _smc_drawings(ctx, gid: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    st = ctx.indicators.get("structure") or {}
    # 供需区（OB） → demand/supply
    for ob in (st.get("orderBlocks") or [])[-3:]:
        kind = "demand" if ob["direction"] == "bull" else "supply"
        out.append({
            "id": _mk_id("ob"),
            "kind": kind,
            "points": [
                {"ts": int(ob["from"]), "price": float(ob["top"])},
                {"ts": int(ob["to"]), "price": float(ob["bottom"])},
            ],
            "label": "OB " + ("需求" if kind == "demand" else "供给"),
            "style": {"color": "#16a34a" if kind == "demand" else "#dc2626", "fill": ("#16a34a30" if kind == "demand" else "#dc262630")},
            "groupId": gid,
        })
    # FVG
    for fv in (st.get("fvg") or [])[-3:]:
        out.append({
            "id": _mk_id("fvg"),
            "kind": "fvg",
            "points": [
                {"ts": int(fv["from"]), "price": float(fv["top"])},
                {"ts": int(fv["to"]), "price": float(fv["bottom"])},
            ],
            "label": "FVG " + ("看涨" if fv["direction"] == "bull" else "看跌"),
            "style": {"color": "#9333ea", "fill": "#9333ea30"},
            "groupId": gid,
        })
    # BOS 线
    for b in (st.get("bos") or [])[-2:]:
        out.append({
            "id": _mk_id("bos"),
            "kind": "hline",
            "points": [{"ts": int(b["ts"]), "price": float(b["price"])}],
            "label": "BOS " + ("↑" if b["direction"] == "up" else "↓"),
            "style": {"color": "#2563eb", "dash": True},
            "groupId": gid,
        })
    return out


def _levels_drawings(ctx, gid: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    lvl = ctx.levels or {}
    for z in (lvl.get("resistanceZones") or [])[:3]:
        out.append({
            "id": _mk_id("res"),
            "kind": "hline",
            "points": [{"ts": int(ctx.bars[-1]["ts"]), "price": float(z["price"])}],
            "label": f"压力 {z['price']:.2f} · 强度{z.get('strength', 1)}",
            "style": {"color": "#dc2626", "dash": True},
            "groupId": gid,
        })
    for z in (lvl.get("supportZones") or [])[:3]:
        out.append({
            "id": _mk_id("sup"),
            "kind": "hline",
            "points": [{"ts": int(ctx.bars[-1]["ts"]), "price": float(z["price"])}],
            "label": f"支撑 {z['price']:.2f} · 强度{z.get('strength', 1)}",
            "style": {"color": "#16a34a", "dash": True},
            "groupId": gid,
        })
    return out


def _trend_drawings(ctx, gid: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    ma = (ctx.indicators.get("ma") or {})
    last_ts = int(ctx.bars[-1]["ts"])
    if ma.get(20):
        out.append({
            "id": _mk_id("ma20"),
            "kind": "hline",
            "points": [{"ts": last_ts, "price": float(ma[20])}],
            "label": f"MA20 {ma[20]:.2f}",
            "style": {"color": "#2563eb"},
            "groupId": gid,
        })
    if ma.get(60):
        out.append({
            "id": _mk_id("ma60"),
            "kind": "hline",
            "points": [{"ts": last_ts, "price": float(ma[60])}],
            "label": f"MA60 {ma[60]:.2f}",
            "style": {"color": "#9333ea"},
            "groupId": gid,
        })
    # 趋势线自动识别结果（优先），无结果时回退 swing 连线
    tls = ctx.indicators.get("trendlines") or {}
    up = tls.get("uptrend")
    down = tls.get("downtrend")
    channel = tls.get("channel")
    drew = False
    if up:
        end = up.get("extend") or up["p1"]
        out.append({
            "id": _mk_id("utl"),
            "kind": "trendline",
            "points": [
                {"ts": int(up["p0"]["ts"]), "price": float(up["p0"]["price"])},
                {"ts": int(end["ts"]), "price": float(end["price"])},
            ],
            "label": f"上升趋势线·触点{up.get('touches', 2)}" + ("(已破)" if up.get("broken") else ""),
            "style": {"color": "#16a34a", "dash": bool(up.get("broken")), "width": 2},
            "groupId": gid,
        })
        drew = True
    if down:
        end = down.get("extend") or down["p1"]
        out.append({
            "id": _mk_id("dtl"),
            "kind": "trendline",
            "points": [
                {"ts": int(down["p0"]["ts"]), "price": float(down["p0"]["price"])},
                {"ts": int(end["ts"]), "price": float(end["price"])},
            ],
            "label": f"下降趋势线·触点{down.get('touches', 2)}" + ("(已破)" if down.get("broken") else ""),
            "style": {"color": "#dc2626", "dash": bool(down.get("broken")), "width": 2},
            "groupId": gid,
        })
        drew = True
    if channel:
        # 通道以两条平行 trendline 表达（前端 priceChannelLine 只需2点，但双轨更直观）
        for key, name in (("upper", "上轨"), ("lower", "下轨")):
            seg = channel.get(key)
            if not seg:
                continue
            out.append({
                "id": _mk_id("chn"),
                "kind": "trendline",
                "points": [
                    {"ts": int(seg["p0"]["ts"]), "price": float(seg["p0"]["price"])},
                    {"ts": int(seg["p1"]["ts"]), "price": float(seg["p1"]["price"])},
                ],
                "label": f"通道{name}",
                "style": {"color": "#d97706", "dash": True},
                "groupId": gid,
            })
        drew = True
    if not drew:
        # 回退：连接最近两个 swing 高低点
        st = ctx.indicators.get("structure") or {}
        highs = (st.get("swingHighs") or [])[-2:]
        lows = (st.get("swingLows") or [])[-2:]
        if len(highs) == 2:
            out.append({
                "id": _mk_id("th"),
                "kind": "trendline",
                "points": [
                    {"ts": int(highs[0]["ts"]), "price": float(highs[0]["price"])},
                    {"ts": int(highs[1]["ts"]), "price": float(highs[1]["price"])},
                ],
                "label": "阻力趋势",
                "style": {"color": "#dc2626"},
                "groupId": gid,
            })
        if len(lows) == 2:
            out.append({
                "id": _mk_id("tl"),
                "kind": "trendline",
                "points": [
                    {"ts": int(lows[0]["ts"]), "price": float(lows[0]["price"])},
                    {"ts": int(lows[1]["ts"]), "price": float(lows[1]["price"])},
                ],
                "label": "支撑趋势",
                "style": {"color": "#16a34a"},
                "groupId": gid,
            })
    return out


def _fib_drawings(ctx, gid: str) -> list[dict[str, Any]]:
    """近段最近波段：取近 80 根内 highest / lowest 作为起止画斐波那契。"""
    out: list[dict[str, Any]] = []
    n = min(80, len(ctx.bars))
    if n < 10:
        return out
    seg = ctx.bars[-n:]
    hi_idx = max(range(len(seg)), key=lambda i: float(seg[i]["high"]))
    lo_idx = min(range(len(seg)), key=lambda i: float(seg[i]["low"]))
    if hi_idx == lo_idx:
        return out
    if hi_idx > lo_idx:
        # 上涨波段：从低到高
        p0 = {"ts": int(seg[lo_idx]["ts"]), "price": float(seg[lo_idx]["low"])}
        p1 = {"ts": int(seg[hi_idx]["ts"]), "price": float(seg[hi_idx]["high"])}
    else:
        p0 = {"ts": int(seg[hi_idx]["ts"]), "price": float(seg[hi_idx]["high"])}
        p1 = {"ts": int(seg[lo_idx]["ts"]), "price": float(seg[lo_idx]["low"])}
    out.append({
        "id": _mk_id("fib"),
        "kind": "fibonacci",
        "points": [p0, p1],
        "label": "斐波那契回撤",
        "style": {"color": "#d97706"},
        "groupId": gid,
    })
    return out


def _patterns_drawings(
    ctx, gid: str,
    min_strength: int = 2,
    direction_filter: str | None = None,
) -> list[dict[str, Any]]:
    """将 detect_patterns() 结果转为可视化 drawings + annotations。

    单根形态 → annotation marker (buy/sell)；多根形态 → zone 区域高亮。
    """
    out: list[dict[str, Any]] = []
    patterns = ctx.indicators.get("patterns") or []
    if not patterns:
        return out

    # bars 按 ts 索引，用于多根形态区间查找
    ts_to_idx: dict[int, int] = {int(b["ts"]): i for i, b in enumerate(ctx.bars)}

    for pat in patterns:
        strength = int(pat.get("strength", 1))
        if strength < min_strength:
            continue
        direction = pat.get("direction", "neutral")
        if direction_filter and direction_filter != "all" and direction != direction_filter:
            continue

        code = pat.get("code", "")
        name = pat.get("name", code)
        ts = int(pat.get("ts", 0))
        is_bullish = direction == "bullish"
        star = "\u2605" if strength >= 3 else ""
        label = f"{name}{star} {'\u2191' if is_bullish else '\u2193'}"

        if code in _MULTI_BAR_PATTERNS:
            # 多根形态：zone 高亮
            span = _PATTERN_SPAN.get(code, 2)
            idx = ts_to_idx.get(ts)
            if idx is None:
                continue
            start_idx = max(0, idx - span + 1)
            top = max(float(ctx.bars[j]["high"]) for j in range(start_idx, idx + 1))
            bottom = min(float(ctx.bars[j]["low"]) for j in range(start_idx, idx + 1))
            color = "#16a34a" if is_bullish else "#dc2626"
            out.append({
                "id": _mk_id("pat"),
                "kind": "zone",
                "points": [
                    {"ts": int(ctx.bars[start_idx]["ts"]), "price": top},
                    {"ts": ts, "price": bottom},
                ],
                "label": label,
                "style": {"color": color, "fill": f"{color}20"},
                "groupId": gid,
            })
        else:
            # 单根形态：annotation marker
            idx = ts_to_idx.get(ts)
            if idx is None:
                continue
            bar = ctx.bars[idx]
            if is_bullish:
                price = float(bar["low"])
                marker = "buy"
            else:
                price = float(bar["high"])
                marker = "sell"
            out.append({
                "id": _mk_id("pat"),
                "kind": "annotation",
                "points": [{"ts": ts, "price": price}],
                "label": label,
                "marker": marker,
                "style": {"color": "#16a34a" if is_bullish else "#dc2626"},
                "groupId": gid,
            })
    return out


def _chanlun_drawings(ctx, gid: str) -> list[dict[str, Any]]:
    """缠论：中枢区间（rect）+ 一/二/三买点（annotation）+ 近期笔（连线）。"""
    out: list[dict[str, Any]] = []
    chan = ctx.indicators.get("chanlun") or {}
    # 中枢区间（取最近 2 个）
    for c in (chan.get("centers") or [])[-2:]:
        try:
            active = c.get("status") != "broken"
            color = "#0891b2" if active else "#94a3b8"
            out.append({
                "id": _mk_id("center"),
                "kind": "rect",
                "points": [
                    {"ts": int(c["start_ts"]), "price": float(c["top"])},
                    {"ts": int(c.get("break_ts") or c["end_ts"]), "price": float(c["bottom"])},
                ],
                "label": "中枢" + ("" if active else "(已破)"),
                "style": {"color": color, "fill": f"{color}22", "dash": not active},
                "groupId": gid,
            })
        except (KeyError, TypeError, ValueError):
            continue
    # 买点标记
    _bp_label = {"first": "一买", "second": "二买", "third": "三买"}
    for bp in (chan.get("buy_points") or []):
        try:
            name = _bp_label.get(bp.get("type", ""), "买点")
            out.append({
                "id": _mk_id("chanbp"),
                "kind": "annotation",
                "points": [{"ts": int(bp["ts"]), "price": float(bp["price"])}],
                "label": name,
                "marker": "buy",
                "style": {"color": "#16a34a"},
                "groupId": gid,
            })
        except (KeyError, TypeError, ValueError):
            continue
    # 卖点标记
    _sp_label = {"first": "一卖", "second": "二卖", "third": "三卖"}
    for sp in (chan.get("sell_points") or []):
        try:
            name = _sp_label.get(sp.get("type", ""), "卖点")
            out.append({
                "id": _mk_id("chansp"),
                "kind": "annotation",
                "points": [{"ts": int(sp["ts"]), "price": float(sp["price"])}],
                "label": name,
                "marker": "sell",
                "style": {"color": "#dc2626"},
                "groupId": gid,
            })
        except (KeyError, TypeError, ValueError):
            continue
    # 近期笔连线（最近 6 笔）
    for p in (chan.get("pens") or [])[-6:]:
        try:
            up = p.get("direction") == "up"
            p0_price = float(p["low"] if up else p["high"])
            p1_price = float(p["high"] if up else p["low"])
            out.append({
                "id": _mk_id("pen"),
                "kind": "segment",
                "points": [
                    {"ts": int(p["start_ts"]), "price": p0_price},
                    {"ts": int(p["end_ts"]), "price": p1_price},
                ],
                "style": {"color": "#f59e0b" if up else "#6366f1", "width": 1},
                "groupId": gid,
            })
        except (KeyError, TypeError, ValueError):
            continue
    # 大级别线段（最近 4 段，粗线）
    for s in (chan.get("segments") or [])[-4:]:
        try:
            up = s.get("direction") == "up"
            out.append({
                "id": _mk_id("seg"),
                "kind": "segment",
                "points": [
                    {"ts": int(s["start_ts"]), "price": float(s["start_price"])},
                    {"ts": int(s["end_ts"]), "price": float(s["end_price"])},
                ],
                "label": "线段" + ("↑" if up else "↓"),
                "style": {"color": "#b91c1c" if up else "#15803d", "width": 3},
                "groupId": gid,
            })
        except (KeyError, TypeError, ValueError):
            continue
    return out


_HANDLERS = {
    "smc": _smc_drawings,
    "levels": _levels_drawings,
    "trend": _trend_drawings,
    "fib": _fib_drawings,
    "patterns": _patterns_drawings,
    "chanlun": _chanlun_drawings,
}


def apply_playbook(
    symbol: str,
    period: str,
    playbook: str,
    adjust: str = "qfq",
) -> dict[str, Any]:
    """执行 playbook，返回 {drawings, groupId}。不写事件也不落库。"""
    handler = _HANDLERS.get(playbook)
    if not handler:
        raise ValueError(f"未知 playbook: {playbook}")
    ctx = market_state.get_or_create(symbol, detect_market(symbol), normalize_period(period), adjust=adjust)
    if not ctx.bars:
        ctx.refresh(force=False)
    if not ctx.bars:
        return {"drawings": [], "groupId": _gid(playbook), "reason": "no_data"}
    gid = _gid(playbook)
    return {
        "drawings": handler(ctx, gid),
        "groupId": gid,
        "playbook": playbook,
    }


__all__ = ["apply_playbook", "list_playbooks", "PLAYBOOKS", "_patterns_drawings"]
