"""Baostock 数据源：A 股日/周/月复权真相源，带 SQLite 本地持久化。

Baostock 主要用作日线以上历史与除权因子的补充数据源。分钟线支持
`5m/15m/30m/60m`，1m 未提供。session（bs.login/logout）由 provider 单例
懒加载并在解释器退出时清理，避免每次调用握手成本。

本地持久化策略（market.db / baostock_bars 表）：
    fetch_bars 先查 SQLite 本地缓存；对指向过去的历史请求，命中即权威返回，
    不触发 baostock API。对“要最新”的请求（end 缺省或指向今天）额外引入尾部
    新鲜度 TTL：TTL 内刚拉过才信任缓存，超过 TTL 则强制补拉尾部，以刷新当日
    在盘/盘后仍在变动的活动 K 线并补上新交易日；缺头/缺尾时仅拉取缺失区间。
    结果写回 SQLite（INSERT OR REPLACE），避免对同一历史区间重复调用接口。
    分钟线滚动保留 _INTRADAY_RETENTION_DAYS 天（默认 90，24h 节流清理），
    过期 meta 条目读取时惰性删除，日/周/月线永久保留供回测。
    qfq 复权漂移修正：除权后历史 qfq 价被重算，锚点 bar 价格偏差超阈值
    （_QFQ_DRIFT_TOLERANCE，默认 0.1%）时全量重拉并先清后写，保证
    缓存中的前复权历史始终与数据源一致。

API 限制适配（baostock 官方：单账号日限 50000 次数据接口调用、禁止并发）：
    并发：全部 _bs.* 调用收敛在类级 _session_lock（RLock）内，进程内严格串行。
    配额：每次 query_* 前经 _consume_quota 原子计数（持久化于
    baostock_meta(category='quota', key=日期)，跨重启不丢、按自然日重置、
    按接口拆分统计）。默认配额 _DAILY_QUOTA=45000（留 5000 buffer 防同账号
    多端共用，BAOSTOCK_DAILY_QUOTA 可调），80% 水位告警；超限抛
    ProviderError，自动落入既有兜底路径（fetch_bars 返回陈旧缓存、
    meta 类接口返回空），不阻塞分析流程。login/logout 不计入数据接口配额。

数据流：
    fetch_bars(symbol, period, start, end, adjust)
      → _BaostockCache.query()           # SQLite 本地查询
      → 历史请求全命中 → 直接返回缓存
      → 最新请求：尾部 TTL 内 → 直接返回缓存
      → 未命中/部分命中/尾部过期 → baostock API   # 仅拉取缺失/尾部区间
      → _BaostockCache.upsert()           # 持久化到 SQLite
      → 返回合并后数据
"""
from __future__ import annotations

import atexit
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timedelta
from threading import Lock, RLock
from typing import Any

from .base import (
    Adjust,
    Bar,
    MarketDataProvider,
    ProviderError,
    SymbolMeta,
    detect_market,
    is_intraday,
    normalize_period,
    strip_prefix,
)

logger = logging.getLogger(__name__)

try:  # pragma: no cover
    import baostock as _bs  # type: ignore
    _HAS_BS = True
except Exception:  # pragma: no cover
    _bs = None  # type: ignore
    _HAS_BS = False


_PERIOD_MAP = {
    "5m": "5", "15m": "15", "30m": "30", "60m": "60",
    "1d": "d", "1w": "w", "1M": "m",
}

_ADJUST_MAP = {"qfq": "2", "hfq": "1", "none": "3"}

# baostock error_msg / 异常中属于“会话半死”可补救的关键词：包含则重登重试
_SESSION_DEAD_MARKERS = (
    "网络", "接收", "发送", "连接", "超时", "该用户未登录",
    "connection", "timeout", "decompress", "invalid distance",
    "remote end", "broken pipe",
)

# baostock 官方返回的“永久性”错误码，命中后应拉长负缓存（避免反复骚扰登录接口）：
#   10001011 - IP 被列入黑名单（需联系官方解禁，短期重试无意义）
#   10001005 - 账号被封禁
# 其余错误码视为瞬态，走默认负缓存冷却。
_PERMANENT_ERROR_CODES = {"10001011", "10001005"}
# 永久性错误的负缓存时长（默认 24h）；可经 BAOStock_BAN_COOLDOWN 覆盖。
_BAN_COOLDOWN = float(
    os.environ.get("BAOSTOCK_BAN_COOLDOWN", str(24 * 3600))
)

# 尾部“新鲜度”TTL：对于想要最新数据的请求，即便缓存尾部已落在容差窗口内，
# 也仅在 TTL 内信任缓存；超过 TTL 则强制补拉尾部，以刷新当日在盘/盘后仍在
# 变动的活动 K 线，并及时补上新出现的交易日。可经环境变量覆盖。
#   分钟线默认 60s；日/周/月线默认 300s（盘中约 5 分钟刷新一次尾部）。
_TAIL_FRESH_TTL_INTRADAY = float(
    os.environ.get("BAOSTOCK_TAIL_TTL_INTRADAY", "60")
)
_TAIL_FRESH_TTL_DAILY = float(
    os.environ.get("BAOSTOCK_TAIL_TTL_DAILY", "300")
)

# 分钟线本地滚动保留天数：超出后自动清理（日/周/月线永久保留供回测）。
_INTRADAY_RETENTION_DAYS = int(
    os.environ.get("BAOSTOCK_INTRADAY_RETENTION_DAYS", "90")
)
# 同一 (symbol, period, adjust) 键的清理节流间隔（秒）
_PRUNE_INTERVAL = 24 * 3600

# qfq 前复权漂移判定阈值：除权除息后 baostock 会重算全部历史 qfq 价格，
# 增量补拉无法修正缓存中的旧历史 bar。锚点 bar（缓存尾部已收线的 K 线）
# 在新拉数据中的 close 偏差超过该比例即判定漂移，触发全量重拉。
# 0.1% 远低于最小分红/送转造成的复权因子变化，且高于行情源自身噪声。
_QFQ_DRIFT_TOLERANCE = float(
    os.environ.get("BAOSTOCK_QFQ_DRIFT_TOLERANCE", "0.001")
)

# 日调用配额：baostock 官方限制 50000 次/账号/天（数据接口）。默认预留
# 5000 buffer——同一账号可能在其他进程/机器共用，本地计数偏低时不至于
# 触线被封。可用 BAOSTOCK_DAILY_QUOTA 覆盖（调回 50000 即满血）。
_DAILY_QUOTA = int(os.environ.get("BAOSTOCK_DAILY_QUOTA", "45000"))
# 配额预警水位：当日用量首次达到该比例时输出一次 warning。
_QUOTA_WARN_RATIO = 0.8


# ── SQLite 持久化缓存 ──

