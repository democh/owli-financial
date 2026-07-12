"""trade_listener MySQL 数据源：默认优先的本地行情数据源。

数据来源：trade_listener 数据库
- stock_history: 日线 OHLCV + 复权价 (adjust_price_f)
- stock_info: 股票基本信息 + 基础面

只支持日线级别（1d/1w/1M），分钟线不支持（DB 中无分钟数据）。
连接配置自动从 .connections.json 读取，失败时静默返回空。

使用 pymysql（同步驱动），Agent 工具在线程池中执行，无需事件循环，
避免了 aiomysql 跨线程/跨 loop 导致的死锁问题。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .base import (
    Adjust,
    Bar,
    MarketDataProvider,
    ProviderError,
    SymbolMeta,
    detect_market,
    normalize_period,
    strip_prefix,
)

logger = logging.getLogger(__name__)

try:
    import pymysql
    import pymysql.cursors
    _HAS_PYMYSQL = True
except ImportError:
    pymysql = None  # type: ignore
    _HAS_PYMYSQL = False


# ── 连接管理（pymysql 同步 + thread-local 独立连接）──
# 每个线程拥有独立的 MySQL 连接，避免锁竞争和串行化卡死。
# Agent 工具在线程池(max_workers=4)中执行，每个线程一个连接。

_thread_local = threading.local()
_config_cache: dict[str, Any] | None = None
_config_lock = threading.Lock()

# 连接失败负缓存：_get_conn() 中 pymysql.connect 失败时记录冷却截止时间，
# 冷却期内直接 raise ProviderError，避免每次 fetch_bars 都阻塞 5s connect_timeout。
_CONN_FAILED_UNTIL: float = 0.0
_CONN_COOLDOWN: float = 30.0


def _find_config() -> dict[str, Any] | None:
    """从 .connections.json 中查找 trade_listener 连接配置（线程安全，只算一次）。"""
    global _config_cache
    with _config_lock:
        if _config_cache is not None:
            return _config_cache

        workspace = os.getenv("WORKSPACE_DIR", "")
        search_paths = []
        if workspace:
            search_paths.append(Path(workspace) / "databases" / ".connections.json")
        search_paths.extend([
            Path.cwd() / "databases" / ".connections.json",
            Path.cwd() / "workspace" / "databases" / ".connections.json",
            Path.cwd().parent / "workspace" / "databases" / ".connections.json",
        ])

        for p in search_paths:
            if p.exists():
                try:
                    configs = json.loads(p.read_text(encoding="utf-8"))
                    for c in configs:
                        if c.get("database") == "trade_listener" and c.get("db_type") == "mysql":
                            enc_pwd = c.get("enc_password", "")
                            password = base64.b64decode(enc_pwd).decode("utf-8") if enc_pwd else ""
                            _config_cache = {
                                "host": c.get("host", "127.0.0.1"),
                                "port": c.get("port", 3306),
                                "user": c.get("username", "root"),
                                "password": password,
                                "db": c.get("database", "trade_listener"),
                            }
                            return _config_cache
                except Exception as e:
                    logger.debug(f"读取 {p} 失败: {e}")
        return None


def _get_conn():
    """获取当前线程的 MySQL 连接（thread-local，断开自动重连）。

    每个线程独立连接，无锁竞争，无串行化。
    Agent 工具在线程池(max_workers=4)中执行，最多 4 个连接。

    连接失败负缓存：pymysql.connect 失败后 _CONN_COOLDOWN 秒内直接 raise，
    避免 MySQL 不可达时每次 fetch_bars 都阻塞 connect_timeout=5s。
    已有线程本地连接不受负缓存影响。
    """
    if not _HAS_PYMYSQL:
        raise ProviderError("pymysql 未安装")

    global _CONN_FAILED_UNTIL

    conn = getattr(_thread_local, "conn", None)

    # 优先使用已建立的线程本地连接（不受负缓存影响）
    if conn is not None:
        try:
            conn.ping(reconnect=True)  # reconnect=True: 断开时自动重连
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _thread_local.conn = None

    # 无可用连接 → 检查负缓存，冷却期内直接快速失败
    if _CONN_FAILED_UNTIL and time.monotonic() < _CONN_FAILED_UNTIL:
        raise ProviderError("MySQL 连接冷却中（近期连接失败）")

    # 冷却期已过或首次尝试 → 尝试新建连接
    config = _find_config()
    if config is None:
        raise ProviderError("未找到 trade_listener 连接配置（.connections.json）")

    try:
        conn = pymysql.connect(
            host=config["host"],
            port=config["port"],
            user=config["user"],
            password=config["password"],
            database=config["db"],
            charset="utf8mb4",
            autocommit=True,
            connect_timeout=5,
            read_timeout=15,
            write_timeout=15,
            cursorclass=pymysql.cursors.DictCursor,
        )
        _thread_local.conn = conn
        # 连接成功 → 清除负缓存
        _CONN_FAILED_UNTIL = 0.0
        logger.info(f"trade_listener MySQL 线程连接已建立 [{threading.current_thread().name}]: {config['host']}:{config['port']}")
        return conn
    except Exception as e:
        _CONN_FAILED_UNTIL = time.monotonic() + _CONN_COOLDOWN
        raise ProviderError(f"MySQL 连接失败: {e}") from e


def _run_query(sql: str, params: tuple = ()) -> list[dict]:
    """同步执行查询，返回 dict 列表。无锁，无串行化。"""
    conn = _get_conn()
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def _serialize(v: Any) -> Any:
    """Decimal/datetime → float/str"""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if hasattr(v, "year") and not isinstance(v, datetime):  # datetime.date
        return v.isoformat()
    return v


# ── 日期/周期辅助 ──

def _default_range(period: str) -> tuple[str, str]:
    """默认拉取区间。"""
    end = datetime.now()
    if period == "1w":
        start = end - timedelta(days=365 * 5)
    elif period == "1M":
        start = end - timedelta(days=365 * 10)
    else:
        start = end - timedelta(days=365 * 3)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def _resample_to_weekly(bars: list[Bar]) -> list[Bar]:
    """日线 → 周线聚合。"""
    if not bars:
        return []
    weeks: list[Bar] = []
    cur: Bar | None = None
    for b in bars:
        dt = datetime.fromtimestamp(b["ts"] / 1000)
        week_start = dt - timedelta(days=dt.weekday())
        ws_ts = int(week_start.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        if cur is None or ws_ts != cur["ts"]:
            if cur:
                weeks.append(cur)
            cur = {"ts": ws_ts, "open": b["open"], "high": b["high"], "low": b["low"],
                   "close": b["close"], "volume": b.get("volume", 0), "closed": True}
            if "amount" in b:
                cur["amount"] = b["amount"]
        else:
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["volume"] = cur.get("volume", 0) + b.get("volume", 0)
            if "amount" in b:
                cur["amount"] = cur.get("amount", 0) + b["amount"]
    if cur:
        weeks.append(cur)
    return weeks


def _resample_to_monthly(bars: list[Bar]) -> list[Bar]:
    """日线 → 月线聚合。"""
    if not bars:
        return []
    months: list[Bar] = []
    cur: Bar | None = None
    for b in bars:
        dt = datetime.fromtimestamp(b["ts"] / 1000)
        m_ts = int(dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
        if cur is None or m_ts != cur["ts"]:
            if cur:
                months.append(cur)
            cur = {"ts": m_ts, "open": b["open"], "high": b["high"], "low": b["low"],
                   "close": b["close"], "volume": b.get("volume", 0), "closed": True}
            if "amount" in b:
                cur["amount"] = b["amount"]
        else:
            cur["high"] = max(cur["high"], b["high"])
            cur["low"] = min(cur["low"], b["low"])
            cur["close"] = b["close"]
            cur["volume"] = cur.get("volume", 0) + b.get("volume", 0)
            if "amount" in b:
                cur["amount"] = cur.get("amount", 0) + b["amount"]
    if cur:
        months.append(cur)
    return months


class MysqlProvider(MarketDataProvider):
    """trade_listener MySQL 数据源实现。

    默认优先的本地行情数据源，使用 pymysql 同步驱动，无事件循环依赖。
    仅支持日线及以上周期（1d/1w/1M），分钟线走其他 provider。
    """

    provider_name = "mysql"
    supports_periods = {"1d", "1w", "1M"}
    supports_markets = {"SH", "SZ", "BJ"}

    def __init__(self) -> None:
        """懒连接构造：仅校验 pymysql 已安装，不发起网络连接。

        实际的 ``pymysql.connect`` 延迟到首次 ``_get_conn()`` 调用
        （即 ``fetch_bars`` / ``list_symbols`` 执行时），避免在
        ``available_providers()`` 探测阶段就触发阻塞 TCP 握手。
        """
        if not _HAS_PYMYSQL:
            raise ProviderError("pymysql 未安装")
        # 预读配置：若 .connections.json 中无 trade_listener 条目，直接标记不可用
        config = _find_config()
        if config is None:
            raise ProviderError("未找到 trade_listener 连接配置（.connections.json）")
        self._config = config

    # ── 标的列表 ──

    def list_symbols(self, market: str = "", keyword: str = "") -> list[SymbolMeta]:
        try:
            sql = (
                "SELECT code, name, market, exchange FROM stock_info "
                "WHERE status = 1 AND code NOT LIKE 'sh%%' AND code NOT LIKE 'sz%%' "
                "AND code NOT LIKE 'bj%%' AND code NOT LIKE 'hk%%'"
            )
            params: list = []
            if market:
                sql += " AND market = %s"
                params.append(market)
            if keyword:
                # 数据库中部分股票名称含半角/全角空格（如"新 希 望"、"新　华　都"），
                # 嵌套 REPLACE 去掉两种空格后再做 LIKE 模糊匹配
                sql += (
                    " AND (code LIKE %s"
                    " OR REPLACE(REPLACE(name, ' ', ''), '\u3000', '') LIKE %s)"
                )
                params.extend([f"%{keyword}%", f"%{keyword}%"])
            sql += " ORDER BY code LIMIT 2000"
            rows = _run_query(sql, tuple(params))
        except Exception as e:
            logger.warning(f"MySQL list_symbols 失败: {e}")
            return []

        results: list[SymbolMeta] = []
        for r in rows:
            code = str(r.get("code", "")).strip()
            if not code:
                continue
            m = detect_market(code)
            results.append({
                "symbol": code,
                "market": m,
                "name": str(r.get("name", "")).strip(),
                "type": "stock",
                "provider": self.provider_name,
            })
        return results

    # ── 历史 K 线 ──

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
        if p not in self.supports_periods:
            raise ProviderError(f"MySQL provider 不支持 {p} 周期")

        code = strip_prefix(symbol)
        s_date, e_date = start, end
        if not s_date or not e_date:
            ds, de = _default_range(p)
            s_date = s_date or ds
            e_date = e_date or de

        # 标准化日期格式为 YYYY-MM-DD
        s_date = s_date.replace("/", "-")
        e_date = e_date.replace("/", "-")
        if len(s_date) == 8 and s_date.isdigit():
            s_date = f"{s_date[:4]}-{s_date[4:6]}-{s_date[6:]}"
        if len(e_date) == 8 and e_date.isdigit():
            e_date = f"{e_date[:4]}-{e_date[4:6]}-{e_date[6:]}"

        # 取原始 OHLC + 复权价列，复权在 Python 侧按"复权因子等比缩放整根 K 线"完成。
        # 关键：不能只替换 close（会导致 close 与 open/high/low 不在同一价格标度，
        # 破坏 ATR/KDJ/形态/突破等所有混用 close 与 high/low 的指标与策略）。
        # 复权因子 = 复权收盘价 / 原始收盘价，同一交易日对 OHLC 一致，等比缩放后四价自洽。
        sql = (
            "SELECT date, open, high, low, close, adjust_price_f, adjust_price, volume, money "
            "FROM stock_history WHERE code = %s AND date >= %s AND date <= %s "
            "ORDER BY date ASC"
        )

        try:
            rows = _run_query(sql, (code, s_date, e_date))
        except Exception as e:
            raise ProviderError(f"MySQL 查询失败 {code}: {e}") from e

        if not rows:
            return []

        bars: list[Bar] = []
        for r in rows:
            d = r.get("date")
            if d is None:
                continue
            if isinstance(d, datetime):
                ts = int(d.timestamp() * 1000)
            elif hasattr(d, "year"):  # datetime.date
                ts = int(datetime(d.year, d.month, d.day).timestamp() * 1000)
            elif isinstance(d, str):
                ts = int(datetime.strptime(d, "%Y-%m-%d").timestamp() * 1000)
            else:
                continue

            raw_open = float(_serialize(r.get("open", 0)) or 0)
            raw_high = float(_serialize(r.get("high", 0)) or 0)
            raw_low = float(_serialize(r.get("low", 0)) or 0)
            raw_close = float(_serialize(r.get("close", 0)) or 0)

            # 复权因子：qfq 用前复权收盘价，hfq 用后复权收盘价，none 不复权。
            # factor = 复权收盘 / 原始收盘；对同一交易日的 OHLC 一致，等比缩放保持四价自洽。
            factor = 1.0
            if raw_close > 0:
                if adjust == "qfq":
                    adj = _serialize(r.get("adjust_price_f"))
                    if adj is not None and float(adj) > 0:
                        factor = float(adj) / raw_close
                elif adjust == "hfq":
                    adj = _serialize(r.get("adjust_price"))
                    if adj is not None and float(adj) > 0:
                        factor = float(adj) / raw_close

            # volume 单位对齐：trade_listener 的 volume 是「股」，统一换算为「手」
            # (100 股)，与其他数据源保持同标度。
            raw_volume = float(_serialize(r.get("volume", 0)) or 0)

            bar: Bar = {
                "ts": ts,
                "open": raw_open * factor,
                "high": raw_high * factor,
                "low": raw_low * factor,
                "close": raw_close * factor,
                "volume": raw_volume / 100.0,
                "closed": True,
            }
            money = r.get("money")
            if money is not None:
                bar["amount"] = float(_serialize(money) or 0)
            bars.append(bar)

        bars.sort(key=lambda b: b["ts"])

        if p == "1w":
            return _resample_to_weekly(bars)
        if p == "1M":
            return _resample_to_monthly(bars)
        return bars

    # ── 基础面 ──

    def fetch_fundamentals(self, symbol: str) -> dict[str, Any]:
        code = strip_prefix(symbol)
        try:
            rows = _run_query(
                "SELECT * FROM stock_info WHERE code = %s LIMIT 1",
                (code,),
            )
        except Exception as e:
            logger.debug(f"MySQL 基础面查询失败 {code}: {e}")
            return {}

        if not rows:
            return {}

        r = rows[0]
        result: dict[str, Any] = {}
        for k, v in r.items():
            if k in ("id", "created_at", "updated_at"):
                continue
            sv = _serialize(v)
            if sv is not None:
                result[str(k)] = sv
        return result
