"""量化指标计算包（拆分自旧 indicators.py）。

模块划分：
- basic       ：核心技术指标（MA/EMA/RSI/MACD/BOLL/ATR/KDJ/CCI/OBV/VWAP/StochRSI）+ 客观解读
- patterns    ：talib K 线形态识别（CDL*），未装 talib 时返回 []
- structure   ：Swing 高低点、SMC BOS/CHoCH、订单块、FVG、供需区
- multi_tf    ：多周期对齐（主周期 + higher timeframe 趋势方向）
- talib_full  ：TA-Lib 全量指标动态计算（8大函数组约200+函数）
- chanlun     ：缠论核心引擎（K线包含/走势分段/中枢/背驰/买卖点）
- snapshot    ：整合 compute + levels + patterns + structure + interpret + chanlun 的最终快照

外部使用者只需 `from .indicators import snapshot, compute, detect_levels, interpret`，
包内子模块可按需精细化导入。
"""
from .basic import (
    compute,
    detect_levels,
    interpret,
    _atr,  # 供 structure 复用
    _ema_series,
    _sma,
)
from .patterns import detect_patterns
from .structure import analyze_structure
from .multi_tf import analyze_multi_tf
from .talib_full import compute_all_talib, GROUP_CN
from .chanlun import analyze_chanlun
from .snapshot import snapshot

__all__ = [
    "compute",
    "detect_levels",
    "interpret",
    "detect_patterns",
    "analyze_structure",
    "analyze_multi_tf",
    "compute_all_talib",
    "GROUP_CN",
    "analyze_chanlun",
    "snapshot",
    "_atr",
    "_ema_series",
    "_sma",
]
