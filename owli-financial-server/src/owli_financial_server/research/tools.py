"""研报/资讯分析工具组（research）。

基于 akshare 提供机构研报、分析师一致预期、公司公告、个股新闻与龙虎榜数据。
全部工具返回 JSON-safe 结果并 emit ``research_result`` 事件供研报面板渲染；
akshare 不可用时返回结构化错误，提示降级到 web_search / fetch_page。
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from ..market.providers import akshare_client as ak
from ..market.providers.base import ProviderError, strip_prefix

logger = logging.getLogger(__name__)

_DISCLAIMER = "研报观点与评级来自第三方机构，仅供参考，不代表本助手立场，不构成投资建议。"

_on_event: Callable[[dict[str, Any]], None] | None = None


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


def _err(symbol: str, section: str, e: Exception) -> str:
    return json.dumps({
        "success": False,
        "symbol": strip_prefix(symbol) if symbol else "",
        "section": section,
        "detail": str(e),
        "fallback": "akshare 数据不可用，请改用 web_search / fetch_page 获取并注明来源。",
        "akshare_unavailable": isinstance(e, ak.AkshareUnavailable),
    }, ensure_ascii=False)


def _ok(symbol: str, section: str, data: Any, **extra: Any) -> str:
    sym = strip_prefix(symbol) if symbol else ""
    _emit({"type": "research_result", "symbol": sym, "section": section, "data": data})
    return json.dumps({
        "success": True, "symbol": sym, "section": section, "data": data,
        "disclaimer": _DISCLAIMER, **extra,
    }, ensure_ascii=False)


# ── 东财研报原始接口（保留 akshare 丢弃的目标价字段）──

_EM_REPORT_URL = "https://reportapi.eastmoney.com/report/list"


def _to_float(v: Any) -> float | None:
    """解析东财数值字段（字符串数字/None），非法值返回 None。"""
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def _fetch_research_raw(code: str, limit: int) -> tuple[list[dict[str, Any]], int]:
    """直调东财研报接口，返回 (原始行, currentYear)。

    akshare 的 stock_research_report_em 在列映射时把 indvAimPriceT/L
    （目标价上/下限）标为 "-" 丢弃，导致一致预期无法聚合目标价；此处请求
    同一接口（单页 pageSize 覆盖 limit）保留全部原始字段。
    结果复用 akshare 缓存（research TTL）；抓取失败写同 TTL 负缓存，
    防止限流期每次查询都空等超时。
    """
    key = ak._cache_key("em_research_raw", {"code": code, "_limit": limit})
    ttl = ak._ttl_for("research")
    cache = ak._get_cache()
    if cache is not None:
        hit = cache.get(key, ttl)
        if hit is not None:
            if "neg" in hit:
                raise ProviderError(f"东财研报接口暂不可用: {hit['neg']}")
            return hit.get("rows", []), int(hit.get("year") or date.today().year)

    import requests
    params = {
        "industryCode": "*", "pageSize": str(max(limit, 100)), "industry": "*",
        "rating": "*", "ratingChange": "*", "beginTime": "2000-01-01",
        "endTime": f"{date.today().year + 1}-01-01", "pageNo": "1",
        "fields": "", "qType": "0", "orgCode": "", "code": code,
        "rcode": "", "p": "1", "pageNum": "1", "pageNumber": "1",
    }
    try:
        r = requests.get(_EM_REPORT_URL, params=params, timeout=15)
        j = r.json()
        rows = j.get("data") or []
        year = int(j.get("currentYear") or date.today().year)
    except Exception as e:
        if cache is not None:
            cache.put(key, {"neg": str(e)[:200]})
        raise ProviderError(f"东财研报接口请求失败: {e}") from e
    if cache is not None:
        cache.put(key, {"rows": rows, "year": year})
    return rows, year


def _raw_report_rows(rows: list[dict[str, Any]], year: int, limit: int) -> list[dict[str, Any]]:
    """原始行 → 中文列研报表（列名与 akshare 对齐，新增目标价上下限列）。"""
    out: list[dict[str, Any]] = []
    for i, x in enumerate(rows[:limit], 1):
        row: dict[str, Any] = {
            "序号": i,
            "股票代码": x.get("stockCode"),
            "股票简称": x.get("stockName"),
            "报告名称": x.get("title"),
            "东财评级": x.get("emRatingName"),
            "机构": x.get("orgSName"),
            "日期": (x.get("publishDate") or "")[:10],
        }
        cnt = _to_float(x.get("count"))
        if cnt is not None:
            row["近一月个股研报数"] = cnt
        lo, hi = _to_float(x.get("indvAimPriceL")), _to_float(x.get("indvAimPriceT"))
        if lo is not None and lo > 0:
            row["目标价下限"] = lo
        if hi is not None and hi > 0:
            row["目标价上限"] = hi
        for label, fld in (
            (f"{year}-盈利预测-收益", "predictThisYearEps"),
            (f"{year}-盈利预测-市盈率", "predictThisYearPe"),
            (f"{year + 1}-盈利预测-收益", "predictNextYearEps"),
            (f"{year + 1}-盈利预测-市盈率", "predictNextYearPe"),
        ):
            v = _to_float(x.get(fld))
            if v is not None:
                row[label] = v
        out.append(row)
    return out


class GetResearchReportsTool(Tool):
    name = "get_research_reports"
    description = (
        "获取个股近期机构研报列表（标题、机构、评级、目标价、发布日期）。"
        "用于了解卖方观点与预期变化。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "返回条数，默认 20"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 20, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_research_report_em", category="research", limit=int(limit), symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "research_reports", e)
        return _ok(symbol, "research_reports", rows, rows=len(rows))


class GetAnalystConsensusTool(Tool):
    name = "get_analyst_consensus"
    description = (
        "汇总个股分析师一致预期：从近期研报聚合评级分布与目标价区间（最低/最高/平均/样本数）。"
        "用于快速把握卖方整体倾向。数据源：东财研报接口（保留目标价原始字段；"
        "接口失败时降级 akshare，此时无目标价）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "聚合的研报条数，默认 40"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 40, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        limit = int(limit)
        rating_counts: dict[str, int] = {}
        targets: list[tuple[float, str]] = []  # (目标价中值, 日期)
        report_rows: list[dict[str, Any]] = []
        report_count = 0
        try:
            raw, year = _fetch_research_raw(code, limit)
            raw = raw[:limit]
            report_count = len(raw)
            for x in raw:
                rk = str(x.get("emRatingName") or "").strip()
                if rk:
                    rating_counts[rk] = rating_counts.get(rk, 0) + 1
                lo, hi = _to_float(x.get("indvAimPriceL")), _to_float(x.get("indvAimPriceT"))
                a = lo if (lo is not None and lo > 0) else hi
                b = hi if (hi is not None and hi > 0) else lo
                if a is not None and b is not None and a > 0 and b > 0:
                    targets.append(((a + b) / 2, (x.get("publishDate") or "")[:10]))
            report_rows = _raw_report_rows(raw, year, 10)
        except ProviderError as e:
            # 降级 akshare（其列映射丢弃目标价，仅聚合评级分布）
            logger.info(f"东财原始研报获取失败，降级 akshare {code}: {e}")
            try:
                rows = ak.call("stock_research_report_em", category="research", limit=limit, symbol=code)
            except (ProviderError, Exception) as e2:
                return _err(symbol, "analyst_consensus", e2)
            report_count = len(rows)
            for r in rows:
                rk = next((r.get(k) for k in ("东财评级", "评级", "最新评级", "投资评级") if r.get(k)), None)
                if rk:
                    rating_counts[str(rk)] = rating_counts.get(str(rk), 0) + 1
            report_rows = rows[:10]

        if targets:
            prices = [p for p, _ in targets]
            dates = [d for _, d in targets if d]
            target_price: dict[str, Any] = {
                "最低": round(min(prices), 2),
                "最高": round(max(prices), 2),
                "平均": round(sum(prices) / len(prices), 2),
                "样本数": len(prices),
                "最新日期": max(dates) if dates else None,
            }
        else:
            target_price = {"样本数": 0, "说明": "近期研报均未给出目标价"}
        summary = {
            "报告数": report_count,
            "评级分布": rating_counts,
            "目标价": target_price,
        }
        return _ok(symbol, "analyst_consensus", {"汇总": summary, "研报列表": report_rows})


class GetAnnouncementsTool(Tool):
    name = "get_announcements"
    description = (
        "获取个股近期公司公告（定期报告、重大事项、股权变动等）标题与披露时间。"
        "用于跟踪信息面变化。数据源：akshare（巨潮资讯 cninfo）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "days": {"type": "integer", "description": "回溯天数，默认 90"},
            "keyword": {"type": "string", "description": "标题关键词过滤，可选"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", days: int = 90, keyword: str = "", **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        end = date.today()
        start = end - timedelta(days=max(1, int(days)))
        try:
            rows = ak.call(
                "stock_zh_a_disclosure_report_cninfo", category="research",
                symbol=code, market="沪深京", keyword=keyword or "",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
            )
        except (ProviderError, Exception) as e:
            return _err(symbol, "announcements", e)
        return _ok(symbol, "announcements", rows, rows=len(rows))


class GetCompanyNewsTool(Tool):
    name = "get_company_news"
    description = (
        "获取个股近期相关新闻资讯（标题、来源、时间、摘要）。用于捕捉催化剂与舆情。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "返回条数，默认 20"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 20, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_news_em", category="research", limit=int(limit), symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "company_news", e)
        return _ok(symbol, "company_news", rows, rows=len(rows))


class GetDragonTigerTool(Tool):
    name = "get_dragon_tiger"
    description = (
        "获取龙虎榜数据（上榜个股、上榜原因、买卖席位净额）。传入 symbol 时仅返回该股，"
        "否则返回区间内全市场龙虎榜。用于追踪游资与机构席位动向。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码，可选；留空返回全市场"},
            "days": {"type": "integer", "description": "回溯天数，默认 30"},
            "limit": {"type": "integer", "description": "返回行数上限，默认 40"},
        },
    }

    def run(self, symbol: str = "", days: int = 30, limit: int = 40, **kwargs: Any) -> str:
        end = date.today()
        start = end - timedelta(days=max(1, int(days)))
        try:
            rows = ak.call(
                "stock_lhb_detail_em", category="research",
                start_date=start.strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"),
            )
        except (ProviderError, Exception) as e:
            return _err(symbol, "dragon_tiger", e)
        if symbol:
            code = strip_prefix(symbol)
            rows = [r for r in rows if code in {str(v) for v in r.values()}]
        if isinstance(rows, list) and len(rows) > int(limit):
            rows = rows[: int(limit)]
        return _ok(symbol, "dragon_tiger", rows, rows=len(rows))


def register_research_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册研报/资讯分析工具组。"""
    if on_event is not None:
        set_event_callback(on_event)
    if workspace is not None:
        try:
            ak.init_cache(workspace)
        except Exception as e:
            logger.warning(f"akshare 缓存初始化失败: {e}")
    registry.register(GetResearchReportsTool())
    registry.register(GetAnalystConsensusTool())
    registry.register(GetAnnouncementsTool())
    registry.register(GetCompanyNewsTool())
    registry.register(GetDragonTigerTool())
