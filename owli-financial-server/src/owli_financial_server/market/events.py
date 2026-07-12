"""行情事件总线：广播式 pub/sub，服务端主动推送到 /ws/market 面板。

新架构下不再有插件 /ws/ingest 增量：只承担 Agent 写事件
（analysis_result / analysis_clear）与手动 refresh 广播（market_snapshot）。

线程安全：publish() 可从任意线程调用，通过 loop.call_soon_threadsafe()
投递到订阅者所在事件循环。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

_subscribers: list[tuple[asyncio.Queue[dict[str, Any] | None], asyncio.AbstractEventLoop]] = []
_lock = threading.Lock()


def _safe_put(q: asyncio.Queue, event: dict[str, Any]) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass  # 丢帧，不阻塞高频行情


async def subscribe() -> asyncio.Queue[dict[str, Any] | None]:
    """订阅行情事件（由 /ws/market handler 调用）。"""
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=1024)
    loop = asyncio.get_running_loop()
    with _lock:
        _subscribers.append((queue, loop))
    logger.debug(f"Market event subscriber added, total: {len(_subscribers)}")
    return queue


async def unsubscribe(queue: asyncio.Queue) -> None:
    with _lock:
        _subscribers[:] = [(q, l) for q, l in _subscribers if q is not queue]
    logger.debug(f"Market event subscriber removed, total: {len(_subscribers)}")


def publish(event: dict[str, Any]) -> None:
    """发布行情事件到所有订阅者（线程安全）。"""
    with _lock:
        snapshot = _subscribers[:]
    for q, loop in snapshot:
        try:
            loop.call_soon_threadsafe(_safe_put, q, event)
        except RuntimeError:
            pass  # 事件循环已关闭


def subscriber_count() -> int:
    with _lock:
        return len(_subscribers)
