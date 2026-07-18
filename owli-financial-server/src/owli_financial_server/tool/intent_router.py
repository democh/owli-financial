"""意图路由器：两阶段多标签意图识别，驱动工具组动态加载。

架构（关键词快速路径 + LLM 语义兜底）：
- 第一层：关键词预筛（detect_groups_with_confidence），零延迟。
  某组命中关键词数 ≥ 阈值即视为高置信，直接采用，跳过 LLM。
- 第二层：LLM 多标签分类（llm_detect_groups），仅当关键词未命中
  或低置信时触发，用于覆盖同义词/隐含意图等语义表达。设严格超时，
  超时/失败降级为关键词结果，绝不阻塞主流程。
- route_groups：两层编排入口。

命中后对应工具组的 schema 和使用指南才注入本轮 LLM 请求，降低 token。

架构要点：
- ALWAYS_ON_TOOLS：核心常驻工具，每轮始终可用
- TOOL_GROUPS：5 个领域组（memory/quant/fundamental/macro/research），按意图命中动态激活
- 累积策略：会话中已激活的组保持可用，上下文压缩时重置
"""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..core.llm import LLMClient

logger = logging.getLogger(__name__)

# ── 核心常驻工具（始终加载）──────────────────────────────────
ALWAYS_ON_TOOLS: set[str] = {
    # 文件操作
    "read_file",
    "write_file",
    "edit_file",
    "list_dir",
    "glob",
    "grep",
    # 执行
    "run_shell",
    "run_code",
    # 其他核心
    "share_file",
    "update_plan",
    "web_search",
    "fetch_page",
}

# ── 领域工具组定义 ──────────────────────────────────────────
# 每组含：tools(工具名集合)、guide(md指南路径)、keywords(触发关键词)
TOOL_GROUPS: dict[str, dict] = {
    "memory": {
        "tools": {
            "memory_list",
            "memory_read",
            "memory_write",
            "memory_search",
            "memory_update",
            "memory_delete",
        },
        "guide": "system/memory.md",
        "desc": "记忆与经验：读写、搜索、更新、删除长期记忆与历史经验",
        "keywords": [
            "记忆", "记住", "经验", "历史", "memory",
            "回忆", "之前说过", "记录下来", "保存经验",
            "查记忆", "读取记忆", "搜索记忆", "更新记忆",
            "删除记忆", "记忆库", "之前提到",
        ],
    },
    "quant": {
        "tools": {
            "get_kline",
            "get_index_kline",
            "list_indices",
            "get_indicators",
            "analyze_symbol",
            "detect_levels",
            "fetch_history",
            "list_symbols",
            "run_strategy",
            "apply_drawing_playbook",
            "annotate_patterns",
            "draw_line",
            "add_annotation",
            "emit_signal",
            "clear_analysis",
        },
        "guide": "system/quant.md",
        "desc": "行情量化分析：一站式 analyze_symbol 编排、拉取 K 线与技术指标、指数行情、执行策略/playbook、绘制划线、产出交易研判信号",
        "keywords": [
            "行情", "股票", "k线", "kline", "划线", "趋势线",
            "技术分析", "指标", "macd", "均线", "支撑", "压力",
            "分析当前标的", "研判", "买卖点", "量化",
            "股价", "个股", "标的", "信号", "策略", "strategy",
            "playbook", "smc", "供需区", "斐波那契", "形态",
            "形态标注", "标注形态", "吞没", "锤子线", "十字星",
            "三白兵", "乌云盖顶", "早晨之星", "黄昏之星",
            "缠论", "中枢", "买点", "背驰", "笔", "分型",
            "指数", "大盘", "上证", "深证", "沪深300", "创业板指",
            "科创50", "上证50", "中证500", "上证指数", "大盘走势",
        ],
    },
    "fundamental": {
        "tools": {
            "get_financials",
            "get_financial_indicators",
            "get_valuation",
            "get_earnings_forecast",
            "get_shareholders",
            "get_dividends",
            "compare_peers",
        },
        "guide": "system/fundamental.md",
        "desc": "基本面分析：财报与财务指标、估值、盈利预测、股东结构、分红、同业对比",
        "keywords": [
            "基本面", "财报", "财务", "营收", "净利润", "毛利率",
            "roe", "估值", "市盈率", "pe", "市净率", "pb", "peg",
            "市值", "股息", "分红", "送转", "股东", "持仓", "十大股东",
            "盈利预测", "业绩", "成长性", "基本面分析",
            "同业", "可比公司", "比较", "基本面基本",
        ],
    },
    "macro": {
        "tools": {
            "get_macro_indicator",
            "get_industry_data",
            "get_sector_flow",
            "get_market_overview",
            "get_economic_calendar",
            "get_macro_news",
            "get_industry_news",
        },
        "guide": "system/macro.md",
        "desc": "宏观分析：宏观经济指标(CPI/PPI/PMI/M2/GDP/LPR)、行业板块、资金流向、市场总览、经济日历、宏观政策新闻、行业新闻",
        "keywords": [
            "宏观", "cpi", "ppi", "pmi", "m2", "gdp", "lpr", "利率",
            "货币", "经济数据", "经济周期", "宏观分析",
            "行业板块", "板块", "行业", "资金流", "北向资金",
            "主力资金", "市场情绪", "市场总览", "涨跌家数",
            "经济日历", "板块轮动", "热点", "资金流向",
            "宏观新闻", "政策新闻", "财经要闻", "政策动向",
            "货币政策", "财政政策", "监管动态", "政策导向",
            "行业新闻", "行业资讯", "板块新闻",
        ],
    },
    "research": {
        "tools": {
            "get_research_reports",
            "get_analyst_consensus",
            "get_announcements",
            "get_company_news",
            "get_dragon_tiger",
            "get_stock_news",
        },
        "guide": "system/research.md",
        "desc": "研报与资讯：机构研报、分析师一致预期、公司公告、个股新闻(多源爬虫)、龙虎榜",
        "keywords": [
            "研报", "研究报告", "机构评级", "评级", "目标价",
            "分析师", "一致预期", "卖方", "公告", "披露",
            "新闻", "资讯", "舆情", "催化剂", "龙虎榜",
            "游资", "席位", "机构席位", "上榜", "研报分析",
            "个股新闻", "东方财富新闻", "新浪财经", "多源新闻",
        ],
    },
    "sentiment": {
        "tools": {
            "analyze_sentiment",
        },
        "guide": "system/sentiment.md",
        "desc": "个股情绪分析：一站式跨维度情绪简报（资金面+量价+龙虎榜+新闻舆情），产出情绪评分/标签/一句话结论",
        "keywords": [
            "情绪分析", "个股情绪", "市场情绪", "资金情绪", "舆情分析",
            "情绪面", "资金面分析", "主力资金", "市场热度", "情绪",
            "sentiment", "热度分析", "资金流向分析", "龙虎榜情绪",
        ],
    },
}

