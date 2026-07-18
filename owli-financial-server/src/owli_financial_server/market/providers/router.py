"""Provider router：按周期/标的/偏好路由到具体数据源，附带降级链。

当前唯一内置数据源为 Baostock（开源库，本地 SQLite 缓存毫秒级），覆盖
分钟级 (5m/15m/30m/60m) 与日线以上 (1d/1w/1M) 全周期。

如果指定 ``prefer``，会把该 provider 排到最前；provider 抛错时按剩余优先级降级
并 ``logger.warning``。未安装的 provider 在 ``available_providers`` 中被跳过。
"""
from __future__ import annotations

import logging
import socket
import time
from threading import Lock
from typing import Any

from .base import (
    Adjust,
    Bar,
    MarketDataProvider,
    ProviderError,
    SymbolMeta,
    normalize_period,
)

logger = logging.getLogger(__name__)

# 全局 socket 默认超时：防止 baostock 等在线数据源在网络不可达时无限挂起。
# 15s 足够覆盖正常 HTTP/TCP 请求。
if socket.getdefaulttimeout() is None:
    socket.setdefaulttimeout(15)

# 失败 provider 的负缓存冷却时间（秒）：避免对不可达的数据源反复发起
# 阻塞 connect，导致事件循环或工作线程被反复钉死。
_FAILED_COOLDOWN = 30.0

_INSTANCES: dict[str, MarketDataProvider] = {}
_FAILED_UNTIL: dict[str, float] = {}
_INSTANCES_LOCK = Lock()


def _try_instantiate(name: str) -> MarketDataProvider | None:
    """按名字实例化 provider（懒加载 + 缓存 + 失败负缓存 + 未安装时静默返回 None）。

    失败负缓存：实例化失败时记录时间戳，在 ``_FAILED_COOLDOWN`` 秒内直接返回
    None 而不重试，避免对不可达的数据源反复发起阻塞连接。
    """
    with _INSTANCES_LOCK:
        if name in _INSTANCES:
            return _INSTANCES[name]

        # 负缓存检查：仍在冷却期内则跳过
        deadline = _FAILED_UNTIL.get(name)
        if deadline is not None:
            if time.monotonic() < deadline:
                return None
            _FAILED_UNTIL.pop(name, None)

        try:
            if name == "baostock":
                from .baostock_provider import BaostockProvider
                inst: MarketDataProvider = BaostockProvider()
            else:
                return None
            _INSTANCES[name] = inst
            return inst
        except ProviderError as e:
            logger.info(f"provider {name} 不可用: {e}")
            _FAILED_UNTIL[name] = time.monotonic() + _FAILED_COOLDOWN
            return None
        except Exception as e:  # pragma: no cover
            logger.warning(f"provider {name} 初始化异常: {e}")
            _FAILED_UNTIL[name] = time.monotonic() + _FAILED_COOLDOWN
            return None


_KNOWN_PROVIDERS = ("baostock",)


def available_providers() -> list[str]:
    """探测当前环境实际可用的 provider 名字。"""
    names: list[str] = []
    for n in _KNOWN_PROVIDERS:
        if _try_instantiate(n) is not None:
            names.append(n)
    return names


def _priority_chain(period: str, prefer: str | None) -> list[str]:
    """按周期给出 provider 优先级链，prefer 排在最前（去重）。

    当前仅内置 baostock 单一数据源，覆盖分钟线与日线以上全周期；
    链式结构保留以便未来接入新的开源数据源时平滑扩展。
    """
    chain = list(_KNOWN_PROVIDERS)
    if prefer and prefer in _KNOWN_PROVIDERS:
        chain = [prefer] + [n for n in chain if n != prefer]
    return chain


def resolve_provider(
    period: str = "1d",
    symbol: str = "",
    prefer: str | None = None,
) -> MarketDataProvider:
    """返回第一个可用的 provider 实例。全部不可用时抛 ProviderError。

    调用方拿到 provider 后如果 fetch_bars 抛错，可以主动调用 fetch_bars(..., prefer=next)
    再切换；或直接使用本模块 fetch_bars() 统一入口（自带降级）。
    """
    for name in _priority_chain(period, prefer):
        inst = _try_instantiate(name)
        if inst is not None:
            return inst
    raise ProviderError(
        "行情数据源不可用，请安装 baostock（pip install baostock）"
    )


def fetch_bars(
    symbol: str,
    period: str = "1d",
    start: str | None = None,
    end: str | None = None,
    adjust: Adjust = "qfq",
    prefer: str | None = None,
    market: str = "",
    **kwargs: Any,
) -> tuple[list[Bar], str]:
    """统一入口：按优先级链尝试拉取，返回 (bars, 命中 provider 名)。

    - 任一 provider 抛 ProviderError，logger.warning 并降级到下一个。
    - 全部失败时抛出最后一次异常。
    - ``market`` 可显式指定市场（SH/SZ），用于指数等裸代码有歧义的场景；
      provider 内部优先用该值而非 detect_market。
    """
    p = normalize_period(period)
    last_err: Exception | None = None
    for name in _priority_chain(p, prefer):
        inst = _try_instantiate(name)
        if inst is None:
            continue
        if p not in inst.supports_periods:
            continue
        try:
            bars = inst.fetch_bars(
                symbol, period=p, start=start, end=end,
                adjust=adjust, market=market, **kwargs,
            )
            if bars:
                return bars, inst.provider_name
            logger.info(f"provider {name} 返回空 bars {symbol}:{p}")
        except ProviderError as e:
            logger.warning(f"provider {name} 拉取失败 {symbol}:{p}: {e}，尝试降级")
            last_err = e
        except Exception as e:  # pragma: no cover
            logger.warning(f"provider {name} 未预期异常 {symbol}:{p}: {e}，尝试降级")
            last_err = e
    if last_err:
        raise ProviderError(f"所有 provider 拉取 {symbol}:{p} 失败: {last_err}") from last_err
    return [], ""


def list_symbols(
    market: str = "",
    keyword: str = "",
    prefer: str | None = None,
    type: str = "",
) -> list[SymbolMeta]:
    """直接通过 provider 在线搜索标的代码（不经过本地 SQLite 缓存）。

    查询流程：
    1. 按 chain 优先级在线搜索
    2. 有结果即返回，不再降级到下一个 provider

    ``type`` 可按标的类型过滤（stock/index/etf），由各 provider 决定是否支持。
    """
    seen: set[str] = set()
    results: list[SymbolMeta] = []
    chain = list(_KNOWN_PROVIDERS)
    if prefer and prefer in chain:
        chain = [prefer] + [n for n in chain if n != prefer]
    for name in chain:
        inst = _try_instantiate(name)
        if inst is None:
            continue
        try:
            for s in inst.list_symbols(market=market, keyword=keyword, type=type):
                key = f"{s.get('market', '')}:{s.get('symbol', '')}"
                if key in seen:
                    continue
                seen.add(key)
                results.append(s)
        except Exception as e:
            logger.warning(f"provider {name} list_symbols 异常: {e}")
        # 有结果时不再继续尝试下一个 provider
        if results:
            break
        if len(results) >= 500:
            break

    return results
