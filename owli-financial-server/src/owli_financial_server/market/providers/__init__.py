"""行情数据源层：基于开源库的单一数据源（Baostock）。

提供统一 MarketDataProvider 抽象，router 根据周期/标的/偏好路由到最合适的 provider，
BaostockProvider 内置 SQLite 本地持久化（market.db：K线/元数据/全量代码三张表）。
provider 依赖为 optional，未安装时在 router.resolve_provider 中被跳过。
"""
from .base import Bar, MarketDataProvider, ProviderError, SymbolMeta
from .baostock_provider import lookup_stock_meta, lookup_stock_name
from .router import (
    available_providers,
    fetch_bars,
    list_symbols,
    resolve_provider,
)

__all__ = [
    "Bar",
    "SymbolMeta",
    "MarketDataProvider",
    "ProviderError",
    "available_providers",
    "fetch_bars",
    "list_symbols",
    "lookup_stock_meta",
    "lookup_stock_name",
    "resolve_provider",
]
