"""量柱战法检测（量学：黄金柱/倍量柱）：倍量阳柱后三日不破实体半位且缩量 → 黄金柱，回踩不破柱顶为买点。

状态机：none → candidate（倍量柱出现）→ golden（黄金柱成立）→ trigger（回踩企稳收阳，买点触发）

判定规则（参数可覆盖）：
1. 倍量柱（将军柱）：近 lookback 根内，成交量 ≥ 前 5 日均量 × vol_mult（默认1.9）且收阳，
   取最近一根满足条件的 K 线为候选柱。
2. 黄金柱确认：柱后 confirm_bars（默认3）日，每日最低价 ≥ 柱体半位（(open+close)/2），
   且三日缩量（均量 < 柱量 × shrink，默认0.8）。
3. 买点（trigger）：黄金柱成立后回踩（低点 ≤ 柱顶 × (1+touch_tol)）不破柱顶
   （low ≥ 柱收盘价 × (1-break_tol)），最新 K 收阳企稳。

输出：
{
    "phase": "none"|"candidate"|"golden"|"trigger",
    "pillar": {"ts","open","close","high","low","vol","vol_ratio","half"} | None,
    "guard":  {"bars","held","avg_vol_ratio"} | None,
    "trigger": {"ts","price"} | None,
    "stop":   柱体半位 | None,
    "target": 柱顶 + (柱顶 - 半位) | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides

DEFAULTS: dict[str, float | int] = {
    "lookback": 30,
    "vol_mult": 1.9,        # 倍量阈值
    "vol_ma": 5,            # 均量基准
    "confirm_bars": 3,      # 黄金柱确认天数
    "shrink": 0.8,          # 确认期缩量阈值
    "touch_tol": 0.02,      # 回踩柱顶容差
    "break_tol": 0.03,      # 跌破柱顶容差
    "min_body": 0.02,       # 柱体最小涨幅（过滤假倍量）
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "pillar": None,
        "guard": None,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_liangzhu(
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
        opens = [float(b["open"]) for b in bars]
        closes = [float(b["close"]) for b in bars]
        highs = [float(b["high"]) for b in bars]
        lows = [float(b["low"]) for b in bars]
        vols = [float(b.get("volume", 0) or 0) for b in bars]

        lb = min(int(cfg["lookback"]), n - 2)
        vma_n = int(cfg["vol_ma"])
        vol_mult = float(cfg["vol_mult"])
        confirm = int(cfg["confirm_bars"])

        # ── 1) 找最近的倍量阳柱（需留 confirm 根确认期）──
        pillar_idx = -1
        for i in range(n - 1 - confirm, n - lb, -1):
            if i < vma_n:
                continue
            vma = sum(vols[i - vma_n:i]) / vma_n
            if vma <= 0:
                continue
            body_gain = (closes[i] - opens[i]) / opens[i] if opens[i] > 0 else 0.0
            if vols[i] >= vma * vol_mult and closes[i] > opens[i] and body_gain >= float(cfg["min_body"]):
                pillar_idx = i
                break
        if pillar_idx < 0:
            return result

        half = (opens[pillar_idx] + closes[pillar_idx]) / 2.0
        top = closes[pillar_idx]
        vma = sum(vols[pillar_idx - vma_n:pillar_idx]) / vma_n
        result["pillar"] = {
            "ts": int(bars[pillar_idx].get("ts", 0)),
            "open": round(opens[pillar_idx], 4),
            "close": round(closes[pillar_idx], 4),
            "high": round(highs[pillar_idx], 4),
            "low": round(lows[pillar_idx], 4),
            "vol": round(vols[pillar_idx], 2),
            "vol_ratio": round(vols[pillar_idx] / vma, 4) if vma > 0 else None,
            "half": round(half, 4),
        }
        result["stop"] = round(half, 4)
        result["target"] = round(top + (top - half), 4)
        result["phase"] = "candidate"

        # ── 2) 黄金柱确认：柱后 confirm 日守住半位 + 缩量 ──
        guard_bars = bars[pillar_idx + 1: pillar_idx + 1 + confirm]
        if len(guard_bars) < confirm:
            return result
        held = all(float(b["low"]) >= half for b in guard_bars)
        g_vols = [float(b.get("volume", 0) or 0) for b in guard_bars]
        avg_gvol = sum(g_vols) / len(g_vols)
        shrink_ratio = avg_gvol / vols[pillar_idx] if vols[pillar_idx] > 0 else 1.0
        result["guard"] = {
            "bars": confirm,
            "held": held,
            "avg_vol_ratio": round(shrink_ratio, 4),
        }
        if not held or shrink_ratio > float(cfg["shrink"]):
            return result
        result["phase"] = "golden"

        # ── 3) 买点：回踩不破柱顶，企稳收阳 ─────────────
        after_idx = pillar_idx + 1 + confirm
        if after_idx >= n:
            return result
        seg_lows = lows[after_idx:]
        pb_low = min(seg_lows) if seg_lows else closes[-1]
        touch_tol = float(cfg["touch_tol"])
        break_tol = float(cfg["break_tol"])
        # 曾回踩贴近柱顶 且 全程未有效跌破柱顶
        touched = pb_low <= top * (1 + touch_tol)
        intact = pb_low >= top * (1 - break_tol)
        last = bars[-1]
        stable = closes[-1] > float(last["open"]) and lows[-1] <= top * (1 + touch_tol + 0.01)
        if touched and intact and stable:
            result["phase"] = "trigger"
            result["trigger"] = {"ts": int(last.get("ts", 0)), "price": round(closes[-1], 4)}
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_liangzhu", "DEFAULTS"]