# 构建反查索引：工具名 -> 组名
_TOOL_TO_GROUP: dict[str, str] = {}
for _grp, _info in TOOL_GROUPS.items():
    for _t in _info["tools"]:
        _TOOL_TO_GROUP[_t] = _grp


def detect_groups(text: str) -> set[str]:
    """基于关键词匹配检测用户输入命中的工具组。

    纯字符串包含匹配，零延迟。采用宽松策略：只要文本中包含
    任一关键词即命中该组，宁多勿少。

    Args:
        text: 用户输入文本

    Returns:
        命中的工具组名集合（可能为空集，表示仅核心工具即可）
    """
    if not text:
        return set()
    lowered = text.lower()
    hit: set[str] = set()
    for group_name, info in TOOL_GROUPS.items():
        for kw in info["keywords"]:
            if kw in lowered:
                hit.add(group_name)
                break
    return hit


def get_active_tool_names(active_groups: set[str]) -> set[str]:
    """返回当前活跃的工具名集合 = 核心常驻 ∪ 已激活领域组。

    Args:
        active_groups: 已激活的领域组名集合

    Returns:
        完整的活跃工具名集合
    """
    tools = set(ALWAYS_ON_TOOLS)
    for grp in active_groups:
        info = TOOL_GROUPS.get(grp)
        if info:
            tools |= info["tools"]
    return tools


def get_group_for_tool(tool_name: str) -> str | None:
    """反查工具所属的领域组名。

    Args:
        tool_name: 工具名

    Returns:
        组名，若为核心工具或不存在的工具则返回 None
    """
    return _TOOL_TO_GROUP.get(tool_name)


