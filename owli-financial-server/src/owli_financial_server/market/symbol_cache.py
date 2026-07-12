"""股票代码本地缓存：SQLite 持久化 + 异步初始化 + 优先查询。

复用 ``market.db``，新增 ``symbols`` 表存储全部 A 股标的代码。
服务启动时异步从 MySQL 拉取全量并更新；查询时优先走本地 SQLite，
未命中再降级到 provider 在线搜索。

数据流：
    用户输入 → router.list_symbols(keyword)
      → SymbolCache.search(keyword)         # SQLite LIKE，毫秒级
      → 未命中 → provider 在线搜索          # 降级
      → 结果回写 SymbolCache.upsert_batch()  # 缓存

前缀标准化：
    所有进入缓存的 symbol 统一经过 strip_prefix() 处理为裸代码。
    查询时关键词也先 strip_prefix() 再做 LIKE 匹配。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta
from threading import Lock
from typing import Any

from .providers.base import SymbolMeta, detect_market, strip_prefix

logger = logging.getLogger(__name__)

_CREATE_SYMBOLS_SQL = """\
CREATE TABLE IF NOT EXISTS symbols (
    symbol     TEXT NOT NULL,
    market     TEXT NOT NULL,
    name       TEXT DEFAULT '',
    type       TEXT DEFAULT 'stock',
    provider   TEXT DEFAULT '',
    updated_at TEXT,
    PRIMARY KEY (symbol, market)
)
"""

_CREATE_SYMBOL_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_market ON symbols(market)",
]


class SymbolCache:
    """股票代码 SQLite 缓存（线程安全）。

    复用 ``market.db``，在 ``MarketStore`` 初始化后追加 ``symbols`` 表。
    所有 symbol 在存入/查询时统一经过 :func:`strip_prefix` 标准化为裸代码。
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = Lock()
        self._init_table()

    def _init_table(self) -> None:
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(_CREATE_SYMBOLS_SQL)
            for sql in _CREATE_SYMBOL_INDEX_SQL:
                conn.execute(sql)
            conn.commit()
        finally:
            conn.close()
        logger.info(f"SymbolCache 表已就绪: {self._db_path}")

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ── 查询 ──────────────────────────────────────────────

    def search(
        self, keyword: str = "", market: str = "", limit: int = 200,
    ) -> list[SymbolMeta]:
        """本地 SQLite 搜索。关键词同时匹配 symbol 和 name。

        - 关键词先 ``strip_prefix`` 标准化（``SH600111`` → ``600111``）
        - 无关键词时返回全量（按 market 过滤）
        - 返回结果携带 ``market`` 字段，前端可拼装 ``SH600111`` 显示
        """
        kw = strip_prefix(keyword).lower() if keyword else ""
        market = (market or "").upper()

        clauses: list[str] = []
        params: list[Any] = []

        if kw:
            clauses.append("(LOWER(symbol) LIKE ? OR LOWER(name) LIKE ?)")
            params.extend([f"%{kw}%", f"%{kw}%"])
        if market:
            clauses.append("market = ?")
            params.append(market)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self._lock:
            conn = self._get_conn()
            try:
                rows = conn.execute(
                    f"SELECT symbol, market, name, type, provider FROM symbols "
                    f"{where} ORDER BY symbol LIMIT ?",
                    tuple(params),
                ).fetchall()
            finally:
                conn.close()

        return [dict(r) for r in rows]

    def get_by_symbol(self, symbol: str) -> SymbolMeta | None:
        """精确查询单个标的，先 strip_prefix。"""
        bare = strip_prefix(symbol)
        m = detect_market(bare)
        with self._lock:
            conn = self._get_conn()
            try:
                row = conn.execute(
                    "SELECT symbol, market, name, type, provider FROM symbols "
                    "WHERE symbol = ? AND market = ?",
                    (bare, m),
                ).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    # ── 写入 ──────────────────────────────────────────────

    def upsert_batch(self, items: list[SymbolMeta]) -> int:
        """批量 upsert（INSERT OR REPLACE）。所有 symbol 先 strip_prefix。"""
        if not items:
            return 0
        now = datetime.now().isoformat()
        rows: list[tuple[str, str, str, str, str, str]] = []
        for item in items:
            sym = strip_prefix(str(item.get("symbol", "")))
            if not sym:
                continue
            mkt = str(item.get("market") or detect_market(sym) or "").upper()
            name = str(item.get("name", ""))
            typ = str(item.get("type", "stock"))
            prov = str(item.get("provider", ""))
            rows.append((sym, mkt, name, typ, prov, now))

        with self._lock:
            conn = self._get_conn()
            try:
                conn.executemany(
                    "INSERT OR REPLACE INTO symbols "
                    "(symbol, market, name, type, provider, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    rows,
                )
                conn.commit()
            finally:
                conn.close()
        logger.info(f"SymbolCache upsert {len(rows)} 条")
        return len(rows)

    # ── 状态 ──────────────────────────────────────────────

    def count(self) -> int:
        with self._lock:
            conn = self._get_conn()
            try:
                return conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            finally:
                conn.close()

    def last_updated(self) -> str | None:
        with self._lock:
            conn = self._get_conn()
            try:
                row = conn.execute(
                    "SELECT MAX(updated_at) FROM symbols"
                ).fetchone()
                return row[0] if row else None
            finally:
                conn.close()

    def is_stale(self, max_age_hours: int = 24) -> bool:
        """检查缓存是否过期。空表或超过 max_age_hours 即视为过期。"""
        if self.count() == 0:
            return True
        ts = self.last_updated()
        if not ts:
            return True
        try:
            dt = datetime.fromisoformat(ts)
            return datetime.now() - dt > timedelta(hours=max_age_hours)
        except (ValueError, TypeError):
            return True

    # ── 全量刷新 ──────────────────────────────────────────

    def refresh_from_providers(self) -> int:
        """从 MySQL 拉取全量 A 股标的并 upsert。

        - 调用 MysqlProvider.list_symbols() 获取 stock_info 表全量股票
        - 返回 upsert 条数
        """
        items: list[SymbolMeta] = []

        try:
            from .providers.router import _try_instantiate
            inst = _try_instantiate("mysql")
            if inst is not None:
                items = inst.list_symbols()
                logger.info(f"MySQL A 股拉取 {len(items)} 条")
            else:
                logger.warning("MySQL provider 不可用，跳过全量拉取")
        except Exception as e:
            logger.warning(f"MySQL 全量拉取失败: {e}")

        if not items:
            logger.warning("refresh_from_providers: 无数据可写入")
            return 0
        return self.upsert_batch(items)


