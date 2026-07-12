"""提示词模块：从 md/ 子目录加载 Markdown 模板并构建提示词。"""
from .builder import (
    _load_md,
    build_system_prompt,
    build_tools_overview,
    build_group_guides,
    build_multi_turn_guardrails,
    build_intent_prompt,
    # 上下文管理 prompt
    build_summarize_prompt,
    # 运行时消息模板
    build_loop_warning_msg,
)
from . import messages

__all__ = [
    "_load_md",
    "build_system_prompt",
    "build_tools_overview",
    "build_group_guides",
    "build_multi_turn_guardrails",
    "build_intent_prompt",
    # 上下文管理
    "build_summarize_prompt",
    # 运行时消息
    "build_loop_warning_msg",
]
