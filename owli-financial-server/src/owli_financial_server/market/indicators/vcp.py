"""VCP 波动收缩检测（Minervini 体系）：回调幅度逐次收敛 + 成交量递减 + 放量突破 pivot。

状态机：none → contracting（收缩中）→ breakout（放量突破 pivot，买点触发）

判定规则（参数可覆盖）：
1. 收缩序列：复用 swing 分形点，取最近 2~4 段"高点→回调低点"的回调，
   幅度 = (前高-回调低)/前高，要求逐次递减（后一段 < 前一段 × shrink_ratio，默认0.8），
   且首次回调幅度 ≤ max_first_retrace（默认0.35）、末次 ≤ max_last_retrace（默认0.10）。
2. 成交量递减：每段回调期均量 < 前一段回调期（或拉升期）均量 × 1.0（严格递减放宽为不增）。
3. 收紧：近 tight_bars（默认5）根振幅（最高-最低）/收盘 ≤ ATR 占比阈值（缩量小阴小阳）。
4. 突破（breakout）：最新 K 收阳、量比 ≥ ignite_vol_ratio（默认1.5）、
   收盘 > pivot（最近一次回调前的波段高点）。

输出：
{
    "phase": "none"|"contracting"|"breakout",
    "contractions": [回调幅度列表, 如 0.25, 0.12, 0.06],
    "pivot":  突破位 | None,
    "pivot_ts": pivot 点时间 | None,
    "vol_declining": bool,
    "trigger": {"ts","price","vol_ratio"} | None,
    "stop":   末次收缩低点 | None,
    "target": pivot + (pivot - 末次低点) | None,
    "params": {...},
}
"""
from __future__ import annotations

from typing import Any

from ._utils import _apply_overrides, _vol_ratio
from .basic import _atr
from .structure import _find_swings

DEFAULTS: dict[str, float | int] = {
    "lookback": 90,
    "swing_left": 3,
    "swing_right": 3,
    "min_contractions": 2,
    "max_contractions": 4,
    "shrink_ratio": 0.8,
    "max_first_retrace": 0.35,
    "max_last_retrace": 0.10,
    "tight_bars": 5,
    "tight_atr_mult": 1.5,     # 近 tight_bars 振幅 ≤ ATR × 此倍数
    "ignite_vol_ratio": 1.5,
}


def _empty(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "phase": "none",
        "contractions": [],
        "pivot": None,
        "pivot_ts": None,
        "vol_declining": False,
        "trigger": None,
        "stop": None,
        "target": None,
        "params": params,
    }


def detect_vcp(
    bars: list[dict[str, Any]],
    indicators: dict[str, Any] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    cfg = _apply_overrides(DEFAULTS, overrides)
    result = _empty(cfg)
    n = len(bars)
    if n < 50:
        return result

    try:
        lb = min(int(cfg["lookback"]), n)
        seg = bars[-lb:]
        closes = [float(b["close"]) for b in seg]
        highs = [float(b["high"]) for b in seg]
        lows = [float(b["low"]) for b in seg]
        vols = [float(b.get("volume", 0) or 0) for b in seg]

        s_highs, s_lows = _find_swings(seg, int(cfg["swing_left"]), int(cfg["swing_right"]))
        if len(s_highs) < 2 or len(s_lows) < int(cfg["min_contractions"]):
            return result

        # ── 1) 构造交替的 高→低→高→低 序列，取最近几段回调 ──
        # 按时间合并 swing 点
        pts: list[dict[str, Any]] = []
        for p in s_highs:
            pts.append({"index": p["index"], "ts": p["ts"], "price": p["price"], "kind": "H"})
        for p in s_lows:
            pts.append({"index": p["index"], "ts": p["ts"], "price": p["price"], "kind": "L"})
        pts.sort(key=lambda x: x["index"])
        # 去除连续同类（保留更极端者）
        merged: list[dict[str, Any]] = []
        for p in pts:
            if merged and merged[-1]["kind"] == p["kind"]:
                if p["kind"] == "H" and p["price"] > merged[-1]["price"]:
                    merged[-1] = p
                elif p["kind"] == "L" and p["price"] < merged[-1]["price"]:
                    merged[-1] = p
                continue
            merged.append(p)
        # 最近 max_contractions+1 个高点与对应回调低点
        max_c = int(cfg["max_contractions"])
        retraces: list[dict[str, Any]] = []
        for i in range(len(merged) - 1):
            if merged[i]["kind"] == "H" and merged[i + 1]["kind"] == "L":
                h, l = merged[i], merged[i + 1]
                depth = (h["price"] - l["price"]) / h["price"] if h["price"] > 0 else 0.0
                retraces.append({
                    "high_idx": h["index"], "high_ts": h["ts"], "high": h["price"],
                    "low_idx": l["index"], "low_ts": l["ts"], "low": l["price"],
                    "depth": depth,
                })
        if len(retraces) < int(cfg["min_contractions"]):
            return result
        recent = retraces[-max_c:]

        # 收缩校验：逐次递减
        min_c = int(cfg["min_contractions"])
        chosen: list[dict[str, Any]] | None = None
        for cnt in range(len(recent), min_c - 1, -1):
            cand = recent[-cnt:]
            depths = [r["depth"] for r in cand]
            ok = all(depths[i + 1] < depths[i] * float(cfg["shrink_ratio"]) for i in range(len(depths) - 1))
            if ok and depths[0] <= float(cfg["max_first_retrace"]) and depths[-1] <= float(cfg["max_last_retrace"]):
                chosen = cand
                break
        if not chosen:
            return result
        result["contractions"] = [round(r["depth"], 4) for r in chosen]

        # ── 2) 成交量递减 ─────────────────────────────
        seg_vols: list[float] = []
        prev_end = max(0, chosen[0]["high_idx"] - 1)
        for r in chosen:
            v = vols[prev_end:r["low_idx"] + 1]
            seg_vols.append(sum(v) / len(v) if v else 0.0)
            prev_end = r["low_idx"] + 1
        vol_declining = all(seg_vols[i + 1] <= seg_vols[i] * 1.05 for i in range(len(seg_vols) - 1))
        result["vol_declining"] = vol_declining

        last_r = chosen[-1]
        result["pivot"] = round(last_r["high"], 4)
        result["pivot_ts"] = int(last_r["high_ts"])
        result["stop"] = round(last_r["low"], 4)
        result["target"] = round(last_r["high"] + (last_r["high"] - last_r["low"]), 4)

        # ── 3) 收紧（缩量小实体）────────────────────────
        tight_bars = int(cfg["tight_bars"])
        # 优先复用 indicators 已计算的 ATR(14)
        atr = (indicators or {}).get("atr")
        if atr is None:
            atr = _atr(highs, lows, closes, 14)
        if atr is None:
            return result
        rng = max(highs[-tight_bars:]) - min(lows[-tight_bars:])
        tight = rng <= atr * float(cfg["tight_atr_mult"]) * (tight_bars / 3.0)
        if not (tight and vol_declining):
            return result
        result["phase"] = "contracting"

        # ── 4) 放量突破 pivot ─────────────────────────
        last = seg[-1]
        last_close = closes[-1]
        vol_ratio = _vol_ratio(vols)
        if (
            last_close > float(last["open"])
            and last_close > last_r["high"]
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


__all__ = ["detect_vcp", "DEFAULTS"]
