"""龙回头检测：强势股首次缩量回踩 MA10/MA20，企稳收阳即买（回踩介入，早于梅开二度的再启动确认）。

状态机：none → setup（强势股回踩中）→ trigger（企稳收阳，买点触发）

判定规则（参数可覆盖）：
1. 强势拉升：近 lookback 根内最高点为峰（排除最后2根），峰前 wave_max_bars 内
   最低点为起点，涨幅 ≥ min_gain（默认30%）。
2. 首次回踩：峰后 3~15 根内，最低价首次触及 MA10/MA20（low ≤ 均线 × (1+touch_tol)），
   且未有效跌破 MA20（low ≥ MA20 × (1-break_tol)）。
3. 缩量：回踩期均量 < 拉升期均量 × shrink（默认0.8）。
4. 企稳收阳（trigger）：最新K收阳 且 收盘 ≥ 回踩均线 × (1-touch_tol) 且
   最低价仍贴近均线（low ≤ 均线 × (1+touch_tol+0.01)）。

输出：
{
    "phase": "none"|"setup"|"trigger",
    "wave":  {"start_ts","start_price","peak_ts","peak_price","gain"} | None,
    "ma_period": 10|20|None,       # 回踩的均线周期
    "ma_value": 回踩均线现价 | None,
    "pullback": {"low_ts","low_price","avg_vol_ratio"} | None,
    "trigger": {"ts","price"} | None,
    "stop":   止损（回踩低点与均线取低） | None,
    "target": 前高 | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides
from .basic import _sma

DEFAULTS: dict[str, float | int] = {
    "lookback": 60,
    "wave_max_bars": 40,
    "min_gain": 0.30,
    "pb_min_bars": 3,
    "pb_max_bars": 15,
    "shrink": 0.8,
    "touch_tol": 0.02,   # 触及均线容差
    "break_tol": 0.05,   # 跌破 MA20 容差
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "wave": None,
        "ma_period": None,
        "ma_value": None,
        "pullback": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_longhuitou(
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
        closes_all = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in seg]
        lows = [float(b["low"]) for b in seg]
        closes = [float(b["close"]) for b in seg]
        vols = [float(b.get("volume", 0) or 0) for b in seg]
        m = len(seg)

        # ── 1) 强势拉升段 ─────────────────────────────
        peak_idx = max(range(m - 2), key=lambda i: highs[i])
        peak = highs[peak_idx]
        s0 = max(0, peak_idx - int(cfg["wave_max_bars"]))
        start_idx = min(range(s0, peak_idx + 1), key=lambda i: lows[i])
        start = lows[start_idx]
        gain = (peak - start) / start if start > 0 else 0.0
        if gain < float(cfg["min_gain"]) or peak_idx - start_idx < 5:
            return result
        result["wave"] = {
            "start_ts": int(seg[start_idx].get("ts", 0)),
            "start_price": round(start, 4),
            "peak_ts": int(seg[peak_idx].get("ts", 0)),
            "peak_price": round(peak, 4),
            "gain": round(gain, 4),
        }
        result["target"] = round(peak, 4)

        # ── 2) 回踩期窗口 ─────────────────────────────
        pb_bars = m - 1 - peak_idx
        if pb_bars < int(cfg["pb_min_bars"]) or pb_bars > int(cfg["pb_max_bars"]):
            return result
        pb_low_idx = min(range(peak_idx + 1, m), key=lambda i: lows[i])
        pb_low = lows[pb_low_idx]

        # 均线（对齐全局 closes，取 seg 末尾值；优先复用 indicators 已计算的 MA）
        ma_map = (indicators or {}).get("ma") or {}
        ma10 = ma_map.get(10)
        ma20 = ma_map.get(20)
        if ma10 is None:
            ma10 = _sma(closes_all[:n], 10)
        if ma20 is None:
            ma20 = _sma(closes_all[:n], 20)
        # 回踩时点的均线：用全局 closes 截至 pb 低点对应位置
        pb_global_idx = n - m + pb_low_idx
        ma10_at_pb = _sma(closes_all[:pb_global_idx + 1], 10)
        ma20_at_pb = _sma(closes_all[:pb_global_idx + 1], 20)

        touch_tol = float(cfg["touch_tol"])
        break_tol = float(cfg["break_tol"])
        ma_period = None
        ma_value = None
        # 触及判定：回踩低点贴近 MA10 或 MA20
        if ma10_at_pb and lows[pb_low_idx] <= ma10_at_pb * (1 + touch_tol) and pb_low >= ma10_at_pb * (1 - break_tol):
            ma_period, ma_value = 10, ma10
        elif ma20_at_pb and lows[pb_low_idx] <= ma20_at_pb * (1 + touch_tol) and pb_low >= ma20_at_pb * (1 - break_tol):
            ma_period, ma_value = 20, ma20
        if ma_period is None:
            return result

        # ── 3) 缩量 ─────────────────────────────
        wave_vol = sum(vols[start_idx:peak_idx + 1]) / (peak_idx - start_idx + 1)
        pb_vols = vols[peak_idx + 1:]
        pb_vol = sum(pb_vols) / len(pb_vols) if pb_vols else 0.0
        shrink_ratio = pb_vol / wave_vol if wave_vol > 0 else 1.0
        result["ma_period"] = ma_period
        result["ma_value"] = round(ma_value, 4) if ma_value else None
        result["pullback"] = {
            "low_ts": int(seg[pb_low_idx].get("ts", 0)),
            "low_price": round(pb_low, 4),
            "avg_vol_ratio": round(shrink_ratio, 4),
        }
        result["stop"] = round(min(pb_low, (ma_value or pb_low)) , 4)
        if shrink_ratio > float(cfg["shrink"]):
            return result
        result["phase"] = "setup"

        # ── 4) 企稳收阳 ─────────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        last_open = float(last["open"])
        ma_now = ma10 if ma_period == 10 else ma20
        if ma_now is None:
            return result
        stable = (
            last_close > last_open
            and last_close >= ma_now * (1 - touch_tol)
            and lows[-1] <= ma_now * (1 + touch_tol + 0.01)
        )
        if stable:
            result["phase"] = "trigger"
            result["trigger"] = {"ts": int(last.get("ts", 0)), "price": round(last_close, 4)}
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_longhuitou", "DEFAULTS"]
