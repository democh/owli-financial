"""MarketDataProvider 抽象：定义历史行情拉取契约。

Bar 结构与 market.state 中保持一致（ts 毫秒时间戳），provider 内部转换。
provider 实现应处理各自数据源的复权字段命名差异、分钟/日线接口分歧，
统一返回按 ts 升序排列的 OHLCV list[dict]。
"""
from __future__ import annotations

from typing import Any, Literal, Protocol, TypedDict

Adjust = Literal["qfq", "hfq", "none"]


class Bar(TypedDict, total=False):
    ts: int          # 毫秒时间戳
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float    # 成交额（可选）
    closed: bool     # 是否为收线（历史 bar 恒为 True）


class SymbolMeta(TypedDict, total=False):
    symbol: str      # 标的代码（不带交易所前缀，如 600519）
    market: str      # SH/SZ/HK/US/BJ
    name: str        # 中文名
    type: str        # stock/etf/index/fund
    provider: str    # 数据来源


class ProviderError(Exception):
    """数据源调用异常：网络失败、限速、字段缺失等。"""


class MarketDataProvider(Protocol):
    """数据源统一契约。"""

    provider_name: str
    supports_periods: set[str]     # 支持的周期集合，如 {"1m","5m","1d"}
    supports_markets: set[str]     # 支持的市场集合，如 {"SH","SZ","HK","US"}

    def list_symbols(
        self, market: str = "", keyword: str = "", type: str = "",
    ) -> list[SymbolMeta]:
        """按市场/关键词搜索标的，可按 type 过滤（stock/index/etf）。

        空关键词允许返回默认列表或热门列表。
        """
        ...

    def fetch_bars(
        self,
        symbol: str,
        period: str = "1d",
        start: str | None = None,
        end: str | None = None,
        adjust: Adjust = "qfq",
        **kwargs: Any,
    ) -> list[Bar]:
        """拉取历史 K 线。start/end 格式 YYYY-MM-DD，缺省时按 provider 默认。"""
        ...

    def fetch_fundamentals(self, symbol: str) -> dict[str, Any]:
        """基础面信息，缺失时返回 {}。"""
        ...


# ── 通用工具 ──

_PERIOD_ALIASES = {
    "1min": "1m", "5min": "5m", "15min": "15m", "30min": "30m", "60min": "60m",
    "1hour": "60m", "1h": "60m", "day": "1d", "d": "1d", "week": "1w", "w": "1w",
    "month": "1M", "M": "1M",
}


def normalize_period(period: str) -> str:
    """把用户/provider 各自的周期写法统一成 1m/5m/15m/30m/60m/1d/1w/1M。"""
    p = (period or "1d").strip().lower()
    if p in _PERIOD_ALIASES:
        return _PERIOD_ALIASES[p]
    return period if period in {"1m", "5m", "15m", "30m", "60m", "1d", "1w", "1M"} else period


def is_intraday(period: str) -> bool:
    """判断是否为分钟级周期。"""
    return normalize_period(period) in {"1m", "5m", "15m", "30m", "60m"}


def detect_market(symbol: str) -> str:
    """从裸标的代码推断市场：6/9 开头 = SH，0/2/3 = SZ，8/4 = BJ，5/6 位 = HK。

    支持已经带前缀（SH600519 / sh.600519）的写法，统一转成裸代码 + market。
    """
    s = (symbol or "").strip().upper()
    if s.startswith(("SH.", "SS.")):
        return "SH"
    if s.startswith("SZ."):
        return "SZ"
    if s.startswith("BJ."):
        return "BJ"
    if s.startswith("SH") and len(s) > 2 and s[2].isdigit():
        return "SH"
    if s.startswith("SZ") and len(s) > 2 and s[2].isdigit():
        return "SZ"
    if s.startswith("HK") or (len(s) == 5 and s.isdigit()):
        return "HK"
    if len(s) >= 6 and s[:6].isdigit():
        code = s[:6]
        if code[0] in ("6", "9"):
            return "SH"
        if code[0] in ("0", "2", "3"):
            return "SZ"
        if code[0] in ("8", "4"):
            return "BJ"
    if s.isalpha():
        return "US"
    return ""


def strip_prefix(symbol: str) -> str:
    """把 SH600519 / sh.600519 转成 600519（保留纯字母如美股 AAPL）。"""
    s = (symbol or "").strip().upper()
    for pfx in ("SH.", "SZ.", "BJ.", "SS.", "SH", "SZ", "BJ"):
        if s.startswith(pfx) and len(s) > len(pfx) and s[len(pfx)].isdigit():
            return s[len(pfx):]
    return s
