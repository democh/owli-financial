"""策略 DSL：YAML 加载 + Pydantic 校验 + 安全表达式求值。

DSL 完全声明式：条件（表达式）+ 划线动作 + LLM 提示片段。
表达式引擎使用 asteval（未装则退化为受限 eval + 白名单）。

外部约定：
    Strategy(name, description, timeframes, inputs, signals[], drawings[], llm)

signals[i] = {when: str, emit: EmitSpec}
drawings[j] = {kind, at, from_structure?, label?, style?}
"""
from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
    _HAS_YAML = True
except Exception:  # pragma: no cover
    yaml = None  # type: ignore
    _HAS_YAML = False

try:  # pragma: no cover
    from pydantic import BaseModel, Field, ValidationError, field_validator
    _HAS_PYD = True
except Exception:  # pragma: no cover
    BaseModel = object  # type: ignore
    Field = lambda *a, **k: None  # type: ignore  # noqa: E731
    ValidationError = Exception  # type: ignore
    _HAS_PYD = False

    def field_validator(*args, **kwargs):  # type: ignore
        def _wrap(fn):
            return fn
        return _wrap

try:  # pragma: no cover
    from asteval import Interpreter as _Interpreter  # type: ignore
    _HAS_ASTEVAL = True
except Exception:  # pragma: no cover
    _Interpreter = None  # type: ignore
    _HAS_ASTEVAL = False

logger = logging.getLogger(__name__)


# ── Pydantic 模型 ──────────────────────────────────────────

class EmitSpec(BaseModel):
    direction: str = "neutral"
    confidence: float = 0.5
    horizon: str = "short"
    rationale_hint: str = ""
    entry: str | float | None = None
    stop_loss: str | float | None = None
    take_profit: list[str | float] | None = None

    if _HAS_PYD:
        @field_validator("direction")  # type: ignore
        @classmethod
        def _check_direction(cls, v: str) -> str:
            if v not in ("long", "short", "neutral", "watch"):
                raise ValueError(f"direction 必须为 long|short|neutral|watch，得到 {v}")
            return v


class SignalRule(BaseModel):
    when: str
    emit: EmitSpec


class DrawingRule(BaseModel):
    kind: str
    at: str | float | None = None
    from_structure: str | None = None  # nearest_swing_low/high, latest_bos, latest_ob, latest_fvg
    to: str | float | None = None
    label: str = ""
    style: dict[str, Any] = {}


class LLMHint(BaseModel):
    system_hint: str = ""
    fields: list[str] = []


class Strategy(BaseModel):
    name: str
    description: str = ""
    timeframes: list[str] = []
    inputs: dict[str, Any] = {}
    signals: list[SignalRule] = []
    drawings: list[DrawingRule] = []
    llm: LLMHint = LLMHint()


# ── 加载 / 校验 ──────────────────────────────────────────

def load_strategy(yaml_text: str) -> Strategy:
    """从 YAML 文本加载策略并校验。"""
    if not _HAS_YAML:
        raise RuntimeError("缺少 pyyaml 依赖，无法解析策略")
    data = yaml.safe_load(yaml_text) or {}
    if not isinstance(data, dict):
        raise ValueError("策略 YAML 顶层必须是映射")
    if _HAS_PYD:
        return Strategy(**data)
    # fallback：简单填充
    return Strategy.construct(**data) if _HAS_PYD else Strategy(**data)  # type: ignore


def load_from_workspace(workspace: str, name: str) -> Strategy:
    """从 workspace/strategies/{name}.yaml 或内置 preset 加载。"""
    p = Path(workspace) / "strategies" / f"{name}.yaml"
    if p.exists():
        return load_strategy(p.read_text(encoding="utf-8"))
    return load_preset(name)


# ── Preset 管理 ──────────────────────────────────────────

def _library_dir() -> Path:
    return Path(__file__).parent / "library"


def list_preset_names() -> list[str]:
    d = _library_dir()
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.yaml"))


def load_preset(name: str) -> Strategy:
    p = _library_dir() / f"{name}.yaml"
    if not p.exists():
        raise FileNotFoundError(f"内置策略 {name} 不存在")
    return load_strategy(p.read_text(encoding="utf-8"))


def ensure_presets_installed(workspace: str) -> list[str]:
    """首次启动把内置 preset 复制到 workspace/strategies/（已存在则跳过）。"""
    target = Path(workspace) / "strategies"
    target.mkdir(parents=True, exist_ok=True)
    installed: list[str] = []
    for src in _library_dir().glob("*.yaml"):
        dst = target / src.name
        if not dst.exists():
            try:
                shutil.copy2(src, dst)
                installed.append(dst.stem)
            except Exception as e:
                logger.warning(f"preset {src.name} 复制失败: {e}")
    return installed


# ── 安全表达式求值 ──────────────────────────────────────────

_ALLOWED_BUILTINS = {"min": min, "max": max, "abs": abs, "round": round, "len": len}


