"""行情上下文注册表：按需拉取的 SymbolContext（替代旧滑动窗口）。

架构变化：
- 旧：由 /ws/ingest 推送 tick/bar → SymbolState 增量维护滑动窗口。
- 新：由 REST/工具触发 SymbolContext.refresh() → providers.fetch_bars 拉取历史
  → indicators.snapshot 计算指标 → 写入 SymbolContext.bars/indicators/...。

一个 SymbolContext 表示"当前会话中被打开过的 {symbol}:{period}"。REST
/api/market/kline 与 Agent 的 fetch_history/run_strategy 工具都会创建或
刷新它。/ws/market 面板仍订阅 events，服务端主动 refresh 时以 market_snapshot
广播给前端。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from . import indicators as market_indicators
from .providers import ProviderError, fetch_bars
from .providers.base import strip_prefix

logger = logging.getLogger(__name__)

# 每个 (symbol, period) 保留的最大 K 线根数
MAX_BARS = 2000


def state_key(symbol: str, period: str) -> str:
    return f"{symbol}:{period}"


@dataclass
class SymbolContext:
    """单个 (symbol, period) 的按需上下文。"""

    symbol: str
    market: str
    period: str
    adjust: str = "qfq"
    bars: list[dict[str, Any]] = field(default_factory=list)
    indicators: dict[str, Any] = field(default_factory=dict)
    levels: dict[str, Any] = field(default_factory=dict)
    interpret: dict[str, Any] = field(default_factory=dict)
    patterns: list[dict[str, Any]] = field(default_factory=list)
    structure: dict[str, Any] = field(default_factory=dict)
    mtf: dict[str, Any] = field(default_factory=dict)
    source: str = ""              # 命中的 provider 名
    last_fetch_at: float = 0.0

    def snapshot(self, count: int = MAX_BARS) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "market": self.market,
            "period": self.period,
            "adjust": self.adjust,
            "bars": self.bars[-count:],
            "indicators": self.indicators,
            "levels": self.levels,
            "interpret": self.interpret,
            "patterns": self.patterns,
            "structure": self.structure,
            "mtf": self.mtf,
            "source": self.source,
            "updated_at": self.last_fetch_at,
        }

    def refresh(
        self,
        force: bool = False,
        start: str | None = None,
        end: str | None = None,
        provider: str | None = None,
        ttl_sec: int = 60,
    ) -> dict[str, Any]:
        """按需从 provider 拉取；短时间内多次 refresh 会命中 ttl 缓存。

        force=True：强制重拉；provider：指定优先 provider。
        """
        now = time.time()
        if not force and self.bars and (now - self.last_fetch_at) < ttl_sec:
            return self.snapshot()
        try:
            bars, name = fetch_bars(
                self.symbol, period=self.period, start=start, end=end,
                adjust=self.adjust, prefer=provider, market=self.market,
            )
        except ProviderError as e:
            logger.warning(f"SymbolContext.refresh 失败 {self.symbol}:{self.period}: {e}")
            if not self.bars:
                # 首次拉取失败：返回空快照，前端可继续按缓存/占位渲染
                self.last_fetch_at = now
            return self.snapshot()
        # 保留最近 MAX_BARS 根
        self.bars = bars[-MAX_BARS:] if bars else []
        self.source = name or self.source
        self.last_fetch_at = now
        # 计算指标 / 关键位 / 解读
        if self.bars:
            last = self.bars[-1]
            snap = market_indicators.snapshot(
                self.symbol, self.period, self.bars, bool(last.get("closed", True)),
            )
            self.indicators = snap.get("indicators", {}) or {}
            self.levels = snap.get("levels", {}) or {}
            self.interpret = snap.get("interpret", {}) or {}
            # P1 拆包后会追加 patterns/structure/mtf；当前保留空/兼容旧字段
            self.patterns = snap.get("patterns", []) or []
            self.structure = snap.get("structure", {}) or {}
            self.mtf = snap.get("mtf", {}) or {}
        return self.snapshot()


_contexts: dict[str, SymbolContext] = {}
_lock = threading.Lock()


def get_or_create(
    symbol: str,
    market: str,
    period: str,
    adjust: str = "qfq",
) -> SymbolContext:
    """获取或创建指定 (symbol, period) 的上下文。

    symbol 会被标准化为裸代码（strip_prefix），确保 SH600519 / sh.600519 / 600519
    都映射到同一个上下文，避免因前缀差异产生多个 context。
    """
    symbol = strip_prefix(symbol)
    key = state_key(symbol, period)
    with _lock:
        ctx = _contexts.get(key)
        if ctx is None:
            ctx = SymbolContext(symbol=symbol, market=market, period=period, adjust=adjust)
            _contexts[key] = ctx
        else:
            # 允许运行时切换复权
            if adjust and ctx.adjust != adjust:
                ctx.adjust = adjust
                # 复权变了 → 缓存的 bars 失效
                ctx.bars = []
                ctx.last_fetch_at = 0
        return ctx


def get(symbol: str, period: str) -> SymbolContext | None:
    symbol = strip_prefix(symbol)
    with _lock:
        return _contexts.get(state_key(symbol, period))


def get_all() -> list[SymbolContext]:
    """返回所有已建上下文（用于 /ws/market 首屏回放）。"""
    with _lock:
        return list(_contexts.values())


def list_symbols() -> list[dict[str, Any]]:
    """列出当前已建上下文摘要，兼容旧 /ws/market market_symbols 帧。"""
    with _lock:
        return [
            {
                "symbol": ctx.symbol,
                "market": ctx.market,
                "period": ctx.period,
                "adjust": ctx.adjust,
                "bars": len(ctx.bars),
                "source": ctx.source,
                "updated_at": ctx.last_fetch_at,
            }
            for ctx in _contexts.values()
        ]


def remove(symbol: str, period: str) -> bool:
    symbol = strip_prefix(symbol)
    with _lock:
        return _contexts.pop(state_key(symbol, period), None) is not None


def clear() -> None:
    with _lock:
        _contexts.clear()


# ── 兼容旧代码：为 tools.py 与老调用点保留 SymbolState 别名 ──
SymbolState = SymbolContext
def get_all_states() -> list[SymbolContext]:
    """deprecated 别名：旧代码可能还在调用 get_all_states。"""
    return get_all()
