"""Baostock 数据源：A 股日/周/月复权真相源。

Baostock 主要用作日线以上历史与除权因子的补充数据源。分钟线支持
`5m/15m/30m/60m`，1m 未提供。session（bs.login/logout）由 provider 单例
懒加载并在解释器退出时清理，避免每次调用握手成本。
"""
from __future__ import annotations

import atexit
import logging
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


def _is_session_dead(msg: str) -> bool:
    m = (msg or "").lower()
    return any(k.lower() in m for k in _SESSION_DEAD_MARKERS)


class BaostockProvider(MarketDataProvider):
    """Baostock 数据源实现。"""

    provider_name = "baostock"
    supports_periods = {"5m", "15m", "30m", "60m", "1d", "1w", "1M"}
    supports_markets = {"SH", "SZ"}

    _session_lock: RLock = RLock()  # 可重入：fetch_bars 持锁期间可调用 _reset_and_relogin
    _logged_in: bool = False

    def __init__(self) -> None:
        if not _HAS_BS:
            raise ProviderError("baostock 未安装，请 pip install baostock")
        self._ensure_login()

    @classmethod
    def _ensure_login(cls) -> None:
        with cls._session_lock:
            if cls._logged_in:
                return
            try:
                lg = _bs.login()
                if lg and getattr(lg, "error_code", "0") != "0":
                    raise ProviderError(f"baostock 登录失败: {lg.error_msg}")
                cls._logged_in = True
                atexit.register(cls._logout_on_exit)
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

    # ── 标的搜索：Baostock 不做主搜，返回空让 router 交给 mysql ──
    def list_symbols(self, market: str = "", keyword: str = "") -> list[SymbolMeta]:
        return []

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
        # baostock 不允许并发调用（会封 IP），全程持锁串行化。
        # 使用 RLock 以便内部 _reset_and_relogin 可重入获取同一把锁。
        with self._session_lock:
            return self._fetch_bars_locked(symbol, period, start, end, adjust, **kwargs)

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

    def fetch_fundamentals(self, symbol: str) -> dict[str, Any]:
        return {}
