"""行情 REST 路由。

提供前端与 Agent 使用的 HTTP 面：
- GET  /api/market/symbols?keyword=&market=&provider=       → provider 联合搜索
- GET  /api/market/kline?symbol=&period=&start=&end=&adjust=&provider= → K 线快照
- POST /api/market/refresh                                  → 强制刷新并广播 market_snapshot
- GET  /api/market/providers                                → 当前可用的 provider
- GET  /api/market/strategies                               → 列出 workspace 下策略
- GET  /api/market/strategies/{name}                        → 读取单条策略 YAML
- POST /api/market/strategies/{name}                        → 保存 / 覆盖策略
- DELETE /api/market/strategies/{name}                      → 删除策略
- POST /api/market/strategies/{name}/run                    → 触发规则引擎（P2 起启用）
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Response

from ...market import state as market_state
from ...market import events as market_events
from ...market.providers import (
    ProviderError,
    available_providers,
    fetch_bars,
    list_symbols as providers_list_symbols,
    lookup_stock_name,
)
from ...market.providers.base import detect_market, normalize_period, strip_prefix
from ...market.store import get_market_store

logger = logging.getLogger(__name__)

_STRATEGY_DISCLAIMER = (
    "本内容为基于技术分析的观点，仅供研究参考，不构成任何投资建议，市场有风险。"
)


def _normalize_strategy_signal(
    raw: dict[str, Any] | None,
    symbol: str,
    period: str,
    ts: int,
    group_id: str,
) -> dict[str, Any] | None:
    """把规则引擎产出的 signal(snake_case) 归一化为前端 Signal(camelCase)。

    引擎 _emit_from_rule 产出 stop_loss/take_profit/rationale_hint，而前端 Signal
    期望 stopLoss/takeProfit/rationale，字段不一致会导致研判卡片入场/止损/正文为空。
    这里统一转换，并按 emit_signal 工具的口径补齐 riskReward 与免责声明。
    """
    if not raw:
        return None

    def _num(v: Any) -> float | None:
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    entry = _num(raw.get("entry"))
    stop = _num(raw.get("stop_loss"))
    tp_raw = raw.get("take_profit") or []
    if isinstance(tp_raw, (int, float)):
        tps = [float(tp_raw)]
    else:
        tps = [float(x) for x in tp_raw if isinstance(x, (int, float))]

    risk_reward: float | None = None
    if entry is not None and stop is not None and tps:
        risk = abs(entry - stop)
        reward = abs(tps[0] - entry)
        if risk > 0:
            risk_reward = round(reward / risk, 2)

    try:
        conf = max(0.0, min(1.0, float(raw.get("confidence", 0.5))))
    except (TypeError, ValueError):
        conf = 0.5

    levels_raw = raw.get("key_levels") or raw.get("keyLevels") or []
    levels = [float(x) for x in levels_raw if isinstance(x, (int, float))]

    return {
        "symbol": symbol,
        "period": period,
        "ts": ts,
        "direction": str(raw.get("direction", "neutral")),
        "confidence": conf,
        "horizon": str(raw.get("horizon", "short")),
        "rationale": raw.get("rationale") or raw.get("rationale_hint") or "",
        "keyLevels": levels,
        "entry": entry,
        "stopLoss": stop,
        "takeProfit": tps,
        "riskReward": risk_reward,
        "groupId": group_id,
        "disclaimer": _STRATEGY_DISCLAIMER,
    }


def create_market_router(workspace: str) -> APIRouter:
    """创建行情 REST 路由。workspace 用于初始化策略存储。"""
    # store 初始化（策略/研判落库）
    try:
        get_market_store(workspace)
    except Exception as e:
        logger.warning(f"MarketStore 初始化失败: {e}")

    router = APIRouter()

    @router.get("/api/market/providers")
    async def get_providers() -> dict[str, Any]:
        """探测当前环境可用的 provider。

        ``available_providers()`` 会实例化每个 provider（含可能的网络 I/O），
        必须在线程池中执行以避免阻塞事件循环。
        """
        names = await asyncio.to_thread(available_providers)
        return {"providers": names}

    @router.get("/api/market/symbols")
    async def get_symbols(
        market: str = "",
        keyword: str = "",
        provider: str = "",
    ) -> dict[str, Any]:
        """按市场/关键词联网搜索标的。直接通过 provider 在线查询，不经过本地缓存。"""
        try:
            items = await asyncio.to_thread(
                providers_list_symbols,
                market=market, keyword=keyword, prefer=provider or None,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"搜索失败: {e}")
        return {"count": len(items), "symbols": items[:500]}

    @router.get("/api/market/kline")
    async def get_kline(
        response: Response,
        symbol: str = Query(..., description="标的代码"),
        period: str = "1d",
        start: str = "",
        end: str = "",
        adjust: str = "qfq",
        provider: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        """获取 K 线快照：命中缓存时 header X-Cache: hit。"""
        p = normalize_period(period)
        symbol = strip_prefix(symbol)
        m = detect_market(symbol)
        ctx = market_state.get_or_create(symbol, m, p, adjust=adjust or "qfq")
        # 判断本次是否走了 provider（简单启发：force 或 bars 空）
        cache_hit = bool(ctx.bars) and not force
        try:
            snap = await asyncio.to_thread(
                ctx.refresh,
                force=bool(force),
                start=start or None,
                end=end or None,
                provider=provider or None,
            )
        except ProviderError as e:
            raise HTTPException(status_code=502, detail=str(e))
        response.headers["X-Cache"] = "hit" if cache_hit else "miss"
        # 查本地缓存补股票中文名（未命中返回空串，前端 fallback 显示代码）
        stock_name = await asyncio.to_thread(lookup_stock_name, symbol)
        return {"success": True, "name": stock_name, **snap}

    @router.post("/api/market/refresh")
    async def refresh_kline(body: dict[str, Any]) -> dict[str, Any]:
        """强制刷新并广播 market_snapshot 到 /ws/market。"""
        symbol = strip_prefix(str(body.get("symbol", "")).strip())
        if not symbol:
            raise HTTPException(status_code=400, detail="symbol 不能为空")
        period = str(body.get("period", "1d")).strip() or "1d"
        adjust = str(body.get("adjust", "qfq")).strip() or "qfq"
        provider = str(body.get("provider", "")).strip() or None
        start = body.get("start") or None
        end = body.get("end") or None
        m = detect_market(symbol)
        ctx = market_state.get_or_create(symbol, m, period, adjust=adjust)
        try:
            snap = await asyncio.to_thread(
                ctx.refresh, force=True, start=start, end=end, provider=provider,
            )
        except ProviderError as e:
            raise HTTPException(status_code=502, detail=str(e))
        try:
            stock_name = await asyncio.to_thread(lookup_stock_name, symbol)
            market_events.publish({"type": "market_snapshot", "name": stock_name, **snap})
        except Exception:
            pass
        return {"success": True, "bars": len(ctx.bars), "source": ctx.source}

    # ── strategies CRUD（workspace/strategies/*.yaml 与 DB 互为镜像） ──

    def _strategy_path(name: str) -> Path:
        safe = name.replace("/", "_").replace("..", "_").strip()
        if not safe:
            raise HTTPException(status_code=400, detail="策略名不能为空")
        p = Path(workspace) / "strategies" / f"{safe}.yaml"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    @router.get("/api/market/strategies")
    async def list_strategies() -> dict[str, Any]:
        """列出 workspace 下的所有策略（文件为准，DB 兜底）。"""
        def _do():
            results: dict[str, dict[str, Any]] = {}
            strategies_dir = Path(workspace) / "strategies"
            if not strategies_dir.exists():
                return {"count": 0, "strategies": []}
            for p in sorted(strategies_dir.glob("*.yaml")):
                results[p.stem] = {
                    "name": p.stem,
                    "path": str(p),
                    "updated_at": p.stat().st_mtime,
                    "source": "file",
                }
            try:
                for row in get_market_store().list_strategies():
                    if row["name"] not in results:
                        results[row["name"]] = {**row, "source": "db"}
            except Exception as e:
                logger.debug(f"DB list_strategies 失败: {e}")
            return {"count": len(results), "strategies": list(results.values())}
        return await asyncio.to_thread(_do)  # type: ignore

    @router.get("/api/market/strategies/{name}")
    async def get_strategy(name: str) -> dict[str, Any]:
        def _do():
            path = _strategy_path(name)
            if path.exists():
                return {
                    "name": name,
                    "yaml": path.read_text(encoding="utf-8"),
                    "path": str(path),
                    "source": "file",
                }
            row = get_market_store().get_strategy(name)
            if not row:
                return None
            return {**row, "source": "db"}
        result = await asyncio.to_thread(_do)
        if result is None:
            raise HTTPException(status_code=404, detail=f"策略 {name} 不存在")
        return result  # type: ignore

    @router.post("/api/market/strategies/{name}")
    async def upsert_strategy(name: str, body: dict[str, Any]) -> dict[str, Any]:
        yaml_text = str(body.get("yaml", "")).strip()
        if not yaml_text:
            raise HTTPException(status_code=400, detail="yaml 内容不能为空")
        description = str(body.get("description", "")).strip()
        path = _strategy_path(name)
        try:
            await asyncio.to_thread(path.write_text, yaml_text, "utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"写入文件失败: {e}")
        try:
            await asyncio.to_thread(get_market_store().upsert_strategy, name, yaml_text, description)
        except Exception as e:
            logger.warning(f"upsert_strategy DB 落库失败: {e}")
        return {"success": True, "name": name, "path": str(path)}

    @router.delete("/api/market/strategies/{name}")
    async def delete_strategy(name: str) -> dict[str, Any]:
        path = _strategy_path(name)
        removed = False
        if path.exists():
            try:
                path.unlink()
                removed = True
            except Exception as e:
                logger.warning(f"删除策略文件失败: {e}")
        try:
            await asyncio.to_thread(get_market_store().delete_strategy, name)
        except Exception as e:
            logger.debug(f"DB delete_strategy 失败: {e}")
        return {"success": True, "removed": removed}

    @router.post("/api/market/strategies/{name}/run")
    async def run_strategy(name: str, body: dict[str, Any]) -> dict[str, Any]:
        """触发规则引擎执行策略：加载 YAML → 求值 signals/drawings → 产出 facts + signal + 自动落图。

        与 Agent 工具 (RunStrategyTool) 行为一致：
        - 执行引擎产出 drawings
        - 落库到 market.db (save_analysis)
        - 广播 analysis_result 事件到 /ws/market → 前端图表自动渲染
        """
        import time as _time
        try:
            from ...market.strategies.engine import load_and_run as engine_run  # type: ignore
        except Exception:
            raise HTTPException(
                status_code=501,
                detail="策略引擎尚未启用，请先加载 DSL 引擎模块",
            )
        symbol = strip_prefix(str(body.get("symbol", "")).strip())
        period = str(body.get("period", "1d")).strip() or "1d"
        if not symbol:
            raise HTTPException(status_code=400, detail="symbol 不能为空")
        params = body.get("params") or {}
        adjust = str(body.get("adjust", "qfq")).strip() or "qfq"
        try:
            result = await asyncio.to_thread(
                engine_run,
                workspace=workspace, symbol=symbol, period=period,
                strategy_name=name, params=params, adjust=adjust,
            )
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"策略 {name} 不存在")
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"策略执行失败: {e}")

        if not result.get("success"):
            return {"success": False, "detail": result.get("error", "策略执行失败")}

        # ── 自动落图 + 研判联动：与 RunStrategyTool 行为一致 ──
        drawings = result.get("drawings") or []
        group_id = result.get("groupId", f"strategy:{name}")
        ts_ms = int(_time.time() * 1000)
        # 归一化 signal 为前端 Signal(camelCase)，供研判卡片直接渲染
        signal = _normalize_strategy_signal(
            result.get("signal"), symbol, period, ts_ms, group_id
        )

        # 1) 划线落库（仅当有划线）
        if drawings:
            try:
                await asyncio.to_thread(
                    get_market_store().save_analysis,
                    symbol, period, ts_ms,
                    drawings=drawings,
                    narrative=f"策略 {name} 执行",
                    group_id=group_id,
                    strategy=name,
                )
            except Exception as e:
                logger.warning(f"策略划线落库失败: {e}")

        # 2) 广播 analysis_result → 前端 /ws/market 自动渲染图表 + 研判卡片
        #    关键修复：只要有划线【或】有信号就广播（原实现仅 if drawings，
        #    导致只出信号不出划线的策略无法联动研判卡片）。
        #    publish 内部用 call_soon_threadsafe，非阻塞，可在事件循环上直接调用。
        if drawings or signal:
            try:
                market_events.publish({
                    "type": "analysis_result",
                    "symbol": symbol,
                    "period": period,
                    "ts": ts_ms,
                    "groupId": group_id,
                    "drawings": drawings,
                    "signal": signal,
                })
            except Exception as e:
                logger.debug(f"策略结果广播失败: {e}")

        # 3) 保存执行记录（SQLite 写入移入线程池）
        try:
            await asyncio.to_thread(
                get_market_store().save_strategy_run,
                symbol=symbol,
                period=period,
                strategy=name,
                facts=result.get("facts") or {},
                drawings=drawings,
                signal=signal,
                source="rule",
            )
        except Exception as e:
            logger.debug(f"save_strategy_run 失败: {e}")

        # 扁平化返回，匹配前端 StrategyRunResult 接口
        return {
            "success": True,
            "strategy": result.get("strategy", name),
            "facts": result.get("facts"),
            "signal": signal,
            "triggered": signal is not None,
            "drawings_count": len(drawings),
            "groupId": group_id,
            "llm_hint": result.get("llm_hint"),
        }

    _ = os  # 保留 os 引用以便后续拓展环境变量分支
    return router