# 注意：baostock_bars 的查询索引由 PRIMARY KEY (symbol, period, adjust, ts)
# 自动覆盖，无需额外二级索引（历史上的 idx_bs_bars_lookup 与 PK 完全重复，
# 建表时通过 DROP INDEX IF EXISTS 迁移清理）。
_CREATE_BARS_SQL = """\
CREATE TABLE IF NOT EXISTS baostock_bars (
    symbol    TEXT NOT NULL,
    period    TEXT NOT NULL,
    adjust    TEXT NOT NULL,
    ts        INTEGER NOT NULL,
    open      REAL NOT NULL,
    high      REAL NOT NULL,
    low       REAL NOT NULL,
    close     REAL NOT NULL,
    volume    REAL DEFAULT 0,
    amount    REAL DEFAULT 0,
    PRIMARY KEY (symbol, period, adjust, ts)
)
"""

# ── 通用键值缓存表：基本面 / 分红 / 季频财务 / 交易日历等 ──

_CREATE_META_SQL = """\
CREATE TABLE IF NOT EXISTS baostock_meta (
    category  TEXT NOT NULL,
    key       TEXT NOT NULL,
    payload   TEXT NOT NULL,
    created   REAL NOT NULL,
    PRIMARY KEY (category, key)
)
"""

# ── 全量股票代码缓存表 ──

_CREATE_STOCKS_SQL = """\
CREATE TABLE IF NOT EXISTS baostock_stocks (
    code         TEXT PRIMARY KEY,
    symbol       TEXT NOT NULL,
    market       TEXT NOT NULL,
    name         TEXT DEFAULT '',
    trade_status TEXT DEFAULT '1',
    type         TEXT DEFAULT 'stock',
    updated_at   TEXT
)
"""

_CREATE_STOCKS_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_bs_stocks_symbol ON baostock_stocks(symbol)",
    "CREATE INDEX IF NOT EXISTS idx_bs_stocks_name ON baostock_stocks(name)",
    "CREATE INDEX IF NOT EXISTS idx_bs_stocks_market ON baostock_stocks(market)",
]


def _date_str_to_ts(s: str) -> int:
    """YYYY-MM-DD → 当日 00:00:00 的毫秒时间戳。"""
    try:
        return int(datetime.strptime(s, "%Y-%m-%d").timestamp() * 1000)
    except Exception:
        return 0


def _ts_to_date_str(ts_ms: int) -> str:
    """毫秒时间戳 → YYYY-MM-DD。"""
    try:
        return datetime.fromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d")


