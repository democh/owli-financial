"""集成快照：整合 basic 指标 + patterns + structure + interpret + levels。

保持向后兼容的 `snapshot(symbol, period, bars, bar_closed)` API，供 state.refresh 使用。
新增 `patterns / structure / mtf / chanlun / trendlines / meikaierdu` 字段可被前端 UI 与策略引擎消费。

支持通过 `set_pattern_params()` 全局设置战法检测器参数覆盖（从 workspace/pattern_params.yaml 加载）。
"""
from __future__ import annotations

import logging
from typing import Any

from .basic import compute, detect_levels, interpret, _HAS_TALIB, _HAS_NUMPY
from .patterns import detect_patterns
from .structure import analyze_structure
from .chanlun import analyze_chanlun, _empty_result as _empty_chanlun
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

logger = logging.getLogger(__name__)

# 战法检测器注册表：key → (检测函数, 异常兜底值)
_PATTERN_DETECTORS: dict[str, tuple[Any, dict[str, Any]]] = {
    "longhuitou": (detect_longhuitou, {"phase": "none"}),
    "laoyatou": (detect_laoyatou, {"phase": "none"}),
    "vcp": (detect_vcp, {"phase": "none"}),
    "liangzhu": (detect_liangzhu, {"phase": "none"}),
    "cuphandle": (detect_cuphandle, {"phase": "none"}),
    "qixing": (detect_qixing, {"phase": "none"}),
    "wyckoff": (detect_wyckoff, {"phase": "none"}),
    "harmonic": (detect_harmonic, {"pattern": None}),
}

# 全局战法参数覆盖：key → {param: value}，由 set_pattern_params() 设置
_pattern_params: dict[str, dict[str, Any]] = {}


def set_pattern_params(params: dict[str, dict[str, Any]] | None) -> None:
    """全局设置战法检测器参数覆盖（如 {"vcp": {"shrink_ratio": 0.7}}）。

    通常在 server 启动时从 workspace/pattern_params.yaml 加载并调用一次。
    """
    global _pattern_params
    _pattern_params = dict(params or {})
    if _pattern_params:
        logger.info(f"战法参数覆盖已加载: {list(_pattern_params.keys())}")


def snapshot(
    symbol: str, period: str, bars: list[dict[str, Any]], bar_closed: bool,
    *,
    include_patterns: bool = True,
    include_structure: bool = True,
    mtf: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """产出对齐契约的 IndicatorSnapshot（新增 patterns/structure/mtf）。"""
    last = bars[-1] if bars else {}
    indicators = compute(bars)
    if include_patterns:
        indicators["patterns"] = detect_patterns(bars)
    structure = analyze_structure(bars) if include_structure else {}
    if structure:
        indicators["structure"] = structure
    if mtf:
        indicators["mtf"] = mtf
    # 缠论分析
    try:
        indicators["chanlun"] = analyze_chanlun(bars, indicators)
    except Exception:
        indicators["chanlun"] = _empty_chanlun()
    # 趋势线 + 通道
    try:
        indicators["trendlines"] = detect_trendlines(bars)
    except Exception:
        indicators["trendlines"] = {"uptrend": None, "downtrend": None, "channel": None}
    # 梅开二度形态
    try:
        indicators["meikaierdu"] = detect_meikaierdu(bars)
    except Exception:
        indicators["meikaierdu"] = {"phase": "none", "wave1": None, "pullback": None,
                                    "neckline": None, "trigger": None, "target": None, "score": 0.0}
    # 战法检测器（龙回头/老鸭头/VCP/量柱/杯柄/旗形/威科夫/谐波）
    for key, (fn, fallback) in _PATTERN_DETECTORS.items():
        overrides = _pattern_params.get(key) or {}
        try:
            indicators[key] = fn(bars, indicators=indicators, **overrides)
        except Exception:
            indicators[key] = dict(fallback)
    return {
        "symbol": symbol,
        "period": period,
        "ts": int(last.get("ts", 0)),
        "barClosed": bar_closed,
        "ohlcv": last,
        "indicators": indicators,
        "levels": detect_levels(bars),
        "interpret": interpret(bars),
        "engine": "talib" if (_HAS_TALIB and _HAS_NUMPY) else "python",
    }


__all__ = ["snapshot", "set_pattern_params"]