# ── 第一层：关键词预筛（含置信度）────────────────────────────
def detect_groups_with_confidence(text: str) -> tuple[set[str], int]:
    """关键词预筛，同时返回命中组与最大单组命中关键词数。

    Args:
        text: 用户输入文本

    Returns:
        (命中组名集合, 所有组中单组最大命中关键词数)。
        最大命中数用于判断高置信（≥阈值则可跳过 LLM）。
    """
    if not text:
        return set(), 0
    lowered = text.lower()
    hit: set[str] = set()
    max_hits = 0
    for group_name, info in TOOL_GROUPS.items():
        cnt = 0
        for kw in info["keywords"]:
            if kw in lowered:
                cnt += 1
        if cnt > 0:
            hit.add(group_name)
            if cnt > max_hits:
                max_hits = cnt
    return hit, max_hits


# ── 第二层：LLM 多标签分类 ─────────────────────────────────────
def llm_detect_groups(text: str, llm: "LLMClient") -> set[str]:
    """调用 LLM 进行多标签意图分类，返回需要激活的领域组。

    使用结构化 JSON 输出（response_format），解析后仅保留合法组名。
    调用方负责异常/超时控制（见 route_groups）。

    Args:
        text: 用户输入文本
        llm: LLMClient 实例

    Returns:
        合法领域组名集合（可能为空）
    """
    # 延迟导入，避免模块循环依赖
    from ..prompts import build_intent_prompt

    prompt = build_intent_prompt(text)
    resp = llm.chat(
        [{"role": "user", "content": prompt}],
        stream=False,
        response_format={"type": "json_object"},
    )
    content = resp.get("choices", [{}])[0].get("message", {}).get("content") or ""
    if not content:
        return set()
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return set()
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, list):
        return set()
    return {g for g in raw_groups if isinstance(g, str) and g in TOOL_GROUPS}


# ── 两阶段编排入口 ────────────────────────────────────────────
def route_groups(
    text: str,
    llm: "LLMClient | None" = None,
    *,
    enabled: bool = True,
    high_conf_threshold: int = 2,
    timeout: float = 4.0,
) -> set[str]:
    """两阶段意图路由：关键词快速路径 + LLM 语义兜底。

    - 关键词高置信（某组命中≥阈值）→ 直接返回关键词结果，跳过 LLM
    - 否则若 enabled 且提供 llm → 超时可控地调用 LLM，与关键词结果取并集；
      超时/异常降级为关键词结果
    - enabled=False 或无 llm → 退回纯关键词

    Args:
        text: 用户输入文本
        llm: 用于意图分类的 LLMClient，为 None 时仅用关键词
        enabled: 是否启用 LLM 兜底层
        high_conf_threshold: 高置信阈值（单组命中关键词数 ≥ 此值即跳过 LLM）
        timeout: LLM 调用超时（秒）

    Returns:
        需要激活的领域组名集合
    """
    kw_groups, max_hits = detect_groups_with_confidence(text)

    # 高置信快速路径：关键词强命中，无需 LLM
    if max_hits >= high_conf_threshold:
        return kw_groups

    # 未启用或无可用 LLM：退回纯关键词
    if not enabled or llm is None:
        return kw_groups

    # P16: 低置信/未命中：提交到模块级共享 pool，避免高频 route 时重复创建/销毁线程。
    # 超时/异常只 cancel 本 future；残留任务依靠 LLM 自身超时回收。
    try:
        future = _get_router_pool().submit(llm_detect_groups, text, llm)
    except RuntimeError as e:
        logger.warning(f"router pool 不可用，降级为关键词结果: {e}")
        return kw_groups
    try:
        llm_groups = future.result(timeout=timeout)
        return kw_groups | llm_groups
    except Exception as e:  # 含 TimeoutError，降级为关键词结果
        future.cancel()
        logger.warning(f"LLM 意图分类失败/超时，降级为关键词结果: {e}")
        return kw_groups


# P16: 模块级共享线程池（daemon 线程，不阻止进程退出）。
# 惰性创建：首次 route_groups 需要 LLM 兜底时才分配，避免非交互入口无谓创建线程。
_ROUTER_POOL: ThreadPoolExecutor | None = None


def _get_router_pool() -> ThreadPoolExecutor:
    global _ROUTER_POOL
    if _ROUTER_POOL is None:
        _ROUTER_POOL = ThreadPoolExecutor(
            max_workers=4,
            thread_name_prefix="intent-router",
        )
    return _ROUTER_POOL

