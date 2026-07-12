"""多周期对齐：主周期 + higher timeframe 趋势方向。

由 provider 侧按需拉取 HTF，与主周期指标一同产出趋势方向判定，用于策略引擎
的 confluence 校验（同向趋势 → confidence 加权，反向 → 减权）。
"""
from __future__ import annotations

from typing import Any

from .basic import compute


# 主周期 → 推荐的辅助周期
_HTF_MAP: dict[str, list[str]] = {
    "1m": ["5m", "15m", "1d"],
    "5m": ["15m", "60m", "1d"],
    "15m": ["60m", "1d"],
    "30m": ["60m", "1d"],
    "60m": ["1d", "1w"],
    "1h": ["1d", "1w"],
    "1d": ["1w", "1M"],
    "1w": ["1M"],
    "1M": [],
}


def _trend_from(indicators: dict[str, Any]) -> str:
    """从 indicators 推断趋势方向：均线排列 + MACD hist。"""
    ma = indicators.get("ma") or {}
    ma5 = ma.get(5)
    ma20 = ma.get(20)
    ma60 = ma.get(60)
    macd = indicators.get("macd") or {}
    hist = macd.get("macd")
    up_ma = ma5 and ma20 and ma5 > ma20
    up_ma_slow = ma20 and ma60 and ma20 > ma60
    if up_ma and up_ma_slow and (hist is not None and hist >= 0):
        return "up"
    if (not up_ma) and (not up_ma_slow) and (hist is not None and hist < 0):
        return "down"
    return "flat"


def htf_for(period: str) -> list[str]:
    """返回给定主周期推荐的 higher timeframe 列表。"""
    return list(_HTF_MAP.get(period, []))


def analyze_multi_tf(
    bars_by_period: dict[str, list[dict[str, Any]]],
) -> dict[str, dict[str, Any]]:
    """给定 {period: bars} → {period: {trend, rsi, ma}}。

    调用方需事先按周期拉取 bars（用 providers.fetch_bars），本模块只做纯计算。
    """
    out: dict[str, dict[str, Any]] = {}
    for period, bars in bars_by_period.items():
        if not bars:
            continue
        ind = compute(bars)
        out[period] = {
            "trend": _trend_from(ind),
            "rsi": ind.get("rsi"),
            "ma": ind.get("ma"),
        }
    return out


__all__ = ["analyze_multi_tf", "htf_for"]
