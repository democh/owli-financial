"""缠论核心引擎（标准规则）：K线包含处理 → 分型 → 笔 → 中枢(延伸/破坏) → MACD面积背驰 → 买卖点 → 线段 → 趋势。

相对旧版的强化：
- 包含处理：方向未确立时按向上合并，确立后按方向合并；合并K保留 raw_start/raw_end
  （原始 bars 索引范围），供 MACD 面积按原始时间轴累计。
- 分型：标准顶底分型（中间K线 high 与 low 同时最高/最低）。
- 笔：分型严格交替、同向分型保留更极端者、顶底合并K间距 ≥4（分型间至少一根独立K线）。
- 中枢：连续三笔重叠建立（ZG/ZD），支持任意笔数延伸；向上离开且回踩不进 ZG →
  三买确认破坏，向下对称；pen_count ≥ 9 标记 extended（级别扩展）。
- 背驰：按笔的原始 bars 范围累计 MACD 柱（hist）真实面积，相邻同向笔
  "价格更极端 + 面积 < 前段 × 0.8" 判定，输出 area1/area2。
- 买卖点：一/二/三买 + 一/二/三卖（对称规则）。
- 线段：笔端点二次 zigzag 聚合的大级别走势段。
- 趋势：最近线段方向 + 现价与最近中枢的位置关系。

所有函数基于纯 Python 实现，无 talib 依赖。
返回结构直接被 DSL 引擎和 UI 绘图 pipeline 消费。
"""
from __future__ import annotations

import logging
from typing import Any

from .basic import _ema_series

logger = logging.getLogger(__name__)

# 顶底分型间最小合并K间距（缠论：分型间至少一根独立K线）
_MIN_PEN_GAP = 4
# 背驰面积阈值：第二段面积 < 第一段 × ratio 才算背驰
_DIVERGENCE_AREA_RATIO = 0.8


def _empty_result() -> dict[str, Any]:
    return {
        "pens": [],
        "centers": [],
        "divergences": [],
        "buy_points": [],
        "sell_points": [],
        "segments": [],
        "trend": {"direction": "range", "segment_direction": None, "relation_to_center": None},
    }


# ── K线包含处理 ──────────────────────────────────────────────

