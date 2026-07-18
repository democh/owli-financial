"""新闻资讯工具组：个股新闻 / 行业新闻 / 宏观政策新闻。

基于 scrapling + httpx 多源爬虫（东方财富 + 新浪财经），提供比 akshare
stock_news_em 更全面、更实时的新闻聚合能力。工具返回 JSON-safe 结构，
并 emit research_result / macro_result 事件供前端面板渲染。

工具归属：
- get_stock_news → research 组（个股维度，per-symbol）
- get_industry_news → research 组（行业维度，可按关键词或 symbol）
- get_macro_news → macro 组（宏观维度，无 symbol）
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from . import crawlers

logger = logging.getLogger(__name__)

_DISCLAIMER = "新闻资讯来自公开网络爬取，仅供参考，不构成投资建议。"

_on_event: Callable[[dict[str, Any]], None] | None = None


def set_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    global _on_event
    _on_event = cb


def _emit(event: dict[str, Any]) -> None:
    """广播事件：行情总线 + session 事件 hub + fallback 回调。"""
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


def _strip_prefix(symbol: str) -> str:
    """去除股票代码前缀（sh/sz/bj/SH/SZ/BJ.），返回纯 6 位代码。"""
    return re.sub(r'^(sh|sz|bj|SH|SZ|BJ)\.', '', symbol).strip()


def _ok(
    event_type: str, section: str, data: Any, symbol: str = "",
    sources: list[str] | None = None, **extra: Any,
) -> str:
    """构造成功响应并 emit 事件。"""
    sym = _strip_prefix(symbol) if symbol else ""
    _emit({"type": event_type, "symbol": sym, "section": section, "data": data})
    payload: dict[str, Any] = {
        "success": True,
        "section": section,
        "data": data,
        "sources": sources or [],
        "disclaimer": _DISCLAIMER,
    }
    if sym:
        payload["symbol"] = sym
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False, default=str)


def _err(section: str, detail: str, symbol: str = "") -> str:
    """构造错误响应。"""
    payload: dict[str, Any] = {
        "success": False,
        "section": section,
        "detail": detail,
        "fallback": "新闻爬取失败，请改用 web_search 搜索相关新闻。",
    }
    sym = _strip_prefix(symbol) if symbol else ""
    if sym:
        payload["symbol"] = sym
    return json.dumps(payload, ensure_ascii=False)


# ── 个股新闻 ──────────────────────────────────────────────────

class GetStockNewsTool(Tool):
    name = "get_stock_news"
    description = (
        "获取个股相关新闻资讯（多源聚合：东方财富 + 新浪财经）。"
        "按股票代码和/或名称爬取，返回标题、链接、来源、时间、摘要。"
        "比 get_company_news（单一东财源）覆盖面更广，支持按名称搜索。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {
                "type": "string",
                "description": "股票代码（如 600519 或 sh.600519）",
            },
            "name": {
                "type": "string",
                "description": "股票名称（如 贵州茅台），用于新浪搜索",
            },
            "limit": {
                "type": "integer",
                "description": "返回条数，默认 20",
            },
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", name: str = "", limit: int = 20, **kwargs: Any) -> str:
        if not symbol and not name:
            return _err("stock_news", "symbol 或 name 至少提供一个")
        code = _strip_prefix(symbol) if symbol else ""
        limit = max(1, min(int(limit), 50))

        # 缓存命中检查
        cache_key = f"stock_news|{code}|{name}|{limit}"
        cached = crawlers._cache_get("stock_news", cache_key)
        if cached is not None:
            sources = cached.get("sources", [])
            rows = cached.get("rows", [])
            return _ok("research_result", "stock_news", rows, symbol=code,
                       sources=sources, rows=len(rows), cached=True)

        try:
            rows, sources = crawlers.fetch_stock_news(
                code=code, name=name, limit=limit,
            )
        except Exception as e:
            logger.warning(f"个股新闻爬取失败 ({code}/{name}): {e}")
            return _err("stock_news", str(e), symbol=code)

        if not rows:
            return _err("stock_news", "多源爬取均未获取到新闻，可能被反爬或网络异常", symbol=code)

        # 补全代码/名称
        for r in rows:
            if not r.get("代码"):
                r["代码"] = code
            if not r.get("名称"):
                r["名称"] = name

        crawlers._cache_put("stock_news", cache_key, {"rows": rows, "sources": sources})
        return _ok("research_result", "stock_news", rows, symbol=code,
                   sources=sources, rows=len(rows))


# ── 行业新闻 ──────────────────────────────────────────────────

class GetIndustryNewsTool(Tool):
    name = "get_industry_news"
    description = (
        "获取行业/板块新闻资讯（多源聚合：东方财富行业快讯 + 新浪财经搜索）。"
        "传入 keyword 按行业关键词搜索（如 半导体、新能源、医药）；"
        "不传 keyword 返回全市场行业快讯。用于跟踪行业动态与政策风向。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "keyword": {
                "type": "string",
                "description": "行业关键词（如 半导体、新能源、医药），为空时返回全市场行业快讯",
            },
            "limit": {
                "type": "integer",
                "description": "返回条数，默认 20",
            },
        },
    }

    def run(self, keyword: str = "", limit: int = 20, **kwargs: Any) -> str:
        limit = max(1, min(int(limit), 50))
        keyword = (keyword or "").strip()

        cache_key = f"industry_news|{keyword}|{limit}"
        cached = crawlers._cache_get("industry_news", cache_key)
        if cached is not None:
            sources = cached.get("sources", [])
            rows = cached.get("rows", [])
            return _ok("macro_result", "industry_news", rows,
                       sources=sources, rows=len(rows), keyword=keyword, cached=True)

        try:
            rows, sources = crawlers.fetch_industry_news(
                keyword=keyword, limit=limit,
            )
        except Exception as e:
            logger.warning(f"行业新闻爬取失败 ({keyword}): {e}")
            return _err("industry_news", str(e))

        if not rows:
            return _err("industry_news", "多源爬取均未获取到新闻，可能被反爬或网络异常")

        crawlers._cache_put("industry_news", cache_key, {"rows": rows, "sources": sources})
        return _ok("macro_result", "industry_news", rows,
                   sources=sources, rows=len(rows), keyword=keyword)


# ── 宏观与政策新闻 ────────────────────────────────────────────

class GetMacroNewsTool(Tool):
    name = "get_macro_news"
    description = (
        "获取宏观与政策相关新闻（多源聚合：东方财富财经要闻 + 新浪财经滚动新闻）。"
        "覆盖货币政策、财政政策、经济数据解读、监管动态等。用于把握宏观大势与政策导向。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "limit": {
                "type": "integer",
                "description": "返回条数，默认 20",
            },
        },
    }

    def run(self, limit: int = 20, **kwargs: Any) -> str:
        limit = max(1, min(int(limit), 50))

        cache_key = f"macro_news|{limit}"
        cached = crawlers._cache_get("macro_news", cache_key)
        if cached is not None:
            sources = cached.get("sources", [])
            rows = cached.get("rows", [])
            return _ok("macro_result", "macro_news", rows,
                       sources=sources, rows=len(rows), cached=True)

        try:
            rows, sources = crawlers.fetch_macro_news(limit=limit)
        except Exception as e:
            logger.warning(f"宏观新闻爬取失败: {e}")
            return _err("macro_news", str(e))

        if not rows:
            return _err("macro_news", "多源爬取均未获取到新闻，可能被反爬或网络异常")

        crawlers._cache_put("macro_news", cache_key, {"rows": rows, "sources": sources})
        return _ok("macro_result", "macro_news", rows,
                   sources=sources, rows=len(rows))


# ── 注册入口 ──────────────────────────────────────────────────

def register_news_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册新闻资讯爬虫工具组。

    Args:
        registry: 工具注册表
        on_event: 事件回调（Agent 注入）
        workspace: 工作空间根路径（用于初始化 SQLite 缓存）
    """
    if on_event is not None:
        set_event_callback(on_event)
    if workspace is not None:
        try:
            crawlers.init_news_cache(workspace)
        except Exception as e:
            logger.warning(f"news 缓存初始化失败: {e}")
    registry.register(GetStockNewsTool())
    registry.register(GetIndustryNewsTool())
    registry.register(GetMacroNewsTool())
