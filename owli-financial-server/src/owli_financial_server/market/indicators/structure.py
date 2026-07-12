"""市场结构识别：Swing 高低点、SMC BOS/CHoCH、订单块、FVG、供需区。

所有函数基于纯 Python 分形 + ATR 容差判定，无 talib 依赖，
可与 talib 通道并存。返回结构直接被 UI 绘图 pipeline 消费。
"""
from __future__ import annotations

from typing import Any

from .basic import _atr


def _find_swings(
    bars: list[dict[str, Any]], left: int = 3, right: int = 3,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """fractal 分形：中心点 K 线 high/low 严格高于/低于左右 left/right 根。"""
    highs: list[dict[str, Any]] = []
    lows: list[dict[str, Any]] = []
    n = len(bars)
    for i in range(left, n - right):
        h = float(bars[i]["high"])
        l = float(bars[i]["low"])
        is_high = all(h > float(bars[j]["high"]) for j in range(i - left, i)) \
            and all(h >= float(bars[j]["high"]) for j in range(i + 1, i + right + 1))
        is_low = all(l < float(bars[j]["low"]) for j in range(i - left, i)) \
            and all(l <= float(bars[j]["low"]) for j in range(i + 1, i + right + 1))
        if is_high:
            highs.append({"ts": int(bars[i]["ts"]), "price": h, "index": i, "strength": min(3, left)})
        if is_low:
            lows.append({"ts": int(bars[i]["ts"]), "price": l, "index": i, "strength": min(3, left)})
    return highs, lows


def _detect_bos_choch(
    bars: list[dict[str, Any]],
    swing_highs: list[dict[str, Any]],
    swing_lows: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """基于最近若干 swing 判定 BOS（结构突破）和 CHoCH（结构反转）。"""
    bos: list[dict[str, Any]] = []
    choch: list[dict[str, Any]] = []
    if not bars:
        return bos, choch

    # 合并 swings 按 index 排序，附加 kind
    seq = ([{**s, "kind": "high"} for s in swing_highs]
           + [{**s, "kind": "low"} for s in swing_lows])
    seq.sort(key=lambda x: x["index"])
    if len(seq) < 3:
        return bos, choch

    for i in range(2, len(seq)):
        prev = seq[i - 2]
        cur = seq[i - 1]
        nxt = seq[i]
        # 上升结构 BOS：连续两个 high 后 close 突破上一个 high
        if prev["kind"] == "high" and cur["kind"] == "high" and cur["price"] > prev["price"]:
            # 找 cur 之后是否 close > cur.price
            for j in range(cur["index"] + 1, len(bars)):
                if float(bars[j]["close"]) > cur["price"]:
                    bos.append({"ts": int(bars[j]["ts"]), "price": cur["price"], "direction": "up"})
                    break
        if prev["kind"] == "low" and cur["kind"] == "low" and cur["price"] < prev["price"]:
            for j in range(cur["index"] + 1, len(bars)):
                if float(bars[j]["close"]) < cur["price"]:
                    bos.append({"ts": int(bars[j]["ts"]), "price": cur["price"], "direction": "down"})
                    break
        # CHoCH：high→low→high 且新 high 突破之前 low 之前的 high（简化：方向切换）
        if prev["kind"] == "high" and cur["kind"] == "low" and nxt["kind"] == "high":
            if nxt["price"] > prev["price"]:
                choch.append({"ts": int(nxt["ts"]), "price": nxt["price"], "direction": "up"})
        if prev["kind"] == "low" and cur["kind"] == "high" and nxt["kind"] == "low":
            if nxt["price"] < prev["price"]:
                choch.append({"ts": int(nxt["ts"]), "price": nxt["price"], "direction": "down"})
    # 去重（同 ts 保留最后一个）
    def _dedup(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: dict[int, dict[str, Any]] = {}
        for it in items:
            seen[it["ts"]] = it
        return list(seen.values())
    return _dedup(bos)[-6:], _dedup(choch)[-6:]


def _detect_order_blocks(
    bars: list[dict[str, Any]],
    bos_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """订单块：BOS 之前最近一根反向 K 线区间。"""
    ob: list[dict[str, Any]] = []
    if not bars or not bos_events:
        return ob
    ts_to_index = {int(b["ts"]): i for i, b in enumerate(bars)}
    for ev in bos_events[-4:]:
        idx = ts_to_index.get(int(ev["ts"]))
        if idx is None:
            continue
        direction = ev["direction"]
        # 向前找最近一根反向 K 线
        for j in range(idx - 1, max(0, idx - 30), -1):
            o = float(bars[j]["open"])
            c = float(bars[j]["close"])
            if direction == "up" and c < o:  # 上涨 BOS 前的最后一根阴线
                ob.append({
                    "from": int(bars[j]["ts"]),
                    "to": int(bars[idx]["ts"]),
                    "top": float(bars[j]["high"]),
                    "bottom": float(bars[j]["low"]),
                    "direction": "bull",
                })
                break
            if direction == "down" and c > o:
                ob.append({
                    "from": int(bars[j]["ts"]),
                    "to": int(bars[idx]["ts"]),
                    "top": float(bars[j]["high"]),
                    "bottom": float(bars[j]["low"]),
                    "direction": "bear",
                })
                break
    return ob


def _detect_fvg(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """公允价值缺口（FVG）：三根 K 线中 K1.high < K3.low 或 K1.low > K3.high。"""
    out: list[dict[str, Any]] = []
    n = len(bars)
    for i in range(2, n):
        h1 = float(bars[i - 2]["high"])
        l1 = float(bars[i - 2]["low"])
        h3 = float(bars[i]["high"])
        l3 = float(bars[i]["low"])
        if h1 < l3:
            out.append({
                "from": int(bars[i - 2]["ts"]),
                "to": int(bars[i]["ts"]),
                "top": l3,
                "bottom": h1,
                "direction": "bull",
            })
        elif l1 > h3:
            out.append({
                "from": int(bars[i - 2]["ts"]),
                "to": int(bars[i]["ts"]),
                "top": l1,
                "bottom": h3,
                "direction": "bear",
            })
    # 只保留近 40 根内的 FVG
    if bars:
        min_ts = int(bars[max(0, n - 40)]["ts"])
        out = [x for x in out if x["from"] >= min_ts]
    return out[-8:]


def analyze_structure(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """综合 swing / BOS / CHoCH / OB / FVG 结果。"""
    if not bars or len(bars) < 10:
        return {}
    swings_h, swings_l = _find_swings(bars, left=3, right=3)
    bos, choch = _detect_bos_choch(bars, swings_h, swings_l)
    ob = _detect_order_blocks(bars, bos)
    fvg = _detect_fvg(bars)
    # 保留最近 12 个 swing，UI 侧渲染够用
    return {
        "swingHighs": swings_h[-12:],
        "swingLows": swings_l[-12:],
        "bos": bos,
        "choch": choch,
        "orderBlocks": ob,
        "fvg": fvg,
    }


def nearest_swing(structure: dict[str, Any], last_price: float, side: str = "low") -> dict[str, Any] | None:
    """从 structure 中挑选距离 last_price 最近的 swing high/low，供 playbook 使用。"""
    key = "swingLows" if side == "low" else "swingHighs"
    items = structure.get(key, [])
    if not items:
        return None
    if side == "low":
        candidates = [x for x in items if x["price"] < last_price]
    else:
        candidates = [x for x in items if x["price"] > last_price]
    if not candidates:
        return None
    return min(candidates, key=lambda x: abs(x["price"] - last_price))


__all__ = ["analyze_structure", "nearest_swing"]

# _atr 引入用于将来扩展（如加权容差），当前实现直接使用分形
_ = _atr