def _merge_included_bars(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """K线包含关系处理。

    规则：
    - 方向已确立：向上合并取高点/低点的较高值，向下合并取较低值
    - 方向未确立（序列开头）：按向上处理
    - 方向由最近的非包含关系确立（高低点同向抬升=向上，同向下降=向下）

    每根合并K保留 raw_start/raw_end：覆盖的原始 bars 索引范围。
    """
    if len(bars) < 2:
        return [
            {
                "high": float(b["high"]), "low": float(b["low"]),
                "close": float(b.get("close", b["high"])), "ts": int(b.get("ts", 0)),
                "raw_start": i, "raw_end": i,
            }
            for i, b in enumerate(bars)
        ]

    merged: list[dict[str, Any]] = []
    direction = 0  # 0=未定, 1=向上, -1=向下

    for idx, bar in enumerate(bars):
        cur = {
            "high": float(bar["high"]),
            "low": float(bar["low"]),
            "close": float(bar.get("close", bar["high"])),
            "ts": int(bar.get("ts", 0)),
            "raw_start": idx,
            "raw_end": idx,
        }
        if not merged:
            merged.append(cur)
            continue

        prev = merged[-1]
        included = (prev["high"] >= cur["high"] and prev["low"] <= cur["low"]) or \
                   (prev["high"] <= cur["high"] and prev["low"] >= cur["low"])

        if included:
            if direction >= 0:  # 向上或未定 → 取两者较高
                prev["high"] = max(prev["high"], cur["high"])
                prev["low"] = max(prev["low"], cur["low"])
            else:  # 向下 → 取两者较低
                prev["high"] = min(prev["high"], cur["high"])
                prev["low"] = min(prev["low"], cur["low"])
            prev["close"] = cur["close"]
            prev["ts"] = cur["ts"]
            prev["raw_end"] = idx
        else:
            # 非包含 → 确立方向
            if cur["high"] > prev["high"] and cur["low"] > prev["low"]:
                direction = 1
            elif cur["high"] < prev["high"] and cur["low"] < prev["low"]:
                direction = -1
            merged.append(cur)

    return merged


# ── 分型 ──────────────────────────────────────────────

def _find_fractals(merged: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """标准分型：顶=中间K high 严格最高且 low 也最高；底=中间K low 严格最低且 high 也最低。

    合并K序列已无包含关系，单K不会同时是顶与底。
    """
    fractals: list[dict[str, Any]] = []
    for i in range(1, len(merged) - 1):
        prev, cur, nxt = merged[i - 1], merged[i], merged[i + 1]
        is_top = (
            cur["high"] > prev["high"] and cur["high"] > nxt["high"]
            and cur["low"] > prev["low"] and cur["low"] > nxt["low"]
        )
        is_bottom = (
            cur["low"] < prev["low"] and cur["low"] < nxt["low"]
            and cur["high"] < prev["high"] and cur["high"] < nxt["high"]
        )
        if is_top:
            fractals.append({
                "index": i, "type": "top", "price": cur["high"], "ts": cur["ts"],
                "raw_start": cur.get("raw_start", i), "raw_end": cur.get("raw_end", i),
            })
        elif is_bottom:
            fractals.append({
                "index": i, "type": "bottom", "price": cur["low"], "ts": cur["ts"],
                "raw_start": cur.get("raw_start", i), "raw_end": cur.get("raw_end", i),
            })
    return fractals


# ── 笔 ──────────────────────────────────────────────

def _build_pens(
    merged: list[dict[str, Any]],
    fractals: list[dict[str, Any]],
    min_gap: int = _MIN_PEN_GAP,
) -> list[dict[str, Any]]:
    """严格笔构建。

    - 分型严格交替（顶→底→顶→底）
    - 同向分型保留更极端者（后顶更高则替换，后底更低则替换）
    - 相邻顶底合并K索引间距 ≥ min_gap
    - 间距不足时，若新分型比之前同向分型更极端，则回退反向分型重新比较
    """
    cleaned: list[dict[str, Any]] = []
    for raw in fractals:
        f = dict(raw)
        while True:
            if not cleaned:
                cleaned.append(f)
                break
            last = cleaned[-1]
            if f["type"] == last["type"]:
                # 同向：保留更极端者
                if (f["type"] == "top" and f["price"] >= last["price"]) or \
                   (f["type"] == "bottom" and f["price"] <= last["price"]):
                    cleaned[-1] = f
                break
            # 反向：需满足间距（原始K 索引间隔 ≥ 2，即分型间至少 1 根独立K线）
            raw_gap = f.get("raw_start", f["index"]) - last.get("raw_end", last["index"])
            if raw_gap >= 2:
                cleaned.append(f)
                break
            # 间距不足：若能找到更早前一个同向分型且 f 更极端，回退反向分型再比较
            if len(cleaned) >= 2:
                prev_same = cleaned[-2]
                if (f["type"] == "top" and f["price"] > prev_same["price"]) or \
                   (f["type"] == "bottom" and f["price"] < prev_same["price"]):
                    cleaned.pop()
                    continue
            # 否则丢弃当前分型
            break

    pens: list[dict[str, Any]] = []
    for i in range(1, len(cleaned)):
        a, b = cleaned[i - 1], cleaned[i]
        direction = "up" if b["type"] == "top" else "down"
        ma, mb = merged[a["index"]], merged[b["index"]]
        pens.append({
            "start_ts": a["ts"],
            "end_ts": b["ts"],
            "start_index": a["index"],
            "end_index": b["index"],
            "start_raw": ma["raw_start"],
            "end_raw": mb["raw_end"],
            "direction": direction,
            "high": max(a["price"], b["price"]),
            "low": min(a["price"], b["price"]),
            "start_price": a["price"],
            "end_price": b["price"],
        })
    return pens


# ── 中枢 ──────────────────────────────────────────────

def _find_centers(pens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """中枢识别：连续三笔重叠建立，支持延伸与破坏。

    - 区间：ZG = min(三笔各自高点)，ZD = max(三笔各自低点)，ZG > ZD 才成立
    - 延伸：后续笔与 [ZD, ZG] 有重叠 → 更新 end_ts/end_pen/pen_count
    - 破坏：向上完全离开且随后回踩笔低点 > ZG → 三买确认 broken/up；
            向下完全离开且随后反抽笔高点 < ZD → 三卖确认 broken/down；
            若回踩/反抽回到区间内 → 继续延伸
    """
    centers: list[dict[str, Any]] = []
    n = len(pens)
    i = 0
    while i <= n - 3:
        p1, p2, p3 = pens[i], pens[i + 1], pens[i + 2]
        zg = min(p1["high"], p2["high"], p3["high"])
        zd = max(p1["low"], p2["low"], p3["low"])
        if zg <= zd:
            i += 1
            continue

        center: dict[str, Any] = {
            "top": zg,
            "bottom": zd,
            "start_ts": p1["start_ts"],
            "end_ts": p3["end_ts"],
            "start_pen": i,
            "end_pen": i + 2,
            "pen_count": 3,
            "status": "active",
            "extended": False,
        }

        j = i + 3
        while j < n:
            p = pens[j]
            if p["low"] <= zg and p["high"] >= zd:
                # 与中枢区间有重叠 → 延伸
                center["end_ts"] = p["end_ts"]
                center["end_pen"] = j
                center["pen_count"] += 1
                j += 1
                continue
            # 整笔运行在区间之外
            if p["low"] > zg:
                if p["direction"] == "down":
                    # 回踩笔低点 > ZG → 三买确认，中枢向上破坏
                    center["status"] = "broken"
                    center["break_direction"] = "up"
                    center["break_ts"] = p["start_ts"]
                    center["end_ts"] = p["end_ts"]
                    center["end_pen"] = j
                    break
                # 向上运行笔，等待回踩笔确认
                j += 1
                continue
            # p["high"] < zd
            if p["direction"] == "up":
                # 反抽笔高点 < ZD → 三卖确认，中枢向下破坏
                center["status"] = "broken"
                center["break_direction"] = "down"
                center["break_ts"] = p["start_ts"]
                center["end_ts"] = p["end_ts"]
                center["end_pen"] = j
                break
            j += 1

        if center["pen_count"] >= 9:
            center["extended"] = True
        centers.append(center)
        i = center["end_pen"] + 1

    return centers


# ── MACD 面积背驰 ──────────────────────────────────────────────

def _macd_hist_series(closes: list[float]) -> list[float]:
    """MACD 柱（hist = (dif - dea) × 2）序列，与 closes 等长对齐。"""
    if len(closes) < 26:
        return []
    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    n = min(len(ema12), len(ema26))
    dif = [ema12[-n + i] - ema26[-n + i] for i in range(n)]
    dea = _ema_series(dif, 9)
    m = min(len(dif), len(dea))
    return [(dif[-m + i] - dea[-m + i]) * 2 for i in range(m)]


def _pen_macd_area(hist: list[float], pen: dict[str, Any]) -> float:
    """笔范围内的 MACD 柱同号面积（上升笔取正柱和，下降笔取负柱绝对值）。"""
    if not hist:
        return 0.0
    s = pen.get("start_raw")
    e = pen.get("end_raw")
    if s is None or e is None:
        return 0.0
    s = max(0, min(int(s), len(hist) - 1))
    e = max(0, min(int(e), len(hist) - 1))
    if e < s:
        s, e = e, s
    seg = hist[s:e + 1]
    if pen["direction"] == "up":
        return sum(h for h in seg if h > 0)
    return abs(sum(h for h in seg if h < 0))


def _detect_divergence(
    pens: list[dict[str, Any]],
    hist: list[float],
) -> list[dict[str, Any]]:
    """背驰检测：相邻同向笔，价格更极端但 MACD 面积 < 前段 × 0.8。

    返回 [{type: 'bull'|'bear', ts, price, area1, area2}]，按时间升序。
    """
    if len(pens) < 4:
        return []
    for p in pens:
        p["macd_area"] = round(_pen_macd_area(hist, p), 6)

    divergences: list[dict[str, Any]] = []
    for direction, kind in (("down", "bull"), ("up", "bear")):
        same = [p for p in pens if p["direction"] == direction]
        for idx in range(1, len(same)):
            p1, p2 = same[idx - 1], same[idx]
            a1 = p1.get("macd_area") or 0.0
            a2 = p2.get("macd_area") or 0.0
            if a1 <= 0:
                continue
            more_extreme = (p2["low"] < p1["low"]) if direction == "down" else (p2["high"] > p1["high"])
            if more_extreme and a2 < a1 * _DIVERGENCE_AREA_RATIO:
                divergences.append({
                    "type": kind,
                    "ts": p2["end_ts"],
                    "price": p2["low"] if direction == "down" else p2["high"],
                    "area1": round(a1, 4),
                    "area2": round(a2, 4),
                })
    divergences.sort(key=lambda d: d["ts"])
    return divergences


# ── 买卖点 ──────────────────────────────────────────────

def _detect_trade_points(
    pens: list[dict[str, Any]],
    centers: list[dict[str, Any]],
    divergences: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """缠论三类买卖点（对称规则）。

    一买/一卖：趋势末端底/顶背驰
    二买/二卖：一买后反弹回踩不破前低 / 一卖后回砸反抽不过前高
    三买/三卖：中枢向上破坏后回踩不进 ZG / 向下破坏后反抽不进 ZD
    """
    buy_points: list[dict[str, Any]] = []
    sell_points: list[dict[str, Any]] = []

    for div in divergences:
        pt = {
            "type": "first",
            "ts": div["ts"],
            "price": div["price"],
            "area1": div.get("area1"),
            "area2": div.get("area2"),
        }
        (buy_points if div["type"] == "bull" else sell_points).append(pt)

    # 二买：一买之后 反弹(up) + 回踩(down) 不破一买低点
    for bp in list(buy_points):
        after = [p for p in pens if p["end_ts"] > bp["ts"]]
        if len(after) >= 2 and after[0]["direction"] == "up" and after[1]["direction"] == "down":
            pullback = after[1]
            if pullback["low"] > bp["price"]:
                buy_points.append({
                    "type": "second",
                    "ts": pullback["end_ts"],
                    "price": pullback["low"],
                })

    # 二卖：一卖之后 回砸(down) + 反抽(up) 不过一卖高点
    for sp in list(sell_points):
        after = [p for p in pens if p["end_ts"] > sp["ts"]]
        if len(after) >= 2 and after[0]["direction"] == "down" and after[1]["direction"] == "up":
            rebound = after[1]
            if rebound["high"] < sp["price"]:
                sell_points.append({
                    "type": "second",
                    "ts": rebound["end_ts"],
                    "price": rebound["high"],
                })

    # 三买/三卖：中枢破坏确认点即三买卖（回踩/反抽笔终点）
    for i, c in enumerate(centers):
        if c.get("status") != "broken":
            continue
        break_ts = c.get("break_ts", 0)
        direction = c.get("break_direction")
        after = [p for p in pens if p["end_ts"] >= break_ts]
        if direction == "up":
            for p in after:
                if p["direction"] == "down" and p["low"] > c["top"]:
                    buy_points.append({
                        "type": "third",
                        "ts": p["end_ts"],
                        "price": p["low"],
                        "center_ref": i,
                    })
                    break
        elif direction == "down":
            for p in after:
                if p["direction"] == "up" and p["high"] < c["bottom"]:
                    sell_points.append({
                        "type": "third",
                        "ts": p["end_ts"],
                        "price": p["high"],
                        "center_ref": i,
                    })
                    break

    buy_points.sort(key=lambda x: x["ts"])
    sell_points.sort(key=lambda x: x["ts"])
    return buy_points, sell_points


# ── 线段（大级别走势段） ──────────────────────────────────────────────

def _build_segments(pens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """笔端点二次 zigzag：同向笔创新高/低则延伸当前段；
    反向笔跌破/升破段内最近一次回调极值 → 段转折。

    返回 [{direction, start_ts, end_ts, start_price, end_price, high, low}]。
    """
    if not pens:
        return []

    def _mk(direction: str, start: dict[str, Any], end: dict[str, Any]) -> dict[str, Any]:
        return {
            "direction": direction,
            "start_ts": start["ts"],
            "end_ts": end["ts"],
            "start_price": start["price"],
            "end_price": end["price"],
            "high": max(start["price"], end["price"]),
            "low": min(start["price"], end["price"]),
        }

    segments: list[dict[str, Any]] = []
    cur_dir = pens[0]["direction"]
    seg_start = {"ts": pens[0]["start_ts"], "price": pens[0]["start_price"]}
    extreme = {"ts": pens[0]["end_ts"], "price": pens[0]["end_price"]}
    opp_extreme: float | None = None  # 段内最近反向回调极值

    for p in pens[1:]:
        if cur_dir == "up":
            if p["direction"] == "up":
                if p["high"] >= extreme["price"]:
                    extreme = {"ts": p["end_ts"], "price": p["high"]}
            else:
                if opp_extreme is not None and p["low"] < opp_extreme:
                    # 回调低点更低 → 上升段在 extreme 处结束，转折向下
                    segments.append(_mk("up", seg_start, extreme))
                    cur_dir = "down"
                    seg_start = extreme
                    extreme = {"ts": p["end_ts"], "price": p["low"]}
                    opp_extreme = None
                else:
                    opp_extreme = p["low"] if opp_extreme is None else min(opp_extreme, p["low"])
        else:
            if p["direction"] == "down":
                if p["low"] <= extreme["price"]:
                    extreme = {"ts": p["end_ts"], "price": p["low"]}
            else:
                if opp_extreme is not None and p["high"] > opp_extreme:
                    segments.append(_mk("down", seg_start, extreme))
                    cur_dir = "up"
                    seg_start = extreme
                    extreme = {"ts": p["end_ts"], "price": p["high"]}
                    opp_extreme = None
                else:
                    opp_extreme = p["high"] if opp_extreme is None else max(opp_extreme, p["high"])

    segments.append(_mk(cur_dir, seg_start, extreme))
    return segments


# ── 趋势状态 ──────────────────────────────────────────────

def _trend_state(
    segments: list[dict[str, Any]],
    centers: list[dict[str, Any]],
    last_close: float,
) -> dict[str, Any]:
    seg_dir = segments[-1]["direction"] if segments else None
    relation: str | None = None
    if centers:
        c = centers[-1]
        if last_close > c["top"]:
            relation = "above"
        elif last_close < c["bottom"]:
            relation = "below"
        else:
            relation = "inside"
    if seg_dir == "up" and relation != "below":
        state = "up"
    elif seg_dir == "down" and relation != "above":
        state = "down"
    else:
        state = "range"
    return {"direction": state, "segment_direction": seg_dir, "relation_to_center": relation}


# ── 综合入口 ──────────────────────────────────────────────

def analyze_chanlun(bars: list[dict[str, Any]], indicators: dict[str, Any] | None = None) -> dict[str, Any]:
    """缠论综合分析入口。

    返回:
    {
        pens:        [{start_ts, end_ts, direction, high, low, start_price, end_price, macd_area}],
        centers:     [{top, bottom, start_ts, end_ts, status, pen_count, extended, break_direction?, break_ts?}],
        divergences: [{type: 'bull'|'bear', ts, price, area1, area2}],
        buy_points:  [{type: 'first'|'second'|'third', ts, price, center_ref?}],
        sell_points: [{type: 'first'|'second'|'third', ts, price, center_ref?}],
        segments:    [{direction, start_ts, end_ts, start_price, end_price, high, low}],
        trend:       {direction: 'up'|'down'|'range', segment_direction, relation_to_center},
    }
    """
    if not bars or len(bars) < 10:
        return _empty_result()

    try:
        closes = [float(b["close"]) for b in bars]
        merged = _merge_included_bars(bars)
        fractals = _find_fractals(merged)
        pens = _build_pens(merged, fractals)
        centers = _find_centers(pens)
        hist = _macd_hist_series(closes)
        divergences = _detect_divergence(pens, hist)
        buy_points, sell_points = _detect_trade_points(pens, centers, divergences)
        segments = _build_segments(pens)
        trend = _trend_state(segments, centers, closes[-1] if closes else 0.0)

        return {
            "pens": pens[-20:],
            "centers": centers[-6:],
            "divergences": divergences[-4:],
            "buy_points": buy_points[-6:],
            "sell_points": sell_points[-6:],
            "segments": segments[-8:],
            "trend": trend,
        }
    except Exception as e:
        logger.debug(f"缠论分析失败: {e}")
        return _empty_result()


__all__ = ["analyze_chanlun"]
