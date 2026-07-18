"""梅开二度形态检测：第一波放量拉升 → 缩量回踩 → 放量再启动（经典二波战法）。

状态机：none → wave1（第一波确认）→ pullback（缩量回踩中）→ ignition（放量再启动，信号触发）

判定规则（参数可通过 inputs 覆盖）：
1. 第一波拉升：近 lookback 根内最高点为峰（排除最后3根，需留回踩时间），
   峰前 wave1_max_bars 内最低点为起点，涨幅 ≥ wave1_min_gain（默认20%）。
2. 缩量回踩：峰后最低价回撤第一波涨幅的 retrace_min~retrace_max（默认0.236~0.618），
   回调期均量 < 上升期均量 × pullback_shrink（默认0.8）；统计是否守住 MA20（允许3%穿透）。
   回踩深度 > retrace_max 视为形态破坏（phase=none）。
3. 再启动：最新K收阳 且 量比 ≥ ignite_vol_ratio（默认1.5） 且
   （收盘站上回踩期最高收盘 或 距前高 ≤ ignite_near_high，默认5%）。

输出结构：
{
    "phase": "none"|"wave1"|"pullback"|"ignition",
    "wave1":   {"start_ts", "start_price", "peak_ts", "peak_price", "gain", "bars"} | None,
    "pullback": {"start_ts", "low_ts", "low_price", "retrace",
                 "avg_vol_ratio", "ma20_held"} | None,
    "neckline": 前高颈线价 | None,
    "trigger":  {"ts", "price", "vol_ratio"} | None,   # 仅 ignition
    "target":   等幅目标（颈线 + 颈线与回踩低差额） | None,
    "score":    0~1 形态质量分（第一波强度/缩量/回踩深度/启动量能加权）,
    "params":   实际使用的参数,
}
"""
from __future__ import annotations

from typing import Any

DEFAULTS: dict[str, float | int] = {
    "lookback": 120,          # 回看K线数
    "wave1_min_gain": 0.20,   # 第一波最小涨幅
    "wave1_max_bars": 60,     # 第一波最大持续K线数
    "retrace_min": 0.236,     # 回踩深度下限（相对第一波涨幅）
    "retrace_max": 0.618,     # 回踩深度上限
    "pullback_shrink": 0.8,   # 回调期均量 / 上升期均量 上限
    "ignite_vol_ratio": 1.5,  # 启动日量比下限
    "ignite_near_high": 0.05, # 距前高多少以内视为再启动
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "wave1": None,
        "pullback": None,
        "neckline": None,
        "trigger": None,
        "target": None,
        "score": 0.0,
        "params": params,
    }


