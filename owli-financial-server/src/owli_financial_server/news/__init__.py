"""新闻资讯爬虫工具组（news）。

基于 scrapling + httpx 实现多源财经新闻爬取：
- 东方财富（JSON API，httpx 直调，快）
- 新浪财经（HTML 页面，httpx 优先 + StealthyFetcher 降级）

提供三类新闻能力：
- get_stock_news：个股新闻（按代码/名称，多源聚合）
- get_industry_news：行业新闻（按行业关键词）
- get_macro_news：宏观与政策新闻
"""
from __future__ import annotations

from .tools import register_news_tools

__all__ = ["register_news_tools"]
