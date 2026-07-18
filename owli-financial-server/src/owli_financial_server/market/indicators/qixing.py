"""旗形/三角旗突破检测：急涨旗杆 + 小幅下倾/横盘旗面 + 放量续涨（趋势中继）。

状态机：none → pole（旗杆确认）→ flag（旗面整理中）→ breakout（放量突破旗面上沿，买点触发）

判定规则（参数可覆盖）：
1. 旗杆：近 lookback 根内 pole_max_bars（默认10）根内涨幅 ≥ pole_min_gain（默认15%）的急涨段。
2. 旗面：旗杆后 flag_min~flag_max_bars（默认3~15）根整理，回调 ≤ 旗杆涨幅 × flag_max_retrace
   （默认0.5），旗面自身振幅收敛且缩量（均量 < 旗杆均量 × flag_shrink）。
3. 突破（breakout）：最新 K 收阳、量比 ≥ ignite_vol_ratio、收盘 > 旗面上沿（旗面最高价）。

输出：
{
    "phase": "none"|"pole"|"flag"|"breakout",
    "pole": {"start_ts","start_price","peak_ts","peak_price","gain"} | None,
    "flag": {"high","low","low_ts","bars","avg_vol_ratio","pennant"} | None,
    "trigger": {"ts","price","vol_ratio"} | None,
    "stop":   旗面低点 | None,
    "target": 旗面上沿 + 旗杆幅度（等幅） | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides, _vol_ratio

DEFAULTS: dict[str, float | int] = {
    "lookback": 40,
    "pole_max_bars": 10,
    "pole_min_gain": 0.15,
    "flag_min_bars": 3,
    "flag_max_bars": 15,
    "flag_max_retrace": 0.5,
    "flag_shrink": 0.85,
    "ignite_vol_ratio": 1.5,
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "pole": None,
        "flag": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_qixing(
    bars: list[dict[str, Any]],
    indicators: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    cfg = _apply_overrides(DEFAULTS, overrides)
    result = _empty(cfg)
    n = len(bars)
    if n < 20:
        return result

    try:
        lb = min(int(cfg["lookback"]), n)
        seg = bars[-lb:]
        m = len(seg)
        closes = [float(b["close"]) for b in seg]
        highs = [float(b["high"]) for b in seg]
        lows = [float(b["low"]) for b in seg]
        vols = [float(b.get("volume", 0) or 0) for b in seg]

        f_min = int(cfg["flag_min_bars"])
        f_max = int(cfg["flag_max_bars"])

        # ── 1) 旗杆：旗面窗口之前 pole_max_bars 根内的急涨 ──
        flag_start_min = m - f_max      # 旗面最早开始位置
        flag_start_max = m - f_min      # 旗面最晚开始位置
        if flag_start_min < 5:
            return result
        # 旗杆峰 = 旗面窗口之前的高点
        pole_end = max(range(flag_start_min, flag_start_max), key=lambda i: highs[i])
        peak = highs[pole_end]
        pole_start = max(0, pole_end - int(cfg["pole_max_bars"]))
        start_idx = min(range(pole_start, pole_end + 1), key=lambda i: lows[i])
        start_price = lows[start_idx]
        gain = (peak - start_price) / start_price if start_price > 0 else 0.0
        if gain < float(cfg["pole_min_gain"]):
            return result
        result["pole"] = {
            "start_ts": int(seg[start_idx].get("ts", 0)),
            "start_price": round(start_price, 4),
            "peak_ts": int(seg[pole_end].get("ts", 0)),
            "peak_price": round(peak, 4),
            "gain": round(gain, 4),
        }
        result["phase"] = "pole"

        # ── 2) 旗面整理 ─────────────────────────────
        flag_bars = m - 1 - pole_end
        if flag_bars < f_min or flag_bars > f_max:
            return result
        flag_high = max(highs[pole_end + 1:])
        flag_low_idx = min(range(pole_end + 1, m), key=lambda i: lows[i])
        flag_low = lows[flag_low_idx]
        retrace = (peak - flag_low) / (peak - start_price) if (peak - start_price) > 0 else 1.0
        if retrace > float(cfg["flag_max_retrace"]):
            return result
        pole_vol = sum(vols[start_idx:pole_end + 1]) / (pole_end - start_idx + 1)
        f_vols = vols[pole_end + 1:]
        flag_vol = sum(f_vols) / len(f_vols) if f_vols else 0.0
        shrink_ratio = flag_vol / pole_vol if pole_vol > 0 else 1.0
        # 三角旗判定：旗面高低点收敛（后半振幅 < 前半振幅）
        half = len(f_vols) // 2
        pennant = False
        if half >= 1 and len(f_vols) >= 4:
            rng1 = max(highs[pole_end + 1: pole_end + 1 + half]) - min(lows[pole_end + 1: pole_end + 1 + half])
            rng2 = max(highs[pole_end + 1 + half:]) - min(lows[pole_end + 1 + half:])
            pennant = rng2 < rng1 * 0.8
        result["flag"] = {
            "high": round(flag_high, 4),
            "low": round(flag_low, 4),
            "low_ts": int(seg[flag_low_idx].get("ts", 0)),
            "bars": flag_bars,
            "avg_vol_ratio": round(shrink_ratio, 4),
            "pennant": pennant,
        }
        result["stop"] = round(flag_low, 4)
        result["target"] = round(flag_high + (peak - start_price), 4)
        if shrink_ratio > float(cfg["flag_shrink"]):
            return result
        result["phase"] = "flag"

        # ── 3) 放量突破旗面上沿 ─────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        vol_ratio = _vol_ratio(vols)
        if (
            last_close > float(last["open"])
            and last_close > flag_high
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


__all__ = ["detect_qixing", "DEFAULTS"]
