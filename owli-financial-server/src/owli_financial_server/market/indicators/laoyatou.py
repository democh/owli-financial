"""老鸭头检测：MA5/MA10 上穿 MA60（鸭颈）→ 回踩不破 MA60（鸭头）→ 再度金叉放量（鸭嘴张开）。

经典 A 股均线形态，状态机：none → neck（鸭颈形成）→ head（回踩中）→ mouth（鸭嘴张开，买点触发）

判定规则（参数可覆盖）：
1. 鸭颈：近 lookback 根内 MA5 上穿 MA60（金叉），金叉后 MA5/MA10 持续运行于 MA60 上方。
2. 鸭头：金叉后价格冲高回落，回踩阶段最低价不有效跌破 MA60（low ≥ MA60×(1-break_tol)），
   且 MA5 一度下穿 MA10（鸭鼻孔）。
3. 鸭嘴张开（mouth）：最新 K 附近 MA5 重新上穿 MA10（近 mouth_window 根内），
   当日收阳且量比 ≥ ignite_vol_ratio（默认1.5）。

输出：
{
    "phase": "none"|"neck"|"head"|"mouth",
    "neck_ts": 鸭颈金叉时间 | None,
    "head":  {"low_ts","low_price","ma60_held"} | None,
    "ma60":  当前 MA60 值 | None,
    "trigger": {"ts","price","vol_ratio"} | None,
    "stop":   止损（回踩低点） | None,
    "target": 鸭颈后高点（前高） | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides, _vol_ratio

DEFAULTS: dict[str, float | int] = {
    "lookback": 80,
    "break_tol": 0.03,      # 回踩允许穿透 MA60 的幅度
    "ignite_vol_ratio": 1.5,
    "mouth_window": 3,      # 鸭嘴金叉允许发生在最近 N 根内
    "min_neck_bars": 5,     # 鸭颈最少运行根数
}


def _sma_series(values: list[float], period: int) -> list[float | None]:
    out: list[float | None] = [None] * len(values)
    if len(values) < period:
        return out
    acc = sum(values[:period])
    out[period - 1] = acc / period
    for i in range(period, len(values)):
        acc += values[i] - values[i - period]
        out[i] = acc / period
    return out


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "neck_ts": None,
        "head": None,
        "ma60": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_laoyatou(
    bars: list[dict[str, Any]],
    indicators: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    cfg = _apply_overrides(DEFAULTS, overrides)
    result = _empty(cfg)
    n = len(bars)
    if n < 70:
        return result

    try:
        closes = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in bars]
        lows = [float(b["low"]) for b in bars]
        vols = [float(b.get("volume", 0) or 0) for b in bars]
        ma5 = _sma_series(closes, 5)
        ma10 = _sma_series(closes, 10)
        ma60 = _sma_series(closes, 60)
        if ma60[-1] is None:
            return result
        result["ma60"] = round(ma60[-1], 4)

        lb = min(int(cfg["lookback"]), n - 2)
        start = n - lb

        # ── 1) 找鸭颈金叉：MA5 上穿 MA60（最近一次，且距末端足够回踩时间）──
        cross_idx = -1
        for i in range(n - 6, start, -1):
            if ma5[i] is None or ma60[i] is None or ma5[i - 1] is None or ma60[i - 1] is None:
                continue
            if ma5[i - 1] <= ma60[i - 1] and ma5[i] > ma60[i]:
                cross_idx = i
                break
        if cross_idx < 0:
            return result
        result["neck_ts"] = int(bars[cross_idx].get("ts", 0))

        # 金叉后 MA5 必须在 MA60 上方运行（允许最近回踩期 MA5 短暂下弯）
        neck_peak_idx = max(range(cross_idx, n), key=lambda i: highs[i])
        result["target"] = round(highs[neck_peak_idx], 4)
        if neck_peak_idx - cross_idx < int(cfg["min_neck_bars"]):
            return result
        result["phase"] = "neck"

        # ── 2) 鸭头：峰后回踩不破 MA60 ─────────────
        if n - 1 - neck_peak_idx < 2:
            return result
        head_low_idx = min(range(neck_peak_idx + 1, n), key=lambda i: lows[i])
        head_low = lows[head_low_idx]
        break_tol = float(cfg["break_tol"])
        ma60_at_low = ma60[head_low_idx]
        ma60_held = bool(ma60_at_low and head_low >= ma60_at_low * (1 - break_tol))
        # 鸭鼻孔：回踩期 MA5 一度下穿 MA10
        nostril = False
        for i in range(neck_peak_idx + 1, n):
            if ma5[i] is None or ma10[i] is None or ma5[i - 1] is None or ma10[i - 1] is None:
                continue
            if ma5[i - 1] >= ma10[i - 1] and ma5[i] < ma10[i]:
                nostril = True
                break
        if not ma60_held or not nostril:
            return result
        result["head"] = {
            "low_ts": int(bars[head_low_idx].get("ts", 0)),
            "low_price": round(head_low, 4),
            "ma60_held": True,
        }
        result["stop"] = round(head_low, 4)
        result["phase"] = "head"

        # ── 3) 鸭嘴张开：近 mouth_window 根内 MA5 重新上穿 MA10 + 放量收阳 ──
        mouth_window = int(cfg["mouth_window"])
        recross = False
        for i in range(n - 1, max(n - 1 - mouth_window, head_low_idx), -1):
            if ma5[i] is None or ma10[i] is None or ma5[i - 1] is None or ma10[i - 1] is None:
                continue
            if ma5[i - 1] <= ma10[i - 1] and ma5[i] > ma10[i]:
                recross = True
                break
        if not recross:
            return result
        last = bars[-1]
        last_close = closes[-1]
        vol_ratio = _vol_ratio(vols)
        if last_close > float(last["open"]) and vol_ratio >= float(cfg["ignite_vol_ratio"]):
            result["phase"] = "mouth"
            result["trigger"] = {
                "ts": int(last.get("ts", 0)),
                "price": round(last_close, 4),
                "vol_ratio": round(vol_ratio, 4),
            }
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_laoyatou", "DEFAULTS"]
