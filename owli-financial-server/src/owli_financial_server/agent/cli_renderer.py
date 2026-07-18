"""CLI 事件渲染器：Agent 未提供 on_event 回调时，将事件流打印到终端。

仅在 CLI 模式使用；Web 模式下事件经 WebSocket 转发，不经过本模块。
渲染状态（流式输出换行跟踪）封装在 CliEventRenderer 实例内，
避免污染 Agent 实例属性。
"""
from __future__ import annotations

from typing import Any


def _format_size(size: int) -> str:
    """字节数格式化为人类可读字符串。"""
    if size >= 1024 * 1024:
        return f"{size / 1024 / 1024:.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size} B"


class CliEventRenderer:
    """把 Agent 事件渲染为终端输出（含流式 delta 的换行管理）。"""

    def __init__(self) -> None:
        self._streamed_any: bool = False
        self._cur_kind: str = ""

    def render(self, event: dict[str, Any]) -> None:
        et = event["type"]
        if et == "reasoning_delta":
            self._stream_delta(event, "reasoning", "[reasoning] ")
        elif et == "content_delta":
            self._stream_delta(event, "content", "agent> ")
        elif et == "stream_end":
            if self._streamed_any:
                print()
            self._streamed_any = False
        elif et == "reasoning":
            reasoning = event["content"]
            preview = reasoning if len(reasoning) <= 300 else reasoning[:300] + "..."
            print(f"[reasoning] {preview}")
        elif et == "usage":
            print(f"[usage] prompt={event['prompt_tokens']} completion={event['completion_tokens']} total={event['total_tokens']}")
        elif et == "warning":
            print(f"[warn] {event['content']}")
        elif et == "tool_call":
            print(f"[tool] {event['name']}({event['args']})")
        elif et == "tool_result":
            preview = event.get("preview", event["result"])
            print(f"[result] {preview}")
        elif et == "separator":
            print("-" * 40)
        elif et == "context_compressed":
            before = event.get('before_messages', '?')
            after = event.get('after_messages', '?')
            saved = event.get('saved_tokens', 0)
            has_summary = '摘要' if event.get('has_summary') else '截断'
            print(f"[context] 已压缩: {before}→{after}条消息, 节省~{saved}tokens ({has_summary})")
        elif et == "token_warning":
            pct = event.get('usage_pct', 0)
            print(f"[token] ⚠ 上下文已使用约 {pct}%，可手动压缩")
        elif et == "plan_created":
            steps = event.get("steps", [])
            print(f"[plan] 生成执行计划 ({len(steps)} 步)")
            for i, s in enumerate(steps, 1):
                print(f"  STEP {i}: {s}")
        elif et == "plan_update":
            steps = event.get("steps", [])
            completed = sum(1 for s in steps if s.get("status") == "completed")
            print(f"[plan] 更新进度 ({completed}/{len(steps)} 完成)")
        elif et == "done":
            pass
        elif et == "error":
            print(f"[error] {event['content']}")
        elif et == "file_ready":
            size_str = _format_size(event.get("size", 0))
            print(f"[file] {event.get('filename', '')} ({size_str}) -> {event.get('path', '')}")

    def _stream_delta(self, event: dict[str, Any], kind: str, prefix: str) -> None:
        """流式 delta 输出：类型切换时换行并打印前缀。"""
        if not self._streamed_any or self._cur_kind != kind:
            if self._streamed_any:
                print()
            print(prefix, end="", flush=True)
            self._cur_kind = kind
        print(event["content"], end="", flush=True)
        self._streamed_any = True
