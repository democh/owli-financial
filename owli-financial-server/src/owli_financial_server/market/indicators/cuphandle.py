"""杯柄形态检测（Cup & Handle，欧奈尔体系）：U 型杯 + 小幅下倾柄部 + 放量突破柄沿。

状态机：none → cup（杯体形成）→ handle（柄部回调中）→ breakout（放量突破柄沿，买点触发）

判定规则（参数可覆盖）：
1. 杯体：近 lookback 根内左杯沿高点 → 杯底（回撤 depth_min~depth_max，默认12%~35%）→
   右杯沿回到左沿 ±rim_tol（默认5%）内；杯底要求圆润（底部区 cup_bottom_zone 内
   运行时间占比 ≥ bottom_time_ratio）。
2. 柄部：右杯沿后 handle_bars 内小幅回调，幅度 ≤ 杯深 × handle_max_depth（默认0.5），
   缩量（均量 < 杯体均量 × handle_shrink）。
3. 突破（breakout）：最新 K 收阳、量比 ≥ ignite_vol_ratio、收盘 > 柄沿（右杯沿高/柄部高点）。

输出：
{
    "phase": "none"|"cup"|"handle"|"breakout",
    "cup": {"left_ts","left_price","bottom_ts","bottom_price","right_ts","right_price","depth"} | None,
    "handle": {"low_ts","low_price","depth","avg_vol_ratio"} | None,
    "pivot":  柄沿突破位 | None,
    "trigger": {"ts","price","vol_ratio"} | None,
    "stop":   柄部低点 | None,
    "target": pivot + 杯深 | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides, _vol_ratio

DEFAULTS: dict[str, float | int] = {
    "lookback": 120,
    "depth_min": 0.12,
    "depth_max": 0.35,
    "rim_tol": 0.05,           # 右杯沿与左杯沿的允许偏差
    "bottom_zone": 0.5,        # 杯底区 = 杯深下部 50%
    "bottom_time_ratio": 0.3,  # 底部运行时间占比
    "handle_min_bars": 3,
    "handle_max_bars": 20,
    "handle_max_depth": 0.5,   # 柄深 ≤ 杯深 × 0.5
    "handle_shrink": 0.9,
    "ignite_vol_ratio": 1.5,
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "cup": None,
        "handle": None,
        "pivot": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_cuphandle(
    bars: list[dict[str, Any]],
    indicators: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    cfg = _apply_overrides(DEFAULTS, overrides)
    result = _empty(cfg)
    n = len(bars)
    if n < 40:
        return result

    try:
        lb = min(int(cfg["lookback"]), n)
        seg = bars[-lb:]
        m = len(seg)
        closes = [float(b["close"]) for b in seg]
        highs = [float(b["high"]) for b in seg]
        lows = [float(b["low"]) for b in seg]
        vols = [float(b.get("volume", 0) or 0) for b in seg]

        h_min = int(cfg["handle_min_bars"])
        h_max = int(cfg["handle_max_bars"])

        # ── 1) 杯体：左沿 → 杯底 → 右沿 ─────────────────
        # 右沿候选：最近 handle_max_bars+1 根之前的局部高点
        search_end = m - h_min
        if search_end < 20:
            return result
        # 右杯沿 = search_end 前最近的高点区域
        right_idx = max(range(search_end - 1, max(search_end - h_max, 0), -1), key=lambda i: highs[i])
        right = highs[right_idx]
        # 左杯沿 = 右沿之前 lookback 内的最高点
        left_idx = max(range(0, right_idx - 5), key=lambda i: highs[i]) if right_idx > 5 else -1
        if left_idx < 0:
            return result
        left = highs[left_idx]
        rim_tol = float(cfg["rim_tol"])
        if abs(right - left) / left > rim_tol:
            return result
        # 杯底
        bottom_idx = min(range(left_idx, right_idx + 1), key=lambda i: lows[i])
        bottom = lows[bottom_idx]
        depth = (left - bottom) / left if left > 0 else 0.0
        if depth < float(cfg["depth_min"]) or depth > float(cfg["depth_max"]):
            return result
        # U 型校验：杯体期间在杯深下部 bottom_zone 区域运行的时间占比
        zone_top = bottom + (left - bottom) * float(cfg["bottom_zone"])
        in_zone = sum(1 for i in range(left_idx, right_idx + 1) if lows[i] <= zone_top)
        cup_bars = right_idx - left_idx + 1
        if in_zone / cup_bars < float(cfg["bottom_time_ratio"]) or cup_bars < 10:
            return result
        result["cup"] = {
            "left_ts": int(seg[left_idx].get("ts", 0)),
            "left_price": round(left, 4),
            "bottom_ts": int(seg[bottom_idx].get("ts", 0)),
            "bottom_price": round(bottom, 4),
            "right_ts": int(seg[right_idx].get("ts", 0)),
            "right_price": round(right, 4),
            "depth": round(depth, 4),
        }
        result["phase"] = "cup"

        # ── 2) 柄部 ─────────────────────────────
        handle_bars = m - 1 - right_idx
        if handle_bars < h_min or handle_bars > h_max:
            return result
        handle_low_idx = min(range(right_idx + 1, m), key=lambda i: lows[i])
        handle_low = lows[handle_low_idx]
        handle_depth = (right - handle_low) / (left - bottom) if (left - bottom) > 0 else 1.0
        if handle_depth > float(cfg["handle_max_depth"]):
            return result
        cup_vol = sum(vols[left_idx:right_idx + 1]) / cup_bars
        h_vols = vols[right_idx + 1:]
        handle_vol = sum(h_vols) / len(h_vols) if h_vols else 0.0
        vol_ratio_h = handle_vol / cup_vol if cup_vol > 0 else 1.0
        result["handle"] = {
            "low_ts": int(seg[handle_low_idx].get("ts", 0)),
            "low_price": round(handle_low, 4),
            "depth": round(handle_depth, 4),
            "avg_vol_ratio": round(vol_ratio_h, 4),
        }
        result["pivot"] = round(right, 4)
        result["stop"] = round(handle_low, 4)
        result["target"] = round(right + (left - bottom), 4)
        if vol_ratio_h > float(cfg["handle_shrink"]):
            return result
        result["phase"] = "handle"

        # ── 3) 放量突破柄沿 ─────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        vol_ratio = _vol_ratio(vols)
        if (
            last_close > float(last["open"])
            and last_close > right
            and vol_ratio >= float(cfg["ignite_vol_ratio"])
        ):
            result["phase"] = "breakout"
            result["trigger"] = {
                "ts": int(last.get("ts", 0)),
                "price": round(last_close, 4),
                "vol_ratio": round(vol_ratio, 4),
            }
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_cuphandle", "DEFAULTS"]
