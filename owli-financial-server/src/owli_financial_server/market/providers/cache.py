"""内存 LRU + 磁盘 csv 双层缓存。

- 内存 LRU：``{symbol}:{period}:{adjust}`` → ``list[Bar]``，默认 32 键。
- 磁盘 csv：``{workspace}/databases/market_cache/{provider}/{symbol}_{period}_{adjust}.csv``。
- TTL：统一 10 分钟（600s），可通过 ``.env`` (MARKET_CACHE_TTL_MIN / MARKET_CACHE_TTL_DAY) 覆盖。
- 命中规则：请求区间被缓存覆盖 → 直接切片；仅缺尾部 → 拉 ``[cache_last_ts+1, end]`` 增量合并。
"""
from __future__ import annotations

import logging
import os
import time
from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Any

from .base import Bar, is_intraday, normalize_period

logger = logging.getLogger(__name__)

try:  # pragma: no cover
    import pandas as _pd  # type: ignore
    _HAS_PD = True
except Exception:  # pragma: no cover
    _pd = None  # type: ignore
    _HAS_PD = False


DEFAULT_MAX_ENTRIES = 32
DEFAULT_TTL_MIN = int(os.getenv("MARKET_CACHE_TTL_MIN", "600"))   # 秒，默认 10 分钟
DEFAULT_TTL_DAY = int(os.getenv("MARKET_CACHE_TTL_DAY", "600"))   # 秒，默认 10 分钟


