"""量化指标计算包（拆分自旧 indicators.py）。

模块划分：
- basic       ：核心技术指标（MA/EMA/RSI/MACD/BOLL/ATR/KDJ/CCI/OBV/VWAP/StochRSI）+ 客观解读
- patterns    ：talib K 线形态识别（CDL*），未装 talib 时返回 []
- structure   ：Swing 高低点、SMC BOS/CHoCH、订单块、FVG、供需区
- multi_tf    ：多周期对齐（主周期 + higher timeframe 趋势方向）
- talib_full  ：TA-Lib 全量指标动态计算（8大函数组约200+函数）
- chanlun     ：缠论核心引擎（K线包含/分型/笔/中枢延伸/面积背驰/买卖点/线段/趋势）
- trendlines  ：趋势线自动识别（上升/下降趋势线拟合 + 价格通道）
- meikaierdu  ：梅开二度形态检测（第一波拉升→缩量回踩→放量再启动）
- longhuitou  ：龙回头（强势股首次缩量回踩 MA10/MA20 企稳）
- laoyatou    ：老鸭头（MA5/10 上穿 MA60 → 回踩不破 → 鸭嘴张开）
- vcp         ：VCP 波动收缩（回调幅度与量能逐次收敛 + 放量突破 pivot）
- liangzhu    ：量柱战法（倍量柱→黄金柱→回踩不破柱顶）
- cuphandle   ：杯柄形态（U 型杯 + 柄部 + 突破柄沿）
- qixing      ：旗形/三角旗突破（急涨旗杆 + 整理旗面 + 放量续涨）
- wyckoff     ：威科夫吸筹简化版（交易区间→Spring 假摔→SOS 突破）
- harmonic    ：谐波形态（Gartley/Bat/Crab 斐波那契比例 + PRZ）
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
from .trendlines import detect_trendlines
from .meikaierdu import detect_meikaierdu
from .longhuitou import detect_longhuitou
from .laoyatou import detect_laoyatou
from .vcp import detect_vcp
from .liangzhu import detect_liangzhu
from .cuphandle import detect_cuphandle
from .qixing import detect_qixing
from .wyckoff import detect_wyckoff
from .harmonic import detect_harmonic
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
    "detect_trendlines",
    "detect_meikaierdu",
    "detect_longhuitou",
    "detect_laoyatou",
    "detect_vcp",
    "detect_liangzhu",
    "detect_cuphandle",
    "detect_qixing",
    "detect_wyckoff",
    "detect_harmonic",
    "snapshot",
    "_atr",
    "_ema_series",
    "_sma",
]
