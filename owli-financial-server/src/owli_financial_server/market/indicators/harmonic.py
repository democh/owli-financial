"""谐波形态检测：Gartley / Bat / Crab（斐波那契比例的多段结构，D 点 PRZ 反转）。

算法：
1. 复用 swing 分形点（left/right 默认 4），取最近 5 个严格交替的已确认 swing 点 X-A-B-C-D
   （D 点必须为已确认 swing，且距最新 K 线不超过 swing_right+2 根以保证 PRZ 时效）。
2. 比例匹配（容差 ratio_tol，默认 ±8%）：
   - Gartley: B=XA×0.618,  D=XA×0.786, D=BC×1.272~1.618
   - Bat:     B=XA×0.382~0.50, D=XA×0.886, D=BC×1.618~2.618
   - Crab:    B=XA×0.382~0.618, D=XA×1.618, D=BC×2.618~3.618
3. 方向：X→A 向上为看跌形态（D 点为卖出 PRZ），X→A 向下为看涨形态（D 点为买入 PRZ）。
4. 触发：最新 K 在 PRZ 内出现反转（看涨形态收阳 / 看跌形态收阴）。

输出：
{
    "pattern": "gartley"|"bat"|"crab"|null,
    "direction": "bull"|"bear"|null,    # bull = D 点买入
    "points": {"X":{ts,price},"A":{...},"B":{...},"C":{...},"D":{...}} | null,
    "ratios": {"b_xa","d_xa","d_bc"},
    "prz": {"low","high"} | null,
    "trigger": {"ts","price"} | null,
    "stop":   D 点外侧（X 之外 ×1.1 缓冲） | null,
    "target1": AD×0.382 回撤位 | null,
    "target2": AD×0.618 回撤位 | null,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides
from .structure import _find_swings

DEFAULTS: dict[str, float | int] = {
    "lookback": 120,
    "swing_left": 4,
    "swing_right": 4,
    "ratio_tol": 0.08,       # 比例匹配容差（相对）
}

# 各形态比例定义：B/XA、(D/XA)、D/BC 范围
_PATTERNS: dict[str, dict[str, tuple[float, float]]] = {
    "gartley": {"b_xa": (0.586, 0.65), "d_xa": (0.75, 0.83), "d_bc": (1.272, 1.618)},
    "bat":     {"b_xa": (0.35, 0.53), "d_xa": (0.85, 0.92), "d_bc": (1.618, 2.618)},
    "crab":    {"b_xa": (0.35, 0.65), "d_xa": (1.55, 1.70), "d_bc": (2.618, 3.618)},
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "pattern": None,
        "direction": None,
        "points": None,
        "ratios": None,
        "prz": None,
        "trigger": None,
        "stop": None,
        "target1": None,
        "target2": None,
        "params": params,
    }


def _in(value: float, lo: float, hi: float, tol: float) -> bool:
    """值是否落在 [lo×(1-tol), hi×(1+tol)] 容差区间内。"""
    return lo * (1 - tol) <= value <= hi * (1 + tol)


def detect_harmonic(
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
        s_highs, s_lows = _find_swings(seg, int(cfg["swing_left"]), int(cfg["swing_right"]))

        # 合并排序 + 去连续同类（保留更极端）
        pts: list[dict[str, Any]] = []
        for p in s_highs:
            pts.append({"index": p["index"], "ts": p["ts"], "price": p["price"], "kind": "H"})
        for p in s_lows:
            pts.append({"index": p["index"], "ts": p["ts"], "price": p["price"], "kind": "L"})
        pts.sort(key=lambda x: x["index"])
        merged: list[dict[str, Any]] = []
        for p in pts:
            if merged and merged[-1]["kind"] == p["kind"]:
                if p["kind"] == "H" and p["price"] > merged[-1]["price"]:
                    merged[-1] = p
                elif p["kind"] == "L" and p["price"] < merged[-1]["price"]:
                    merged[-1] = p
                continue
            merged.append(p)
        if len(merged) < 5:
            return result
        x, a, b, c, d = merged[-5:]

        # 方向：X→A 向上（X 低 A 高）= 看跌形态；向下 = 看涨形态
        if x["kind"] == "L" and a["kind"] == "H":
            direction = "bear"
        elif x["kind"] == "H" and a["kind"] == "L":
            direction = "bull"
        else:
            return result

        xa = abs(a["price"] - x["price"])
        if xa <= 0:
            return result
        ab = abs(b["price"] - a["price"])
        bc = abs(c["price"] - b["price"])
        cd = abs(d["price"] - c["price"])
        b_xa = ab / xa
        d_xa = abs(d["price"] - a["price"]) / xa
        d_bc = cd / bc if bc > 0 else 0.0

        tol = float(cfg["ratio_tol"])
        matched = None
        for name, spec in _PATTERNS.items():
            if (
                _in(b_xa, *spec["b_xa"], tol)
                and _in(d_xa, *spec["d_xa"], tol)
                and _in(d_bc, *spec["d_bc"], tol)
            ):
                matched = name
                break
        if not matched:
            return result

        # D 点必须未过期：D 之后 K 线数不超过 swing_right+2（保证 PRZ 时效）
        if len(seg) - 1 - d["index"] > int(cfg["swing_right"]) + 2:
            return result

        result["pattern"] = matched
        result["direction"] = direction
        result["points"] = {
            k: {"ts": int(p["ts"]), "price": round(p["price"], 4)}
            for k, p in (("X", x), ("A", a), ("B", b), ("C", c), ("D", d))
        }
        result["ratios"] = {"b_xa": round(b_xa, 4), "d_xa": round(d_xa, 4), "d_bc": round(d_bc, 4)}

        # PRZ：D 点 ± 0.2×ATR 简化为 ±CD×0.1
        prz_pad = cd * 0.1
        result["prz"] = {"low": round(d["price"] - prz_pad, 4), "high": round(d["price"] + prz_pad, 4)}
        ad = abs(d["price"] - a["price"])
        if direction == "bull":
            result["stop"] = round(d["price"] - ad * 0.1, 4)
            result["target1"] = round(d["price"] + ad * 0.382, 4)
            result["target2"] = round(d["price"] + ad * 0.618, 4)
        else:
            result["stop"] = round(d["price"] + ad * 0.1, 4)
            result["target1"] = round(d["price"] - ad * 0.382, 4)
            result["target2"] = round(d["price"] - ad * 0.618, 4)

        # 触发：最新 K 反转（bull 收阳 / bear 收阴）且价格处于 PRZ 附近
        last = seg[-1]
        last_close = float(last["close"])
        last_open = float(last["open"])
        near_prz = result["prz"]["low"] <= last_close <= result["prz"]["high"]
        reversal = (direction == "bull" and last_close > last_open) or (direction == "bear" and last_close < last_open)
        if near_prz and reversal:
            result["trigger"] = {"ts": int(last.get("ts", 0)), "price": round(last_close, 4)}
        return result
    except Exception:
        return _empty(cfg)


__all__ = ["detect_harmonic", "DEFAULTS"]
