"""策略 DSL 与规则引擎包。

分层：
- dsl        ：YAML 加载 + Pydantic 校验 + asteval 安全表达式引擎
- engine     ：策略执行入口（run(symbol, period, name, params)），产出 facts/drawings/signal
- playbooks  ：预置划线剧本（SMC / 关键位 / 趋势 / 斐波）
- library    ：内置 6 套 preset yaml（在包目录 library/*.yaml）

外部使用：
    from ..strategies import run, list_preset_names, load_preset
"""
from .engine import run, load_and_run
from .dsl import (
    Strategy,
    load_strategy,
    load_from_workspace,
    list_preset_names,
    load_preset,
    ensure_presets_installed,
)
from .playbooks import apply_playbook, list_playbooks

__all__ = [
    "run",
    "load_and_run",
    "Strategy",
    "load_strategy",
    "load_from_workspace",
    "list_preset_names",
    "load_preset",
    "ensure_presets_installed",
    "apply_playbook",
    "list_playbooks",
]
