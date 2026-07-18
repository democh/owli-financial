"""基本面 / 宏观 / 研报分析 REST 路由。

为前端个股、宏观、研报面板提供**主动拉取**入口（不必等待 Agent 触发）。
底层复用 fundamental/macro/research 工具组：调用即返回 JSON-safe 结构，
同时工具内部会 emit *_result 事件广播到 /ws/market，供面板实时联动。

端点：
- GET  /api/analysis/tools                        → 列出可用分析工具（按组）
- POST /api/analysis/{tool_name}                  → 执行指定分析工具
- GET  /api/analysis/fundamental/{tool_name}      → 便捷 GET（query 传参）
- GET  /api/analysis/macro/{tool_name}
- GET  /api/analysis/research/{tool_name}
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request

from ...tool.registry import ToolRegistry
from ...fundamental import register_fundamental_tools
from ...macro import register_macro_tools
from ...research import register_research_tools
from ...news import register_news_tools
from ...analysis import register_sentiment_tools

logger = logging.getLogger(__name__)


def create_analysis_router(workspace: str) -> APIRouter:
    """创建分析 REST 路由。workspace 用于初始化 akshare 磁盘缓存。"""
    registry = ToolRegistry()
    try:
        register_fundamental_tools(registry, workspace=workspace)
        register_macro_tools(registry, workspace=workspace)
        register_research_tools(registry, workspace=workspace)
        register_news_tools(registry, workspace=workspace)
        register_sentiment_tools(registry, workspace=workspace)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"分析工具组注册失败: {e}")

    # 按组归类工具名，供前端发现与白名单校验
    groups: dict[str, list[str]] = {"fundamental": [], "macro": [], "research": [], "sentiment": []}
    try:
        from ...tool.intent_router import TOOL_GROUPS
        for grp in groups:
            names = TOOL_GROUPS.get(grp, {}).get("tools") or set()
            groups[grp] = sorted(n for n in names if registry.get(n) is not None)
    except Exception:  # noqa: BLE001
        # 回退：以已注册工具全集为准
        for grp in groups:
            groups[grp] = []
    allowed: set[str] = {n for names in groups.values() for n in names}

    router = APIRouter()

    def _run(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        if tool_name not in allowed:
            raise HTTPException(status_code=404, detail=f"未知分析工具: {tool_name}")
        raw = registry.execute(tool_name, args)
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return {"success": True, "result": raw}

    @router.get("/api/analysis/tools")
    async def list_analysis_tools() -> dict[str, Any]:
        return {"groups": groups}

    @router.post("/api/analysis/{tool_name}")
    async def run_analysis(tool_name: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        args = body or {}
        if not isinstance(args, dict):
            raise HTTPException(status_code=400, detail="请求体必须为 JSON 对象")
        return await asyncio.to_thread(_run, tool_name, args)

    async def _run_get(tool_name: str, request: Request) -> dict[str, Any]:
        # query 参数原样透传；registry.execute 会按工具 schema 过滤未知键
        args: dict[str, Any] = dict(request.query_params)
        return await asyncio.to_thread(_run, tool_name, args)

    @router.get("/api/analysis/fundamental/{tool_name}")
    async def run_fundamental(tool_name: str, request: Request) -> dict[str, Any]:
        return await _run_get(tool_name, request)

    @router.get("/api/analysis/macro/{tool_name}")
    async def run_macro(tool_name: str, request: Request) -> dict[str, Any]:
        return await _run_get(tool_name, request)

    @router.get("/api/analysis/research/{tool_name}")
    async def run_research(tool_name: str, request: Request) -> dict[str, Any]:
        return await _run_get(tool_name, request)

    @router.get("/api/analysis/sentiment/{tool_name}")
    async def run_sentiment(tool_name: str, request: Request) -> dict[str, Any]:
        return await _run_get(tool_name, request)

    return router
