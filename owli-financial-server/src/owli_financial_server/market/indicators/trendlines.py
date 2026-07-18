"""趋势线自动识别：基于 swing 高低点拟合上升/下降趋势线与价格通道。

算法：
1. 复用 structure._find_swings 取分形 swing 点（自带 index/ts/price）。
2. 上升趋势线：枚举低点对（第二低点更高、间距 ≥ min_gap 根），要求线后价格
   有效跌破（收盘 < 线 - ATR×0.5）的比例 ≤ 20%；统计触点（第三低点落在线
   附近 ±ATR×0.3）。评分 = 触点×2 - 破位数 + 新近度，取最高分。
3. 下降趋势线对称（高点对、第二高点更低、价格在下方）。
4. 通道：趋势线对侧最远极值点的平行线（上升通道上轨 / 下降通道下轨）。

输出（全部为绘图友好结构，p0 锚点 + extend 延伸至最新 bar）：
{
    "uptrend":   {"p0": {ts, price}, "p1": {ts, price}, "extend": {ts, price},
                  "slope": 每根K价格增量, "touches": n, "broken": bool} | None,
    "downtrend": {...} | None,
    "channel":   {"direction": "up"|"down",
                  "upper": {"p0": {ts, price}, "p1": {ts, price}},
                  "lower": {"p0": {ts, price}, "p1": {ts, price}}} | None,
}
"""
from __future__ import annotations

from typing import Any

from .basic import _atr
from .structure import _find_swings

# 有效性参数（以 ATR 为尺度）
_MIN_GAP = 5            # 两个锚点最小K线间距
_TOL_BREAK = 0.5        # 收盘破位容差（ATR 倍数）
_TOL_TOUCH = 0.3        # 触点判定容差（ATR 倍数）
_MAX_BREAK_RATIO = 0.2  # 破位K线占比上限，超过标记 broken
_MAX_ANCHORS = 8        # 参与枚举的最近 swing 点数


def _fit_line(
    points: list[dict[str, Any]],
    bars: list[dict[str, Any]],
    atr: float,
    side: str,
) -> dict[str, Any] | None:
    """枚举点对拟合最佳趋势线。

    side="low"：上升趋势线（低点连线，价格运行在上方）
    side="high"：下降趋势线（高点连线，价格运行在下方）
    """
    best: dict[str, Any] | None = None
    n = len(bars)
    for i in range(len(points)):
        for j in range(i + 1, len(points)):
            a, b = points[i], points[j]
            ia, ib = int(a["index"]), int(b["index"])
            if ib - ia < _MIN_GAP:
                continue
            pa, pb = float(a["price"]), float(b["price"])
            if side == "low" and pb <= pa:
                continue
            if side == "high" and pb >= pa:
                continue
            slope = (pb - pa) / (ib - ia)

            touches = 2  # 两个锚点本身
            break_count = 0
            checked = 0
            for k in range(ib, n):
                line_price = pa + slope * (k - ia)
                checked += 1
                if side == "low":
                    probe = float(bars[k]["low"])
                    close = float(bars[k]["close"])
                    if k > ib + 1 and abs(probe - line_price) <= atr * _TOL_TOUCH:
                        touches += 1
                    if close < line_price - atr * _TOL_BREAK:
                        break_count += 1
                else:
                    probe = float(bars[k]["high"])
                    close = float(bars[k]["close"])
                    if k > ib + 1 and abs(probe - line_price) <= atr * _TOL_TOUCH:
                        touches += 1
                    if close > line_price + atr * _TOL_BREAK:
                        break_count += 1

            break_ratio = break_count / checked if checked else 1.0
            broken = checked > 0 and break_ratio > _MAX_BREAK_RATIO
            # 评分：触点多、破位少、锚点越近越好
            score = touches * 2.0 - break_count + ib / max(n, 1)
            if best is None or score > best["score"]:
                best = {
                    "p0": a, "p1": b,
                    "slope": slope,
                    "touches": touches,
                    "broken": broken,
                    "score": score,
                    "ia": ia, "ib": ib,
                }
    return best