# ── 单例管理 ──────────────────────────────────────────────

_CACHE: SymbolCache | None = None
_CACHE_LOCK = Lock()


def get_symbol_cache(workspace: str | None = None) -> SymbolCache | None:
    """获取 SymbolCache 单例。首次调用需提供 workspace。

    返回 None 表示未初始化（此时调用方应直接降级到 provider 搜索）。
    """
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            if workspace is None:
                workspace = os.getenv("WORKSPACE_DIR") or os.getcwd()
            db_path = os.path.join(workspace, "databases", "market.db")
            try:
                _CACHE = SymbolCache(db_path)
            except Exception as e:
                logger.warning(f"SymbolCache 初始化失败: {e}")
                return None
    return _CACHE


def reset_symbol_cache() -> None:
    """重置单例（测试用）。"""
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = None


# ── 异步初始化 ────────────────────────────────────────────

_REFRESHING = False
_REFRESH_LOCK = Lock()


async def init_symbol_cache_async(workspace: str) -> int:
    """异步初始化股票代码缓存。

    在服务 lifespan 中通过 ``asyncio.create_task`` 调用，非阻塞：
    1. 检查 ``is_stale(24h)``
    2. 过期或空表 → 在线程中执行 ``refresh_from_providers()``
    3. 返回 upsert 条数（0 = 跳过或失败）
    """
    global _REFRESHING
    # 防止并发重复刷新
    with _REFRESH_LOCK:
        if _REFRESHING:
            logger.info("SymbolCache 刷新已在进行中，跳过")
            return 0
        _REFRESHING = True

    try:
        cache = get_symbol_cache(workspace)
        if cache is None:
            logger.warning("SymbolCache 不可用，跳过异步初始化")
            return 0

        if not cache.is_stale(max_age_hours=24):
            logger.info(
                f"SymbolCache 缓存新鲜（{cache.count()} 条，"
                f"最后更新 {cache.last_updated()}），跳过刷新"
            )
            return 0

        logger.info("SymbolCache 缓存过期或为空，启动异步刷新...")
        count = await asyncio.to_thread(cache.refresh_from_providers)
        logger.info(f"SymbolCache 异步刷新完成，共 {count} 条")
        return count
    except Exception as e:
        logger.warning(f"SymbolCache 异步初始化失败: {e}")
        return 0
    finally:
        with _REFRESH_LOCK:
            _REFRESHING = False


async def refresh_symbol_cache_async(workspace: str) -> int:
    """强制刷新（REST 端点 /api/market/symbols/refresh 调用）。

    与 ``init_symbol_cache_async`` 不同，不检查 is_stale，直接拉取。
    """
    global _REFRESHING
    with _REFRESH_LOCK:
        if _REFRESHING:
            logger.info("SymbolCache 刷新已在进行中，跳过")
            return 0
        _REFRESHING = True

    try:
        cache = get_symbol_cache(workspace)
        if cache is None:
            return 0
        count = await asyncio.to_thread(cache.refresh_from_providers)
        logger.info(f"SymbolCache 强制刷新完成，共 {count} 条")
        return count
    except Exception as e:
        logger.warning(f"SymbolCache 强制刷新失败: {e}")
        return 0
    finally:
        with _REFRESH_LOCK:
            _REFRESHING = False