class MarketCache:
    """双层缓存：内存 LRU + 磁盘。线程安全（内存层加锁，磁盘 IO 假设短时间内不冲突）。"""

    def __init__(self, workspace_root: Path | str, max_entries: int = DEFAULT_MAX_ENTRIES) -> None:
        self._root = Path(workspace_root) / "databases" / "market_cache"
        self._mem: OrderedDict[str, tuple[list[Bar], float]] = OrderedDict()
        self._lock = Lock()
        self._max_entries = max_entries

    # ── key ──
    @staticmethod
    def _key(provider: str, symbol: str, period: str, adjust: str) -> str:
        return f"{provider}:{symbol}:{normalize_period(period)}:{adjust}"

    def _disk_path(self, provider: str, symbol: str, period: str, adjust: str) -> Path:
        d = self._root / provider
        self._root.mkdir(parents=True, exist_ok=True)
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{symbol}_{normalize_period(period)}_{adjust}.csv"

    def _ttl(self, period: str) -> int:
        return DEFAULT_TTL_MIN if is_intraday(period) else DEFAULT_TTL_DAY

    # ── mem ──
    def _mem_get(self, key: str, period: str) -> list[Bar] | None:
        with self._lock:
            item = self._mem.get(key)
            if not item:
                return None
            bars, ts = item
            if time.time() - ts > self._ttl(period):
                self._mem.pop(key, None)
                return None
            self._mem.move_to_end(key)
            return list(bars)

    def _mem_set(self, key: str, bars: list[Bar]) -> None:
        with self._lock:
            self._mem[key] = (list(bars), time.time())
            self._mem.move_to_end(key)
            while len(self._mem) > self._max_entries:
                self._mem.popitem(last=False)

    # ── disk ──
    def _disk_load(self, provider: str, symbol: str, period: str, adjust: str) -> list[Bar]:
        if not _HAS_PD:
            return []
        path = self._disk_path(provider, symbol, period, adjust)
        if not path.exists():
            return []
        try:
            df = _pd.read_csv(path)
        except Exception as e:
            logger.warning(f"cache disk load 失败 {path}: {e}")
            return []
        bars: list[Bar] = []
        for _, row in df.iterrows():
            try:
                bars.append({
                    "ts": int(row["ts"]),
                    "open": float(row["open"]),
                    "high": float(row["high"]),
                    "low": float(row["low"]),
                    "close": float(row["close"]),
                    "volume": float(row["volume"]),
                    **({"amount": float(row["amount"])} if "amount" in row and row["amount"] == row["amount"] else {}),
                    "closed": True,
                })
            except (KeyError, TypeError, ValueError):
                continue
        bars.sort(key=lambda b: b["ts"])
        return bars

    def _disk_save(self, provider: str, symbol: str, period: str, adjust: str, bars: list[Bar]) -> None:
        if not _HAS_PD or not bars:
            return
        path = self._disk_path(provider, symbol, period, adjust)
        try:
            df = _pd.DataFrame(bars)
            df.to_csv(path, index=False)
        except Exception as e:
            logger.warning(f"cache disk save 失败 {path}: {e}")

    # ── public ──
    def get(
        self,
        provider: str,
        symbol: str,
        period: str,
        adjust: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> tuple[list[Bar], bool]:
        """返回 (bars_in_range, is_full_hit)。命中定义：区间被完全覆盖。

        - 内存缓存优先，TTL 内命中直接返回。
        - 内存未命中则尝试磁盘加载并回填内存。
        - 若 (start_ts, end_ts) 提供，按 ts 切片；末尾覆盖不足时 is_full_hit=False。
        """
        key = self._key(provider, symbol, period, adjust)
        bars = self._mem_get(key, period)
        if bars is None:
            bars = self._disk_load(provider, symbol, period, adjust)
            if bars:
                self._mem_set(key, bars)
        if not bars:
            return [], False
        if start_ts is None and end_ts is None:
            return list(bars), True
        s = start_ts or 0
        e = end_ts or 10**14
        sliced = [b for b in bars if s <= b["ts"] <= e]
        # 判断末尾是否达到 end_ts（分钟线 60s、日线 24h 容差）
        last_ts = bars[-1]["ts"] if bars else 0
        tol_ms = 60 * 1000 if is_intraday(period) else 24 * 3600 * 1000
        full = bool(sliced) and (end_ts is None or last_ts + tol_ms >= (end_ts or 0))
        return sliced, full

    def put(self, provider: str, symbol: str, period: str, adjust: str, bars: list[Bar]) -> None:
        """写入内存 + 磁盘。若已有历史缓存，做增量合并（按 ts 去重取新）。"""
        if not bars:
            return
        key = self._key(provider, symbol, period, adjust)
        existing = self._mem_get(key, period) or self._disk_load(provider, symbol, period, adjust)
        merged = self._merge_bars(existing, bars)
        self._mem_set(key, merged)
        self._disk_save(provider, symbol, period, adjust, merged)

    @staticmethod
    def _merge_bars(old: list[Bar], new: list[Bar]) -> list[Bar]:
        by_ts: dict[int, Bar] = {b["ts"]: b for b in old}
        for b in new:
            by_ts[b["ts"]] = b
        return sorted(by_ts.values(), key=lambda x: x["ts"])

    def tail_ts(self, provider: str, symbol: str, period: str, adjust: str) -> int:
        """返回当前缓存的最后一个 ts（用于增量拉取起点）。"""
        key = self._key(provider, symbol, period, adjust)
        bars = self._mem_get(key, period)
        if bars is None:
            bars = self._disk_load(provider, symbol, period, adjust)
            if bars:
                self._mem_set(key, bars)
        return bars[-1]["ts"] if bars else 0

    def invalidate(
        self,
        provider: str | None = None,
        symbol: str | None = None,
    ) -> int:
        """按 provider/symbol 前缀清除内存缓存。返回清理条数。"""
        with self._lock:
            keys = list(self._mem.keys())
            removed = 0
            for k in keys:
                if provider and not k.startswith(f"{provider}:"):
                    continue
                if symbol and f":{symbol}:" not in k:
                    continue
                self._mem.pop(k, None)
                removed += 1
            return removed


_CACHE: MarketCache | None = None
_CACHE_LOCK = Lock()


def get_cache(workspace_root: Path | str | None = None) -> MarketCache:
    """全局单例。首次调用需传入 workspace_root（server_app 启动时调用）。"""
    global _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            if workspace_root is None:
                raise RuntimeError("MarketCache 未初始化，请先传入 workspace_root")
            _CACHE = MarketCache(workspace_root)
        return _CACHE


def init_cache(workspace_root: Path | str) -> MarketCache:
    """强制重建缓存（测试用）。"""
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = MarketCache(workspace_root)
        return _CACHE


def _param_to_ts(value: Any) -> int:
    """辅助：YYYY-MM-DD 或毫秒 int → 毫秒 ts。"""
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        v = int(value)
        return v if v > 10**11 else v * 1000
    if isinstance(value, str):
        from datetime import datetime
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%Y%m%d"):
            try:
                return int(datetime.strptime(value, fmt).timestamp() * 1000)
            except ValueError:
                continue
    return 0
