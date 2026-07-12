"""集成快照：整合 basic 指标 + patterns + structure + interpret + levels。

保持向后兼容的 `snapshot(symbol, period, bars, bar_closed)` API，供 state.refresh 使用。
新增 `patterns / structure / mtf` 字段可被前端 UI 与策略引擎消费。
"""
from __future__ import annotations

from typing import Any

from .basic import compute, detect_levels, interpret, _HAS_TALIB, _HAS_NUMPY
from .patterns import detect_patterns
from .structure import analyze_structure
from .chanlun import analyze_chanlun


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
        indicators["chanlun"] = {"pens": [], "centers": [], "divergences": [], "buy_points": []}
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


__all__ = ["snapshot"]
