"""Baostock 数据源：A 股日/周/月复权真相源，带 SQLite 本地持久化。

Baostock 主要用作日线以上历史与除权因子的补充数据源。分钟线支持
`5m/15m/30m/60m`，1m 未提供。session（bs.login/logout）由 provider 单例
懒加载并在解释器退出时清理，避免每次调用握手成本。

本地持久化策略（market.db / baostock_bars 表）：
    fetch_bars 先查 SQLite 本地缓存，命中则直接返回，不触发 baostock API；
    未命中或仅缺尾部时才调用 API 拉取缺失区间，结果写回 SQLite 持久化，
    避免对同一历史区间重复调用接口。

数据流：
    fetch_bars(symbol, period, start, end, adjust)
      → _BaostockCache.query()           # SQLite 本地查询
      → 全命中 → 直接返回缓存
      → 未命中/部分命中 → baostock API     # 仅拉取缺失区间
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


# ── SQLite 持久化缓存 ──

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

_CREATE_BARS_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_bs_bars_lookup "
    "ON baostock_bars(symbol, period, adjust, ts)",
]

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
    线程安全（内部 Lock 串行化 SQLite 读写）。
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._lock = Lock()
        self._init_db()

    def _init_db(self) -> None:
        try:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            conn = sqlite3.connect(self._db_path)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA encoding='UTF-8'")
                conn.execute(_CREATE_BARS_SQL)
                conn.execute(_CREATE_META_SQL)
                conn.execute(_CREATE_STOCKS_SQL)
                for sql in _CREATE_BARS_INDEX_SQL:
                    conn.execute(sql)
                for sql in _CREATE_STOCKS_INDEX_SQL:
                    conn.execute(sql)
                conn.commit()
            finally:
                conn.close()
            logger.info(f"BaostockCache 表已就绪: {self._db_path}")
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache 初始化失败: {e}")

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        return conn

    # ── 查询 ──

    def query(
        self, symbol: str, period: str, adjust: str,
        start_ts: int, end_ts: int,
    ) -> list[Bar]:
        """查询本地缓存的 K 线数据，按 ts 升序返回。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    rows = conn.execute(
                        "SELECT ts, open, high, low, close, volume, amount "
                        "FROM baostock_bars "
                        "WHERE symbol=? AND period=? AND adjust=? "
                        "AND ts>=? AND ts<=? ORDER BY ts",
                        (symbol, period, adjust, start_ts, end_ts),
                    ).fetchall()
                finally:
                    conn.close()
            return [self._row_to_bar(r) for r in rows]
        except Exception as e:
            logger.warning(f"BaostockCache 查询失败: {e}")
            return []

    def max_ts(self, symbol: str, period: str, adjust: str) -> int:
        """返回该键最大的 ts（用于判断是否需要拉取最新数据）。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    row = conn.execute(
                        "SELECT MAX(ts) FROM baostock_bars "
                        "WHERE symbol=? AND period=? AND adjust=?",
                        (symbol, period, adjust),
                    ).fetchone()
                finally:
                    conn.close()
            return int(row[0]) if row and row[0] else 0
        except Exception:
            return 0

    def min_ts(self, symbol: str, period: str, adjust: str) -> int:
        """返回该键最小的 ts（用于判断是否需要拉取更早数据）。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    row = conn.execute(
                        "SELECT MIN(ts) FROM baostock_bars "
                        "WHERE symbol=? AND period=? AND adjust=?",
                        (symbol, period, adjust),
                    ).fetchone()
                finally:
                    conn.close()
            return int(row[0]) if row and row[0] else 0
        except Exception:
            return 0

    # ── 写入 ──

    def upsert(
        self, symbol: str, period: str, adjust: str,
        bars: list[Bar],
    ) -> int:
        """批量 upsert K 线数据（INSERT OR REPLACE，按 ts 去重取新）。"""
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
                try:
                    conn.executemany(
                        "INSERT OR REPLACE INTO baostock_bars "
                        "(symbol, period, adjust, ts, open, high, low, close, volume, amount) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?)",
                        rows,
                    )
                    conn.commit()
                finally:
                    conn.close()
            return len(rows)
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache 写入失败: {e}")
            return 0

    # ── 通用键值缓存（基本面 / 分红 / 季频财务 / 交易日历）──

    def get_meta(self, category: str, key: str, ttl: float) -> Any | None:
        """读取键值缓存，超过 ttl 秒视为过期返回 None。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    row = conn.execute(
                        "SELECT payload, created FROM baostock_meta "
                        "WHERE category=? AND key=?",
                        (category, key),
                    ).fetchone()
                finally:
                    conn.close()
            if not row:
                return None
            if time.time() - float(row["created"]) > ttl:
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
                try:
                    conn.execute(
                        "INSERT OR REPLACE INTO baostock_meta "
                        "(category, key, payload, created) VALUES (?,?,?,?)",
                        (category, key, payload, time.time()),
                    )
                    conn.commit()
                finally:
                    conn.close()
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
                try:
                    conn.executemany(
                        "INSERT OR REPLACE INTO baostock_stocks "
                        "(code, symbol, market, name, trade_status, type, updated_at) "
                        "VALUES (?,?,?,?,?,?,?)",
                        rows,
                    )
                    conn.commit()
                finally:
                    conn.close()
            return len(rows)
        except Exception as e:  # pragma: no cover
            logger.warning(f"BaostockCache stocks 写入失败: {e}")
            return 0

    def query_stocks(
        self, keyword: str = "", market: str = "", limit: int = 500,
    ) -> list[dict[str, str]]:
        """本地关键词搜索股票代码（LIKE symbol/name）。"""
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
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    rows = conn.execute(
                        f"SELECT symbol, market, name, type, trade_status FROM baostock_stocks "
                        f"{where} ORDER BY symbol LIMIT ?",
                        tuple(params),
                    ).fetchall()
                finally:
                    conn.close()
            return [dict(r) for r in rows]
        except Exception as e:
            logger.warning(f"BaostockCache stocks 查询失败: {e}")
            return []

    def stocks_count(self) -> int:
        """返回缓存表中的股票代码总数。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    return conn.execute(
                        "SELECT COUNT(*) FROM baostock_stocks"
                    ).fetchone()[0]
                finally:
                    conn.close()
        except Exception:
            return 0

    def stocks_last_updated(self) -> str:
        """返回最近一次全量更新的时间戳字符串（YYYY-MM-DD HH:MM:SS）。"""
        try:
            with self._lock:
                conn = self._get_conn()
                try:
                    row = conn.execute(
                        "SELECT MAX(updated_at) FROM baostock_stocks"
                    ).fetchone()
                finally:
                    conn.close()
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
_CACHE_LOCK = Lock()


