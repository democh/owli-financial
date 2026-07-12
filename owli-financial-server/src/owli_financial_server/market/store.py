"""行情研判落库：基于 SQLite 持久化 Agent 划线、信号、策略与执行记录。

数据库路径：{workspace}/databases/market.db（复用现有 databases 目录）
表：
- analysis(id, symbol, period, ts, group_id, strategy, drawings_json, annotations_json, narrative, created_at)
- signals(id, symbol, period, ts, direction, confidence, horizon, rationale,
          key_levels_json, entry, stop_loss, take_profit_json, risk_reward, created_at)
- strategies(name PK, yaml TEXT, description TEXT, updated_at)：DSL 与 workspace 文件互为镜像
- strategy_runs(id, symbol, period, strategy, facts_json, drawings_json, signal_json, source, created_at)
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime
from threading import RLock
from typing import Any

logger = logging.getLogger(__name__)

_CREATE_ANALYSIS_SQL = """\
CREATE TABLE IF NOT EXISTS analysis (
    id             TEXT PRIMARY KEY,
    symbol         TEXT NOT NULL,
    period         TEXT NOT NULL,
    ts             INTEGER,
    group_id       TEXT DEFAULT 'agent-analysis',
    strategy       TEXT DEFAULT '',
    drawings_json  TEXT DEFAULT '[]',
    annotations_json TEXT DEFAULT '[]',
    narrative      TEXT DEFAULT '',
    created_at     TEXT
)
"""

_CREATE_SIGNALS_SQL = """\
CREATE TABLE IF NOT EXISTS signals (
    id             TEXT PRIMARY KEY,
    symbol         TEXT NOT NULL,
    period         TEXT NOT NULL,
    ts             INTEGER,
    direction      TEXT,
    confidence     REAL,
    horizon        TEXT,
    rationale      TEXT DEFAULT '',
    key_levels_json TEXT DEFAULT '[]',
    entry          REAL,
    stop_loss      REAL,
    take_profit_json TEXT DEFAULT '[]',
    risk_reward    REAL,
    created_at     TEXT
)
"""

_CREATE_STRATEGIES_SQL = """\
CREATE TABLE IF NOT EXISTS strategies (
    name           TEXT PRIMARY KEY,
    yaml           TEXT NOT NULL,
    description    TEXT DEFAULT '',
    updated_at     TEXT
)
"""

_CREATE_STRATEGY_RUNS_SQL = """\
CREATE TABLE IF NOT EXISTS strategy_runs (
    id             TEXT PRIMARY KEY,
    symbol         TEXT NOT NULL,
    period         TEXT NOT NULL,
    strategy       TEXT NOT NULL,
    facts_json     TEXT DEFAULT '{}',
    drawings_json  TEXT DEFAULT '[]',
    signal_json    TEXT DEFAULT '{}',
    source         TEXT DEFAULT 'rule',
    created_at     TEXT
)
"""

# 旧库无损迁移：补齐列
_MIGRATE_ANALYSIS_SQL = [
    "ALTER TABLE analysis ADD COLUMN group_id TEXT DEFAULT 'agent-analysis'",
    "ALTER TABLE analysis ADD COLUMN strategy TEXT DEFAULT ''",
]
_MIGRATE_SIGNALS_SQL = [
    "ALTER TABLE signals ADD COLUMN entry REAL",
    "ALTER TABLE signals ADD COLUMN stop_loss REAL",
    "ALTER TABLE signals ADD COLUMN take_profit_json TEXT DEFAULT '[]'",
    "ALTER TABLE signals ADD COLUMN risk_reward REAL",
]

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

_CREATE_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_analysis_symbol ON analysis(symbol, period)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_group ON analysis(symbol, group_id)",
    "CREATE INDEX IF NOT EXISTS idx_signals_symbol ON signals(symbol, period)",
    "CREATE INDEX IF NOT EXISTS idx_strategy_runs_symbol ON strategy_runs(symbol, period)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name)",
    "CREATE INDEX IF NOT EXISTS idx_symbols_market ON symbols(market)",
]


class MarketStore:
    """行情研判存储（线程安全）。"""

    def __init__(self, workspace: str) -> None:
        self._db_path = os.path.join(workspace, "databases", "market.db")
        # 可重入锁：DB 方法在持锁期间会通过 _get_conn -> _ensure_db 再次获取本锁，
        # 非可重入 Lock 会导致首次 DB 操作自死锁（永久持锁），阻塞后续所有存储访问。
        self._lock = RLock()
        self._db_ready = False

    def _ensure_db(self) -> None:
        """惰性初始化数据库（首次使用时才创建目录和表）。"""
        if self._db_ready:
            return
        with self._lock:
            if self._db_ready:
                return
            self._init_db()
            self._db_ready = True

    def _init_db(self) -> None:
        os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
        conn = sqlite3.connect(self._db_path)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA encoding='UTF-8'")
            conn.execute(_CREATE_ANALYSIS_SQL)
            conn.execute(_CREATE_SIGNALS_SQL)
            conn.execute(_CREATE_STRATEGIES_SQL)
            conn.execute(_CREATE_STRATEGY_RUNS_SQL)
            conn.execute(_CREATE_SYMBOLS_SQL)
            for sql in _MIGRATE_ANALYSIS_SQL + _MIGRATE_SIGNALS_SQL:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError:
                    pass  # 列已存在
            for sql in _CREATE_INDEX_SQL:
                conn.execute(sql)
            conn.commit()
        finally:
            conn.close()
        logger.info(f"MarketStore 已初始化: {self._db_path}")

    def _get_conn(self) -> sqlite3.Connection:
        self._ensure_db()
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ── analysis ──
    def save_analysis(
        self, symbol: str, period: str, ts: int,
        drawings: list[Any] | None = None,
        annotations: list[Any] | None = None,
        narrative: str = "",
        group_id: str = "agent-analysis",
        strategy: str = "",
    ) -> str:
        rec_id = f"an-{uuid.uuid4().hex[:12]}"
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute(
                    """INSERT INTO analysis
                       (id, symbol, period, ts, group_id, strategy,
                        drawings_json, annotations_json, narrative, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rec_id, symbol, period, int(ts),
                        group_id or "agent-analysis", strategy or "",
                        json.dumps(drawings or [], ensure_ascii=False),
                        json.dumps(annotations or [], ensure_ascii=False),
                        narrative, datetime.now().isoformat(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return rec_id

    # ── signals ──
    def save_signal(
        self, symbol: str, period: str, ts: int,
        direction: str, confidence: float, horizon: str = "",
        rationale: str = "", key_levels: list[Any] | None = None,
        entry: float | None = None, stop_loss: float | None = None,
        take_profit: list[Any] | None = None, risk_reward: float | None = None,
    ) -> str:
        rec_id = f"sig-{uuid.uuid4().hex[:12]}"
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute(
                    """INSERT INTO signals
                       (id, symbol, period, ts, direction, confidence, horizon, rationale, key_levels_json,
                        entry, stop_loss, take_profit_json, risk_reward, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rec_id, symbol, period, int(ts),
                        direction, float(confidence), horizon, rationale,
                        json.dumps(key_levels or [], ensure_ascii=False),
                        entry, stop_loss,
                        json.dumps(take_profit or [], ensure_ascii=False),
                        risk_reward,
                        datetime.now().isoformat(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return rec_id

    def list_signals(self, symbol: str, period: str, limit: int = 50) -> list[dict]:
        with self._lock:
            conn = self._get_conn()
            try:
                cursor = conn.execute(
                    """SELECT * FROM signals WHERE symbol = ? AND period = ?
                       ORDER BY created_at DESC LIMIT ?""",
                    (symbol, period, limit),
                )
                rows = cursor.fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    # ── strategies (DSL 持久化，与 workspace 文件互为镜像) ──
    def upsert_strategy(self, name: str, yaml_text: str, description: str = "") -> None:
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute(
                    """INSERT INTO strategies(name, yaml, description, updated_at)
                       VALUES(?, ?, ?, ?)
                       ON CONFLICT(name) DO UPDATE SET
                           yaml=excluded.yaml,
                           description=excluded.description,
                           updated_at=excluded.updated_at""",
                    (name, yaml_text, description, datetime.now().isoformat()),
                )
                conn.commit()
            finally:
                conn.close()

    def get_strategy(self, name: str) -> dict | None:
        with self._lock:
            conn = self._get_conn()
            try:
                row = conn.execute(
                    "SELECT * FROM strategies WHERE name = ?", (name,),
                ).fetchone()
            finally:
                conn.close()
        return dict(row) if row else None

    def list_strategies(self) -> list[dict]:
        with self._lock:
            conn = self._get_conn()
            try:
                rows = conn.execute(
                    "SELECT name, description, updated_at FROM strategies ORDER BY name",
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    def delete_strategy(self, name: str) -> bool:
        with self._lock:
            conn = self._get_conn()
            try:
                cur = conn.execute("DELETE FROM strategies WHERE name = ?", (name,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    # ── strategy_runs ──
    def save_strategy_run(
        self, symbol: str, period: str, strategy: str,
        facts: dict | None = None,
        drawings: list | None = None,
        signal: dict | None = None,
        source: str = "rule",
    ) -> str:
        rec_id = f"run-{uuid.uuid4().hex[:12]}"
        with self._lock:
            conn = self._get_conn()
            try:
                conn.execute(
                    """INSERT INTO strategy_runs
                       (id, symbol, period, strategy, facts_json, drawings_json, signal_json,
                        source, created_at)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rec_id, symbol, period, strategy,
                        json.dumps(facts or {}, ensure_ascii=False),
                        json.dumps(drawings or [], ensure_ascii=False),
                        json.dumps(signal or {}, ensure_ascii=False),
                        source, datetime.now().isoformat(),
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        return rec_id

    def list_strategy_runs(
        self, symbol: str = "", period: str = "", strategy: str = "", limit: int = 50,
    ) -> list[dict]:
        clauses = []
        params: list[Any] = []
        if symbol:
            clauses.append("symbol = ?")
            params.append(symbol)
        if period:
            clauses.append("period = ?")
            params.append(period)
        if strategy:
            clauses.append("strategy = ?")
            params.append(strategy)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._get_conn()
            try:
                rows = conn.execute(
                    f"SELECT * FROM strategy_runs {where} ORDER BY created_at DESC LIMIT ?",
                    tuple(params),
                ).fetchall()
            finally:
                conn.close()
        return [dict(r) for r in rows]

    # ── symbols（股票代码缓存）──
    def upsert_symbols(self, items: list[dict[str, Any]]) -> int:
        """批量 upsert 标的列表（INSERT OR REPLACE）。"""
        if not items:
            return 0
        now = datetime.now().isoformat()
        from .providers.base import strip_prefix, detect_market
        rows: list[tuple[str, str, str, str, str, str]] = []
        for item in items:
            sym = strip_prefix(str(item.get("symbol", "")))
            if not sym:
                continue
            mkt = str(item.get("market") or detect_market(sym) or "").upper()
            rows.append((
                sym, mkt,
                str(item.get("name", "")),
                str(item.get("type", "stock")),
                str(item.get("provider", "")),
                now,
            ))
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
        return len(rows)

    def query_symbols(
        self, keyword: str = "", market: str = "", limit: int = 200,
    ) -> list[dict]:
        """本地 SQLite 标的搜索。关键词同时匹配 symbol 和 name。"""
        from .providers.base import strip_prefix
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

    def count_symbols(self) -> int:
        with self._lock:
            conn = self._get_conn()
            try:
                return conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            finally:
                conn.close()


_store: MarketStore | None = None


def get_market_store(workspace: str | None = None) -> MarketStore:
    """获取 MarketStore 单例。首次调用需提供 workspace。"""
    global _store
    if _store is None:
        if workspace is None:
            workspace = os.getenv("WORKSPACE_DIR") or os.getcwd()
        _store = MarketStore(workspace)
    return _store


def reset_market_store() -> None:
    global _store
    _store = None
