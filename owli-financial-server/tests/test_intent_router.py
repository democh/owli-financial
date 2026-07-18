"""intent_router 单元测试：关键词预筛、置信度、LLM 兜底、两阶段编排。"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from owli_financial_server.tool.intent_router import (  # noqa: E402
    ALWAYS_ON_TOOLS,
    TOOL_GROUPS,
    detect_groups,
    detect_groups_with_confidence,
    get_active_tool_names,
    get_group_for_tool,
    llm_detect_groups,
    route_groups,
)


# ── detect_groups ─────────────────────────────────────────────

class TestDetectGroups:
    def test_empty_text(self):
        assert detect_groups("") == set()
        assert detect_groups(None) == set()  # type: ignore[arg-type]

    def test_no_hit(self):
        assert detect_groups("帮我读一下这个文件") == set()

    def test_single_group(self):
        assert detect_groups("分析一下贵州茅台的股票行情") == {"quant"}

    def test_multi_groups(self):
        hit = detect_groups("结合宏观 CPI 数据看这家公司的基本面财报")
        assert hit == {"fundamental", "macro"}

    def test_case_insensitive(self):
        # 英文关键词不区分大小写
        assert "quant" in detect_groups("看下 MACD 指标")
        assert "quant" in detect_groups("run strategy playbook")

    def test_memory_group(self):
        assert detect_groups("记住这个经验，以后用") == {"memory"}

    def test_research_group(self):
        assert "research" in detect_groups("最近有什么研报和机构评级")


# ── get_active_tool_names ─────────────────────────────────────

class TestGetActiveToolNames:
    def test_empty_groups_returns_always_on(self):
        assert get_active_tool_names(set()) == set(ALWAYS_ON_TOOLS)

    def test_union_with_group_tools(self):
        tools = get_active_tool_names({"quant"})
        assert tools >= ALWAYS_ON_TOOLS
        assert "run_strategy" in tools
        assert "get_kline" in tools
        # 未激活组的工具不应出现
        assert "get_financials" not in tools

    def test_unknown_group_ignored(self):
        assert get_active_tool_names({"nonexistent"}) == set(ALWAYS_ON_TOOLS)


# ── get_group_for_tool ────────────────────────────────────────

class TestGetGroupForTool:
    def test_grouped_tool(self):
        assert get_group_for_tool("run_strategy") == "quant"
        assert get_group_for_tool("memory_write") == "memory"

    def test_core_tool_returns_none(self):
        assert get_group_for_tool("read_file") is None

    def test_unknown_tool_returns_none(self):
        assert get_group_for_tool("not_a_tool") is None

    def test_reverse_index_covers_all_group_tools(self):
        for info in TOOL_GROUPS.values():
            for tool in info["tools"]:
                assert get_group_for_tool(tool) is not None


# ── detect_groups_with_confidence ─────────────────────────────

class TestDetectGroupsWithConfidence:
    def test_empty(self):
        assert detect_groups_with_confidence("") == (set(), 0)

    def test_max_hits_counts_per_group(self):
        # "股票/行情/macd/均线" 均为 quant 关键词
        groups, max_hits = detect_groups_with_confidence("股票行情 macd 均线共振")
        assert groups == {"quant"}
        assert max_hits >= 4

    def test_max_hits_is_per_group_not_total(self):
        # 两组各命中 1 个关键词：总数 2 但单组最大为 1
        groups, max_hits = detect_groups_with_confidence("宏观 研报")
        assert groups == {"macro", "research"}
        assert max_hits == 1


# ── llm_detect_groups ─────────────────────────────────────────

def _make_llm(content: str | None) -> Mock:
    llm = Mock()
    llm.chat.return_value = {
        "choices": [{"message": {"content": content}}],
    }
    return llm


class TestLlmDetectGroups:
    def test_valid_json(self):
        llm = _make_llm('{"groups": ["quant", "macro"]}')
        assert llm_detect_groups("xxx", llm) == {"quant", "macro"}

    def test_filters_illegal_groups(self):
        llm = _make_llm('{"groups": ["quant", "ssh", "db", 123]}')
        assert llm_detect_groups("xxx", llm) == {"quant"}

    def test_invalid_json_returns_empty(self):
        llm = _make_llm("not json at all")
        assert llm_detect_groups("xxx", llm) == set()

    def test_empty_content_returns_empty(self):
        assert llm_detect_groups("xxx", _make_llm(None)) == set()
        assert llm_detect_groups("xxx", _make_llm("")) == set()

    def test_groups_not_list_returns_empty(self):
        llm = _make_llm('{"groups": "quant"}')
        assert llm_detect_groups("xxx", llm) == set()

    def test_uses_json_response_format(self):
        llm = _make_llm('{"groups": []}')
        llm_detect_groups("你好", llm)
        _, kwargs = llm.chat.call_args
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["stream"] is False


# ── route_groups ──────────────────────────────────────────────

class TestRouteGroups:
    def test_high_confidence_skips_llm(self):
        # 单组命中 ≥ 阈值（默认 2）时直接返回，不调用 LLM
        llm = _make_llm('{"groups": ["macro"]}')
        result = route_groups("股票行情 macd 均线", llm)
        assert "quant" in result
        llm.chat.assert_not_called()

    def test_disabled_returns_keyword_only(self):
        llm = _make_llm('{"groups": ["quant"]}')
        result = route_groups("帮我看看这个东西", llm, enabled=False)
        assert result == set()
        llm.chat.assert_not_called()

    def test_no_llm_returns_keyword_only(self):
        result = route_groups("看下研报", llm=None)
        assert result == {"research"}

    def test_llm_union_with_keyword(self):
        # 关键词命中 1 个（低置信），LLM 补充另一组
        llm = _make_llm('{"groups": ["macro"]}')
        result = route_groups("帮我看看研报怎么样", llm)
        assert result == {"research", "macro"}

    def test_llm_failure_degrades_to_keyword(self):
        llm = Mock()
        llm.chat.side_effect = RuntimeError("api down")
        result = route_groups("帮我看看研报怎么样", llm)
        assert result == {"research"}

    def test_llm_timeout_degrades_to_keyword(self):
        import time

        llm = Mock()

        def _slow(*a, **k):
            time.sleep(2)
            return {"choices": [{"message": {"content": '{"groups": ["macro"]}'}}]}

        llm.chat.side_effect = _slow
        result = route_groups("帮我看看研报怎么样", llm, timeout=0.2)
        # 超时后降级为关键词结果
        assert result == {"research"}
