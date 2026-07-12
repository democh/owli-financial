"""集中管理的运行时消息模板。

这些消息较短且高度动态（含运行时变量），不适合独立 .md 文件，
但仍从代码中抽出统一管理，便于维护和调整措辞。
"""
from __future__ import annotations


# ── 用户交互消息 ─────────────────────────────────────────────────


def user_rejected_msg(tool_name: str) -> str:
    """用户拒绝执行某工具操作时的 system 消息。"""
    return f"用户拒绝了 {tool_name} 操作。请采用替代方案。"


def user_rejected_tool_result(tool_name: str) -> str:
    """用户拒绝执行时的 tool 结果消息。"""
    return f"[用户拒绝执行: {tool_name}，请采用替代方案]"


def user_stop_tool_result(tool_name: str) -> str:
    """用户请求停止时的 tool 结果消息。"""
    return f"[用户请求停止，跳过: {tool_name}]"


def confirmation_timeout_result(tool_name: str) -> str:
    """确认超时时的 tool 结果消息。"""
    return f"[确认超时，跳过: {tool_name}]"


# ── 上下文管理消息 ────────────────────────────────────────────────


def history_summary_msg(summary: str) -> str:
    """压缩后注入历史摘要的 system 消息。"""
    return (
        f"## 历史对话摘要\n\n{summary}\n\n"
        f"（以上为早期对话的压缩摘要，后续为最近消息）"
    )


EMERGENCY_COMPRESS_MSG = "[上下文紧急压缩：仅保留最近消息]"


# ── 循环检测工具结果 ─────────────────────────────────────────────


LOOP_SKIP_RESULT = "操作已在循环检测中跳过，请获取最新页面状态后尝试不同方案"
