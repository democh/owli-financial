"""威科夫吸筹检测（简化版）：交易区间（TR）→ Spring 假摔收回 → SOS 放量突破。

事件序列（简化，参数可覆盖）：
1. 交易区间 TR：近 lookback 根内（排除最近 spring_window 根），价格主要在
   support~resistance 区间震荡，区间幅度 ≤ range_max_width（默认20%），
   区间内运行时间占比 ≥ range_time_ratio（默认60%）。
2. Spring（假摔）：近 spring_window 根内最低价跌破支撑 spring_depth（默认3%）内，
   但收盘收回支撑之上 → 吸筹末端信号，止损位 = Spring 低点。
3. SOS（Sign of Strength）：最新 K 放量收阳（量比 ≥ ignite_vol_ratio）收盘突破
   阻力 → 买点确认，目标 = 阻力 + 区间幅度（等幅）。

输出：
{
    "phase": "none"|"range"|"spring"|"sos",
    "range": {"support","resistance","width","time_ratio"} | None,
    "spring": {"ts","low","recovered"} | None,
    "trigger": {"ts","price","vol_ratio"} | None,
    "stop":   Spring 低点（无 Spring 时为支撑） | None,
    "target": 阻力 + 区间幅度 | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides, _vol_ratio

DEFAULTS: dict[str, float | int] = {
    "lookback": 90,
    "range_max_width": 0.20,
    "range_time_ratio": 0.60,
    "spring_window": 12,
    "spring_depth": 0.03,       # Spring 允许跌穿支撑的幅度
    "ignite_vol_ratio": 1.5,
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "range": None,
        "spring": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_wyckoff(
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

        sw = int(cfg["spring_window"])

        # ── 1) 交易区间：用排除最近 spring_window 根的部分估算支撑/阻力 ──
        body_end = m - sw
        if body_end < 25:
            return result
        body = seg[:body_end]
        b_highs = [float(b["high"]) for b in body]
        b_lows = [float(b["low"]) for b in body]
        b_closes = [float(b["close"]) for b in body]
        # 阻力/支撑用 90%/10% 分位（抗极值）
        sh = sorted(b_highs)
        sl = sorted(b_lows)
        resistance = sh[int(len(sh) * 0.90)]
        support = sl[int(len(sl) * 0.10)]
        if support <= 0 or resistance <= support:
            return result
        width = (resistance - support) / support
        if width > float(cfg["range_max_width"]):
            return result
        in_range = sum(1 for c in b_closes if support <= c <= resistance)
        time_ratio = in_range / len(b_closes)
        if time_ratio < float(cfg["range_time_ratio"]):
            return result
        result["range"] = {
            "support": round(support, 4),
            "resistance": round(resistance, 4),
            "width": round(width, 4),
            "time_ratio": round(time_ratio, 4),
        }
        result["phase"] = "range"

        # ── 2) Spring：最近 spring_window 根内假摔收回 ──
        spring_low = None
        spring_idx = -1
        for i in range(body_end, m):
            if lows[i] < support * (1 - 0.001) and lows[i] >= support * (1 - float(cfg["spring_depth"])):
                if closes[i] > support or (i + 1 < m and closes[i + 1] > support):
                    if spring_low is None or lows[i] < spring_low:
                        spring_low = lows[i]
                        spring_idx = i
        if spring_low is not None:
            result["spring"] = {
                "ts": int(seg[spring_idx].get("ts", 0)),
                "low": round(spring_low, 4),
                "recovered": True,
            }
            result["stop"] = round(spring_low, 4)
            result["phase"] = "spring"
        else:
            result["stop"] = round(support, 4)
        result["target"] = round(resistance + (resistance - support), 4)

        # ── 3) SOS：放量收阳突破阻力 ─────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        vol_ratio = _vol_ratio(vols)
        if (
            last_close > float(last["open"])
            and last_close > resistance
            and vol_ratio >= float(cfg["ignite_vol_ratio"])
        ):
            result["phase"] = "sos"
            result["trigger"] = {
                "ts": int(last.get("ts", 0)),
                "price": round(last_close, 4),
                "vol_ratio": round(vol_ratio, 4),
            }
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_wyckoff", "DEFAULTS"]
