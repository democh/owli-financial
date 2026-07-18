"""战法检测器共享辅助函数。

抽取 8 个战法检测器（longhuitou/laoyatou/vcp/liangzhu/cuphandle/qixing/wyckoff/harmonic）
的重复代码：参数覆盖、量比计算。
"""
from __future__ import annotations

from typing import Any


def _apply_overrides(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """把 **overrides 中合法的数值参数覆盖到 DEFAULTS 副本上。

    规则：仅覆盖 defaults 中已存在的 key，且值必须为 int/float（防注入）。
    """
    cfg = dict(defaults)
    for k, v in overrides.items():
        if k in cfg and isinstance(v, (int, float)):
            cfg[k] = v
    return cfg


def _vol_ratio(vols: list[float], ma_n: int = 5) -> float:
    """最新一根量 / 前 ma_n 根均量（不含最新一根）。

    用于"放量突破"判定：vol_ratio ≥ 1.5 视为放量。
    """
    n = len(vols)
    if n < ma_n + 1:
        return 0.0
    vol_ma = sum(vols[-(ma_n + 1):-1]) / ma_n
    return vols[-1] / vol_ma if vol_ma > 0 else 0.0


__all__ = ["_apply_overrides", "_vol_ratio"]
