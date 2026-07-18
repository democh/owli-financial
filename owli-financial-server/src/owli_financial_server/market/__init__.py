"""行情量化模块：按需拉取历史行情，计算指标，供 Agent 划线分析。

- providers: 开源数据源（baostock）+ SQLite 本地持久化 + router
- state: 按需拉取的 SymbolContext 注册表（替代旧滑动窗口）
- indicators: 技术指标计算（ta-lib 优先，纯 Python 兜底）
- events: 行情广播事件总线（/ws/market 订阅）
- store: SQLite 落库 Agent 研判 / 信号 / 策略执行记录
- tools: Agent 工具组（get_kline/fetch_history/run_strategy/draw_line 等）
"""
from .tools import register_market_tools, set_market_event_callback
from .store import get_market_store, reset_market_store

__all__ = [
    "register_market_tools",
    "set_market_event_callback",
    "get_market_store",
    "reset_market_store",
]