def detect_meikaierdu(bars: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    """梅开二度形态检测入口。"""
    cfg = dict(DEFAULTS)
    for k, v in overrides.items():
        if k in cfg and isinstance(v, (int, float)):
            cfg[k] = v

    result = _empty(cfg)
    n = len(bars)
    if n < 40:
        return result

    try:
        lb = min(int(cfg["lookback"]), n)
        seg = bars[-lb:]
        highs = [float(b["high"]) for b in seg]
        lows = [float(b["low"]) for b in seg]
        closes = [float(b["close"]) for b in seg]
        vols = [float(b.get("volume", 0) or 0) for b in seg]
        m = len(seg)

        # ── 1) 第一波：峰 = 区间内最高点（排除最后3根）────────────────
        if m < 10:
            return result
        peak_idx = max(range(m - 3), key=lambda i: highs[i])
        peak = highs[peak_idx]
        s0 = max(0, peak_idx - int(cfg["wave1_max_bars"]))
        start_idx = min(range(s0, peak_idx + 1), key=lambda i: lows[i])
        start = lows[start_idx]
        gain = (peak - start) / start if start > 0 else 0.0
        if gain < float(cfg["wave1_min_gain"]) or peak_idx - start_idx < 5:
            return result

        result["wave1"] = {
            "start_ts": int(seg[start_idx].get("ts", 0)),
            "start_price": round(start, 4),
            "peak_ts": int(seg[peak_idx].get("ts", 0)),
            "peak_price": round(peak, 4),
            "gain": round(gain, 4),
            "bars": peak_idx - start_idx,
        }
        result["neckline"] = round(peak, 4)

        # 峰后不足2根 → 第一波进行中/刚见顶
        if peak_idx + 2 >= m:
            result["phase"] = "wave1"
            return result

        # ── 2) 回踩：峰后最低点 ────────────────────────────────
        pb_idx = min(range(peak_idx + 1, m), key=lambda i: lows[i])
        pb_low = lows[pb_idx]
        retrace = (peak - pb_low) / (peak - start) if peak > start else 1.0

        wave1_bars = peak_idx - start_idx + 1
        wave1_vol = sum(vols[start_idx:peak_idx + 1]) / wave1_bars if wave1_bars else 0.0
        pb_vols = vols[peak_idx + 1:pb_idx + 1]
        pb_vol = sum(pb_vols) / len(pb_vols) if pb_vols else 0.0
        shrink = pb_vol / wave1_vol if wave1_vol > 0 else 1.0

        # MA20 守住判定（允许 3% 穿透）
        ma20_held = True
        if pb_idx >= 19:
            ma20_at_pb = sum(closes[pb_idx - 19:pb_idx + 1]) / 20
            ma20_held = pb_low >= ma20_at_pb * 0.97

        result["pullback"] = {
            "start_ts": int(seg[peak_idx].get("ts", 0)),
            "low_ts": int(seg[pb_idx].get("ts", 0)),
            "low_price": round(pb_low, 4),
            "retrace": round(retrace, 4),
            "avg_vol_ratio": round(shrink, 4),
            "ma20_held": ma20_held,
        }

        # 回踩过深 → 形态破坏
        if retrace > float(cfg["retrace_max"]):
            result["phase"] = "none"
            return result
        result["phase"] = "pullback"

        # ── 3) 再启动 ─────────────────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        last_open = float(last["open"])
        vol_base = sum(vols[-20:]) / 20 if m >= 20 else (sum(vols) / m if m else 0.0)
        vol_ratio = vols[-1] / vol_base if vol_base > 0 else 1.0
        pb_high_close = max(closes[peak_idx:m]) if peak_idx < m else peak
        near_high = (peak - last_close) / peak <= float(cfg["ignite_near_high"]) if peak > 0 else False
        breakout = last_close >= pb_high_close or near_high
        shrink_ok = shrink <= float(cfg["pullback_shrink"])
        ignite = (
            last_close > last_open
            and vol_ratio >= float(cfg["ignite_vol_ratio"])
            and breakout
            and pb_idx < m - 1
            and shrink_ok
        )
        if not ignite:
            return result

        result["phase"] = "ignition"
        result["trigger"] = {
            "ts": int(last.get("ts", 0)),
            "price": round(last_close, 4),
            "vol_ratio": round(vol_ratio, 2),
        }
        # 等幅目标：颈线 + (颈线 - 回踩低)
        result["target"] = round(peak + (peak - pb_low), 4)

        # 形态质量分：第一波强度30% + 缩量30% + 回踩深度(接近0.382)20% + 启动量能20%
        in_range = float(cfg["retrace_min"]) <= retrace <= float(cfg["retrace_max"])
        score = 0.0
        score += min(gain / 0.5, 1.0) * 0.3
        score += (1.0 - min(shrink, 1.0)) * 0.3
        if in_range:
            score += max(0.0, 1.0 - abs(retrace - 0.382) / 0.382) * 0.2
        score += min(vol_ratio / 3.0, 1.0) * 0.2
        result["score"] = round(max(0.0, min(score, 1.0)), 3)
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_meikaierdu", "DEFAULTS"]
