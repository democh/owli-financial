"""宏观分析工具组（macro）。

基于 akshare 提供宏观经济指标、行业板块、资金流向、市场总览与经济日历。
全部工具返回 JSON-safe 结果并 emit ``macro_result`` 事件供宏观面板渲染；
akshare 不可用时返回结构化错误，提示降级到 web_search。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from ..market.providers import akshare_client as ak
from ..market.providers.base import ProviderError

logger = logging.getLogger(__name__)

_DISCLAIMER = "本内容基于公开宏观/市场数据整理，仅供研究参考，不构成任何投资建议。"

_on_event: Callable[[dict[str, Any]], None] | None = None

# 宏观指标名 -> akshare 无参函数
_MACRO_MAP: dict[str, str] = {
    "cpi": "macro_china_cpi_monthly",
    "ppi": "macro_china_ppi_yearly",
    "pmi": "macro_china_pmi_yearly",
    "m2": "macro_china_money_supply",
    "money_supply": "macro_china_money_supply",
    "gdp": "macro_china_gdp_yearly",
    "lpr": "macro_china_lpr",
    "shibor": "macro_china_shibor_all",
    "margin": "macro_china_market_margin_sh",
}


def set_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    global _on_event
    _on_event = cb


def _emit(event: dict[str, Any]) -> None:
    try:
        from ..market import events as market_events
        market_events.publish(event)
    except Exception:
        pass
    try:
        from ..core import get_event_hub, session_context
        sid = session_context.get_current()
        if sid:
            get_event_hub().emit(sid, event)
            return
    except Exception:
        pass
    if _on_event:
        try:
            _on_event(event)
        except Exception:
            pass


def _err(section: str, e: Exception, **extra: Any) -> str:
    return json.dumps({
        "success": False,
        "section": section,
        "message": ak.friendly_message(e),
        "detail": str(e),
        "fallback": "akshare 数据不可用，请改用 web_search / fetch_page 获取并注明来源。",
        "akshare_unavailable": isinstance(e, ak.AkshareUnavailable),
        **extra,
    }, ensure_ascii=False)


def _ok(section: str, data: Any, **extra: Any) -> str:
    _emit({"type": "macro_result", "section": section, "data": data})
    return json.dumps({
        "success": True, "section": section, "data": data,
        "disclaimer": _DISCLAIMER, **extra,
    }, ensure_ascii=False)


# 同花顺行业概要 -> 统一行业排行 schema
def _adapt_industry_rank_ths(rows: list[dict]) -> list[dict]:
    return ak.rename_records(rows, {
        "序号": "排名", "板块": "板块名称", "均价": "均价",
        "领涨股": "领涨股票", "领涨股-最新价": "领涨股-最新价",
        "领涨股-涨跌幅": "领涨股-涨跌幅",
    })


# 同花顺资金流 -> 统一板块资金 schema
def _adapt_sector_flow_ths(rows: list[dict]) -> list[dict]:
    return ak.rename_records(rows, {
        "序号": "排名", "行业": "名称", "行业-涨跌幅": "涨跌幅",
        "净额": "主力净流入(亿)", "流入资金": "流入资金(亿)",
        "流出资金": "流出资金(亿)", "行业指数": "板块指数",
        "领涨股": "领涨股票",
    })


# 同花顺资金流 indicator 映射（东财口径 -> 同花顺 symbol）
_THS_FLOW_PERIOD: dict[str, str] = {
    "今日": "即时", "3日": "3日", "5日": "5日", "10日": "10日", "20日": "20日",
}


class GetMacroIndicatorTool(Tool):
    name = "get_macro_indicator"
    description = (
        "获取中国宏观经济指标时间序列。支持 indicator：cpi/ppi/pmi/m2/gdp/lpr/shibor/margin。"
        "用于研判货币与经济周期对市场的影响。数据源：akshare（国家统计局/央行）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "indicator": {"type": "string", "description": "指标名：cpi/ppi/pmi/m2/gdp/lpr/shibor/margin"},
            "limit": {"type": "integer", "description": "返回最近的记录数，默认 24"},
        },
        "required": ["indicator"],
    }

    def run(self, indicator: str = "", limit: int = 24, **kwargs: Any) -> str:
        key = (indicator or "").strip().lower()
        func = _MACRO_MAP.get(key)
        if not func:
            return _err("macro_indicator", ProviderError(
                f"不支持的指标 {indicator}，可选：{', '.join(sorted(_MACRO_MAP))}"))
        try:
            rows = ak.call(func, category="macro", limit=int(limit), tail=True)
        except (ProviderError, Exception) as e:
            return _err("macro_indicator", e, indicator=key)
        return _ok("macro_indicator", rows, indicator=key, source=func, rows=len(rows))


class GetIndustryDataTool(Tool):
    name = "get_industry_data"
    description = (
        "获取行业板块数据。不传 industry 时返回全部行业板块的涨跌幅/市盈率/总市值/领涨股快照排行；"
        "传入 industry（板块名，如 '半导体'）时返回该板块的历史行情序列。数据源：akshare（东财，行业排行失败时自动降级同花顺）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "industry": {"type": "string", "description": "行业板块名称，如 半导体；留空则返回全行业排行"},
            "limit": {"type": "integer", "description": "返回行数上限，默认 30"},
        },
    }

    def run(self, industry: str = "", limit: int = 30, **kwargs: Any) -> str:
        try:
            if industry and industry.strip():
                rows = ak.call(
                    "stock_board_industry_hist_em", category="realtime",
                    limit=int(limit), tail=True, symbol=industry.strip(),
                )
                return _ok("industry_hist", rows, industry=industry.strip(), rows=len(rows))
            # 行业排行：主源东财（push2），备用同花顺行业概要
            rows, src = ak.call_first([
                {"func": "stock_board_industry_name_em", "limit": int(limit)},
                {"func": "stock_board_industry_summary_ths", "limit": int(limit),
                 "adapter": _adapt_industry_rank_ths},
            ], category="realtime")
            return _ok("industry_rank", rows, rows=len(rows), source=src)
        except (ProviderError, Exception) as e:
            return _err("industry_data", e, industry=industry)


class GetSectorFlowTool(Tool):
    name = "get_sector_flow"
    description = (
        "获取板块资金流向排行（主力净流入）。sector_type：'行业资金流'/'概念资金流'/'地域资金流'；"
        "indicator：'今日'/'5日'/'10日'。用于捕捉资金主线与热点轮动。数据源：akshare（东财，失败时自动降级同花顺）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "sector_type": {"type": "string", "description": "行业资金流/概念资金流/地域资金流，默认 行业资金流"},
            "indicator": {"type": "string", "description": "今日/5日/10日，默认 今日"},
            "limit": {"type": "integer", "description": "返回行数上限，默认 20"},
        },
    }

    def run(self, sector_type: str = "行业资金流", indicator: str = "今日", limit: int = 20, **kwargs: Any) -> str:
        st = sector_type or "行业资金流"
        ind = indicator or "今日"
        is_concept = "概念" in st
        ths_symbol = _THS_FLOW_PERIOD.get(ind, "即时")
        # 主源东财（push2），备用同花顺行业/概念资金流
        try:
            rows, src = ak.call_first([
                {"func": "stock_sector_fund_flow_rank", "limit": int(limit),
                 "params": {"indicator": ind, "sector_type": st}},
                {"func": "stock_fund_flow_concept" if is_concept else "stock_fund_flow_industry",
                 "limit": int(limit), "params": {"symbol": ths_symbol},
                 "adapter": _adapt_sector_flow_ths},
            ], category="realtime")
        except (ProviderError, Exception) as e:
            return _err("sector_flow", e)
        return _ok("sector_flow", rows, sector_type=st, indicator=ind, rows=len(rows), source=src)


class GetMarketOverviewTool(Tool):
    name = "get_market_overview"
    description = (
        "获取 A 股市场总览：涨跌家数分布/市场活跃度，以及北向资金（沪深港通）净流入概况。"
        "用于快速判断市场情绪与资金面。数据源：akshare（乐咕/东财）。"
    )
    parameters = {"type": "object", "properties": {}}

    def run(self, **kwargs: Any) -> str:
        activity: Any = []
        northbound: Any = []
        errs = []
        try:
            # 乐咕返回英文字段 item/value，归一为中文以与前端/其他工具保持一致
            raw_activity = ak.call("stock_market_activity_legu", category="realtime")
            activity = ak.rename_records(raw_activity, {"item": "项目", "value": "数值"})
        except Exception as e:
            errs.append(f"activity:{e}")
        try:
            northbound = ak.call("stock_hsgt_fund_flow_summary_em", category="realtime")
        except Exception as e:
            errs.append(f"northbound:{e}")
        if not activity and not northbound:
            return _err("market_overview", ProviderError("; ".join(errs) or "无数据"))
        return _ok("market_overview", {"activity": activity, "northbound": northbound})


class GetEconomicCalendarTool(Tool):
    name = "get_economic_calendar"
    description = (
        "获取指定日期的全球经济数据日历（重要宏观数据发布与预期/前值）。"
        "用于提示影响市场的事件窗口。数据源：akshare（百度）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "date": {"type": "string", "description": "日期 YYYYMMDD，默认今日"},
        },
    }

    def run(self, date: str = "", **kwargs: Any) -> str:
        from datetime import date as _date
        d = (date or "").strip() or _date.today().strftime("%Y%m%d")
        try:
            rows = ak.call("news_economic_baidu", category="realtime", date=d)
        except (ProviderError, Exception) as e:
            return _err("economic_calendar", e, date=d)
        return _ok("economic_calendar", rows, date=d, rows=len(rows))


def register_macro_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册宏观分析工具组。"""
    if on_event is not None:
        set_event_callback(on_event)
    if workspace is not None:
        try:
            ak.init_cache(workspace)
        except Exception as e:
            logger.warning(f"akshare 缓存初始化失败: {e}")
    registry.register(GetMacroIndicatorTool())
    registry.register(GetIndustryDataTool())
    registry.register(GetSectorFlowTool())
    registry.register(GetMarketOverviewTool())
    registry.register(GetEconomicCalendarTool())
