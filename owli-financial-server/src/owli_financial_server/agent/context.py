"""Agent 上下文管理器。

负责 LLM 对话的消息组装、Token 预算控制、上下文压缩、guardrails/skills 注入等。

核心设计：
- Prefix Cache 优化：guardrails/skills/board_failures 维护在独立字段中，
  在 build_llm_messages() 时追加到末尾，不破坏 messages 前缀稳定性。
- 分层压缩策略：CRITICAL 永不压缩，DISPOSABLE 优先丢弃，NORMAL 通过摘要压缩。
- 滑动窗口循环检测：渐进式干预（Level 0-3），成本感知。
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any

from ..prompts import build_multi_turn_guardrails, build_summarize_prompt
from ..prompts.messages import history_summary_msg

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

_CHARS_PER_TOKEN = 2

# 分层优先级（数值越小越重要）
PRIORITY_CRITICAL = 0
PRIORITY_HIGH = 1
PRIORITY_NORMAL = 2
PRIORITY_DISPOSABLE = 3

# 用户约束声明关键词
_CRITICAL_KEYWORDS = (
    "记住", "一定要", "不要", "永远", "必须", "禁止",
    "不允许", "不可以", "remember", "always", "never", "must", "important",
)

# 实体提取停用词
_ENTITY_STOPWORDS = frozenset({
    "True", "OpenAI", "None", "HTML", "TODO", "URL", "Firefox", "Session",
    "Windows", "Agent", "Ubuntu", "Debian", "Redis", "Safari", "README",
    "Docker", "Config", "ASCII", "MacOS", "Logger", "JSON", "HTTPS", "Null",
    "UX", "MySQL", "SQL", "WebSocket", "Python", "Chrome", "Debug", "Linux",
    "UTF", "CSV", "Node", "False", "Warning", "CSS", "FIXME", "GitLab",
    "BUG", "API", "HTTP", "Info", "Error", "GitHub", "OK", "UI", "NOTE",
})

# 折叠标记
_FOLD_MARKER = "➤⬜"
_FOLD_KEEP_CHARS = 300

EMERGENCY_COMPRESS_MSG = "[上下文紧急压缩：仅保留最近消息]"


# ---------------------------------------------------------------------------
# 模块级函数
# ---------------------------------------------------------------------------

def _estimate_tokens(text: str | list) -> int:
    """基于字符数的粗略 token 估算。

    支持 str 和 list[dict] 两种输入。当传入 messages 列表时，序列化所有
    消息内容后估算。中文/JSON 混合内容约 2 字符/token（比纯英文更保守），
    宁可高估也不要低估，避免触发 400 错误。
    """
    if isinstance(text, list):
        return sum(max(1, len(str(m.get("content", ""))) // _CHARS_PER_TOKEN) for m in text)
    return max(1, len(text) // _CHARS_PER_TOKEN)


def _estimate_msg_tokens(msg: dict) -> int:
    """带缓存的单条消息 token 估算（P11）。

    在消息内部写入 ``_token_cache = (特征, tokens)``，下次命中相同特征时直接返回。
    特征 = (content 字符数, tool_calls 字符数)，任一变化即失效。
    ``_token_cache`` 以 ``_`` 开头，LLMClient._sanitize_messages 会自动剥离，不会透传给 API。
    """
    content = msg.get("content", "")
    if not isinstance(content, str):
        if isinstance(content, list):
            # 多模态 content：文本部分累加 + 图片固定 4000
            content_len = 0
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    content_len += len(part.get("text", ""))
                elif isinstance(part, dict) and part.get("type") == "image_url":
                    content_len += 4000
            content = ""
        else:
            content = str(content)
            content_len = len(content)
    else:
        content_len = len(content)

    tc_len = 0
    tc = msg.get("tool_calls")
    if tc:
        for call in tc:
            fn = call.get("function", {})
            tc_len += len(fn.get("name", "")) + len(fn.get("arguments", ""))

    sig = (content_len, tc_len)
    cached = msg.get("_token_cache")
    if cached and cached[0] == sig:
        return cached[1]

    tokens = max(1, (content_len + tc_len) // _CHARS_PER_TOKEN)
    msg["_token_cache"] = (sig, tokens)
    return tokens


def _args_similarity(a: str, b: str) -> float:
    """计算两个工具参数字符串的相似度（0-1）。

    使用 token 集合的 Jaccard 相似度，相比字符级 SequenceMatcher
    能更好地区分结构相似但语义不同的参数（如不同 shell 命令共用 JSON 键名）。
    """
    a_tokens = set(re.findall(r"\w+", a.lower()))
    b_tokens = set(re.findall(r"\w+", b.lower()))
    if not a_tokens and not b_tokens:
        return 1.0
    intersection = a_tokens & b_tokens
    union = a_tokens | b_tokens
    return len(intersection) / len(union) if union else 0.0


# ---------------------------------------------------------------------------
# ContextManager
# ---------------------------------------------------------------------------

class ContextManager:
    """Agent 上下文管理器：消息组装、Token 预算、压缩、guardrails/skills 注入。"""

    _WARNING_RATIO = 0.7
    _SUMMARY_MAX_CHARS = 2000

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self._last_orphan_check_len: int = -1
        self._folded_indices: set[int] = set()
        self._current_guardrails: str = ""
        self._current_skills: str = ""
        self._current_board_failures: str = ""
        self._consecutive_cache_misses: int = 0

    # ------------------------------------------------------------------
    # Token 追踪
    # ------------------------------------------------------------------

    def track_usage(self, resp: dict) -> None:
        """从 LLM 响应中提取 token 用量并累加到累计值。"""
        usage = resp.get("usage") or {}
        self._agent._total_tokens += usage.get("total_tokens", 0)

    def maybe_warn_token_usage(self) -> None:
        """Token 用量达到预警阈值时发射警告事件，提醒用户可手动压缩。"""
        a = self._agent
        threshold = a.config.context_token_threshold
        if threshold <= 0:
            return
        ratio = a._total_tokens / threshold
        if ratio < self._WARNING_RATIO:
            return
        if getattr(a, "_token_warned", False):
            return
        a._token_warned = True
        pct = int(ratio * 100)
        a._emit({
            "type": "token_warning",
            "total_tokens": a._total_tokens,
            "threshold": threshold,
            "usage_pct": pct,
            "message": f"上下文已使用约 {pct}%，可点击顶栏压缩按钮主动释放空间",
        })

    # ------------------------------------------------------------------
    # 用户消息标记
    # ------------------------------------------------------------------

    def mark_user_critical(self, user_message: str) -> None:
        """检测用户消息是否包含约束声明关键词，是则标记为 CRITICAL。

        在 Agent.run() 添加用户消息后调用，确保重要约束不被压缩丢弃。
        """
        a = self._agent
        lower = user_message.lower()
        if not any(kw in lower for kw in _CRITICAL_KEYWORDS):
            return
        # 找到最近的 user 消息并标记
        for i in range(len(a.messages) - 1, -1, -1):
            if a.messages[i].get("role") == "user":
                a.messages[i]["_priority"] = PRIORITY_CRITICAL
                break

    # ------------------------------------------------------------------
    # Guardrails / Skills / System 注入
    # ------------------------------------------------------------------

    def inject_guardrails(self, iteration: int) -> None:
        """每隔 N 轮迭代更新 guardrails 内容，确保约束持续生效。

        Prefix Cache 优化：Guardrails 内容维护在独立字段 ``_current_guardrails`` 中，
        不插入 messages 数组，不会破坏前缀稳定性。
        首次调用时设定一次，之后仅在到期时刷新内容。
        """
        a = self._agent
        interval = a.config.guardrails_interval
        if iteration == 0 or (iteration > 0 and iteration % interval == 0):
            mode = getattr(a.config, "mode", "work")
            guardrails = build_multi_turn_guardrails()
            if guardrails:
                self._current_guardrails = guardrails

    def inject_skills(self, user_input: str | None = None) -> None:
        """注入已启用技能的指令到对话中。

        Prefix Cache 优化：技能内容维护在独立字段 ``_current_skills`` 中，
        不插入 messages 数组。每次调用重新加载技能文件，支持热更新。

        懒加载优化：传入 user_input 时，仅注入 trigger 匹配的技能完整指令，
        未匹配的技能仅注入一行摘要，大幅减少 token 消耗。
        """
        a = self._agent
        a.skills.reload()
        instructions = a.skills.get_active_instructions(user_input=user_input)
        self._current_skills = instructions or ""

    def inject_system_once(
        self, marker: str, content: str, priority: int = PRIORITY_NORMAL,
    ) -> None:
        """注入带标记的 system 消息。

        Prefix Cache 优化：guardrails/skills/board_failures 三类标记不再插入 messages
        数组，而是维护在独立字段中，在 build_llm_messages() 时追加到末尾。
        其他标记仍按原逻辑处理（删旧追新）。
        """
        if marker == "guardrails":
            self._current_guardrails = content
            return
        if marker == "skills":
            self._current_skills = content
            return
        if marker == "board_failures":
            self._current_board_failures = content
            return

        # 其他标记：删旧追新
        a = self._agent
        m = {
            "role": "system",
            "content": content,
            "_sysmark": marker,
            "_priority": priority,
        }
        # 删除同标记的旧消息
        a.messages = [
            msg for msg in a.messages
            if not (msg.get("role") == "system" and msg.get("_sysmark") == marker)
        ]
        a.messages.append(m)

    # ------------------------------------------------------------------
    # 折叠旧 tool 结果
    # ------------------------------------------------------------------

    def fold_old_tool_results(self) -> None:
        """仅最近 N 轮保留完整 tool 结果，更早的记录为"待折叠"。

        Prefix Cache 优化：不再原地修改 tool 消息 content，而是将需要折叠的索引
        记录到 ``_folded_indices`` 中。在 build_llm_messages() 组装时才做替换，
        保持 self.messages 的前缀不变，最大化 LLM prefix cache 命中率。
        """
        a = self._agent
        window = getattr(a.config, "tool_fold_window", 3)
        if window <= 0:
            return

        msgs = a.messages
        if len(msgs) <= window * 2:
            return

        # 找到最近 window 轮的 tool 消息边界
        turn_indices: list[int] = []
        for i, m in enumerate(msgs):
            if m.get("role") == "assistant" and m.get("tool_calls"):
                turn_indices.append(i)

        if len(turn_indices) <= window:
            return

        keep_from = turn_indices[-window]

        for i in range(len(msgs)):
            if i >= keep_from:
                break
            m = msgs[i]
            if m.get("role") != "tool":
                continue
            content = m.get("content", "")
            if not isinstance(content, str) or not content:
                continue
            if content.startswith(_FOLD_MARKER):
                continue
            # 记录需要折叠的索引
            self._folded_indices.add(i)

    # ------------------------------------------------------------------
    # 构建 LLM 消息
    # ------------------------------------------------------------------

    def build_llm_messages(self) -> list[dict[str, Any]]:
        """组装发送给 LLM 的最终 messages 列表（不修改 self._agent.messages）。

        Prefix Cache 优化策略：
        1. 原样复制 messages（frozen prefix 不变）
        2. 对 _folded_indices 中的 tool 消息做 content 替换（仅在副本上）
        3. 在末尾追加 guardrails/skills/board_failures（如有）

        这样 messages[0..N] 的前缀在多次 iteration 之间保持一致，
        LLM 提供商的 prefix cache 可以命中，显著降低 prompt token 成本。
        """
        a = self._agent
        result: list[dict[str, Any]] = []

        for i, msg in enumerate(a.messages):
            if i in self._folded_indices:
                # 创建折叠副本
                folded_msg = dict(msg)
                content = msg.get("content", "")
                if isinstance(content, str) and len(content) > _FOLD_KEEP_CHARS:
                    name = msg.get("name", "")
                    folded_msg["content"] = (
                        f"{_FOLD_MARKER} 早期结果已折叠] {name}..."
                        + content[:_FOLD_KEEP_CHARS] + "..."
                    )
                else:
                    folded_msg["content"] = content
                result.append(folded_msg)
            else:
                result.append(dict(msg))

        # 追加 guardrails / skills / board_failures（如有）
        if self._current_skills:
            result.append({
                "role": "system",
                "content": self._current_skills,
                "_sysmark": "skills",
            })
        if self._current_guardrails:
            result.append({
                "role": "system",
                "content": self._current_guardrails,
                "_sysmark": "guardrails",
            })
        if self._current_board_failures:
            result.append({
                "role": "system",
                "content": self._current_board_failures,
                "_sysmark": "board_failures",
            })

        return result

    # ------------------------------------------------------------------
    # 预检
    # ------------------------------------------------------------------

    def preflight_check(self) -> None:
        """LLM 调用前的 token 预检和消息合规性检查。

        P10 优化：orphan 扫描是 O(n²) 级别，长对话每 turn 都跑一次开销大。
        改为增量：仅当 messages 数量发生变化时才做扫描；长度不变说明消息集合稳定，
        且上一轮已被扫过一次，无需重复。压缩后由压缩逻辑显式重置计数器。
        """
        a = self._agent
        estimated = sum(_estimate_msg_tokens(m) for m in a.messages)
        safe_limit = int(a.config.context_token_threshold * 0.7)

        if estimated >= safe_limit:
            logging.getLogger(__name__).info(
                f"Preflight: 估算 {estimated} tokens >= 安全阈值 {safe_limit}，强制压缩"
            )
            self.compress_context(force=True)

        # 增量 orphan 扫描
        cur_len = len(a.messages)
        if cur_len != self._last_orphan_check_len:
            self._fix_orphaned_tool_calls(a.messages)
            self._last_orphan_check_len = len(a.messages)

    def maybe_compress(self) -> None:
        """P8: 收敛压缩链路 —— 保留兼容 API 但改为委托 preflight_check。

        原实现基于 ``_total_tokens`` 计数决策，与 preflight_check 基于消息文本估算
        的路径存在双通道分裂（可能一路已压缩、另一路仍旧继续触发）。现在统一走
        preflight_check：它使用带缓存的 ``_estimate_msg_tokens`` 汇总，并且在超限时
        触发同一份 compress_context(force=True)。
        agent.py 的调用点保留即可，不再会产生重复压缩。
        """
        self.preflight_check()

    # ------------------------------------------------------------------
    # 上下文压缩
    # ------------------------------------------------------------------

    def compress_context(self, force: bool = False) -> dict:
        """主动压缩上下文（可由前端手动触发）。

        分层压缩策略（Tiered Context）：
        1. CRITICAL 永不压缩（用户约束/TurnBoard 快照）
        2. DISPOSABLE 优先丢弃（早期 guardrails/skills 注入）
        3. NORMAL 通过 LLM 摘要压缩
        4. HIGH 和 CRITICAL 保留不动
        5. 压缩后注入 TurnBoard.snapshot() 作为抗压缩锚点
        """
        a = self._agent
        keep = a.config.keep_recent

        if len(a.messages) <= keep + 1:
            return {"compressed": False, "reason": "消息数不足，无需压缩"}

        # 分离 system / middle / recent
        system = [m for m in a.messages if m.get("role") == "system" and m.get("_sysmark") is None]
        before_count = len(a.messages)
        before_tokens = a._total_tokens

        # 取出可压缩的中间消息（保留 system[0] 和最近 keep 条）
        all_msgs = a.messages
        # 找到非 system 的消息边界
        non_system_start = 0
        for i, m in enumerate(all_msgs):
            if m.get("role") != "system":
                non_system_start = i
                break

        recent_start = max(non_system_start, len(all_msgs) - keep)
        middle = all_msgs[non_system_start:recent_start]
        recent = all_msgs[recent_start:]

        # 分离 CRITICAL 和 DISPOSABLE
        critical_msgs = []
        compressible = []
        demoted = []
        max_critical = getattr(a.config, "max_critical_messages", 8)

        for m in middle:
            prio = m.get("_priority", PRIORITY_NORMAL)
            if prio == PRIORITY_CRITICAL:
                if len(critical_msgs) < max_critical:
                    critical_msgs.append(m)
                else:
                    demoted.append(m)
            elif prio == PRIORITY_DISPOSABLE:
                continue  # 丢弃
            elif prio == PRIORITY_HIGH:
                critical_msgs.append(m)  # HIGH 保留
            else:
                compressible.append(m)

        compressible.extend(demoted)

        # 生成结构化摘要
        summary = ""
        if compressible:
            summary = self._build_structured_summary(compressible)

        # 注入 TurnBoard 快照作为抗压缩锚点
        snapshot = ""
        if hasattr(a, "board") and not a.board.is_empty():
            snapshot = a.board.snapshot(max_chars=1500)

        # 重组消息
        a.messages = list(system) + critical_msgs
        if summary:
            a.messages.append({
                "role": "system",
                "content": history_summary_msg(summary),
            })
        if snapshot:
            a.messages.append({
                "role": "system",
                "content": snapshot,
                "_sysmark": "board_snapshot",
                "_priority": PRIORITY_HIGH,
            })
        a.messages.extend(recent)

        after_count = len(a.messages)
        saved_tokens = before_tokens - a._total_tokens

        # 重置状态
        a._token_warned = False
        if hasattr(a, "_call_history"):
            a._call_history.clear()
        if hasattr(a, "_active_groups"):
            a._active_groups.clear()
        self._folded_indices.clear()
        self._last_orphan_check_len = -1

        result = {
            "compressed": True,
            "before_messages": before_count,
            "after_messages": after_count,
            "before_tokens": before_tokens,
            "after_tokens": a._total_tokens,
            "saved_tokens": max(0, saved_tokens),
            "has_summary": bool(summary),
        }

        a._emit({"type": "context_compressed", **result})
        return result

    def emergency_compress(self) -> dict:
        """紧急压缩：当 LLM 返回 400 上下文超长时调用。"""
        _log = logging.getLogger(__name__)
        a = self._agent

        # 先尝试正常压缩
        self.compress_context(force=True)

        total_chars = sum(len(m.get("content", "") or "") for m in a.messages)
        estimated_tokens = total_chars // _CHARS_PER_TOKEN
        safe_limit = int(a.config.context_token_threshold * 0.7)

        if estimated_tokens <= safe_limit:
            _log.info(f"Emergency compress: {estimated_tokens} tokens, OK")
            return {"emergency": True, "tokens_after": estimated_tokens}

        # 仍超限：截断长消息
        _MAX_MSG_LEN = 500
        truncated = 0
        for msg in a.messages:
            content = msg.get("content", "")
            if not content:
                continue
            if isinstance(content, str) and len(content) > _MAX_MSG_LEN:
                role = msg.get("role", "")
                if role == "system":
                    continue  # 不截断 system
                msg["content"] = content[:_MAX_MSG_LEN] + "... [紧急截断]"
                truncated += 1

        if truncated:
            _log.info(f"Emergency compress: 截断 {truncated} 条长消息")

        # 如果仍超限，只保留 system + 最近几条
        total_chars = sum(len(m.get("content", "") or "") for m in a.messages)
        estimated_tokens = total_chars // _CHARS_PER_TOKEN

        if estimated_tokens > safe_limit:
            # 保留 system 消息和最近 3 条
            system_msgs = [m for m in a.messages if m.get("role") == "system"]
            recent_msgs = [m for m in a.messages if m.get("role") != "system"][-3:]
            a.messages = system_msgs + recent_msgs
            _log.info(
                f"Emergency compress: 只保留 {len(a.messages)} 条消息, "
                f"~{estimated_tokens} tokens"
            )
            a.messages.append({
                "role": "system",
                "content": EMERGENCY_COMPRESS_MSG,
            })

        self._folded_indices.clear()
        self._last_orphan_check_len = -1

        total_chars = sum(len(m.get("content", "") or "") for m in a.messages)
        estimated_tokens = total_chars // _CHARS_PER_TOKEN

        return {
            "emergency": True,
            "tokens_after": estimated_tokens,
            "type": "context_compressed",
            "compressed": True,
        }

    # ------------------------------------------------------------------
    # 工具结果截断
    # ------------------------------------------------------------------

    def truncate_tool_result(self, result: str) -> str:
        """工具结果入栈前按上限截断：超长保留头尾并标注，避免单条结果撑爆上下文。

        自适应截断：随着对话变长（messages 数量增多），自动降低单条 tool result
        的保留上限，避免后期 token 消耗过快。
        保留头部 70%、尾部 30%（尾部常含结论/汇总行），中间省略并注明省略字符数。
        """
        if not isinstance(result, str):
            return result
        base_limit = getattr(self._agent.config, "tool_result_max_chars", 6000)
        if base_limit <= 0:
            return result
        msg_count = len(self._agent.messages)
        # 消息越多，限制越紧（每 10 条消息降 500 字符，最低不低于 base_limit 的 1/3）
        adaptive_limit = max(base_limit // 3, base_limit - (msg_count // 10) * 500)
        if len(result) <= adaptive_limit:
            return result

        head_len = int(adaptive_limit * 0.7)
        tail_len = adaptive_limit - head_len
        head = result[:head_len]
        tail = result[-tail_len:]
        omitted = len(result) - adaptive_limit
        return (
            head
            + f"\n\n... [工具结果过长，已省略中间 {omitted} 字符，如需完整内容请缩小查询范围重试] ...\n\n"
            + tail
        )

    # ------------------------------------------------------------------
    # 循环检测
    # ------------------------------------------------------------------

    def is_looping(
        self, current: list[tuple[str, str]], turn_tokens: int = 0,
    ) -> int:
        """滑动窗口循环检测，返回循环级别 0-3。

        成本感知：当本轮累计 token 消耗超过阈值的 30% 时，降低检测阈值。
        渐进干预：
          Level 0: 正常执行
          Level 1: 注入提示（match_count >= threshold - 1 且 > 0）
            → 不跳过执行，但追加 system 消息提醒模型尝试不同策略
          Level 2: 跳过 + 恢复 schema（match_count >= threshold）
            → 当前行为，但不恢复全量 schema，仅追加核心工具
          Level 3: 强制终止（match_count >= threshold + 1）
            → 直接走 _force_final_summary 路径

        宽松检测（只比较工具名、忽略参数）适用于：
        1. 浏览器操作；
        2. 单一工具名的重复调用（如 db_query 反复换 SQL 写法重试）。
        其他多工具组合仍使用严格检测（比较工具名+参数）。
        """
        history = self._agent._call_history
        if not history:
            return 0

        # 提取当前工具名集合
        current_tools = set(name for name, _ in current)

        # 判断是否浏览器操作或单一工具重复
        is_browser_op = any("browser" in name for name, _ in current)
        is_single_tool_repeat = len(current_tools) <= 1

        # 生成当前调用签名
        if is_browser_op or is_single_tool_repeat:
            # 宽松模式：只比较工具名
            current_sig = tuple(sorted(current_tools))
        else:
            # 严格模式：比较工具名 + 参数相似度
            current_sig = tuple(sorted((name, args) for name, args in current))

        # 与历史比较
        match_count = 0
        for h in history:
            h_tools = set(name for name, _ in h)
            if is_browser_op or is_single_tool_repeat:
                h_sig = tuple(sorted(h_tools))
                if h_sig == current_sig:
                    match_count += 1
            else:
                # 严格模式：工具名集合相同 + 参数相似度 > 0.6
                if h_tools != current_tools:
                    continue
                current_args = [args for _, args in current]
                h_args = [args for _, args in h]
                if len(current_args) != len(h_args):
                    continue
                all_similar = all(
                    _args_similarity(ca, ha) > 0.6
                    for ca, ha in zip(current_args, h_args)
                )
                if all_similar:
                    match_count += 1

        # 基础阈值
        base_threshold = 3
        token_threshold = self._agent.config.context_token_threshold
        if turn_tokens > 0 and token_threshold > 0:
            if turn_tokens > token_threshold * 0.3:
                base_threshold = max(2, base_threshold - 1)

        threshold = base_threshold

        if match_count >= threshold + 1:
            return 3
        if match_count >= threshold:
            return 2
        if match_count >= threshold - 1 and match_count > 0:
            return 1
        return 0

    # ------------------------------------------------------------------
    # 静态辅助方法
    # ------------------------------------------------------------------

    @staticmethod
    def _fix_orphaned_tool_calls(messages: list[dict]) -> None:
        """原地修复消息列表中的孤立 tool_calls 和错误消息顺序。

        规则：
        1. assistant(tool_calls) 后必须紧跟对应的 tool 消息
        2. 没有对应 tool 结果 → 删除 tool_calls 字段或整条消息
        3. 孤立的 tool 消息（前面没有对应 assistant）→ 删除
        4. 非 tool 消息夹在 assistant(tool_calls) 和 tool 结果之间 → 移到后面
        """
        i = 0
        while i < len(messages):
            msg = messages[i]
            tc = msg.get("tool_calls")
            if tc:
                expected_ids = {c.get("id", "") for c in tc}
                # 找紧随的 tool 消息
                j = i + 1
                while j < len(messages) and messages[j].get("role") != "tool":
                    j += 1

                if j < len(messages):
                    # 收集连续的 tool 消息
                    tool_msgs = []
                    k = j
                    while k < len(messages) and messages[k].get("role") == "tool":
                        tool_msgs.append(messages[k])
                        k += 1

                    available_tool_ids = {m.get("tool_call_id", "") for m in tool_msgs}

                    # 检查所有期望的 tool_call_id 是否都有对应结果
                    if expected_ids == available_tool_ids or expected_ids.issubset(available_tool_ids):
                        # 完整匹配：检查是否有非 tool 消息夹在中间
                        if j > i + 1:
                            # 有非 tool 消息夹在中间，需要重排
                            displaced = messages[i + 1:j]
                            messages[i + 1:j] = []
                            # 将 displaced 消息插入到 tool 消息之后
                            messages[k - (j - i - 1):k - (j - i - 1)] = displaced
                        i = k
                        continue

                # 不完整：删除孤立的 tool_calls
                parent_tool_call_ids = set()
                for m in tool_msgs if j < len(messages) else []:
                    parent_tool_call_ids.add(m.get("tool_call_id", ""))

                to_remove_indices = set()
                valid_calls = [c for c in tc if c.get("id", "") in parent_tool_call_ids]
                if valid_calls:
                    msg["tool_calls"] = valid_calls
                else:
                    to_remove_indices.add(i)

                # 删除孤立的 tool 消息
                if j < len(messages):
                    for k in range(j, len(messages)):
                        if messages[k].get("role") == "tool":
                            tool_call_id = messages[k].get("tool_call_id", "")
                            if tool_call_id not in expected_ids:
                                to_remove_indices.add(k)
                        else:
                            break

                for idx in sorted(to_remove_indices, reverse=True):
                    messages.pop(idx)

            i += 1

    @staticmethod
    def _extract_arg_hint(args_str: str) -> str:
        """从 tool_calls 的 arguments JSON 中提取关键提示（如文件路径）。"""
        try:
            args = json.loads(args_str) if args_str else {}
        except (json.JSONDecodeError, TypeError):
            return ""
        hints = []
        for key in ("path", "file_path", "file", "command", "query", "url", "symbol"):
            val = args.get(key, "")
            if val:
                hints.append(str(val)[:100])
        return ", ".join(hints)

    @staticmethod
    def _extract_message_text(msg: dict) -> str:
        """从消息中提取纯文本内容（处理多模态 content 格式 + tool_calls）。"""
        content = msg.get("content", "")
        if isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(part.get("text", ""))
            return " ".join(parts)
        if isinstance(content, str):
            return content
        return ""

    @staticmethod
    def _judge_tool_result(content: str) -> tuple[bool, str]:
        """判断 tool 消息的执行结果：(success, hint_text)。"""
        if not content:
            return True, ""
        text = content.lower() if isinstance(content, str) else str(content).lower()
        if "error" in text or "traceback" in text or "failed" in text or "exception" in text:
            return False, content[:80] if isinstance(content, str) else str(content)[:80]
        return True, ""

    @staticmethod
    def _truncate_messages_summary(old_messages: list[dict]) -> str:
        """LLM 摘要失败时的 fallback：截断保留每条消息的关键部分。"""
        parts = []
        for m in old_messages:
            role = m.get("role", "")
            content = m.get("content", "")
            if isinstance(content, str) and content:
                parts.append(f"[{role}] {content[:150]}...")
        return "\n".join(parts)[:ContextManager._SUMMARY_MAX_CHARS]

    def _build_structured_summary(self, old_messages: list[dict]) -> str:
        """确定性结构化提取：从可压缩消息中提取关键事实骨架。

        零 LLM 调用，纯规则提取，保留因果链骨架：
        - user 消息：保留前 200 字符（用户意图不可丢）
        - assistant（纯文本）：保留前 100 字符，标记为 [决策]
        - assistant（tool_calls）：提取工具名 + 参数摘要
        - tool 消息：tool_name + success/fail + 关键提示
        """
        entries = []
        for m in old_messages:
            role = m.get("role", "")
            content = m.get("content", "")
            if not content:
                content = ""
            if isinstance(content, list):
                text = self._extract_message_text(m)
            elif isinstance(content, str):
                text = content
            else:
                text = str(content)
            text = text.strip()

            if role == "user":
                entries.append(f"- [用户] {text[:200]}")
            elif role == "assistant":
                tool_calls = m.get("tool_calls")
                if tool_calls:
                    names = []
                    for tc in tool_calls:
                        fn = tc.get("function", {})
                        name = fn.get("name", "?")
                        args_str = fn.get("arguments", "")
                        arg_hint = self._extract_arg_hint(args_str)
                        if arg_hint:
                            names.append(f"{name}({arg_hint})")
                        else:
                            names.append(name)
                    call_summary = ", ".join(names)
                    entries.append(f"- [调用] {call_summary[:150]}")
                elif text:
                    entries.append(f"- [决策] {text[:100]}")
            elif role == "tool":
                success, hint = self._judge_tool_result(text)
                status = "成功" if success else "失败"
                name = m.get("name", "")
                result = f"- [操作] {name} → {status}"
                if hint:
                    result += f" | {hint[:80]}"
                entries.append(result)

        if not entries:
            return ""

        summary = "## 历史操作摘要（结构化提取）\n\n" + "\n".join(entries)
        if len(summary) > self._SUMMARY_MAX_CHARS:
            # 保留前 N-3 条 + 最后 3 条
            n = len(entries)
            keep = max(3, n - 3)
            head = entries[:keep]
            tail = entries[-3:] if n > 3 else []
            summary = "## 历史操作摘要（结构化提取）\n\n" + "\n".join(head + tail)
            if len(summary) > self._SUMMARY_MAX_CHARS:
                summary = summary[:self._SUMMARY_MAX_CHARS]
        return summary

    def _summarize_old_messages(self, old_messages: list[dict]) -> str:
        """[DEPRECATED] 对旧消息调用 LLM 生成摘要。

        已被 _build_structured_summary() 替代。保留此方法仅为向后兼容。
        新代码请勿调用此方法。
        """
        return self._build_structured_summary(old_messages)


# ---------------------------------------------------------------------------
# ContextBuilder（自动上下文发现，大部分已移除）
# ---------------------------------------------------------------------------

class ContextBuilder:
    """自动上下文发现器（模仿 Cursor 的 Auto-Context）。

    大部分功能已随 intelligence/git_ops 模块移除，保留接口兼容性。
    """

    _DIFF_KEYWORDS = frozenset({
        "diff", "变更", "改了", "修改", "改动", "changed", "modified",
        "最近改", "刚才改", "上一次",
    })

    def __init__(self, workspace: str, max_context_tokens: int = 8000) -> None:
        self._workspace = workspace
        self._max_tokens = max_context_tokens

    def set_workspace(self, workspace: str) -> None:
        self._workspace = workspace

    def _estimate_tokens(self, text: str) -> int:
        """粗略估算 token 数（与全局 _estimate_tokens 统一口径：2 字符/token）。"""
        return max(1, len(text) // _CHARS_PER_TOKEN)

    def _get_project_structure(self) -> str:
        """获取项目结构摘要（已移除 intelligence 模块）。"""
        return ""

    def _get_git_diff_context(self) -> str:
        """获取 Git diff 摘要（已移除 git_ops 模块）。"""
        return ""

    def _get_semantic_context(self, query: str, token_budget: int) -> str:
        """语义搜索相关代码（已移除 intelligence 模块）。"""
        return ""

    def _read_file_context(self, file_path: str, token_budget: int) -> str:
        """读取文件内容作为上下文（P6：超长时按头 70% / 尾 30% 保留）。"""
        full = os.path.join(self._workspace, file_path)
        if not os.path.isfile(full):
            return ""
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            return ""
        char_budget = token_budget * _CHARS_PER_TOKEN
        if len(content) <= char_budget:
            return f"--- {file_path} ---\n{content}\n"
        head_len = int(char_budget * 0.7)
        tail_len = char_budget - head_len
        return (
            f"--- {file_path} (截断) ---\n"
            f"{content[:head_len]}\n"
            f"... [省略 {len(content) - char_budget} 字符] ...\n"
            f"{content[-tail_len:]}\n"
        )

    def _should_inject_diff(self, user_message: str) -> bool:
        """检测用户消息是否回指最近变更，自动注入 git diff 上下文。"""
        lower = user_message.lower()
        return any(kw in lower for kw in self._DIFF_KEYWORDS)

    def _extract_entities(self, text: str) -> list[str]:
        """从用户消息中提取可能的代码实体（函数名/类名/文件名）。"""
        # 提取 CamelCase / snake_case 标识符
        candidates = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text)
        return [
            c for c in candidates
            if c not in _ENTITY_STOPWORDS and len(c) >= 3
        ]

    def _find_test_file(self, file_path: str) -> str | None:
        """查找文件对应的测试文件。

        支持常见命名约定：
        - foo.py -> test_foo.py / tests/test_foo.py
        - foo.ts -> foo.test.ts / foo.spec.ts / __tests__/foo.test.ts
        """
        base, ext = os.path.splitext(file_path)
        candidates = []
        if ext == ".py":
            name = os.path.basename(base)
            candidates = [
                f"test_{name}.py",
                f"tests/test_{name}.py",
                f"{base}_test.py",
            ]
        elif ext == ".ts":
            candidates = [
                f"{base}.test.ts",
                f"{base}.spec.ts",
                f"__tests__/{os.path.basename(base)}.test.ts",
            ]
        elif ext == ".js":
            candidates = [
                f"{base}.test.js",
                f"{base}.spec.js",
                f"__tests__/{os.path.basename(base)}.test.js",
            ]
        for c in candidates:
            full = os.path.join(self._workspace, c)
            if os.path.isfile(full):
                return c
        return None

    def auto_discover_context(
        self, user_message: str, max_files: int = 5, token_budget: int = 4000,
    ) -> str:
        """自动发现与用户请求相关的文件上下文（Auto-Context，模仿 Cursor）。

        策略：
        1. 从用户消息中提取关键实体（函数名/类名/文件名）
        2. 用 search_symbols 定位这些实体的定义
        3. 查找关联测试文件（foo.py -> test_foo.py）
        4. 查找依赖关系
        """
        # 语义搜索已移除，仅做文件名匹配
        entities = self._extract_entities(user_message)
        parts = []
        budget = token_budget
        found = 0

        for entity in entities:
            if found >= max_files or budget <= 0:
                break
            # 尝试直接作为文件路径
            for ext in (".py", ".ts", ".js", ".tsx", ".jsx"):
                candidate = f"{entity}{ext}"
                full = os.path.join(self._workspace, candidate)
                if os.path.isfile(full):
                    content = self._read_file_context(candidate, budget)
                    if content:
                        parts.append(content)
                        budget -= self._estimate_tokens(content)
                        found += 1
                        break

        return "\n\n".join(parts)

    def detect_project_tech(self) -> str:
        """检测项目使用的框架和语言，生成摘要注入 prompt。

        检测源：package.json / pyproject.toml / go.mod / Cargo.toml / pom.xml
        """
        checks = [
            ("package.json", "Node.js/JavaScript"),
            ("pyproject.toml", "Python"),
            ("go.mod", "Go"),
            ("Cargo.toml", "Rust"),
            ("pom.xml", "Java/Maven"),
        ]
        detected = []
        for filename, tech in checks:
            if os.path.isfile(os.path.join(self._workspace, filename)):
                detected.append(tech)
        if not detected:
            return ""
        return f"项目技术栈：{', '.join(detected)}"

    def build_context(
        self,
        user_message: str,
        mentioned_files: list[str] | None = None,
        include_git_diff: bool = False,
        include_project_structure: bool = False,
        auto_discover: bool = False,
    ) -> str:
        """构建增强上下文。

        Args:
            user_message: 用户消息文本
            mentioned_files: @file 引用的文件路径列表
            include_git_diff: 是否包含 Git diff
            include_project_structure: 是否包含项目结构
            auto_discover: 是否启用自动文件发现
        """
        parts: list[str] = []
        token_budget = self._max_tokens

        if include_project_structure:
            struct_text = self._get_project_structure()
            if struct_text:
                parts.append(struct_text)
                token_budget -= self._estimate_tokens(struct_text)

        if mentioned_files:
            for file_path in mentioned_files:
                if token_budget <= 200:
                    break
                content = self._read_file_context(file_path, token_budget)
                if content:
                    parts.append(content)
                    token_budget -= self._estimate_tokens(content)

        if include_git_diff or self._should_inject_diff(user_message):
            diff_text = self._get_git_diff_context()
            if diff_text:
                parts.append(diff_text)
                token_budget -= self._estimate_tokens(diff_text)

        if auto_discover:
            auto_text = self.auto_discover_context(
                user_message, max_files=5, token_budget=min(4000, token_budget),
            )
            if auto_text:
                parts.append(auto_text)
                token_budget -= self._estimate_tokens(auto_text)

        return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# 单例
# ---------------------------------------------------------------------------

_context_builder: ContextBuilder | None = None


def get_context_builder() -> ContextBuilder:
    """获取全局 ContextBuilder 单例。"""
    global _context_builder
    if _context_builder is None:
        _context_builder = ContextBuilder(os.getcwd())
    return _context_builder


def init_context_builder(workspace: str) -> ContextBuilder:
    """初始化全局 ContextBuilder。"""
    global _context_builder
    _context_builder = ContextBuilder(workspace)
    return _context_builder