class _BaostockCache:
    """SQLite 持久化缓存：baostock K 线数据本地存储。

    复用 ``market.db``，新增 ``baostock_bars`` 表存储全部历史 K 线。
    所有查询以 (symbol, period, adjust, ts) 为复合键，支持区间查询与批量 upsert。
    线程安全：单连接复用 + Lock 串行化读写，避免每次操作重复建连。
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = Lock()
        self._conn: sqlite3.Connection | None = None
        self._init_db()

    def _init_db(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            # 单连接复用：check_same_thread=False，由 self._lock 保证串行访问。
            conn = sqlite3.connect(self._db_path, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            # WAL 模式下 synchronous=NORMAL 是安全点：显著降低 fsync 开销，
            # 掉电最多丢最近一个检查点内的事务，缓存场景可接受。
            conn.execute("PRAGMA synchronous=NORMAL")
            # 与 store.py（同库）并发写时等待而非立即报 database is locked。
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute(_CREATE_BARS_SQL)
            conn.execute(_CREATE_META_SQL)
            conn.execute(_CREATE_STOCKS_SQL)
            # 迁移：清理与 PRIMARY KEY 完全重复的历史冗余索引
            conn.execute("DROP INDEX IF EXISTS idx_bs_bars_lookup")
            for sql in _CREATE_STOCKS_INDEX_SQL:
                conn.execute(sql)
            conn.commit()
            self._conn = conn
            logger.info(f"BaostockCache 表已就绪: {self._db_path}")
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache 初始化失败: {e}")

    def _get_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise ProviderError("BaostockCache 未初始化成功")
        return self._conn

    # ── 查询 ──

    def query(
        self, symbol: str, period: str, adjust: str,
        start_ts: int, end_ts: int,
    ) -> list[Bar]:
        """查询本地缓存的 K 线数据，按 ts 升序返回。"""
        try:
            with self._lock:
                rows = self._get_conn().execute(
                    "SELECT ts, open, high, low, close, volume, amount "
                    "FROM baostock_bars "
                    "WHERE symbol=? AND period=? AND adjust=? "
                    "AND ts>=? AND ts<=? ORDER BY ts",
                    (symbol, period, adjust, start_ts, end_ts),
                ).fetchall()
            return [self._row_to_bar(r) for r in rows]
        except Exception as e:
            logger.warning(f"BaostockCache 查询失败: {e}")
            return []

    def max_ts(self, symbol: str, period: str, adjust: str) -> int:
        """返回该键最大的 ts（用于判断是否需要拉取最新数据）。"""
        try:
            with self._lock:
                row = self._get_conn().execute(
                    "SELECT MAX(ts) FROM baostock_bars "
                    "WHERE symbol=? AND period=? AND adjust=?",
                    (symbol, period, adjust),
                ).fetchone()
            return int(row[0]) if row and row[0] else 0
        except Exception:
            return 0

    def min_ts(self, symbol: str, period: str, adjust: str) -> int:
        """返回该键最小的 ts（用于判断是否需要拉取更早数据）。"""
        try:
            with self._lock:
                row = self._get_conn().execute(
                    "SELECT MIN(ts) FROM baostock_bars "
                    "WHERE symbol=? AND period=? AND adjust=?",
                    (symbol, period, adjust),
                ).fetchone()
            return int(row[0]) if row and row[0] else 0
        except Exception:
            return 0

    def delete_bars(self, symbol: str, period: str, adjust: str) -> int:
        """删除某 (symbol, period, adjust) 键的全部 K 线。

        用于 qfq 复权漂移修正：除权后全量重拉前清空旧复权价历史，
        避免已消失/变更 ts 的残留（正常 upsert 只能覆盖同名 ts）。
        """
        try:
            with self._lock:
                conn = self._get_conn()
                cur = conn.execute(
                    "DELETE FROM baostock_bars "
                    "WHERE symbol=? AND period=? AND adjust=?",
                    (symbol, period, adjust),
                )
                conn.commit()
            return cur.rowcount
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache 删除失败: {e}")
            return 0

    # ── 写入 ──

    def upsert(
        self, symbol: str, period: str, adjust: str,
        bars: list[Bar],
    ) -> int:
        """批量 upsert K 线数据（INSERT OR REPLACE，按 ts 去重取新）。

        分钟线附带滚动保留：超过 ``_INTRADAY_RETENTION_DAYS`` 的旧数据按
        ``_PRUNE_INTERVAL`` 节流自动清理，避免短周期数据无限膨胀。
        """
        if not bars:
            return 0
        rows = [
            (symbol, period, adjust, b["ts"],
             b["open"], b["high"], b["low"], b["close"],
             b.get("volume", 0), b.get("amount", 0))
            for b in bars
        ]
        try:
            with self._lock:
                conn = self._get_conn()
                conn.executemany(
                    "INSERT OR REPLACE INTO baostock_bars "
                    "(symbol, period, adjust, ts, open, high, low, close, volume, amount) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    rows,
                )
                if is_intraday(period):
                    self._prune_intraday_locked(conn, symbol, period, adjust)
                conn.commit()
            return len(rows)
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache 写入失败: {e}")
            return 0

    def _prune_intraday_locked(
        self, conn: sqlite3.Connection, symbol: str, period: str, adjust: str,
    ) -> None:
        """清理过老的分钟线数据（调用方须持有 self._lock 且在事务内）。

        以 baostock_meta(category='prune') 记录每键上次清理时间，节流
        ``_PRUNE_INTERVAL`` 秒，避免每次 upsert 都执行 DELETE。
        """
        now = time.time()
        prune_key = f"{symbol}:{period}:{adjust}"
        row = conn.execute(
            "SELECT created FROM baostock_meta WHERE category='prune' AND key=?",
            (prune_key,),
        ).fetchone()
        if row and now - float(row["created"]) < _PRUNE_INTERVAL:
            return
        cutoff_ms = int((now - _INTRADAY_RETENTION_DAYS * 86400) * 1000)
        cur = conn.execute(
            "DELETE FROM baostock_bars "
            "WHERE symbol=? AND period=? AND adjust=? AND ts<?",
            (symbol, period, adjust, cutoff_ms),
        )
        conn.execute(
            "INSERT OR REPLACE INTO baostock_meta (category, key, payload, created) "
            "VALUES ('prune', ?, '{}', ?)",
            (prune_key, now),
        )
        if cur.rowcount > 0:
            logger.info(
                f"BaostockCache 分钟线滚动清理 {prune_key}: 删除 {cur.rowcount} 行"
                f"（保留 {_INTRADAY_RETENTION_DAYS} 天）"
            )

    # ── API 日调用配额（baostock 官方 50000 次/账号/天）──

    def quota_incr(
        self, day: str, api_name: str, limit: int, warn_ratio: float = 0.8,
    ) -> int:
        """当日数据接口调用计数原子 +1，返回已用次数；达到 limit 抛 ProviderError。

        存储于 baostock_meta(category='quota', key=YYYY-MM-DD)，payload 含
        总次数与按接口拆分（by_api），便于排查配额消耗来源；按自然日键控，
        次日自动重置。调用方须在外层捕获 ProviderError 走缓存兜底路径。
        """
        with self._lock:
            conn = self._get_conn()
            row = conn.execute(
                "SELECT payload FROM baostock_meta "
                "WHERE category='quota' AND key=?",
                (day,),
            ).fetchone()
            try:
                data = json.loads(row["payload"]) if row else {}
            except Exception:
                data = {}
            used = int(data.get("count", 0))
            if used >= limit:
                raise ProviderError(
                    f"baostock 日调用配额已用尽（{used}/{limit}），次日自动重置；"
                    "已缓存的历史数据仍可正常使用"
                )
            data["count"] = used + 1
            by_api = data.get("by_api") or {}
            by_api[api_name] = int(by_api.get(api_name, 0)) + 1
            data["by_api"] = by_api
            conn.execute(
                "INSERT OR REPLACE INTO baostock_meta (category, key, payload, created) "
                "VALUES ('quota', ?, ?, ?)",
                (day, json.dumps(data, ensure_ascii=False), time.time()),
            )
            conn.commit()
        new_used = data["count"]
        if new_used == int(limit * warn_ratio):
            logger.warning(
                f"baostock 当日调用已达 {new_used}/{limit}"
                f"（{warn_ratio:.0%} 水位），请控制拉取频率"
            )
        return new_used

    def quota_snapshot(self, day: str) -> dict[str, Any]:
        """读取当日配额使用情况（观测/日志用）。未产生调用时返回零值。"""
        try:
            with self._lock:
                row = self._get_conn().execute(
                    "SELECT payload FROM baostock_meta "
                    "WHERE category='quota' AND key=?",
                    (day,),
                ).fetchone()
            if not row:
                return {"count": 0, "by_api": {}}
            return json.loads(row["payload"])
        except Exception:
            return {"count": 0, "by_api": {}}

    # ── 通用键值缓存（基本面 / 分红 / 季频财务 / 交易日历）──

    def get_meta(self, category: str, key: str, ttl: float) -> Any | None:
        """读取键值缓存，超过 ttl 秒视为过期返回 None（并惰性删除过期条目）。"""
        try:
            with self._lock:
                conn = self._get_conn()
                row = conn.execute(
                    "SELECT payload, created FROM baostock_meta "
                    "WHERE category=? AND key=?",
                    (category, key),
                ).fetchone()
                if not row:
                    return None
                if time.time() - float(row["created"]) > ttl:
                    # 惰性删除：过期条目即时清理，避免 meta 表无限膨胀
                    conn.execute(
                        "DELETE FROM baostock_meta WHERE category=? AND key=?",
                        (category, key),
                    )
                    conn.commit()
                    return None
                return json.loads(row["payload"])
        except Exception:
            return None

    def put_meta(self, category: str, key: str, value: Any) -> None:
        """写入键值缓存（INSERT OR REPLACE）。"""
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except Exception:
            return
        try:
            with self._lock:
                conn = self._get_conn()
                conn.execute(
                    "INSERT OR REPLACE INTO baostock_meta "
                    "(category, key, payload, created) VALUES (?,?,?,?)",
                    (category, key, payload, time.time()),
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache meta 写入失败: {e}")

    # ── 全量股票代码缓存 ──

    def upsert_stocks(self, rows: list[tuple[str, str, str, str, str, str, str]]) -> int:
        """批量 upsert 股票代码。rows = [(code, symbol, market, name, trade_status, type, updated_at), ...]"""
        if not rows:
            return 0
        try:
            with self._lock:
                conn = self._get_conn()
                conn.executemany(
                    "INSERT OR REPLACE INTO baostock_stocks "
                    "(code, symbol, market, name, trade_status, type, updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    rows,
                )
                conn.commit()
            return len(rows)
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache stocks 写入失败: {e}")
            return 0

    def query_stocks(
        self, keyword: str = "", market: str = "", limit: int = 500,
        type: str = "",
    ) -> list[dict[str, str]]:
        """本地关键词搜索股票代码（LIKE symbol/name），可按 type 过滤（stock/index/etf）。"""
        clauses: list[str] = []
        params: list[Any] = []
        kw = strip_prefix(keyword).lower() if keyword else ""
        if kw:
            clauses.append("(LOWER(symbol) LIKE ? OR LOWER(name) LIKE ?)")
            params.extend([f"%{kw}%", f"%{kw}%"])
        mk = (market or "").upper()
        if mk:
            clauses.append("market = ?")
            params.append(mk)
        tp = (type or "").lower()
        if tp:
            clauses.append("type = ?")
            params.append(tp)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        try:
            with self._lock:
                rows = self._get_conn().execute(
                    f"SELECT symbol, market, name, type, trade_status FROM baostock_stocks "
                    f"{where} ORDER BY symbol LIMIT ?",
                    tuple(params),
                ).fetchall()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.warning(f"BaostockCache stocks 查询失败: {e}")
            return []

    def stocks_count(self) -> int:
        """返回缓存表中的股票代码总数。"""
        try:
            with self._lock:
                return self._get_conn().execute(
                    "SELECT COUNT(*) FROM baostock_stocks"
                ).fetchone()[0]
        except Exception:
            return 0

    def stocks_last_updated(self) -> str:
        """返回最近一次全量更新的时间戳字符串（YYYY-MM-DD HH:MM:SS）。"""
        try:
            with self._lock:
                row = self._get_conn().execute(
                    "SELECT MAX(updated_at) FROM baostock_stocks"
                ).fetchone()
            return str(row[0]) if row and row[0] else ""
        except Exception:
            return ""

    @staticmethod
    def _row_to_bar(row: sqlite3.Row) -> Bar:
        bar: Bar = {
            "ts": int(row["ts"]),
            "open": float(row["open"]),
            "high": float(row["high"]),
            "low": float(row["low"]),
            "close": float(row["close"]),
            "volume": float(row["volume"]),
            "closed": True,
        }
        if row["amount"]:
            bar["amount"] = float(row["amount"])
        return bar


_CACHE: _BaostockCache | None = None
_CACHE_FAILED_UNTIL: float = 0.0
_CACHE_LOCK = Lock()


def _get_cache() -> _BaostockCache | None:
    """获取 _BaostockCache 单例（首次调用惰性初始化）。返回 None 表示不可用。

    初始化失败（_init_db 内部吞异常、连接为 None）时进入 60s 负缓存，
    避免每次行情调用都重复尝试建库。
    """
    global _CACHE, _CACHE_FAILED_UNTIL
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is not None:
            return _CACHE
        if time.monotonic() < _CACHE_FAILED_UNTIL:
            return None
        workspace = os.getenv("WORKSPACE_DIR") or os.getcwd()
        db_path = os.path.join(workspace, "databases", "market.db")
        cache = _BaostockCache(db_path)
        if cache._conn is None:
            _CACHE_FAILED_UNTIL = time.monotonic() + 60
            return None
        _CACHE = cache
    return _CACHE


def lookup_stock_name(symbol: str) -> str:
    """根据裸代码从本地 market.db 查中文名（baostock_stocks → symbols 双表兜底）。"""
    cache = _get_cache()
    if cache is None:
        return ""
    sym = strip_prefix(symbol).upper()
    try:
        with cache._lock:
            conn = cache._get_conn()
            # 优先查 baostock_stocks（全量代码缓存，名称最全）
            row = conn.execute(
                "SELECT name FROM baostock_stocks WHERE symbol = ? LIMIT 1",
                (sym,),
            ).fetchone()
            if row and row["name"]:
                return row["name"]
            # 兜底查 symbols 表（list_symbols 写入）
            row = conn.execute(
                "SELECT name FROM symbols WHERE symbol = ? LIMIT 1",
                (sym,),
            ).fetchone()
            return (row["name"] if row else "") or ""
    except Exception:
        return ""


def lookup_stock_meta(symbol: str) -> dict[str, str]:
    """根据裸代码从本地 baostock_stocks 表查元数据（market/name/type）。

    用于指数代码的市场解析：``detect_market`` 对上证系列指数裸代码
    （000xxx）会误判为 SZ，这里通过全量代码缓存表的 type/market 字段
    准确还原。未命中返回空 dict。
    """
    cache = _get_cache()
    if cache is None:
        return {}
    sym = strip_prefix(symbol).upper()
    try:
        with cache._lock:
            row = cache._get_conn().execute(
                "SELECT symbol, market, name, type FROM baostock_stocks "
                "WHERE symbol = ? LIMIT 1",
                (sym,),
            ).fetchone()
        if not row:
            return {}
        return {
            "symbol": row["symbol"] or sym,
            "market": (row["market"] or "").upper(),
            "name": row["name"] or "",
            "type": (row["type"] or "").lower(),
        }
    except Exception:
        return {}


def _is_session_dead(msg: str) -> bool:
    m = (msg or "").lower()
    return any(k.lower() in m for k in _SESSION_DEAD_MARKERS)


def _is_permanent_error(code: str, msg: str) -> bool:
    """识别 baostock 永久性错误（IP 黑名单 / 账号封禁），用于拉长负缓存。"""
    if (code or "") in _PERMANENT_ERROR_CODES:
        return True
    m = (msg or "").lower()
    return "黑名单" in m or "封禁" in m


def _ban_remaining(cls: type) -> int:
    """负缓存剩余秒数（用于日志）。"""
    return max(0, int(cls._ban_until - time.monotonic()))


class BaostockProvider(MarketDataProvider):
    """Baostock 数据源实现。"""

    provider_name = "baostock"
    supports_periods = {"5m", "15m", "30m", "60m", "1d", "1w", "1M"}
    supports_markets = {"SH", "SZ"}

    _session_lock: RLock = RLock()  # 可重入：fetch_bars 持锁期间可调用 _reset_and_relogin
    _logged_in: bool = False
    # 永久性错误（IP 黑名单 / 账号封禁）的负缓存：记录触发时间与原因，
    # 在 _BAN_COOLDOWN 内直接拒绝登录尝试，避免每个 fetch 都打一次 login
    # 产生 "login failed!" 噪音。
    _ban_until: float = 0.0
    _ban_reason: str = ""

    def __init__(self) -> None:
        if not _HAS_BS:
            raise ProviderError("baostock 未安装，请 pip install baostock")
        # 不在初始化时登录，延迟到首次需要调用 API 时。
        # 这样即使 baostock 不可用（IP 黑名单等），仍可使用本地 SQLite 缓存。

    @classmethod
    def _ensure_login(cls) -> None:
        with cls._session_lock:
            if cls._logged_in:
                return
            # 永久性错误负缓存：在 _BAN_COOLDOWN 内跳过登录
            now = time.monotonic()
            if cls._ban_until and now < cls._ban_until:
                raise ProviderError(
                    f"baostock 已被临时禁用（{_ban_remaining(cls)}s 后重试）: {cls._ban_reason}"
                )
            try:
                lg = _bs.login()
                code = getattr(lg, "error_code", "0") or "0"
                msg = getattr(lg, "error_msg", "") or ""
                if lg and code != "0":
                    if _is_permanent_error(code, msg):
                        cls._ban_until = now + _BAN_COOLDOWN
                        cls._ban_reason = f"code={code} {msg}"
                        logger.warning(
                            f"baostock 触发永久性错误，禁用 {_BAN_COOLDOWN:.0f}s: {cls._ban_reason}"
                        )
                    raise ProviderError(f"baostock 登录失败: {msg or code}")
                cls._logged_in = True
                cls._ban_until = 0.0
                cls._ban_reason = ""
                atexit.register(cls._logout_on_exit)
            except ProviderError:
                raise
            except Exception as e:
                raise ProviderError(f"baostock 登录异常: {e}") from e

    @classmethod
    def _consume_quota(cls, api_name: str) -> None:
        """数据接口调用前消耗 1 次日配额；超限抛 ProviderError。

        计数持久化在 SQLite（跨进程重启不丢，按自然日重置）。所有
        ``_bs.query_*`` 调用前必须先经此方法——调用点均在 _session_lock
        内，配合 cache._lock 双重保证计数原子性。缓存不可用时放行，
        与无缓存环境的既有行为保持一致。
        """
        cache = _get_cache()
        if cache is None:
            return
        day = datetime.now().strftime("%Y-%m-%d")
        cache.quota_incr(day, api_name, _DAILY_QUOTA, warn_ratio=_QUOTA_WARN_RATIO)

    @classmethod
    def _reset_and_relogin(cls) -> None:
        """会话失效时重置并重新登录（仅在网络错误时调用）。"""
        with cls._session_lock:
            try:
                _bs.logout()
            except Exception:
                pass
            cls._logged_in = False
        try:
            cls._ensure_login()
        except ProviderError:
            raise
        except Exception as e:  # pragma: no cover
            raise ProviderError(f"baostock 重新登录异常: {e}") from e

    @classmethod
    def _logout_on_exit(cls) -> None:  # pragma: no cover
        try:
            _bs.logout()
        except Exception:
            pass
        cls._logged_in = False

    # ── 标的搜索：基于全量股票代码缓存 ──

    _STOCKS_TTL: int = 86400  # 全量股票列表缓存有效期：1 天

    @staticmethod
    def _classify_type(code: str) -> str:
        """从 baostock 代码推断类型：stock / index / etf。"""
        pure = code.split(".")[-1] if "." in code else code
        if code.startswith("sh.") and pure.startswith("000"):
            return "index"
        if pure.startswith("399"):
            return "index"
        if pure.startswith("50") or pure.startswith("51"):
            return "etf"
        if pure.startswith("15") or pure.startswith("16"):
            return "etf"
        return "stock"

    def fetch_all_stocks(self, day: str | None = None) -> int:
        """全量拉取某日所有证券代码并写入 SQLite 缓存，返回写入条数。

        如果 ``day`` 未指定，自动回退到最近交易日（周末/节假日返回 0 条）。
        """
        cache = _get_cache()
        if cache is None:
            return 0
        # ── 调用 baostock API（自动回退到最近交易日）──
        if day is None:
            today = datetime.now()
            days_to_try = [(today - timedelta(days=i)).strftime("%Y-%m-%d")
                           for i in range(8)]
        else:
            days_to_try = [day]
        raw_rows: list[list[str]] = []
        used_day = ""
        try:
            with self._session_lock:
                self._ensure_login()
                for d in days_to_try:
                    self._consume_quota("query_all_stock")
                    rs = _bs.query_all_stock(day=d)
                    if getattr(rs, "error_code", "0") != "0":
                        raise ProviderError(
                            f"query_all_stock 失败: {getattr(rs, 'error_msg', '')}"
                        )
                    tmp: list[list[str]] = []
                    while rs.next():
                        tmp.append(rs.get_row_data())
                    if tmp:
                        raw_rows = tmp
                        used_day = d
                        break
                    # 0 条说明非交易日，继续试前一天
        except ProviderError:
            raise
        except Exception as e:
            raise ProviderError(f"fetch_all_stocks 异常: {e}") from e
        if not raw_rows:
            logger.warning(f"baostock 全量股票代码拉取为空 (tried {days_to_try})")
            return 0
        # ── 解析并 upsert ──
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        upsert_rows: list[tuple[str, str, str, str, str, str, str]] = []
        for row in raw_rows:
            code = row[0] if len(row) > 0 else ""
            if not code:
                continue
            trade_status = row[1] if len(row) > 1 else "1"
            name = row[2] if len(row) > 2 else ""
            pure = strip_prefix(code)
            mk = detect_market(code) or ""
            tp = self._classify_type(code)
            upsert_rows.append((code, pure, mk, name, trade_status, tp, now_str))
        count = cache.upsert_stocks(upsert_rows)
        logger.info(f"baostock 全量股票代码缓存完成: {count} 条 (day={used_day})")
        return count

    def _ensure_stocks_cache(self) -> bool:
        """确保全量股票代码缓存可用，返回 True 表示缓存就绪。"""
        cache = _get_cache()
        n = cache.stocks_count()
        if n > 0:
            # 检查是否过期
            last = cache.stocks_last_updated()
            if last:
                try:
                    last_dt = datetime.strptime(last[:10], "%Y-%m-%d")
                    age = (datetime.now() - last_dt).total_seconds()
                    if age < self._STOCKS_TTL:
                        return True
                except Exception:
                    pass
        # 缓存为空或过期 → 拉取全量
        try:
            self.fetch_all_stocks()
            return cache.stocks_count() > 0
        except Exception as e:
            logger.warning(f"baostock 全量股票代码拉取失败，使用现有缓存: {e}")
            return n > 0

    def list_symbols(
        self, market: str = "", keyword: str = "", type: str = "",
    ) -> list[SymbolMeta]:
        """基于本地 SQLite 缓存的全量股票代码搜索，可按 type 过滤（stock/index/etf）。"""
        if not self._ensure_stocks_cache():
            return []
        cache = _get_cache()
        results = cache.query_stocks(keyword=keyword, market=market, limit=500, type=type)
        return [
            {
                "symbol": r["symbol"],
                "market": r["market"],
                "name": r.get("name", ""),
                "type": r.get("type", "stock"),
                "provider": self.provider_name,
            }
            for r in results
        ]

    # ── 历史 K 线（带 SQLite 本地持久化）──
    def fetch_bars(
        self,
        symbol: str,
        period: str = "1d",
        start: str | None = None,
        end: str | None = None,
        adjust: Adjust = "qfq",
        **kwargs: Any,
    ) -> list[Bar]:
        p = normalize_period(period)
        if p not in _PERIOD_MAP:
            raise ProviderError(f"baostock 不支持 {p} 周期")
        code = strip_prefix(symbol)
        # 市场解析与 _fetch_bars_locked 一致：优先用调用方传入的 market，
        # 回退 detect_market。指数场景由 GetIndexKlineTool 经
        # _resolve_index_market 传入正确 market，避免 000xxx 裸代码歧义。
        m = (kwargs.get("market") or "").upper() or detect_market(symbol)
        # cache key 用 "MARKET:CODE" 组合（如 SH:000001），避免 000xxx 裸代码
        # 在上证指数(sh.000001)与深市个股(sz.000001 平安银行)间缓存冲突。
        # 旧缓存（裸代码 key）因 key 不同自然失效，不影响正确性。
        cache_key = f"{m}:{code}" if m else code

        # 计算请求区间（与 _fetch_bars_locked 保持一致）
        end_dt = datetime.now()
        default_days = 30 if p in {"5m", "15m", "30m", "60m"} else 365 * 3
        start_dt = end_dt - timedelta(days=default_days)
        s = start or start_dt.strftime("%Y-%m-%d")
        e = end or end_dt.strftime("%Y-%m-%d")
        start_ts = _date_str_to_ts(s)
        end_ts = int(end_dt.timestamp() * 1000)

        cache = _get_cache()

        # ── 1. 查询本地 SQLite 缓存 ──
        cached_bars: list[Bar] = []
        if cache:
            cached_bars = cache.query(cache_key, p, adjust, start_ts, end_ts)

        # ── 2. 判断是否需要调用 API ──
        tol_ms = 60 * 1000 if is_intraday(p) else 24 * 3600 * 1000

        # 请求是否触及“最新”区间：end 缺省或指向今天及以后，说明调用方想要
        # 最新数据；对历史回测（end 指向过去）而言，本地缓存即权威，命中即返回。
        wants_latest = (end is None) or (e >= end_dt.strftime("%Y-%m-%d"))
        # 尾部新鲜度 TTL 与记录键：TTL 内刚拉过则信任缓存，否则强制补拉尾部。
        fresh_ttl = _TAIL_FRESH_TTL_INTRADAY if is_intraday(p) else _TAIL_FRESH_TTL_DAILY
        fetch_key = f"{cache_key}:{p}:{adjust}"

        fetch_start = s
        fetch_end = e
        if cached_bars and cache:
            max_ts = cache.max_ts(cache_key, p, adjust)
            min_ts = cache.min_ts(cache_key, p, adjust)
            tail_covered = max_ts >= end_ts - tol_ms
            head_covered = min_ts <= start_ts or min_ts == 0
            # 尾部是否“新鲜”：TTL 内刚成功拉取过（None 表示已过期或从未记录）
            tail_fresh = (
                cache.get_meta("bars_fetch", fetch_key, fresh_ttl) is not None
            )

            if tail_covered and head_covered:
                # 缓存已覆盖请求区间首尾。
                # 历史请求 → 缓存即权威，直接返回；
                # 最新请求 → 仅在 TTL 内信任缓存，否则补拉尾部刷新活动 K 线。
                if not wants_latest or tail_fresh:
                    return cached_bars
                fetch_start = _ts_to_date_str(max_ts) if max_ts > 0 else s
                fetch_end = e
            elif not tail_covered and head_covered:
                # 仅缺尾部（最常见场景：需要最新数据）
                # 从缓存最大 ts 的日期开始重新拉取（INSERT OR REPLACE 处理重叠）
                fetch_start = _ts_to_date_str(max_ts) if max_ts > 0 else s
                fetch_end = e
            elif tail_covered and not head_covered:
                # 仅缺头部（较少见：用户请求了更早的历史数据）
                fetch_start = s
                fetch_end = _ts_to_date_str(min_ts)
                # 若同时想要最新且尾部已过期，顺带把 end 拉到最新以刷新尾部
                if wants_latest and not tail_fresh:
                    fetch_end = e
            else:
                # 首尾均缺 → 拉取全量区间
                fetch_start = s
                fetch_end = e

        # ── 3. 调用 baostock API（仅拉取缺失区间）──
        # baostock 不允许并发调用（会封 IP），全程持锁串行化。
        # 使用 RLock 以便内部 _reset_and_relogin 可重入获取同一把锁。
        try:
            with self._session_lock:
                self._ensure_login()  # 延迟登录：首次调用 API 时才 login
                new_bars = self._fetch_bars_locked(
                    symbol, period, fetch_start, fetch_end, adjust, **kwargs,
                )
                # qfq 复权漂移检测：除权后历史 qfq 价被重算，增量补拉无法
                # 修正缓存中的旧历史；命中漂移时全量重拉覆盖（先清后写）。
                if adjust == "qfq" and cache and cached_bars and new_bars:
                    refetched = self._refetch_on_qfq_drift(
                        cache, cache_key, code, p, cached_bars, new_bars,
                        fetch_end, adjust, **kwargs,
                    )
                    if refetched is not None:
                        new_bars = refetched
        except ProviderError:
            # API 失败（如 IP 黑名单、网络超时）：有缓存则返回陈旧数据兜底
            if cached_bars:
                logger.warning(
                    f"baostock API 失败，返回本地缓存数据 {code}:{p} "
                    f"({len(cached_bars)} bars)"
                )
                return cached_bars
            raise

        # ── 4. 持久化到 SQLite ──
        if cache and new_bars:
            cache.upsert(cache_key, p, adjust, new_bars)
        # 记录本次成功拉取时间（无论是否有新 bar）：即便返回 0 条也说明尾部已
        # 确认到位，TTL 内不必重复打 API；超过 TTL 后才会再次补拉尾部。
        if cache:
            cache.put_meta("bars_fetch", fetch_key, {"at": time.time()})

        # ── 5. 重新查询并返回（合并缓存 + 新数据）──
        if cache:
            result = cache.query(cache_key, p, adjust, start_ts, end_ts)
            if result:
                return result

        return new_bars

    def _fetch_bars_locked(
        self,
        symbol: str,
        period: str = "1d",
        start: str | None = None,
        end: str | None = None,
        adjust: Adjust = "qfq",
        **kwargs: Any,
    ) -> list[Bar]:
        p = normalize_period(period)
        if p not in _PERIOD_MAP:
            raise ProviderError(f"baostock 不支持 {p} 周期")
        code = strip_prefix(symbol)
        # 优先用调用方传入的 market（指数场景：GetIndexKlineTool 已通过
        # _resolve_index_market 解析出正确的 SH/SZ，避免 detect_market 对
        # 000xxx 裸代码误判为 SZ 把上证指数路由成平安银行）。
        m = (kwargs.get("market") or "").upper() or detect_market(symbol)
        if m not in self.supports_markets:
            raise ProviderError(f"baostock 仅支持沪深，收到 market={m}")
        bs_code = f"{m.lower()}.{code}"

        end_dt = datetime.now()
        default_days = 30 if p in {"5m", "15m", "30m", "60m"} else 365 * 3
        start_dt = end_dt - timedelta(days=default_days)
        s = start or start_dt.strftime("%Y-%m-%d")
        e = end or end_dt.strftime("%Y-%m-%d")

        # 分钟线字段：date,time,code,open,high,low,close,volume,amount,adjustflag
        if p in {"5m", "15m", "30m", "60m"}:
            fields = "date,time,open,high,low,close,volume,amount"
        else:
            fields = "date,open,high,low,close,volume,amount"

        # 瞬态错误：重登后重试一次，能救大部分会话半死场景
        last_err: str | Exception | None = None
        for attempt in range(2):
            # 配额消耗放在 try 外：ProviderError 直传上层（不被重试逻辑包装），
            # fetch_bars 捕获后返回缓存兜底。重试同样消耗配额。
            self._consume_quota("query_history_k_data_plus")
            try:
                rs = _bs.query_history_k_data_plus(
                    bs_code, fields, start_date=s, end_date=e,
                    frequency=_PERIOD_MAP[p], adjustflag=_ADJUST_MAP[adjust],
                )
            except Exception as ex:
                if attempt == 0 and _is_session_dead(str(ex)):
                    logger.info(f"baostock 会话失效（{type(ex).__name__}），重登重试 {bs_code}")
                    self._reset_and_relogin()
                    time.sleep(0.3)
                    last_err = ex
                    continue
                raise ProviderError(f"baostock 查询失败 {bs_code}: {ex}") from ex
            if rs.error_code != "0":
                if attempt == 0 and _is_session_dead(rs.error_msg or ""):
                    logger.info(f"baostock 查询错误（{rs.error_msg}），重登重试 {bs_code}")
                    self._reset_and_relogin()
                    time.sleep(0.3)
                    last_err = rs.error_msg
                    continue
                raise ProviderError(f"baostock 查询错误: {rs.error_msg}")
            break
        else:
            raise ProviderError(f"baostock 重试后仍失败: {last_err}")

        bars: list[Bar] = []
        while rs.next():
            row = rs.get_row_data()
            ts = self._row_to_ts(row, p)
            if not ts:
                continue
            try:
                bar: Bar = {
                    "ts": ts,
                    "open": float(row[2 if p in {"5m", "15m", "30m", "60m"} else 1] or 0),
                    "high": float(row[3 if p in {"5m", "15m", "30m", "60m"} else 2] or 0),
                    "low": float(row[4 if p in {"5m", "15m", "30m", "60m"} else 3] or 0),
                    "close": float(row[5 if p in {"5m", "15m", "30m", "60m"} else 4] or 0),
                    "volume": float(row[6 if p in {"5m", "15m", "30m", "60m"} else 5] or 0),
                    "closed": True,
                }
                amt_idx = 7 if p in {"5m", "15m", "30m", "60m"} else 6
                if len(row) > amt_idx and row[amt_idx]:
                    bar["amount"] = float(row[amt_idx])
                bars.append(bar)
            except (TypeError, ValueError):
                continue
        bars.sort(key=lambda b: b["ts"])
        return bars

    def _row_to_ts(self, row: list[str], period: str) -> int:
        try:
            if period in {"5m", "15m", "30m", "60m"}:
                # time 字段格式：YYYYMMDDHHMMSSsss
                t = row[1]
                dt = datetime.strptime(t[:14], "%Y%m%d%H%M%S")
            else:
                dt = datetime.strptime(row[0], "%Y-%m-%d")
            return int(dt.timestamp() * 1000)
        except Exception:
            return 0

    def _refetch_on_qfq_drift(
        self,
        cache: _BaostockCache,
        cache_key: str,
        pure_code: str,
        period: str,
        cached_bars: list[Bar],
        new_bars: list[Bar],
        fetch_end: str,
        adjust: Adjust,
        **kwargs: Any,
    ) -> list[Bar] | None:
        """检测 qfq 前复权漂移，命中则全量重拉修正历史。

        原理：除权除息后 baostock 会以最新价为基准重算全部历史 qfq 价格，
        而增量补拉（INSERT OR REPLACE）只覆盖重叠区间，缓存中除权前的旧
        历史 bar 不会被修正，导致同一 ts 出现新旧两套复权价（qfq 漂移）。

        检测：增量拉取起点是缓存 max_ts 当日，重叠区的锚点 bar（缓存尾部
        已收线的 K 线）在新数据中的 close 偏差超过 ``_QFQ_DRIFT_TOLERANCE``
        即判定漂移。锚点必须已收线——当日在盘 bar 的价格变动是行情本身，
        不能作为复权漂移证据（盘中跳过，次日查询时自然补检）。

        返回全量重拉后的 bars；无漂移、锚点不可用或重拉失败时返回 None
        （调用方回退为增量结果，不阻塞主流程）。调用方须持有 _session_lock。
        """
        anchor = cached_bars[-1]
        anchor_ts = anchor["ts"]
        anchor_close = float(anchor.get("close") or 0)
        if anchor_close <= 0:
            return None
        now_ms = int(time.time() * 1000)
        if is_intraday(period):
            # 分钟线：当根未收线（ts + 周期 > now）不做锚点
            period_ms = int(period[:-1]) * 60 * 1000
            if anchor_ts + period_ms > now_ms:
                return None
        else:
            # 日线以上：当日 bar 可能在盘，不做锚点
            if anchor_ts >= _date_str_to_ts(datetime.now().strftime("%Y-%m-%d")):
                return None
        new_anchor = next((b for b in new_bars if b["ts"] == anchor_ts), None)
        if new_anchor is None:
            return None
        new_close = float(new_anchor.get("close") or 0)
        if new_close <= 0:
            return None
        drift = abs(new_close - anchor_close) / anchor_close
        if drift < _QFQ_DRIFT_TOLERANCE:
            return None

        logger.warning(
            f"检测到 qfq 复权漂移 {pure_code}:{period}（锚点 {anchor_ts} "
            f"缓存 close={anchor_close} vs 新拉 close={new_close}，"
            f"偏差 {drift:.2%}），全量重拉修正历史"
        )
        # 全量重拉起点：缓存全局最早日期，覆盖全部已缓存历史
        min_ts = cache.min_ts(cache_key, period, adjust)
        if min_ts <= 0:
            min_ts = cached_bars[0]["ts"]
        full_start = _ts_to_date_str(min_ts)
        try:
            full_bars = self._fetch_bars_locked(
                pure_code, period, full_start, fetch_end, adjust, **kwargs,
            )
        except ProviderError as e:
            logger.warning(f"qfq 漂移全量重拉失败 {pure_code}:{period}: {e}，保留增量结果")
            return None
        if not full_bars:
            return None
        # 先清后写：消除旧复权价残留（调用方随后统一 upsert full_bars）
        deleted = cache.delete_bars(cache_key, period, adjust)
        logger.info(
            f"qfq 漂移修正 {pure_code}:{period}：清除旧历史 {deleted} 条，"
            f"重拉 {len(full_bars)} 条（{full_start} ~ {fetch_end}）"
        )
        return full_bars

    # ── 辅助方法 ──

    @staticmethod
    def _rs_to_dicts(rs: Any) -> list[dict[str, str]]:
        """将 baostock ResultSet 转换为 list[dict]。"""
        fields = rs.fields
        rows: list[dict[str, str]] = []
        while rs.next():
            row = rs.get_row_data()
            rows.append({f: v for f, v in zip(fields, row)})
        return rows

    def _to_bs_code(self, symbol: str) -> str:
        """标准化为 baostock 代码（sh.600111 / sz.000001）。"""
        code = strip_prefix(symbol)
        m = detect_market(symbol)
        if m not in self.supports_markets:
            raise ProviderError(f"baostock 仅支持沪深，收到 market={m}")
        return f"{m.lower()}.{code}"

    # ── 基本面信息（query_stock_basic + query_stock_industry）──

    def fetch_fundamentals(self, symbol: str) -> dict[str, Any]:
        """获取股票基本信息 + 行业分类，持久化到 SQLite。TTL 30 天。"""
        try:
            bs_code = self._to_bs_code(symbol)
        except ProviderError:
            return {}
        code = strip_prefix(symbol)
        cache_key = code
        ttl = 30 * 24 * 3600

        cache = _get_cache()
        if cache:
            cached = cache.get_meta("fundamental", cache_key, ttl)
            if cached is not None:
                return cached

        try:
            with self._session_lock:
                self._ensure_login()
                self._consume_quota("query_stock_basic")
                rs_basic = _bs.query_stock_basic(code=bs_code)
                self._consume_quota("query_stock_industry")
                rs_industry = _bs.query_stock_industry(code=bs_code)
        except ProviderError:
            return {}

        result: dict[str, Any] = {"symbol": code, "market": detect_market(symbol)}
        if rs_basic.error_code == "0":
            while rs_basic.next():
                d = {f: v for f, v in zip(rs_basic.fields, rs_basic.get_row_data())}
                result["code_name"] = d.get("code_name", "")
                result["ipo_date"] = d.get("ipoDate", "")
                result["type"] = d.get("type", "")
                result["status"] = d.get("status", "")
                break
        if rs_industry.error_code == "0":
            while rs_industry.next():
                d = {f: v for f, v in zip(rs_industry.fields, rs_industry.get_row_data())}
                result["industry"] = d.get("industry", "")
                result["industry_classification"] = d.get("industryClassification", "")
                result["industry_update_date"] = d.get("updateDate", "")
                break

        if cache and len(result) > 2:
            cache.put_meta("fundamental", cache_key, result)
        return result

    # ── 分红送股（query_dividend_data）──

    def fetch_dividend(
        self, symbol: str, year: int, year_type: str = "report",
    ) -> list[dict[str, str]]:
        """获取指定年度分红送配明细。yearType='report' 按报告年度, 'operate' 按除权年度。TTL 30 天。"""
        try:
            bs_code = self._to_bs_code(symbol)
        except ProviderError:
            return []
        code = strip_prefix(symbol)
        cache_key = f"{code}:{year}:{year_type}"
        ttl = 30 * 24 * 3600

        cache = _get_cache()
        if cache:
            cached = cache.get_meta("dividend", cache_key, ttl)
            if cached is not None:
                return cached

        try:
            with self._session_lock:
                self._ensure_login()
                self._consume_quota("query_dividend_data")
                rs = _bs.query_dividend_data(
                    code=bs_code, year=year, yearType=year_type,
                )
        except ProviderError:
            return []

        if rs.error_code != "0":
            return []
        rows = self._rs_to_dicts(rs)
        if cache:
            cache.put_meta("dividend", cache_key, rows)
        return rows

    # ── 季频财务数据（通用模式：profit/growth/balance/cash_flow/dupont/operation）──

    def _fetch_quarterly(
        self, category: str, api_name: str,
        symbol: str, year: int, quarter: int,
    ) -> dict[str, Any]:
        """通用季频数据拉取：先查缓存，未命中调 API 并持久化。TTL 30 天。"""
        try:
            bs_code = self._to_bs_code(symbol)
        except ProviderError:
            return {}
        code = strip_prefix(symbol)
        cache_key = f"{code}:{year}:{quarter}"
        ttl = 30 * 24 * 3600

        cache = _get_cache()
        if cache:
            cached = cache.get_meta(category, cache_key, ttl)
            if cached is not None:
                return cached

        try:
            with self._session_lock:
                self._ensure_login()
                self._consume_quota(api_name)
                fn = getattr(_bs, api_name)
                rs = fn(code=bs_code, year=year, quarter=quarter)
        except ProviderError:
            return {}

        if rs.error_code != "0":
            return {}
        rows = self._rs_to_dicts(rs)
        result: dict[str, Any] = rows[0] if rows else {}
        if cache and result:
            cache.put_meta(category, cache_key, result)
        return result

    def fetch_profit(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """盈利能力：ROE、净利率、毛利率、净利润、EPS、主营收入 等。"""
        return self._fetch_quarterly("profit", "query_profit_data", symbol, year, quarter)

    def fetch_growth(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """成长能力：净资产同比、总资产同比、净利润同比、EPS同比 等。"""
        return self._fetch_quarterly("growth", "query_growth_data", symbol, year, quarter)

    def fetch_balance(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """偿债能力：流动比率、速动比率、现金比率、资产负债率 等。"""
        return self._fetch_quarterly("balance", "query_balance_data", symbol, year, quarter)

    def fetch_cash_flow(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """现金流：CFO/OR、CFO/NP、有形资产占比、EBIT/利息 等。"""
        return self._fetch_quarterly("cashflow", "query_cash_flow_data", symbol, year, quarter)

    def fetch_dupont(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """杜邦分析：ROE 分解为资产周转率×权益乘数×净利率×税负×利息负担。"""
        return self._fetch_quarterly("dupont", "query_dupont_data", symbol, year, quarter)

    def fetch_operation(self, symbol: str, year: int, quarter: int) -> dict[str, Any]:
        """营运能力：应收账款周转率、存货周转率、总资产周转率 等。"""
        return self._fetch_quarterly("operation", "query_operation_data", symbol, year, quarter)

    # ── 交易日历（query_trade_dates）──

    def fetch_trade_dates(
        self, start: str, end: str,
    ) -> list[dict[str, str]]:
        """获取交易日历。返回 [{'calendar_date': 'YYYY-MM-DD', 'is_trading_day': '1'/'0'}]。TTL 7 天。"""
        cache_key = f"{start}:{end}"
        ttl = 7 * 24 * 3600

        cache = _get_cache()
        if cache:
            cached = cache.get_meta("trade_dates", cache_key, ttl)
            if cached is not None:
                return cached

        try:
            with self._session_lock:
                self._ensure_login()
                self._consume_quota("query_trade_dates")
                rs = _bs.query_trade_dates(start_date=start, end_date=end)
        except ProviderError:
            return []

        if rs.error_code != "0":
            return []
        rows = self._rs_to_dicts(rs)
        if cache:
            cache.put_meta("trade_dates", cache_key, rows)
        return rows
