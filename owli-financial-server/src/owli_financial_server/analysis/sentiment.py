"""个股情绪分析编排工具（sentiment）。

跨维度一站式聚合：资金面情绪(主力/超大单/大单净流入) + 量价情绪(量比/涨跌幅/连涨)
+ 龙虎榜情绪(上榜/席位净额) + 新闻舆情情绪(关键词正负面)，产出结构化情绪简报。

评分体系：各维度先独立打 0-100 方向分（50=中性，>50 偏多/热，<50 偏空/冷），
综合分按可用维度权重动态归一（缺失维度不参与、权重自动让渡），
输出逐维度得分理由（dimensions）、维度中文解读（interpretation）、
背离/共振信号与分段完整解读（report），保证评分全程可解释。

复用策略：直接实例化现有 Tool 调用 ``run()`` 并解析 JSON，不改动现有工具逻辑。
子维度失败时降级为 ``null`` 并记入 ``risks``，不阻断整体。

评分为启发式聚合，明确标注"非投资建议"。
"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from ..market.providers.base import strip_prefix

logger = logging.getLogger(__name__)

_DISCLAIMER = "本情绪简报由多源数据启发式聚合生成，评分与标签仅供参考，不构成任何投资建议，市场有风险。"

_on_event: Callable[[dict[str, Any]], None] | None = None


def set_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    global _on_event
    _on_event = cb


def _emit(event: dict[str, Any]) -> None:
    """广播情绪事件：行情总线 + session 事件 hub + fallback 回调。"""
    try:
        from ..market import events as market_events
        market_events.publish(event)
    except Exception:
        pass
    try:
        from ..core import get_event_hub, session_context
        sid = session_context.get_current()
        if sid:
            get_event_hub().emit(sid, event)
            return
    except Exception:
        pass
    if _on_event:
        try:
            _on_event(event)
        except Exception:
            pass


# ── 辅助 ──────────────────────────────────────────────────────

def _to_float(v: Any) -> float | None:
    try:
        f = float(v)
        return f if f == f else None  # 过滤 nan
    except (TypeError, ValueError):
        return None


def _parse_tool_result(raw: str) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (TypeError, ValueError):
        return None


def _first_val(d: dict[str, Any], *keys: str) -> Any:
    """按优先级取 dict 中第一个非 None 值，避免 `or` 链的 falsy-zero bug。"""
    for k in keys:
        v = d.get(k)
        if v is not None:
            return v
    return None


def _grade(score: float) -> str:
    if score >= 70:
        return "情绪亢奋"
    if score >= 55:
        return "情绪偏热"
    if score >= 40:
        return "情绪中性"
    if score >= 25:
        return "情绪偏冷"
    return "情绪冰点"


def _clamp_score(v: float) -> float:
    """维度/综合评分钳制到 0-100。"""
    return max(0.0, min(100.0, v))


def _fmt_money(v: float | None) -> str:
    """金额 → 带单位可读字符串（亿/万/元）。"""
    if v is None:
        return "—"
    a = abs(v)
    if a >= 1e8:
        return f"{v / 1e8:.2f}亿"
    if a >= 1e4:
        return f"{v / 1e4:.2f}万"
    return f"{v:.0f}元"


# ── 新闻关键词情绪词典 ──

_POSITIVE_KEYWORDS = {
    "增长", "超预期", "回购", "增持", "利好", "突破", "上调", "盈利", "分红",
    "合作", "中标", "签约", "涨停", "上涨", "新高", "订单", "业绩", "预增",
    "注入", "收购", "并购", "获批", "创新高", "放量", "龙头", "强势",
}

_NEGATIVE_KEYWORDS = {
    "下降", "亏损", "减持", "利空", "跌停", "下调", "处罚", "违规", "诉讼",
    "退市", "警告", "暴雷", "商誉减值", "质押", "平仓", "爆仓",
    "问询", "立案", "涉嫌", "下跌", "跳水", "闪崩", "创新低", "破发",
    "破净", "停牌", "退市风险", "被查", "罚款",
}


def _classify_news_sentiment(title: str, summary: str = "") -> str:
    """根据标题+摘要关键词判断正/负/中性。标题权重高于摘要。"""
    text_t = (title or "").lower()
    text_s = (summary or "").lower()
    pos = sum(1 for k in _POSITIVE_KEYWORDS if k in text_t) * 2 + \
          sum(1 for k in _POSITIVE_KEYWORDS if k in text_s)
    neg = sum(1 for k in _NEGATIVE_KEYWORDS if k in text_t) * 2 + \
          sum(1 for k in _NEGATIVE_KEYWORDS if k in text_s)
    if pos > neg:
        return "positive"
    if neg > pos:
        return "negative"
    return "neutral"


# ── 编排工具 ──────────────────────────────────────────────────

class AnalyzeSentimentTool(Tool):
    name = "analyze_sentiment"
    description = (
        "一站式个股情绪分析编排：单次调用聚合资金面情绪(主力/超大单/大单净流入及连续性) + "
        "量价情绪(量比/涨跌幅/连涨连跌) + 龙虎榜情绪(上榜/席位净额) + "
        "新闻舆情情绪(关键词正负面/热度)，产出结构化情绪简报："
        "顶部情绪评分(0-100方向分，>50偏多/热、<50偏空/冷，按可用维度动态加权归一)/情绪标签/"
        "一句话结论/完整解读报告，下方分块明细(含各维度得分理由与中文解读)。"
        "read-only。适合用户问「分析一下情绪/资金面/市场热度」时首调。"
        "评分为启发式，非投资建议。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码，如 600519 / SH600519"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        risks: list[str] = []

        # 先从本地缓存获取股票名称（零 HTTP 开销）
        stock_name = self._get_stock_name(symbol)

        # 四维度并行拉取，降低总延迟
        with ThreadPoolExecutor(max_workers=4) as pool:
            fut_fund = pool.submit(self._fetch_fund_flow, symbol, risks)
            fut_vp = pool.submit(self._fetch_volume_price, symbol, risks)
            fut_dt = pool.submit(self._fetch_dragon_tiger, symbol, risks)
            fut_ns = pool.submit(self._fetch_news_sentiment, symbol, stock_name, risks)
            fund_flow = fut_fund.result()
            volume_price = fut_vp.result()
            dragon_tiger = fut_dt.result()
            news_sentiment = fut_ns.result()

        # 各维度中文解读（原地附加 interpretation 字段）
        _build_dimension_interpretations(fund_flow, volume_price, dragon_tiger, news_sentiment)

        # 综合评分 / 标签 / 结论 / 完整解读
        summary = _compute_sentiment_summary(fund_flow, volume_price, dragon_tiger, news_sentiment)

        sentiment_data: dict[str, Any] = {
            "name": stock_name or "",
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "summary": summary,
            "fund_flow": fund_flow,
            "volume_price": volume_price,
            "dragon_tiger": dragon_tiger,
            "news_sentiment": news_sentiment,
            "risks": risks,
        }
        payload: dict[str, Any] = {
            "success": True,
            "symbol": code,
            "section": "stock_sentiment",
            "data": sentiment_data,
            "disclaimer": _DISCLAIMER,
        }
        _emit({"type": "sentiment_result", "symbol": code, "section": "stock_sentiment", "data": sentiment_data})
        return json.dumps(payload, ensure_ascii=False, default=str)

    # ── 股票名称 ──

    @staticmethod
    def _get_stock_name(symbol: str) -> str:
        """从本地 SQLite 缓存查股票名称（零 HTTP 开销）。"""
        try:
            from ..market.providers.baostock_provider import lookup_stock_name
            return lookup_stock_name(symbol) or ""
        except Exception:
            return ""

    # ── 子维度抓取 ──

    def _fetch_fund_flow(self, symbol: str, risks: list[str]) -> dict[str, Any] | None:
        """个股资金流向：东财 push2his 接口 httpx 直抓（替代 akshare，规避限流）。

        fund_flow 模块带完整浏览器 headers（Referer/Origin）+ SQLite 缓存 + 陈旧兜底，
        返回东财原 schema（``主力净流入-净额`` 等），下游解析零改动。
        """
        try:
            from ..market.providers.fund_flow import fetch_individual_fund_flow
            rows = fetch_individual_fund_flow(symbol)
        except Exception as e:
            risks.append(f"资金流向获取失败: {e}")
            return None
        if not rows:
            risks.append("资金流向数据为空")
            return None

        # 取最近 5 个交易日
        recent = rows[-5:] if len(rows) >= 5 else rows
        latest = recent[-1] if recent else {}

        # 用 _first_val 避免 or 链 falsy-zero bug
        main_net = _to_float(_first_val(latest, "主力净流入-净额", "主力净流入净额"))
        main_pct = _to_float(_first_val(latest, "主力净流入-净占比", "主力净流入净占比"))
        huge_net = _to_float(_first_val(latest, "超大单净流入-净额", "超大单净流入净额"))
        big_net = _to_float(_first_val(latest, "大单净流入-净额", "大单净流入净额"))
        turnover_rate = _to_float(_first_val(latest, "换手率"))

        # 近5日平均换手率（情绪活跃度）
        to_vals = [
            _to_float(_first_val(r, "换手率")) for r in recent
        ]
        to_vals = [v for v in to_vals if v is not None]
        avg_turnover = round(sum(to_vals) / len(to_vals), 2) if to_vals else None

        # 连续流入/流出天数
        consecutive = 0
        trend = "neutral"
        for r in reversed(recent):
            v = _to_float(_first_val(r, "主力净流入-净额", "主力净流入净额"))
            if v is None:
                continue
            if consecutive == 0:
                trend = "inflow" if v > 0 else "outflow" if v < 0 else "neutral"
                if trend == "neutral":
                    break
                consecutive = 1
            elif (trend == "inflow" and v > 0) or (trend == "outflow" and v < 0):
                consecutive += 1
            else:
                break

        # 近5日主力净流入合计
        total_main_net = 0.0
        for r in recent:
            v = _to_float(_first_val(r, "主力净流入-净额", "主力净流入净额"))
            if v is not None:
                total_main_net += v

        return {
            "main_net": main_net,
            "main_net_pct": main_pct,
            "huge_order_net": huge_net,
            "big_order_net": big_net,
            "turnover_rate": turnover_rate,
            "avg_turnover_5d": avg_turnover,
            "consecutive_days": consecutive,
            "trend": trend,
            "total_5d_main_net": total_main_net,
            "recent": recent,
        }

    def _fetch_volume_price(self, symbol: str, risks: list[str]) -> dict[str, Any] | None:
        """从 K线数据计算量价情绪。"""
        try:
            from ..market.tools import GetKlineTool
            raw = GetKlineTool().run(symbol=symbol, period="1d", count=30)
        except Exception as e:
            risks.append(f"量价数据获取失败: {e}")
            return None
        data = _parse_tool_result(raw)
        if not data or not data.get("success"):
            risks.append("K线数据不可用")
            return None

        bars = data.get("bars") or []
        if len(bars) < 7:
            risks.append("K线数据不足（少于7根）")
            return None

        # 基本量价（bars[-1] 可能是未收线的当前 bar，价格即时可用）
        last = bars[-1]
        prev = bars[-2]
        close = _to_float(last.get("close"))
        prev_close = _to_float(prev.get("close"))
        change_pct = None
        if close is not None and prev_close and prev_close > 0:
            change_pct = round((close - prev_close) / prev_close * 100, 2)

        # 量比：用最近一根已收线 bar（bars[-2]）的成交量与前5根完整 bar 的均量比较，
        # 避免 bars[-1]（盘中未完成 bar 的部分成交量）导致量比失真
        ref_vol = _to_float(bars[-2].get("volume")) or 0
        prev_vols = [_to_float(b.get("volume")) or 0 for b in bars[-7:-2]]
        avg_vol = sum(prev_vols) / len(prev_vols) if prev_vols else 0
        volume_ratio = round(ref_vol / avg_vol, 2) if avg_vol > 0 else None

        # 连涨/连跌天数（用已收线的 bars 计算，跳过当前未完成 bar）
        completed = bars[:-1] if len(bars) >= 2 else bars
        consecutive_up = 0
        consecutive_down = 0
        for i in range(len(completed) - 1, 0, -1):
            c = _to_float(completed[i].get("close"))
            p = _to_float(completed[i - 1].get("close"))
            if c is None or p is None:
                break
            if c > p:
                if consecutive_down > 0:
                    break
                consecutive_up += 1
            elif c < p:
                if consecutive_up > 0:
                    break
                consecutive_down += 1
            else:
                break

        # 近期涨停/跌停次数（用已收线 bar 计算）
        limit_up_count = 0
        limit_down_count = 0
        for i in range(1, len(completed)):
            c = _to_float(completed[i].get("close"))
            p = _to_float(completed[i - 1].get("close"))
            if c is None or p is None or p == 0:
                continue
            pct = (c - p) / p * 100
            if pct >= 9.8:
                limit_up_count += 1
            elif pct <= -9.8:
                limit_down_count += 1

        # 5日涨幅
        change_5d = None
        if len(bars) >= 6:
            c5 = _to_float(bars[-1].get("close"))
            p5 = _to_float(bars[-6].get("close"))
            if c5 is not None and p5 and p5 > 0:
                change_5d = round((c5 - p5) / p5 * 100, 2)

        return {
            "close": close,
            "change_pct": change_pct,
            "change_5d_pct": change_5d,
            "volume_ratio": volume_ratio,
            "consecutive_up": consecutive_up,
            "consecutive_down": consecutive_down,
            "limit_up_count": limit_up_count,
            "limit_down_count": limit_down_count,
        }

    def _fetch_dragon_tiger(self, symbol: str, risks: list[str]) -> dict[str, Any] | None:
        try:
            from ..research.tools import GetDragonTigerTool
            raw = GetDragonTigerTool().run(symbol=symbol, days=30, limit=10)
        except Exception as e:
            risks.append(f"龙虎榜获取失败: {e}")
            return None
        data = _parse_tool_result(raw)
        if not data or not data.get("success"):
            risks.append("龙虎榜数据不可用")
            return None
        rows = data.get("data") or []
        if not rows:
            return {
                "listed": False, "recent_count": 0, "net_buy": None,
                "buy_amount": None, "sell_amount": None,
                "latest_date": None, "reason": None, "recent": [],
            }

        # 计算净买入：多字段名 fallback + debug 日志
        _NET_BUY_KEYS = (
            "龙虎榜净买额", "净买额", "净买入", "买入净额",
            "龙虎榜净买入", "席位净买额",
        )
        _BUY_KEYS = ("龙虎榜买入额", "买入额", "买入金额")
        _SELL_KEYS = ("龙虎榜卖出额", "卖出额", "卖出金额")
        net_buy = 0.0
        found_key = ""
        buy_total = 0.0
        sell_total = 0.0
        found_buy = False
        found_sell = False
        for r in rows:
            v = _to_float(_first_val(r, *_NET_BUY_KEYS))
            if v is not None:
                net_buy += v
                if not found_key:
                    found_key = next(
                        (k for k in _NET_BUY_KEYS if r.get(k) is not None), "",
                    )
            b = _to_float(_first_val(r, *_BUY_KEYS))
            if b is not None:
                buy_total += b
                found_buy = True
            s = _to_float(_first_val(r, *_SELL_KEYS))
            if s is not None:
                sell_total += s
                found_sell = True
        if not found_key and rows:
            logger.debug(
                f"dragon_tiger 净买入字段未命中，首行键名: {list(rows[0].keys())}"
            )

        # 最近上榜日期与上榜原因（数据源一般按日期倒序，取首个带日期的行）
        latest_date: str | None = None
        reason: str | None = None
        for r in rows:
            d = _first_val(r, "上榜日", "日期", "统计日期")
            if d is not None:
                latest_date = str(d)
                rv = _first_val(r, "解读", "上榜原因", "原因")
                reason = str(rv) if rv is not None else None
                break

        return {
            "listed": True,
            "recent_count": len(rows),
            "net_buy": round(net_buy, 2) if net_buy != 0 else None,
            "buy_amount": round(buy_total, 2) if found_buy else None,
            "sell_amount": round(sell_total, 2) if found_sell else None,
            "latest_date": latest_date,
            "reason": reason,
            "recent": rows[:5],
        }

    def _fetch_news_sentiment(self, symbol: str, name: str, risks: list[str]) -> dict[str, Any] | None:
        try:
            from ..news.tools import GetStockNewsTool
            raw = GetStockNewsTool().run(symbol=symbol, name=name, limit=20)
        except Exception as e:
            risks.append(f"新闻爬取失败: {e}")
            return None
        data = _parse_tool_result(raw)
        if not data or not data.get("success"):
            # 降级东财
            try:
                from ..research.tools import GetCompanyNewsTool
                raw = GetCompanyNewsTool().run(symbol=symbol, limit=20)
                data = _parse_tool_result(raw)
            except Exception as e2:
                risks.append(f"东财新闻也失败: {e2}")
                return None
        if not data or not data.get("success"):
            risks.append("新闻数据不可用")
            return None

        news_list = data.get("data") or []
        if not news_list:
            return {"total": 0, "positive": 0, "negative": 0, "neutral": 0, "score": 0, "recent": []}

        positive = 0
        negative = 0
        neutral = 0
        keyword_count: dict[str, int] = {}
        classified: list[tuple[dict[str, Any], str]] = []

        for item in news_list:
            title = str(item.get("标题") or item.get("title") or "")
            summary = str(item.get("摘要") or item.get("summary") or "")
            sentiment = _classify_news_sentiment(title, summary)
            classified.append((item, sentiment))
            if sentiment == "positive":
                positive += 1
            elif sentiment == "negative":
                negative += 1
            else:
                neutral += 1
            # 统计热词（仅标题，避免摘要噪声）
            for k in _POSITIVE_KEYWORDS | _NEGATIVE_KEYWORDS:
                if k in title:
                    keyword_count[k] = keyword_count.get(k, 0) + 1

        total = len(news_list)
        score = round((positive - negative) / total, 2) if total > 0 else 0

        hot_keywords = sorted(keyword_count.items(), key=lambda x: x[1], reverse=True)[:5]
        # 标注每个热词的情绪倾向，供前端按通用情绪语义着色（正面=绿/负面=红）
        hot_keywords = [
            {
                "keyword": k,
                "count": c,
                "sentiment": "positive" if k in _POSITIVE_KEYWORDS else "negative",
            }
            for k, c in hot_keywords
        ]

        # 近期新闻逐条附加情绪标签（正面/负面/中性），前端按通用情绪语义着色
        _SENTIMENT_ZH = {"positive": "正面", "negative": "负面", "neutral": "中性"}
        recent: list[dict[str, Any]] = []
        for item, s in classified[:8]:
            it = dict(item)
            it["情绪"] = _SENTIMENT_ZH.get(s, "中性")
            recent.append(it)

        return {
            "total": total,
            "positive": positive,
            "negative": negative,
            "neutral": neutral,
            "score": score,
            "hot_keywords": hot_keywords,
            "recent": recent,
        }


# ── 评分 / 标签 / 结论 / 完整解读 ─────────────────────────────

# 维度元数据：(key, 中文名, 权重)。权重和=100；缺失维度不参与加权，权重自动让渡
_DIM_META: tuple[tuple[str, str, int], ...] = (
    ("fund_flow", "资金面", 35),
    ("volume_price", "量价", 25),
    ("news_sentiment", "舆情", 25),
    ("dragon_tiger", "龙虎榜", 15),
)


# ── 维度方向分（0-100，50=中性，>50 偏多/热，<50 偏空/冷）──

def _score_fund_flow(ff: dict[str, Any], reasons: list[str]) -> float:
    """资金面方向分：主力净额 ±15 / 连续性 ±12 / 超大单大单 ±8 / 换手活跃度 ±5。"""
    score = 50.0
    main_net = ff.get("main_net")
    trend = ff.get("trend") or "neutral"
    consecutive = ff.get("consecutive_days") or 0

    if main_net is not None:
        if main_net > 0:
            score += 15
            reasons.append(f"主力净流入{_fmt_money(main_net)}（+15）")
        elif main_net < 0:
            score -= 15
            reasons.append(f"主力净流出{_fmt_money(abs(main_net))}（-15）")
        else:
            reasons.append("主力净额持平（0）")
    else:
        reasons.append("主力净额数据缺失（0）")

    if trend == "inflow" and consecutive > 0:
        pts = min(consecutive * 4, 12)
        score += pts
        reasons.append(f"连续{consecutive}日净流入（+{pts}）")
    elif trend == "outflow" and consecutive > 0:
        pts = min(consecutive * 4, 12)
        score -= pts
        reasons.append(f"连续{consecutive}日净流出（-{pts}）")

    huge = ff.get("huge_order_net")
    big = ff.get("big_order_net")
    if huge is not None and big is not None:
        if huge > 0 and big > 0:
            score += 8
            reasons.append("超大单与大单齐流入（+8）")
        elif huge < 0 and big < 0:
            score -= 8
            reasons.append("超大单与大单齐流出（-8）")
        else:
            reasons.append("超大单与大单方向分歧（0）")
    else:
        reasons.append("超大单/大单数据缺失（0）")

    turnover = ff.get("avg_turnover_5d")
    if turnover is None:
        turnover = ff.get("turnover_rate")
    if turnover is not None:
        if turnover >= 8:
            if trend == "inflow":
                score += 5
                reasons.append(f"均换手{turnover}%高企，流入中持续放量（+5）")
            elif trend == "outflow":
                score -= 5
                reasons.append(f"均换手{turnover}%高企，流出中持续放量（-5）")
            else:
                reasons.append(f"均换手{turnover}%高企，多空分歧加大（0）")
        elif turnover >= 3:
            if trend == "inflow":
                score += 3
                reasons.append(f"均换手{turnover}%活跃，流入温和放大（+3）")
            elif trend == "outflow":
                score -= 3
                reasons.append(f"均换手{turnover}%活跃，流出温和放大（-3）")
            else:
                reasons.append(f"均换手{turnover}%活跃（0）")
        elif turnover < 1:
            score -= 3
            reasons.append(f"均换手{turnover}%偏低，交易冷清（-3）")
        else:
            reasons.append(f"均换手{turnover}%正常（0）")
    return _clamp_score(score)


def _score_volume_price(vp: dict[str, Any], reasons: list[str]) -> float:
    """量价方向分：当日涨跌幅 ±18 / 量比 ±8 / 连涨连跌 ±8 / 涨跌停 ±6。"""
    score = 50.0
    change_pct = vp.get("change_pct")
    if change_pct is not None:
        pts = max(-18.0, min(18.0, change_pct * 3))
        score += pts
        word = "涨" if change_pct >= 0 else "跌"
        reasons.append(f"当日{word}{abs(change_pct):.2f}%（{pts:+.0f}）")
    else:
        reasons.append("当日涨跌幅缺失（0）")

    vr = vp.get("volume_ratio")
    if vr is not None:
        direction = 1 if (change_pct or 0) > 0 else (-1 if (change_pct or 0) < 0 else 0)
        dword = "上涨" if direction > 0 else ("下跌" if direction < 0 else "平盘")
        if vr >= 3:
            pts = 8 * direction
            score += pts
            reasons.append(f"量比{vr}巨量{dword}（{pts:+d}）")
        elif vr >= 1.5:
            pts = 5 * direction
            score += pts
            reasons.append(f"量比{vr}放量{dword}（{pts:+d}）")
        elif vr < 0.7:
            score -= 4
            reasons.append(f"量比{vr}缩量冷清（-4）")
        else:
            reasons.append(f"量比{vr}量能平稳（0）")

    up = vp.get("consecutive_up") or 0
    down = vp.get("consecutive_down") or 0
    if up > 0:
        pts = min(up * 2, 8)
        score += pts
        reasons.append(f"连涨{up}日（+{pts}）")
    elif down > 0:
        pts = min(down * 2, 8)
        score -= pts
        reasons.append(f"连跌{down}日（-{pts}）")

    limit_up = vp.get("limit_up_count") or 0
    limit_down = vp.get("limit_down_count") or 0
    if limit_up > 0:
        pts = min(limit_up * 3, 6)
        score += pts
        reasons.append(f"近30日{limit_up}次涨停（+{pts}）")
    if limit_down > 0:
        pts = min(limit_down * 3, 6)
        score -= pts
        reasons.append(f"近30日{limit_down}次跌停（-{pts}）")
    return _clamp_score(score)


def _score_news_sentiment(ns: dict[str, Any], reasons: list[str]) -> float | None:
    """舆情方向分：50 + 情绪分×40（情绪分∈[-1,1]）。无新闻则不参与评分。"""
    total = ns.get("total") or 0
    if total <= 0:
        reasons.append("无相关新闻，维度不参与评分（权重让渡）")
        return None
    s = ns.get("score") or 0.0
    pts = s * 40
    reasons.append(
        f"正面{ns.get('positive', 0)}/负面{ns.get('negative', 0)}/中性{ns.get('neutral', 0)}条，"
        f"情绪分{s:+.2f}（{pts:+.0f}）"
    )
    return _clamp_score(50 + pts)


def _score_dragon_tiger(dt: dict[str, Any], reasons: list[str]) -> float | None:
    """龙虎榜方向分：净买入 ±20 / 上榜频次 +10。未上榜不参与评分（修复未上榜压分）。"""
    if not dt.get("listed"):
        reasons.append("近30日未上榜，维度不参与评分（权重让渡）")
        return None
    score = 50.0
    net = dt.get("net_buy")
    if net is not None:
        if net > 0:
            score += 20
            reasons.append(f"席位净买入{_fmt_money(net)}（+20）")
        elif net < 0:
            score -= 20
            reasons.append(f"席位净卖出{_fmt_money(abs(net))}（-20）")
        else:
            reasons.append("席位买卖均衡（0）")
    else:
        reasons.append("席位净买额字段缺失（0）")
    count = dt.get("recent_count") or 0
    if count >= 2:
        score += 10
        reasons.append(f"近30日{count}次上榜，持续受资金关注（+10）")
    else:
        reasons.append(f"近30日{count}次上榜（0）")
    return _clamp_score(score)


# ── 维度中文解读（规则模板生成，确定性、可测试）──

def _interpret_fund_flow(ff: dict[str, Any]) -> str:
    main_net = ff.get("main_net")
    trend = ff.get("trend") or "neutral"
    consecutive = ff.get("consecutive_days") or 0
    total_5d = ff.get("total_5d_main_net")
    turnover = ff.get("avg_turnover_5d")
    if turnover is None:
        turnover = ff.get("turnover_rate")

    parts: list[str] = []
    if main_net is not None:
        if main_net > 0:
            parts.append(f"主力当日净流入{_fmt_money(main_net)}")
        elif main_net < 0:
            parts.append(f"主力当日净流出{_fmt_money(abs(main_net))}")
        else:
            parts.append("主力当日净额持平")
    if total_5d is not None:
        if total_5d > 0:
            parts.append(f"近5日合计净流入{_fmt_money(total_5d)}")
        elif total_5d < 0:
            parts.append(f"近5日合计净流出{_fmt_money(abs(total_5d))}")
        else:
            parts.append("近5日合计净额持平")
    if trend in ("inflow", "outflow") and consecutive > 0:
        parts.append(f"连续{consecutive}日{'流入' if trend == 'inflow' else '流出'}")
    sent1 = "，".join(parts) if parts else "主力资金流向数据不足"

    if turnover is not None:
        if turnover >= 8:
            act = "换手高企，交易过热、分歧加大"
        elif turnover >= 3:
            act = "换手活跃，资金参与度高"
        elif turnover >= 1:
            act = "换手正常，资金参与度一般"
        else:
            act = "换手偏低，交易冷清、观望情绪浓"
        return f"{sent1}。5日均换手率{turnover}%，{act}。"
    return f"{sent1}。"


def _interpret_volume_price(vp: dict[str, Any]) -> str:
    close = vp.get("close")
    change_pct = vp.get("change_pct")
    change_5d = vp.get("change_5d_pct")
    vr = vp.get("volume_ratio")
    up = vp.get("consecutive_up") or 0
    down = vp.get("consecutive_down") or 0
    limit_up = vp.get("limit_up_count") or 0
    limit_down = vp.get("limit_down_count") or 0

    s1 = f"最新价{close}" if close is not None else "价格数据缺失"
    if change_pct is not None:
        s1 += f"，当日{'上涨' if change_pct >= 0 else '下跌'}{abs(change_pct):.2f}%"
    if change_5d is not None:
        s1 += f"，近5日累计{'上涨' if change_5d >= 0 else '下跌'}{abs(change_5d):.2f}%"

    parts: list[str] = []
    if vr is not None:
        if vr >= 3:
            parts.append(f"量比{vr}，成交量异常放大，关注多空分歧")
        elif vr >= 1.5:
            parts.append(f"量比{vr}，量能温和放大")
        elif vr < 0.7:
            parts.append(f"量比{vr}，明显缩量，交投清淡")
        else:
            parts.append(f"量比{vr}，量能平稳")
    if up >= 2:
        parts.append(f"已连续上涨{up}日" + ("，短线存在回踩需求" if up >= 4 else ""))
    elif down >= 2:
        parts.append(f"已连续下跌{down}日" + ("，短线存在超跌修复需求" if down >= 4 else ""))
    if limit_up > 0:
        parts.append(f"近30日{limit_up}次涨停，股性活跃")
    if limit_down > 0:
        parts.append(f"近30日{limit_down}次跌停，波动剧烈")
    tail = "；".join(parts)
    return f"{s1}。{tail}。" if tail else f"{s1}。"


def _interpret_dragon_tiger(dt: dict[str, Any]) -> str:
    if not dt.get("listed"):
        return "近30日未登上龙虎榜，股价波动未触发交易所异常波动披露标准，游资关注度较低。"
    count = dt.get("recent_count") or 0
    s = f"近30日上榜{count}次"
    if dt.get("latest_date"):
        s += f"，最近于{dt['latest_date']}上榜"
    if dt.get("reason"):
        s += f"（{dt['reason']}）"
    net = dt.get("net_buy")
    if net is not None:
        if net > 0:
            s += f"，席位合计净买入{_fmt_money(net)}"
        elif net < 0:
            s += f"，席位合计净卖出{_fmt_money(abs(net))}"
        else:
            s += "，席位买卖均衡"
    return s + "。"


def _interpret_news(ns: dict[str, Any]) -> str:
    total = ns.get("total") or 0
    if total <= 0:
        return "近期未获取到相关新闻，舆情维度不参与评分。"
    pos = ns.get("positive") or 0
    neg = ns.get("negative") or 0
    neu = ns.get("neutral") or 0
    score = ns.get("score") or 0
    tone = "偏多" if score > 0.2 else ("偏空" if score < -0.2 else "中性")
    s = f"近{total}条相关新闻：正面{pos}条、负面{neg}条、中性{neu}条，舆情整体{tone}"
    hot = ns.get("hot_keywords") or []
    if hot:
        kws = "、".join(f"「{h['keyword']}」" for h in hot[:3])
        s += f"；高频热词{kws}"
    return s + "。"


def _build_dimension_interpretations(
    fund_flow: dict[str, Any] | None,
    volume_price: dict[str, Any] | None,
    dragon_tiger: dict[str, Any] | None,
    news_sentiment: dict[str, Any] | None,
) -> None:
    """为各维度 dict 原地附加 interpretation 中文解读段落。"""
    if fund_flow is not None:
        fund_flow["interpretation"] = _interpret_fund_flow(fund_flow)
    if volume_price is not None:
        volume_price["interpretation"] = _interpret_volume_price(volume_price)
    if dragon_tiger is not None:
        dragon_tiger["interpretation"] = _interpret_dragon_tiger(dragon_tiger)
    if news_sentiment is not None:
        news_sentiment["interpretation"] = _interpret_news(news_sentiment)


# ── 维度间背离 / 共振检测 ──

def _detect_signals(
    fund_flow: dict[str, Any] | None,
    volume_price: dict[str, Any] | None,
    dragon_tiger: dict[str, Any] | None,
    news_sentiment: dict[str, Any] | None,
) -> list[str]:
    """检测维度间的背离与共振信号，返回信号描述列表。"""
    signals: list[str] = []
    trend = (fund_flow or {}).get("trend") or "neutral"
    consecutive = (fund_flow or {}).get("consecutive_days") or 0
    change_pct = (volume_price or {}).get("change_pct")
    vr = (volume_price or {}).get("volume_ratio")
    up = (volume_price or {}).get("consecutive_up") or 0
    down = (volume_price or {}).get("consecutive_down") or 0
    ns_score = (news_sentiment or {}).get("score") or 0
    ns_total = (news_sentiment or {}).get("total") or 0

    # 共振偏多：资金流入 + 放量上涨 + 舆情偏暖
    if (trend == "inflow" and change_pct is not None and change_pct > 0
            and vr is not None and vr >= 1.5 and ns_total > 0 and ns_score > 0):
        signals.append("共振信号：资金流入、放量上涨、舆情偏暖相互印证，短期多头动能较强。")
    # 共振偏空：资金流出 + 放量下跌 + 舆情偏冷
    elif (trend == "outflow" and change_pct is not None and change_pct < 0
            and vr is not None and vr >= 1.5 and ns_total > 0 and ns_score < 0):
        signals.append("共振信号：资金流出、放量下跌、舆情偏冷相互印证，短期承压明显。")

    # 价涨资退：连涨但主力持续流出
    if up >= 2 and trend == "outflow" and consecutive >= 1:
        signals.append(
            f"背离提示：股价连涨{up}日但主力资金连续{consecutive}日流出，"
            "存在获利了结迹象，注意筹码松动。"
        )
    # 价跌资进：连跌但主力逆势流入
    if down >= 2 and trend == "inflow" and consecutive >= 1:
        signals.append(
            f"背离提示：股价连跌{down}日但主力资金连续{consecutive}日流入，"
            "或有资金逢低布局，关注企稳信号。"
        )
    # 放量滞涨
    if vr is not None and vr >= 2 and change_pct is not None and abs(change_pct) < 1:
        signals.append(
            f"背离提示：量比{vr}明显放大但当日涨跌幅仅{change_pct:+.2f}%，"
            "放量滞涨、多空分歧激烈，警惕变盘。"
        )
    # 舆情暖 + 资金冷
    if ns_total > 0 and ns_score > 0.2 and trend == "outflow":
        signals.append("背离提示：消息面偏暖但主力资金流出，谨防利好兑现后的回落风险。")
    # 舆情冷 + 资金暖
    if ns_total > 0 and ns_score < -0.2 and trend == "inflow":
        signals.append("背离提示：消息面偏空但主力资金逆势流入，或有资金逢低布局。")
    return signals


# ── 情绪标签（保持与前端 tagColor 正则兼容）──

def _build_tags(
    fund_flow: dict[str, Any] | None,
    volume_price: dict[str, Any] | None,
    dragon_tiger: dict[str, Any] | None,
    news_sentiment: dict[str, Any] | None,
) -> list[str]:
    tags: list[str] = []
    if fund_flow:
        main_net = fund_flow.get("main_net")
        if main_net is not None:
            if main_net > 0:
                tags.append("主力净流入")
            elif main_net < 0:
                tags.append("主力净流出")
        trend = fund_flow.get("trend")
        consecutive = fund_flow.get("consecutive_days") or 0
        if trend == "inflow" and consecutive >= 3:
            tags.append(f"连续{consecutive}日净流入")
        elif trend == "outflow" and consecutive >= 3:
            tags.append(f"连续{consecutive}日净流出")
        huge = fund_flow.get("huge_order_net")
        big = fund_flow.get("big_order_net")
        if huge is not None and big is not None and huge > 0 and big > 0:
            tags.append("大单超大单齐流入")
        turnover = fund_flow.get("avg_turnover_5d")
        if turnover is None:
            turnover = fund_flow.get("turnover_rate")
        if turnover is not None:
            if turnover >= 8:
                tags.append("高换手")
            elif turnover >= 3:
                tags.append("换手活跃")
            elif turnover < 0.5:
                tags.append("成交低迷")
    if volume_price:
        change_pct = volume_price.get("change_pct")
        if change_pct is not None:
            if change_pct >= 9.8:
                tags.append("涨停")
            elif change_pct <= -9.8:
                tags.append("跌停")
        vr = volume_price.get("volume_ratio")
        if vr is not None:
            if vr >= 3:
                tags.append("巨量")
            elif vr >= 1.5:
                tags.append("放量")
            elif vr < 0.7:
                tags.append("缩量")
        up = volume_price.get("consecutive_up") or 0
        down = volume_price.get("consecutive_down") or 0
        if up >= 3:
            tags.append(f"连涨{up}日")
        elif down >= 3:
            tags.append(f"连跌{down}日")
        limit_up = volume_price.get("limit_up_count") or 0
        limit_down = volume_price.get("limit_down_count") or 0
        if limit_up >= 2:
            tags.append(f"近期{limit_up}次涨停")
        elif limit_down >= 1:
            tags.append(f"近期{limit_down}次跌停")
    if dragon_tiger and dragon_tiger.get("listed"):
        count = dragon_tiger.get("recent_count") or 0
        if count >= 2:
            tags.append(f"近期{count}次上榜")
        net = dragon_tiger.get("net_buy")
        if net is not None:
            if net > 0:
                tags.append("龙虎榜净买入")
            elif net < 0:
                tags.append("龙虎榜净卖出")
    if news_sentiment and (news_sentiment.get("total") or 0) > 0:
        total = news_sentiment.get("total") or 1
        pos = news_sentiment.get("positive") or 0
        neg = news_sentiment.get("negative") or 0
        if pos / total >= 0.5:
            tags.append("舆情偏多")
        elif neg / total >= 0.5:
            tags.append("舆情偏空")
        else:
            tags.append("舆情中性")
    return list(dict.fromkeys(tags))


def _build_hints(
    fund_flow: dict[str, Any] | None,
    volume_price: dict[str, Any] | None,
    dragon_tiger: dict[str, Any] | None,
    news_sentiment: dict[str, Any] | None,
) -> list[str]:
    """一句话结论末尾追加的重点提示。"""
    hints: list[str] = []
    if fund_flow:
        trend = fund_flow.get("trend")
        consecutive = fund_flow.get("consecutive_days") or 0
        if trend == "inflow" and consecutive >= 3:
            hints.append(f"主力连续{consecutive}日净流入")
        elif trend == "outflow" and consecutive >= 3:
            hints.append(f"主力连续{consecutive}日净流出")
        turnover = fund_flow.get("avg_turnover_5d")
        if turnover is None:
            turnover = fund_flow.get("turnover_rate")
        if turnover is not None and turnover >= 8:
            hints.append(f"5日均换手率{turnover}%，交易过热注意分歧")
    if volume_price:
        vr = volume_price.get("volume_ratio")
        if vr is not None and vr >= 3:
            hints.append(f"量比{vr}，成交量异常放大")
    if dragon_tiger and dragon_tiger.get("listed"):
        count = dragon_tiger.get("recent_count") or 0
        if count >= 2:
            hints.append(f"近期{count}次上榜龙虎榜")
    if news_sentiment and (news_sentiment.get("total") or 0) > 0:
        hot = news_sentiment.get("hot_keywords") or []
        if hot:
            top_kw = hot[0]
            if top_kw.get("count", 0) >= 2:
                hints.append(f"热词「{top_kw['keyword']}」出现{top_kw['count']}次")
    return hints


def _compute_sentiment_summary(
    fund_flow: dict[str, Any] | None,
    volume_price: dict[str, Any] | None,
    dragon_tiger: dict[str, Any] | None,
    news_sentiment: dict[str, Any] | None,
) -> dict[str, Any]:
    """启发式聚合情绪评分/标签/一句话结论/完整解读。非投资建议。

    评分体系：各维度先独立打 0-100 方向分（50=中性，>50 偏多/热，<50 偏空/冷），
    综合分按可用维度权重动态归一（缺失维度不参与、权重自动让渡），
    并返回 coverage（数据覆盖率）与 dimensions（逐维度得分理由），保证评分可解释。
    """
    data_map: dict[str, dict[str, Any] | None] = {
        "fund_flow": fund_flow,
        "volume_price": volume_price,
        "news_sentiment": news_sentiment,
        "dragon_tiger": dragon_tiger,
    }
    scorers = {
        "fund_flow": _score_fund_flow,
        "volume_price": _score_volume_price,
        "news_sentiment": _score_news_sentiment,
        "dragon_tiger": _score_dragon_tiger,
    }

    dimensions: list[dict[str, Any]] = []
    for key, label, weight in _DIM_META:
        reasons: list[str] = []
        data = data_map[key]
        if data is None:
            reasons.append("数据获取失败")
            dim_score = None
        else:
            dim_score = scorers[key](data, reasons)
        available = dim_score is not None
        dimensions.append({
            "key": key,
            "label": label,
            "weight": weight,
            "available": available,
            "score": round(dim_score, 1) if available else None,
            "reasons": reasons,
        })

    # 综合分：可用维度加权平均（动态归一，缺失维度权重让渡）
    total_weight = sum(d["weight"] for d in dimensions if d["available"])
    if total_weight > 0:
        score = sum(d["score"] * d["weight"] for d in dimensions if d["available"]) / total_weight
    else:
        score = 50.0
    score = _clamp_score(score)
    coverage = round(total_weight / 100, 2)
    grade = _grade(score)

    tags = _build_tags(fund_flow, volume_price, dragon_tiger, news_sentiment)
    hints = _build_hints(fund_flow, volume_price, dragon_tiger, news_sentiment)

    # 一句话结论
    verdict_parts: list[str] = []
    # 资金面
    if fund_flow:
        trend = fund_flow.get("trend")
        if trend == "inflow":
            verdict_parts.append("资金面主力净流入")
        elif trend == "outflow":
            verdict_parts.append("资金面主力净流出")
        else:
            verdict_parts.append("资金面多空均衡")
    else:
        verdict_parts.append("资金面数据缺失")

    # 量价
    if volume_price:
        vol_ratio = volume_price.get("volume_ratio")
        change_pct = volume_price.get("change_pct")
        if vol_ratio is not None and vol_ratio >= 1.5:
            verdict_parts.append("放量")
        elif vol_ratio is not None and vol_ratio < 0.7:
            verdict_parts.append("缩量")
        if change_pct is not None and change_pct > 0:
            verdict_parts.append("上涨")
        elif change_pct is not None and change_pct < 0:
            verdict_parts.append("下跌")
    else:
        verdict_parts.append("量价数据缺失")

    # 龙虎榜
    if dragon_tiger and dragon_tiger.get("listed"):
        verdict_parts.append("龙虎榜上榜")
        if dragon_tiger.get("net_buy") and dragon_tiger["net_buy"] > 0:
            verdict_parts.append("净买入")

    # 舆情
    if news_sentiment and news_sentiment.get("total", 0) > 0:
        ns_score = news_sentiment.get("score") or 0
        if ns_score > 0.2:
            verdict_parts.append("舆情偏多")
        elif ns_score < -0.2:
            verdict_parts.append("舆情偏空")
    elif news_sentiment is None:
        verdict_parts.append("舆情数据缺失")

    verdict = "，".join(verdict_parts) + "。"
    if hints:
        verdict += "；".join(hints[:3]) + "。"

    # ── 完整解读（分段：定调 → 分维度展开 → 背离/共振 → 关注点）──
    report: list[str] = []
    avail_labels = "、".join(d["label"] for d in dimensions if d["available"])
    miss_labels = "、".join(d["label"] for d in dimensions if not d["available"])
    p1 = (
        f"综合情绪评分{score:.0f}分，处于「{grade}」区间"
        f"（评分>50偏多/热，<50偏空/冷，50附近为中性）。"
        f"数据覆盖率{coverage * 100:.0f}%（参与评分：{avail_labels or '无'}"
    )
    if miss_labels:
        p1 += f"；未参与：{miss_labels}"
    p1 += "）。"
    report.append(p1)

    for d in dimensions:
        if not d["available"]:
            reason0 = d["reasons"][0] if d["reasons"] else "数据缺失"
            suffix = "" if "让渡" in reason0 else "，权重已让渡给其他维度"
            report.append(f"{d['label']}维度：{reason0}{suffix}。")
            continue
        dim_data = data_map[d["key"]] or {}
        interp = dim_data.get("interpretation") or ""
        report.append(f"{d['label']}维度{d['score']:.0f}分（权重{d['weight']}%）：{interp}")

    signals = _detect_signals(fund_flow, volume_price, dragon_tiger, news_sentiment)
    if signals:
        report.extend(signals)
    else:
        report.append("各维度之间未见明显背离或共振信号。")

    attention: list[str] = []
    if fund_flow:
        turnover = fund_flow.get("avg_turnover_5d")
        if turnover is None:
            turnover = fund_flow.get("turnover_rate")
        if turnover is not None and turnover >= 8:
            attention.append(f"5日均换手率{turnover}%处于高位，交易过热、分歧加大，注意波动风险")
    if coverage < 1:
        attention.append(f"数据覆盖率仅{coverage * 100:.0f}%，评分可信度受限，建议结合其他信息判断")
    if attention:
        report.append("关注点：" + "；".join(attention) + "。")

    return {
        "score": round(score, 1),
        "grade": grade,
        "tags": tags,
        "verdict": verdict,
        "coverage": coverage,
        "dimensions": dimensions,
        "report": report,
    }


def register_sentiment_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册个股情绪分析工具组。

    workspace 参数保留以与其他工具组注册函数签名一致。
    """
    if on_event is not None:
        set_event_callback(on_event)
    registry.register(AnalyzeSentimentTool())
