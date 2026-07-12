"""行情数据源层：双源可插拔（mysql / Baostock）。

提供统一 MarketDataProvider 抽象，router 根据周期/标的/偏好路由到最合适的 provider，
cache 层负责内存 LRU + 磁盘 csv 双层缓存。所有 provider 依赖均为 optional，
未安装时在 router.resolve_provider 中被跳过。
"""
from .base import Bar, MarketDataProvider, ProviderError, SymbolMeta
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
    "resolve_provider",
]