def _get_cache() -> _BaostockCache | None:
    """获取 _BaostockCache 单例（首次调用惰性初始化）。返回 None 表示不可用。"""
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            workspace = os.getenv("WORKSPACE_DIR") or os.getcwd()
            db_path = os.path.join(workspace, "databases", "market.db")
            try:
                _CACHE = _BaostockCache(db_path)
            except Exception as e:  # pragma: no cover
                logger.warning(f"BaostockCache 初始化失败: {e}")
                return None
    return _CACHE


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

    def list_symbols(self, market: str = "", keyword: str = "") -> list[SymbolMeta]:
        """基于本地 SQLite 缓存的全量股票代码搜索。"""
        if not self._ensure_stocks_cache():
            return []
        cache = _get_cache()
        results = cache.query_stocks(keyword=keyword, market=market, limit=500)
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
            cached_bars = cache.query(code, p, adjust, start_ts, end_ts)

        # ── 2. 判断是否需要调用 API ──
        tol_ms = 60 * 1000 if is_intraday(p) else 24 * 3600 * 1000
        if cached_bars and cache:
            max_ts = cache.max_ts(code, p, adjust)
            min_ts = cache.min_ts(code, p, adjust)
            tail_covered = max_ts >= end_ts - tol_ms
            head_covered = min_ts <= start_ts or min_ts == 0

            if tail_covered and head_covered:
                # 缓存已覆盖请求区间首尾 → 全命中，直接返回
                return cached_bars

            if not tail_covered and head_covered:
                # 仅缺尾部（最常见场景：需要最新数据）
                # 从缓存最大 ts 的日期开始重新拉取（INSERT OR REPLACE 处理重叠）
                fetch_start = _ts_to_date_str(max_ts) if max_ts > 0 else s
                fetch_end = e
            elif tail_covered and not head_covered:
                # 仅缺头部（较少见：用户请求了更早的历史数据）
                fetch_start = s
                fetch_end = _ts_to_date_str(min_ts)
            else:
                # 首尾均缺 → 拉取全量区间
                fetch_start = s
                fetch_end = e
        else:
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
            cache.upsert(code, p, adjust, new_bars)

        # ── 5. 重新查询并返回（合并缓存 + 新数据）──
        if cache:
            result = cache.query(code, p, adjust, start_ts, end_ts)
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
        m = detect_market(symbol) or kwargs.get("market", "")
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
                rs_basic = _bs.query_stock_basic(code=bs_code)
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
                rs = _bs.query_trade_dates(start_date=start, end_date=end)
        except ProviderError:
            return []

        if rs.error_code != "0":
            return []
        rows = self._rs_to_dicts(rs)
        if cache:
            cache.put_meta("trade_dates", cache_key, rows)
        return rows