def _to_output(line: dict[str, Any] | None, bars: list[dict[str, Any]]) -> dict[str, Any] | None:
    """内部拟合结果 → 输出结构（p0/p1/extend 带 ts）。"""
    if not line:
        return None
    a, b = line["p0"], line["p1"]
    n = len(bars)
    last_ts = int(bars[-1]["ts"])
    ext_price = float(a["price"]) + line["slope"] * (n - 1 - line["ia"])
    return {
        "p0": {"ts": int(a["ts"]), "price": round(float(a["price"]), 4)},
        "p1": {"ts": int(b["ts"]), "price": round(float(b["price"]), 4)},
        "extend": {"ts": last_ts, "price": round(ext_price, 4)},
        "slope": round(line["slope"], 8),
        "touches": line["touches"],
        "broken": line["broken"],
    }


def _build_channel(
    line: dict[str, Any],
    bars: list[dict[str, Any]],
    side: str,
) -> dict[str, Any] | None:
    """过趋势线对侧最远极值点作平行线，构成通道。"""
    ia, ib = line["ia"], line["ib"]
    pa = float(line["p0"]["price"])
    slope = line["slope"]
    n = len(bars)
    last_ts = int(bars[-1]["ts"])

    if side == "low":
        # 上升通道：上轨过 ia~ib 间最高高点
        hi_idx = max(range(ia, ib + 1), key=lambda k: float(bars[k]["high"]))
        offset = float(bars[hi_idx]["high"]) - (pa + slope * (hi_idx - ia))
        if offset <= 0:
            return None
        base = _to_output(line, bars)
        upper = {
            "p0": {"ts": int(bars[ia]["ts"]), "price": round(pa + offset, 4)},
            "p1": {"ts": last_ts, "price": round(pa + offset + slope * (n - 1 - ia), 4)},
        }
        return {"direction": "up", "upper": upper, "lower": {"p0": base["p0"], "p1": base["extend"]}}
    # 下降通道：下轨过 ia~ib 间最低低点
    lo_idx = min(range(ia, ib + 1), key=lambda k: float(bars[k]["low"]))
    offset = (pa + slope * (lo_idx - ia)) - float(bars[lo_idx]["low"])
    if offset <= 0:
        return None
    base = _to_output(line, bars)
    lower = {
        "p0": {"ts": int(bars[ia]["ts"]), "price": round(pa - offset, 4)},
        "p1": {"ts": last_ts, "price": round(pa - offset + slope * (n - 1 - ia), 4)},
    }
    return {"direction": "down", "upper": {"p0": base["p0"], "p1": base["extend"]}, "lower": lower}


def detect_trendlines(
    bars: list[dict[str, Any]],
    left: int = 3,
    right: int = 3,
) -> dict[str, Any]:
    """趋势线 + 通道综合识别入口。"""
    empty = {"uptrend": None, "downtrend": None, "channel": None}
    if not bars or len(bars) < 20:
        return dict(empty)

    try:
        highs, lows = _find_swings(bars, left=left, right=right)
        closes = [float(b["close"]) for b in bars]
        bar_highs = [float(b["high"]) for b in bars]
        bar_lows = [float(b["low"]) for b in bars]
        atr = _atr(bar_highs, bar_lows, closes, 14) or (closes[-1] * 0.01)

        up_fit = _fit_line(lows[-_MAX_ANCHORS:], bars, atr, side="low")
        down_fit = _fit_line(highs[-_MAX_ANCHORS:], bars, atr, side="high")

        result: dict[str, Any] = {
            "uptrend": _to_output(up_fit, bars),
            "downtrend": _to_output(down_fit, bars),
            "channel": None,
        }
        # 通道优先取未破位的一侧
        if up_fit and not up_fit["broken"]:
            result["channel"] = _build_channel(up_fit, bars, side="low")
        elif down_fit and not down_fit["broken"]:
            result["channel"] = _build_channel(down_fit, bars, side="high")
        elif up_fit:
            result["channel"] = _build_channel(up_fit, bars, side="low")
        elif down_fit:
            result["channel"] = _build_channel(down_fit, bars, side="high")
        return result
    except Exception:
        return dict(empty)


__all__ = ["detect_trendlines"]