class SafeEvaluator:
    """asteval 优先；未装 asteval 时使用受限 eval + 白名单。"""

    def __init__(self, variables: dict[str, Any]) -> None:
        self.variables = variables
        if _HAS_ASTEVAL:
            self._aeval = _Interpreter(minimal=True, use_numpy=False)
            for k, v in variables.items():
                self._aeval.symtable[k] = v
            for k, v in _ALLOWED_BUILTINS.items():
                self._aeval.symtable[k] = v

    def eval(self, expr: str) -> Any:
        expr = (expr or "").strip()
        if not expr:
            return None
        if _HAS_ASTEVAL:
            result = self._aeval(expr)
            if self._aeval.error:
                msgs = "; ".join(str(e.get_error()[1]) for e in self._aeval.error)
                self._aeval.error = []
                if "NotImplementedError" not in msgs:
                    raise ValueError(f"表达式求值错误: {msgs}")
                # asteval minimal 不支持的语法（如 IfExp 三元表达式）→ 受限 eval 兜底
            else:
                return result
        # 兜底：受限 eval，禁 __
        if "__" in expr or "import" in expr or "open(" in expr or "exec" in expr:
            raise ValueError("表达式包含禁用字符")
        globs = {"__builtins__": _ALLOWED_BUILTINS}
        return eval(expr, globs, dict(self.variables))  # noqa: S307


def build_variables(
    bars: list[dict[str, Any]],
    indicators: dict[str, Any],
    inputs: dict[str, Any],
) -> dict[str, Any]:
    """把 indicators / structure / patterns / inputs 整合成表达式可访问的变量集。"""
    last = bars[-1] if bars else {}
    ma_map: dict[int | str, float | None] = {}
    for k, v in (indicators.get("ma") or {}).items():
        try:
            ma_map[int(k)] = v
        except Exception:
            ma_map[k] = v
    ema_map: dict[int | str, float | None] = {}
    for k, v in (indicators.get("ema") or {}).items():
        try:
            ema_map[int(k)] = v
        except Exception:
            ema_map[k] = v

    # 前一根K线数据
    prev = bars[-2] if len(bars) >= 2 else {}
    # 量比计算
    vol_window = bars[-20:] if len(bars) >= 20 else bars
    vol_ma20 = sum(float(b.get("volume", 0)) for b in vol_window) / max(1, len(vol_window))
    vol_ratio = float(last.get("volume", 0)) / vol_ma20 if vol_ma20 else 1.0

    return {
        "close": float(last.get("close", 0)),
        "open": float(last.get("open", 0)),
        "high": float(last.get("high", 0)),
        "low": float(last.get("low", 0)),
        "volume": float(last.get("volume", 0)),
        "ma": ma_map,
        "ema": ema_map,
        "rsi": indicators.get("rsi"),
        "macd": indicators.get("macd"),
        "boll": indicators.get("boll"),
        "atr": indicators.get("atr"),
        "kdj": indicators.get("kdj"),
        "cci": indicators.get("cci"),
        "obv": indicators.get("obv"),
        "patterns": indicators.get("patterns") or [],
        "structure": indicators.get("structure") or {},
        "mtf": indicators.get("mtf") or {},
        # 前一根K线数据（用于缺口策略、KDJ金叉等需要前后对比的场景）
        "prev_close": float(prev.get("close", 0)),
        "prev_open": float(prev.get("open", 0)),
        "prev_high": float(prev.get("high", 0)),
        "prev_low": float(prev.get("low", 0)),
        "prev_volume": float(prev.get("volume", 0)),
        # 量比
        "vol_ma20": vol_ma20,
        "vol_ratio": vol_ratio,
        # interpret 状态（金叉/死叉/超买超卖等客观判断）
        "interpret": indicators.get("interpret") or {},
        # TA-Lib 全量指标（嵌套 dict 供 DSL 表达式访问）
        "talib": indicators.get("talib_full") or {},
        # 唐奇安通道、布林带宽、RSI 背离
        "donchian": indicators.get("donchian"),
        "bandwidth": indicators.get("bandwidth"),
        "divergence": indicators.get("divergence"),
        # 缠论结构
        "chanlun": indicators.get("chanlun") or {},
        # 趋势线 / 通道
        "trendlines": indicators.get("trendlines") or {},
        # 梅开二度形态
        "meikaierdu": indicators.get("meikaierdu") or {},
        # 战法形态
        "longhuitou": indicators.get("longhuitou") or {},
        "laoyatou": indicators.get("laoyatou") or {},
        "vcp": indicators.get("vcp") or {},
        "liangzhu": indicators.get("liangzhu") or {},
        "cuphandle": indicators.get("cuphandle") or {},
        "qixing": indicators.get("qixing") or {},
        "wyckoff": indicators.get("wyckoff") or {},
        "harmonic": indicators.get("harmonic") or {},
        # inputs 展开为顶级变量（如 ma_fast=20 → ma_fast 可直接引用）
        **{k: v for k, v in (inputs or {}).items() if isinstance(k, str) and k.isidentifier()},
    }


__all__ = [
    "Strategy",
    "EmitSpec",
    "SignalRule",
    "DrawingRule",
    "LLMHint",
    "SafeEvaluator",
    "build_variables",
    "load_strategy",
    "load_from_workspace",
    "list_preset_names",
    "load_preset",
    "ensure_presets_installed",
]

# 保留 os 引用以便扩展环境变量
_ = os
