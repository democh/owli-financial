"""TA-Lib 全量指标动态计算引擎。

通过 talib.get_function_groups() 遍历 8 大函数组（排除 Pattern Recognition，
已由 patterns.py 处理），自动检测每个函数的输入参数类型（close/ohlcv/ohlcv+volume），
统一执行并取最新值。

未安装 talib 时整体跳过，不影响主流程。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

try:  # pragma: no cover
    import numpy as _np  # type: ignore
    import talib as _talib  # type: ignore
    from talib import abstract as _abstract  # type: ignore

    _HAS_TALIB = True
except Exception:  # pragma: no cover
    _np = None  # type: ignore
    _talib = None  # type: ignore
    _abstract = None  # type: ignore
    _HAS_TALIB = False


# 函数组映射与中文标签
GROUP_CN: dict[str, str] = {
    "Overlap Studies": "overlap",
    "Momentum Indicators": "momentum",
    "Volume Indicators": "volume",
    "Volatility Indicators": "volatility",
    "Cycle Indicators": "cycle",
    "Price Transform": "price",
    "Statistic Functions": "statistic",
    "Math Transform": "math_transform",
    "Math Operators": "math_operators",
}

# 排除的函数组（已由其他模块处理或不需要）
_EXCLUDE_GROUPS = {"Pattern Recognition"}

# 多输出函数名映射（返回多个数组的函数）
_MULTI_OUTPUT: dict[str, list[str]] = {
    "MACD": ["dif", "dea", "hist"],
    "MACDEXT": ["dif", "dea", "hist"],
    "BBANDS": ["upper", "mid", "lower"],
    "STOCH": ["k", "d"],
    "STOCHF": ["k", "d"],
    "STOCHRSI": ["k", "d"],
    "HT_PHASOR": ["in_phase", "quadrature"],
    "HT_SINE": ["sine", "lead_sine"],
    "AROON": ["down", "up"],
    "ULTOSC": ["ultosc"],
    "MAMA": ["mama", "fama"],
    "BETA": ["beta"],
}

# 输入参数到 numpy 数组的映射键
_INPUT_MAP = {
    "open": "open",
    "high": "high",
    "low": "low",
    "close": "close",
    "volume": "volume",
}


def _is_nan(val: Any) -> bool:
    """检查值是否为 NaN。"""
    try:
        return val != val
    except Exception:
        return True


def _last_valid(arr: Any) -> float | None:
    """取数组最后一个非 NaN 值。"""
    if arr is None:
        return None
    try:
        # numpy 数组
        flat = arr.ravel()
        for i in range(len(flat) - 1, -1, -1):
            v = flat[i]
            if v == v:  # not NaN
                return float(v)
        return None
    except Exception:
        return None


def _build_arrays(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """从 bars 构建 numpy 数组。"""
    opens = _np.array([float(b.get("open", 0)) for b in bars], dtype=float)
    highs = _np.array([float(b["high"]) for b in bars], dtype=float)
    lows = _np.array([float(b["low"]) for b in bars], dtype=float)
    closes = _np.array([float(b["close"]) for b in bars], dtype=float)
    volumes = _np.array([float(b.get("volume", 0)) for b in bars], dtype=float)
    return {
        "open": opens,
        "high": highs,
        "low": lows,
        "close": closes,
        "volume": volumes,
    }


def _get_func_inputs(func_name: str) -> list[str]:
    """通过 talib.abstract 检测函数需要的输入参数。"""
    try:
        info = _abstract.Function(func_name).info
        return list(info.get("inputs", []))
    except Exception:
        # 兜底：根据函数名推断
        if func_name in ("OBV", "AD", "ADOSC", "MFI"):
            return ["open", "high", "low", "close", "volume"]
        if func_name in ("AVGPRICE", "MEDPRICE", "TYPPRICE", "WCLPRICE"):
            return ["open", "high", "low", "close"]
        if func_name in ("BETA", "CORREL"):
            return ["close"]
        return ["close"]


def _call_func(func_name: str, arrays: dict[str, Any]) -> Any:
    """调用 talib 函数，自动传入对应输入参数。"""
    fn = getattr(_talib, func_name, None)
    if fn is None:
        return None
    inputs = _get_func_inputs(func_name)
    args = []
    for inp in inputs:
        key = _INPUT_MAP.get(inp, inp)
        if key in arrays:
            args.append(arrays[key])
    if not args:
        return None
    try:
        return fn(*args)
    except Exception:
        return None


def _process_result(func_name: str, result: Any) -> Any:
    """处理函数返回值：多输出 → dict，单输出 → float。"""
    if result is None:
        return None
    # 检查是否为 tuple（多输出）
    if isinstance(result, (tuple, list)):
        names = _MULTI_OUTPUT.get(func_name, [f"out_{i}" for i in range(len(result))])
        out: dict[str, float | None] = {}
        for i, arr in enumerate(result):
            name = names[i] if i < len(names) else f"out_{i}"
            val = _last_valid(arr)
            if val is not None:
                out[name] = val
        return out if out else None
    # 单输出
    return _last_valid(result)


def compute_all_talib(bars: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """遍历所有非 CDL 函数，自动计算，返回 {group: {func_name: value_or_dict}}。

    需要传入原始 bars（包含 open/high/low/close/volume 的 dict 列表）。
    """
    if not _HAS_TALIB or not bars or len(bars) < 5:
        return {}

    try:
        arrays = _build_arrays(bars)
    except Exception as e:
        logger.debug(f"talib_full: 构建数组失败: {e}")
        return {}

    result: dict[str, dict[str, Any]] = {}

    try:
        groups = _talib.get_function_groups()
    except Exception:
        groups = {}

    for group_name, func_names in groups.items():
        if group_name in _EXCLUDE_GROUPS:
            continue
        group_key = GROUP_CN.get(group_name, group_name.lower().replace(" ", "_"))
        group_result: dict[str, Any] = {}

        for fname in func_names:
            # 跳过已在 basic._compute_talib 中手动处理的函数（避免重复）
            if fname in ("SMA", "EMA", "RSI", "MACD", "BBANDS", "ATR",
                         "STOCH", "CCI", "OBV", "STOCHRSI"):
                continue

            raw = _call_func(fname, arrays)
            if raw is None:
                continue
            val = _process_result(fname, raw)
            if val is not None:
                group_result[fname] = val

        if group_result:
            result[group_key] = group_result

    return result


__all__ = ["compute_all_talib", "GROUP_CN"]
