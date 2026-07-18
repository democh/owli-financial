"""agent.context 单元测试：token 估算、注入、折叠、截断、循环检测、压缩、孤儿修复。"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from owli_financial_server.agent.context import (  # noqa: E402
    ContextManager,
    PRIORITY_CRITICAL,
    PRIORITY_DISPOSABLE,
    _args_similarity,
    _estimate_msg_tokens,
    _estimate_tokens,
)


# ── Fake 依赖 ─────────────────────────────────────────────────

class FakeBoard:
    def __init__(self, empty: bool = True) -> None:
        self._empty = empty

    def is_empty(self) -> bool:
        return self._empty

    def snapshot(self, max_chars: int = 1500) -> str:
        return "BOARD-SNAPSHOT"


class FakeSkills:
    def reload(self) -> None:
        pass

    def get_active_instructions(self, user_input: str | None = None) -> str:
        return "SKILLS-TEXT"


class FakeConfig:
    context_token_threshold = 10000
    keep_recent = 4
    guardrails_interval = 5
    tool_fold_window = 2
    tool_result_max_chars = 1000
    max_critical_messages = 2


class FakeAgent:
    def __init__(self, board_empty: bool = True) -> None:
        self.config = FakeConfig()
        self.messages: list[dict] = []
        self._total_tokens = 0
        self.events: list[dict] = []
        self._call_history: list = []
        self._active_groups = {"quant"}
        self._token_warned = False
        self.board = FakeBoard(empty=board_empty)
        self.skills = FakeSkills()

    def _emit(self, ev: dict) -> None:
        self.events.append(ev)


@pytest.fixture()
def agent() -> FakeAgent:
    return FakeAgent()


@pytest.fixture()
def cm(agent) -> ContextManager:
    return ContextManager(agent)


# ── token 估算 ────────────────────────────────────────────────

class TestEstimateTokens:
    def test_str(self):
        assert _estimate_tokens("abcd") == 2
        assert _estimate_tokens("") == 1  # max(1, ...)

    def test_message_list(self):
        msgs = [{"content": "a" * 100}, {"content": "b" * 100}]
        assert _estimate_tokens(msgs) == 100


class TestEstimateMsgTokens:
    def test_content_only(self):
        assert _estimate_msg_tokens({"content": "x" * 200}) == 100

    def test_tool_calls_counted(self):
        msg = {
            "content": "",
            "tool_calls": [{
                "function": {"name": "run_shell", "arguments": '{"command": "' + "c" * 98 + '"}'},
            }],
        }
        # tc_len = len("run_shell")=9 + len(arguments)=113 → (0 + 122) // 2 = 61
        assert _estimate_msg_tokens(msg) == 61

    def test_cache_hit_and_invalidation(self):
        msg = {"content": "x" * 200}
        t1 = _estimate_msg_tokens(msg)
        assert msg["_token_cache"] is not None
        t2 = _estimate_msg_tokens(msg)
        assert t1 == t2
        # 内容变化后缓存失效
        msg["content"] = "y" * 400
        assert _estimate_msg_tokens(msg) == 200

    def test_multimodal_content(self):
        msg = {
            "content": [
                {"type": "text", "text": "x" * 100},
                {"type": "image_url", "url": "data:..."},
            ],
        }
        # (100 + 4000) // 2
        assert _estimate_msg_tokens(msg) == 2050


class TestArgsSimilarity:
    def test_identical(self):
        assert _args_similarity('{"a": 1}', '{"a": 1}') == 1.0

    def test_disjoint(self):
        assert _args_similarity("alpha beta", "gamma delta") == 0.0

    def test_both_empty(self):
        assert _args_similarity("!!!", "???") == 1.0


# ── note_cache_usage ─────────────────────────────────────────

class TestNoteCacheUsage:
    def test_consecutive_misses_warn(self, cm, caplog):
        with caplog.at_level(logging.WARNING):
            for _ in range(3):
                cm.note_cache_usage(cached_tokens=0, prompt_tokens=2000)
        assert "连续 3 次" in caplog.text

    def test_hit_resets_counter(self, cm, caplog):
        cm.note_cache_usage(0, 2000)
        cm.note_cache_usage(0, 2000)
        cm.note_cache_usage(500, 2000)  # 命中，重置
        with caplog.at_level(logging.WARNING):
            cm.note_cache_usage(0, 2000)
            cm.note_cache_usage(0, 2000)
        assert "无缓存命中" not in caplog.text

    def test_small_prompt_not_counted(self, cm):
        cm.note_cache_usage(0, 500)  # prompt 太小不计入
        assert cm._consecutive_cache_misses == 0


# ── mark_user_critical ────────────────────────────────────────

class TestMarkUserCritical:
    def test_marks_latest_user_message(self, cm, agent):
        agent.messages = [
            {"role": "user", "content": "普通问题"},
            {"role": "assistant", "content": "回答"},
            {"role": "user", "content": "请记住以后一定要用 UTF-8"},
        ]
        cm.mark_user_critical(agent.messages[-1]["content"])
        assert agent.messages[-1]["_priority"] == PRIORITY_CRITICAL
        assert "_priority" not in agent.messages[0]

    def test_no_keyword_no_mark(self, cm, agent):
        agent.messages = [{"role": "user", "content": "今天天气如何"}]
        cm.mark_user_critical("今天天气如何")
        assert "_priority" not in agent.messages[0]


# ── inject_system_once ────────────────────────────────────────

class TestInjectSystemOnce:
    def test_deferred_markers_go_to_fields(self, cm, agent):
        cm.inject_system_once("guardrails", "G")
        cm.inject_system_once("skills", "S")
        cm.inject_system_once("board_failures", "B")
        assert cm._current_guardrails == "G"
        assert cm._current_skills == "S"
        assert cm._current_board_failures == "B"
        assert agent.messages == []  # 不进入 messages

    def test_other_marker_replaces_old(self, cm, agent):
        cm.inject_system_once("custom", "v1")
        cm.inject_system_once("custom", "v2")
        marked = [m for m in agent.messages if m.get("_sysmark") == "custom"]
        assert len(marked) == 1
        assert marked[0]["content"] == "v2"


# ── build_llm_messages ────────────────────────────────────────

class TestBuildLlmMessages:
    def test_appends_deferred_in_order(self, cm, agent):
        agent.messages = [{"role": "user", "content": "hi"}]
        cm._current_skills = "S"
        cm._current_guardrails = "G"
        cm._current_board_failures = "B"
        result = cm.build_llm_messages()
        assert [m.get("_sysmark") for m in result[1:]] == ["skills", "guardrails", "board_failures"]

    def test_folded_indices_replaced_on_copy(self, cm, agent):
        long_content = "x" * 500
        agent.messages = [
            {"role": "tool", "name": "get_kline", "content": long_content},
        ]
        cm._folded_indices.add(0)
        result = cm.build_llm_messages()
        assert result[0]["content"].startswith("➤⬜")
        # 原消息不被修改（prefix cache 稳定性）
        assert agent.messages[0]["content"] == long_content


# ── fold_old_tool_results ─────────────────────────────────────

def _make_turn(call_id: str, result: str = "r" * 400) -> list[dict]:
    return [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": call_id, "function": {"name": "t", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": call_id, "name": "t", "content": result},
    ]


class TestFoldOldToolResults:
    def test_marks_old_tool_messages(self, cm, agent):
        # 4 轮工具调用，window=2 → 前 2 轮的 tool 消息被标记
        agent.messages = sum((_make_turn(f"id{i}") for i in range(4)), [])
        cm.fold_old_tool_results()
        assert cm._folded_indices == {1, 3}

    def test_short_history_noop(self, cm, agent):
        agent.messages = sum((_make_turn(f"id{i}") for i in range(2)), [])
        cm.fold_old_tool_results()
        assert cm._folded_indices == set()


# ── truncate_tool_result ──────────────────────────────────────

class TestTruncateToolResult:
    def test_short_result_unchanged(self, cm):
        assert cm.truncate_tool_result("short") == "short"

    def test_non_str_passthrough(self, cm):
        assert cm.truncate_tool_result({"k": 1}) == {"k": 1}  # type: ignore[arg-type]

    def test_long_result_head_tail(self, cm, agent):
        # base 1000，消息少时 adaptive ≈ 1000；head 700 / tail 300
        result = "H" * 800 + "M" * 1200 + "T" * 800
        out = cm.truncate_tool_result(result)
        assert len(out) < len(result)
        assert out.startswith("H" * 100)
        assert "已省略中间" in out
        assert out.endswith("T" * 100)

    def test_zero_limit_passthrough(self, cm, agent):
        agent.config.tool_result_max_chars = 0
        assert cm.truncate_tool_result("x" * 99999) == "x" * 99999


# ── is_looping ────────────────────────────────────────────────

class TestIsLooping:
    def test_no_history(self, cm):
        assert cm.is_looping([("run_shell", "{}")]) == 0

    def test_single_tool_repeat_escalates(self, cm, agent):
        sig = [("run_shell", '{"command": "ls"}')]
        agent._call_history = [sig] * 4
        assert cm.is_looping(sig) == 3
        agent._call_history = [sig] * 3
        assert cm.is_looping(sig) == 2
        agent._call_history = [sig] * 2
        assert cm.is_looping(sig) == 1
        agent._call_history = [sig]
        assert cm.is_looping(sig) == 0

    def test_different_tools_not_looping(self, cm, agent):
        agent._call_history = [[("read_file", "{}")]] * 5
        assert cm.is_looping([("write_file", "{}")]) == 0


# ── _fix_orphaned_tool_calls ──────────────────────────────────

class TestFixOrphanedToolCalls:
    def test_orphan_pair_removed(self):
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "function": {"name": "t", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "b", "content": "孤儿结果"},
        ]
        ContextManager._fix_orphaned_tool_calls(msgs)
        assert msgs == []

    def test_partial_match_keeps_valid_calls(self):
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "function": {"name": "t", "arguments": "{}"}},
                {"id": "b", "function": {"name": "t", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
        ]
        ContextManager._fix_orphaned_tool_calls(msgs)
        assert len(msgs) == 2
        assert [c["id"] for c in msgs[0]["tool_calls"]] == ["a"]

    def test_complete_match_unchanged(self):
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "a", "function": {"name": "t", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
        ]
        ContextManager._fix_orphaned_tool_calls(msgs)
        assert len(msgs) == 2


# ── compress_context ──────────────────────────────────────────

class TestCompressContext:
    def test_too_few_messages(self, cm, agent):
        agent.messages = [{"role": "user", "content": "hi"}]
        result = cm.compress_context()
        assert result["compressed"] is False

    def test_tiered_compression(self, cm, agent):
        agent.board = FakeBoard(empty=False)
        agent.messages = [
            {"role": "system", "content": "SYS"},
            {"role": "user", "content": "请记住这个约束", "_priority": PRIORITY_CRITICAL},
            {"role": "assistant", "content": "旧回复 1", "_priority": PRIORITY_DISPOSABLE},
            {"role": "user", "content": "旧问题 1"},
            {"role": "assistant", "content": "旧回复 2"},
        ] + [{"role": "user", "content": f"recent {i}"} for i in range(4)]

        result = cm.compress_context()
        assert result["compressed"] is True

        contents = [m.get("content", "") for m in agent.messages]
        # CRITICAL 保留、DISPOSABLE 丢弃、摘要与 board 快照注入、recent 保留
        assert "请记住这个约束" in contents
        assert "旧回复 1" not in contents
        assert any("历史操作摘要" in c for c in contents)
        assert "BOARD-SNAPSHOT" in contents
        assert contents[-4:] == [f"recent {i}" for i in range(4)]
        # 压缩重置路由累积组
        assert agent._active_groups == set()
        # 发射压缩事件
        assert any(e["type"] == "context_compressed" for e in agent.events)


# ── _build_structured_summary ─────────────────────────────────

class TestBuildStructuredSummary:
    def test_extracts_skeleton(self, cm):
        msgs = [
            {"role": "user", "content": "分析一下茅台"},
            {"role": "assistant", "content": "", "tool_calls": [{
                "function": {"name": "get_kline", "arguments": '{"symbol": "600519"}'},
            }]},
            {"role": "tool", "name": "get_kline", "content": "ok data"},
            {"role": "assistant", "content": "看多，回踩买入"},
        ]
        summary = cm._build_structured_summary(msgs)
        assert "[用户] 分析一下茅台" in summary
        assert "get_kline(600519)" in summary
        assert "[操作] get_kline → 成功" in summary
        assert "[决策] 看多，回踩买入" in summary

    def test_error_result_marked_failed(self, cm):
        msgs = [{"role": "tool", "name": "run_shell", "content": "Error: command failed"}]
        summary = cm._build_structured_summary(msgs)
        assert "失败" in summary
