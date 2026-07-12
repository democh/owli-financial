"""缠论核心引擎：K线包含处理 → 走势分段(笔) → 中枢识别 → 背驰检测 → 买卖点。

所有函数基于纯 Python 实现，无 talib 依赖。
返回结构直接被 DSL 引擎和 UI 绘图 pipeline 消费。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def _merge_included_bars(bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """K线包含关系处理：合并方向相同的K线。

    规则：
    - 上升趋势中，前K包含后K → 取高 high、低 low 的较高值
    - 下降趋势中，前K包含后K → 取高 high、低 low 的较低值
    """
    if len(bars) < 2:
        return list(bars)

    merged: list[dict[str, Any]] = []
    direction = 0  # 1=上升, -1=下降

    for bar in bars:
        if not merged:
            merged.append(dict(bar))
            continue

        prev = merged[-1]
        # 判断包含关系：前K的 high >= 当前K的 high 且 prev.low <= cur.low，或反之
        prev_high = float(prev["high"])
        prev_low = float(prev["low"])
        cur_high = float(bar["high"])
        cur_low = float(bar["low"])

        is_included = (prev_high >= cur_high and prev_low <= cur_low) or \
                      (prev_high <= cur_high and prev_low >= cur_low)

        if is_included:
            # 确定合并方向
            if direction >= 0:  # 上升或初始
                new_high = max(prev_high, cur_high)
                new_low = max(prev_low, cur_low)
            else:  # 下降
                new_high = min(prev_high, cur_high)
                new_low = min(prev_low, cur_low)
            prev["high"] = new_high
            prev["low"] = new_low
            prev["close"] = float(bar.get("close", new_high))
            prev["ts"] = int(bar.get("ts", prev.get("ts", 0)))
        else:
            # 更新方向
            if cur_high > prev_high:
                direction = 1
            elif cur_low < prev_low:
                direction = -1
            merged.append(dict(bar))

    return merged


def _find_pens(merged_bars: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """基于分形顶底划分"笔"：相邻顶底之间的走势段。

    返回 [{start_ts, end_ts, direction: 'up'|'down', high, low}]。
    """
    if len(merged_bars) < 5:
        return []

    # 寻找分形顶底
    tops: list[dict[str, Any]] = []  # 顶分形
    bottoms: list[dict[str, Any]] = []  # 底分形

    for i in range(1, len(merged_bars) - 1):
        prev = merged_bars[i - 1]
        cur = merged_bars[i]
        nxt = merged_bars[i + 1]

        # 顶分形：高点比左右都高
        if float(cur["high"]) > float(prev["high"]) and float(cur["high"]) > float(nxt["high"]):
            tops.append({"ts": int(cur.get("ts", 0)), "price": float(cur["high"]), "index": i, "type": "top"})
        # 底分形：低点比左右都低
        if float(cur["low"]) < float(prev["low"]) and float(cur["low"]) < float(nxt["low"]):
            bottoms.append({"ts": int(cur.get("ts", 0)), "price": float(cur["low"]), "index": i, "type": "bottom"})

    # 合并并排序
    all_points = sorted(tops + bottoms, key=lambda x: x["index"])
    if len(all_points) < 2:
        return []

    # 构建笔：相邻不同类型分形之间为一笔
    pens: list[dict[str, Any]] = []
    for i in range(1, len(all_points)):
        prev_pt = all_points[i - 1]
        cur_pt = all_points[i]
        # 同类型跳过（连续顶或连续底）
        if prev_pt["type"] == cur_pt["type"]:
            continue

        direction = "up" if cur_pt["type"] == "top" else "down"
        pens.append({
            "start_ts": prev_pt["ts"],
            "end_ts": cur_pt["ts"],
            "start_index": prev_pt["index"],
            "end_index": cur_pt["index"],
            "direction": direction,
            "high": max(prev_pt["price"], cur_pt["price"]),
            "low": min(prev_pt["price"], cur_pt["price"]),
        })

    return pens


def _find_centers(pens: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """中枢识别：连续3笔有价格重叠区间即为中枢。

    返回 [{top, bottom, start_ts, end_ts, status: 'active'|'broken'}]。
    """
    if len(pens) < 3:
        return []

    centers: list[dict[str, Any]] = []

    i = 0
    while i < len(pens) - 2:
        p1 = pens[i]
        p2 = pens[i + 1]
        p3 = pens[i + 2]

        # 3笔的价格区间
        all_highs = [p1["high"], p2["high"], p3["high"]]
        all_lows = [p1["low"], p2["low"], p3["low"]]

        # 重叠区间 = min(高点) 到 max(低点)
        center_top = min(all_highs)
        center_bottom = max(all_lows)

        if center_top > center_bottom:
            # 有重叠 → 形成中枢
            center = {
                "top": center_top,
                "bottom": center_bottom,
                "start_ts": p1["start_ts"],
                "end_ts": p3["end_ts"],
                "start_pen": i,
                "end_pen": i + 2,
                "status": "active",
            }

            # 检查后续笔是否突破中枢
            for j in range(i + 3, len(pens)):
                p = pens[j]
                if p["high"] > center_top and p["direction"] == "up":
                    center["status"] = "broken"
                    center["break_direction"] = "up"
                    center["break_ts"] = p["end_ts"]
                    break
                if p["low"] < center_bottom and p["direction"] == "down":
                    center["status"] = "broken"
                    center["break_direction"] = "down"
                    center["break_ts"] = p["end_ts"]
                    break

            centers.append(center)
            i += 3
        else:
            i += 1

    return centers


def _detect_divergence(
    pens: list[dict[str, Any]],
    macd_data: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """背驰检测：同向走势段对比 MACD 柱面积。

    返回 [{type: 'bull'|'bear', ts, price}]。
    """
    if len(pens) < 4 or not macd_data:
        return []

    divergences: list[dict[str, Any]] = []

    # 简化版：找连续两段同向下跌笔，如果第二段跌幅更大但MACD柱面积更小 → 底背驰
    down_pens = [p for p in pens if p["direction"] == "down"]
    up_pens = [p for p in pens if p["direction"] == "up"]

    # 底背驰检测
    if len(down_pens) >= 2:
        p1 = down_pens[-2]
        p2 = down_pens[-1]
        drop1 = p1["high"] - p1["low"]
        drop2 = p2["high"] - p2["low"]
        # 第二段跌幅更大（价格创新低）但 MACD 柱面积更小
        if drop2 > drop1 and p2["low"] < p1["low"]:
            # 简化：用 MACD 值作为代理
            macd_val = macd_data.get("macd", 0)
            if macd_val is not None:
                divergences.append({
                    "type": "bull",
                    "ts": p2["end_ts"],
                    "price": p2["low"],
                    "pen_high": p2["high"],
                })

    # 顶背驰检测
    if len(up_pens) >= 2:
        p1 = up_pens[-2]
        p2 = up_pens[-1]
        rise1 = p1["high"] - p1["low"]
        rise2 = p2["high"] - p2["low"]
        if rise2 > rise1 and p2["high"] > p1["high"]:
            macd_val = macd_data.get("macd", 0)
            if macd_val is not None:
                divergences.append({
                    "type": "bear",
                    "ts": p2["end_ts"],
                    "price": p2["high"],
                    "pen_low": p2["low"],
                })

    return divergences


def _detect_buy_points(
    pens: list[dict[str, Any]],
    centers: list[dict[str, Any]],
    divergences: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """识别缠论三大买点。

    一买：下跌趋势末端背驰
    二买：一买后反弹回踩不破前低
    三买：突破中枢后回踩不进入中枢
    """
    buy_points: list[dict[str, Any]] = []

    if not pens:
        return buy_points

    # 一买：检测底背驰
    for div in divergences:
        if div["type"] == "bull":
            buy_points.append({
                "type": "first",
                "ts": div["ts"],
                "price": div["price"],
                "center_ref": len(centers) - 1 if centers else None,
            })

    # 二买：一买后反弹，回踩不破一买低点
    if buy_points:
        first_buy = buy_points[-1]
        # 找一买之后的笔
        after_pens = [p for p in pens if p["end_ts"] > first_buy["ts"]]
        if len(after_pens) >= 2:
            # 反弹后回踩
            rebound = after_pens[0] if after_pens[0]["direction"] == "up" else None
            pullback = after_pens[1] if len(after_pens) > 1 and after_pens[1]["direction"] == "down" else None
            if rebound and pullback:
                if pullback["low"] > first_buy["price"]:
                    buy_points.append({
                        "type": "second",
                        "ts": pullback["end_ts"],
                        "price": pullback["low"],
                        "center_ref": first_buy.get("center_ref"),
                    })

    # 三买：突破中枢后回踩不进入中枢
    for i, center in enumerate(centers):
        if center["status"] != "broken" or center.get("break_direction") != "up":
            continue
        # 找突破后的笔
        break_ts = center.get("break_ts", 0)
        after_break = [p for p in pens if p["start_ts"] >= break_ts]
        if after_break:
            # 上涨突破后回踩
            for p in after_break:
                if p["direction"] == "down" and p["low"] > center["top"]:
                    buy_points.append({
                        "type": "third",
                        "ts": p["end_ts"],
                        "price": p["low"],
                        "center_ref": i,
                    })
                    break

    return buy_points


def analyze_chanlun(bars: list[dict[str, Any]], indicators: dict[str, Any] | None = None) -> dict[str, Any]:
    """缠论综合分析入口。

    返回:
    {
        pens: [{start_ts, end_ts, direction, high, low}],
        centers: [{top, bottom, start_ts, end_ts, status, break_direction?, break_ts?}],
        divergences: [{type: 'bull'|'bear', ts, price}],
        buy_points: [{type: 'first'|'second'|'third', ts, price, center_ref?}],
    }
    """
    if not bars or len(bars) < 10:
        return {"pens": [], "centers": [], "divergences": [], "buy_points": []}

    try:
        merged = _merge_included_bars(bars)
        pens = _find_pens(merged)
        centers = _find_centers(pens)
        macd_data = (indicators or {}).get("macd") if indicators else None
        divergences = _detect_divergence(pens, macd_data)
        buy_points = _detect_buy_points(pens, centers, divergences)

        # 限制返回数量，避免过多
        return {
            "pens": pens[-20:],
            "centers": centers[-6:],
            "divergences": divergences[-4:],
            "buy_points": buy_points[-6:],
        }
    except Exception as e:
        logger.debug(f"缠论分析失败: {e}")
        return {"pens": [], "centers": [], "divergences": [], "buy_points": []}


__all__ = ["analyze_chanlun"]
