"""研报/资讯分析工具组（research）。

基于 akshare 提供机构研报、分析师一致预期、公司公告、个股新闻与龙虎榜数据。
全部工具返回 JSON-safe 结果并 emit ``research_result`` 事件供研报面板渲染；
akshare 不可用时返回结构化错误，提示降级到 web_search / fetch_page。
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from ..market.providers import akshare_client as ak
from ..market.providers.base import ProviderError, strip_prefix

logger = logging.getLogger(__name__)

_DISCLAIMER = "研报观点与评级来自第三方机构，仅供参考，不代表本助手立场，不构成投资建议。"

_on_event: Callable[[dict[str, Any]], None] | None = None


def set_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    global _on_event
    _on_event = cb


def _emit(event: dict[str, Any]) -> None:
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


def _err(symbol: str, section: str, e: Exception) -> str:
    return json.dumps({
        "success": False,
        "symbol": strip_prefix(symbol) if symbol else "",
        "section": section,
        "detail": str(e),
        "fallback": "akshare 数据不可用，请改用 web_search / fetch_page 获取并注明来源。",
        "akshare_unavailable": isinstance(e, ak.AkshareUnavailable),
    }, ensure_ascii=False)


def _ok(symbol: str, section: str, data: Any, **extra: Any) -> str:
    sym = strip_prefix(symbol) if symbol else ""
    _emit({"type": "research_result", "symbol": sym, "section": section, "data": data})
    return json.dumps({
        "success": True, "symbol": sym, "section": section, "data": data,
        "disclaimer": _DISCLAIMER, **extra,
    }, ensure_ascii=False)


class GetResearchReportsTool(Tool):
    name = "get_research_reports"
    description = (
        "获取个股近期机构研报列表（标题、机构、评级、目标价、发布日期）。"
        "用于了解卖方观点与预期变化。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "返回条数，默认 20"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 20, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_research_report_em", category="research", limit=int(limit), symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "research_reports", e)
        return _ok(symbol, "research_reports", rows, rows=len(rows))


class GetAnalystConsensusTool(Tool):
    name = "get_analyst_consensus"
    description = (
        "汇总个股分析师一致预期：从近期研报聚合评级分布与目标价区间。"
        "用于快速把握卖方整体倾向。数据源：akshare（东财研报聚合）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "聚合的研报条数，默认 40"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 40, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_research_report_em", category="research", limit=int(limit), symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "analyst_consensus", e)
        # 聚合评级分布与目标价
        rating_counts: dict[str, int] = {}
        targets: list[float] = []
        rating_keys = ["东财评级", "评级", "最新评级", "投资评级"]
        target_keys = ["目标价", "目标价格", "最新目标价"]
        for r in rows:
            rk = next((r.get(k) for k in rating_keys if r.get(k)), None)
            if rk:
                rating_counts[str(rk)] = rating_counts.get(str(rk), 0) + 1
            tv = next((r.get(k) for k in target_keys if r.get(k) not in (None, "")), None)
            try:
                if tv is not None:
                    targets.append(float(tv))
            except (TypeError, ValueError):
                pass
        summary = {
            "report_count": len(rows),
            "rating_distribution": rating_counts,
            "target_price": {
                "min": min(targets) if targets else None,
                "max": max(targets) if targets else None,
                "avg": round(sum(targets) / len(targets), 2) if targets else None,
                "count": len(targets),
            },
        }
        return _ok(symbol, "analyst_consensus", {"summary": summary, "reports": rows[:10]})


class GetAnnouncementsTool(Tool):
    name = "get_announcements"
    description = (
        "获取个股近期公司公告（定期报告、重大事项、股权变动等）标题与披露时间。"
        "用于跟踪信息面变化。数据源：akshare（巨潮资讯 cninfo）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "days": {"type": "integer", "description": "回溯天数，默认 90"},
            "keyword": {"type": "string", "description": "标题关键词过滤，可选"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", days: int = 90, keyword: str = "", **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        end = date.today()
        start = end - timedelta(days=max(1, int(days)))
        try:
            rows = ak.call(
                "stock_zh_a_disclosure_report_cninfo", category="research",
                symbol=code, market="沪深京", keyword=keyword or "",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
            )
        except (ProviderError, Exception) as e:
            return _err(symbol, "announcements", e)
        return _ok(symbol, "announcements", rows, rows=len(rows))


class GetCompanyNewsTool(Tool):
    name = "get_company_news"
    description = (
        "获取个股近期相关新闻资讯（标题、来源、时间、摘要）。用于捕捉催化剂与舆情。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "返回条数，默认 20"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 20, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_news_em", category="research", limit=int(limit), symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "company_news", e)
        return _ok(symbol, "company_news", rows, rows=len(rows))


class GetDragonTigerTool(Tool):
    name = "get_dragon_tiger"
    description = (
        "获取龙虎榜数据（上榜个股、上榜原因、买卖席位净额）。传入 symbol 时仅返回该股，"
        "否则返回区间内全市场龙虎榜。用于追踪游资与机构席位动向。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码，可选；留空返回全市场"},
            "days": {"type": "integer", "description": "回溯天数，默认 30"},
            "limit": {"type": "integer", "description": "返回行数上限，默认 40"},
        },
    }

    def run(self, symbol: str = "", days: int = 30, limit: int = 40, **kwargs: Any) -> str:
        end = date.today()
        start = end - timedelta(days=max(1, int(days)))
        try:
            rows = ak.call(
                "stock_lhb_detail_em", category="research",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
            )
        except (ProviderError, Exception) as e:
            return _err(symbol, "dragon_tiger", e)
        if symbol:
            code = strip_prefix(symbol)
            rows = [r for r in rows if code in {str(v) for v in r.values()}]
        if isinstance(rows, list) and len(rows) > int(limit):
            rows = rows[: int(limit)]
        return _ok(symbol, "dragon_tiger", rows, rows=len(rows))


def register_research_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册研报/资讯分析工具组。"""
    if on_event is not None:
        set_event_callback(on_event)
    if workspace is not None:
        try:
            ak.init_cache(workspace)
        except Exception as e:
            logger.warning(f"akshare 缓存初始化失败: {e}")
    registry.register(GetResearchReportsTool())
    registry.register(GetAnalystConsensusTool())
    registry.register(GetAnnouncementsTool())
    registry.register(GetCompanyNewsTool())
    registry.register(GetDragonTigerTool())
