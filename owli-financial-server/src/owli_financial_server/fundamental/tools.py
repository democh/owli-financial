"""基本面分析工具组（fundamental）。

基于 akshare 结构化数据源，提供个股财报、财务指标、估值、盈利预测、
股东结构、分红与同业对比。全部工具：
- 返回 JSON-safe 结构化结果供 Agent 分析；
- 同步 emit ``fundamental_result`` 事件供前端个股分析面板渲染；
- akshare 不可用时返回结构化错误，提示 Agent 降级到 web_search / fetch_page。
"""
from __future__ import annotations

import json
import logging
from datetime import date
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from ..market.providers import akshare_client as ak
from ..market.providers.base import ProviderError, strip_prefix, detect_market

logger = logging.getLogger(__name__)

_DISCLAIMER = "本内容基于公开财务数据整理，仅供研究参考，不构成任何投资建议，市场有风险。"

_on_event: Callable[[dict[str, Any]], None] | None = None


def set_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    global _on_event
    _on_event = cb


def _emit(event: dict[str, Any]) -> None:
    """发射基本面结果事件：广播到 /ws/market 总线，并按 session 路由到 /ws/chat。"""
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


def _prefixed(symbol: str) -> str:
    """构造带市场前缀的小写代码，如 600519 -> sh600519（东财部分接口需要）。"""
    code = strip_prefix(symbol)
    m = detect_market(code)  # 'SH' / 'SZ' / 'BJ' / ...
    return f"{str(m).lower()}{code}" if m else code


def _quarter_ends_desc(n: int = 5) -> list[str]:
    """返回最近 n 个已结束季度末 YYYYMMDD（降序）。

    股东/持仓类接口的最近报告期常因披露滞后而暂无数据，需按此序列向前回退。
    """
    t = date.today()
    ends = [(3, 31), (6, 30), (9, 30), (12, 31)]
    candidates = []
    for y in (t.year, t.year - 1, t.year - 2):
        for mm, dd in ends:
            candidates.append(date(y, mm, dd))
    past = sorted((d for d in candidates if d < t), reverse=True)
    return [d.strftime("%Y%m%d") for d in past[:n]]


def _last_quarter_end() -> str:
    """返回最近一个已结束的季度末日期 YYYYMMDD（用于股东/持仓类接口默认值）。"""
    ends = _quarter_ends_desc(1)
    return ends[0] if ends else date.today().strftime("%Y%m%d")


def _err(symbol: str, section: str, e: Exception) -> str:
    """akshare 数据不可用时的结构化错误：提示 Agent 降级。"""
    unavailable = isinstance(e, ak.AkshareUnavailable)
    return json.dumps({
        "success": False,
        "symbol": strip_prefix(symbol),
        "section": section,
        "message": ak.friendly_message(e),
        "detail": str(e),
        "fallback": "akshare 数据不可用，请改用 web_search / fetch_page 获取该信息并注明来源。",
        "akshare_unavailable": unavailable,
    }, ensure_ascii=False)


def _ok(symbol: str, section: str, data: Any, **extra: Any) -> str:
    payload = {
        "success": True,
        "symbol": strip_prefix(symbol),
        "section": section,
        "data": data,
        "disclaimer": _DISCLAIMER,
        **extra,
    }
    _emit({"type": "fundamental_result", "symbol": strip_prefix(symbol), "section": section, "data": data})
    return json.dumps(payload, ensure_ascii=False)


class GetFinancialsTool(Tool):
    name = "get_financials"
    description = (
        "获取个股三大财务报表关键科目摘要（营收、净利润、资产、负债、现金流等）跨报告期数据。"
        "用于分析盈利能力与成长性趋势。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码，如 600519 / SH600519"},
            "periods": {"type": "integer", "description": "返回最近的报告期列数上限，默认 8"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", periods: int = 8, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_financial_abstract", category="fundamental", symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "financials", e)
        # stock_financial_abstract 每行是一个科目，列为各报告期；裁剪列数
        try:
            trimmed = []
            for r in rows:
                items = list(r.items())
                head = items[:3]  # 选项/指标/单位等描述列
                tail = items[3:][: max(0, int(periods))]
                trimmed.append(dict(head + tail))
            rows = trimmed
        except Exception:
            pass
        return _ok(symbol, "financials", rows, rows=len(rows))


class GetFinancialIndicatorsTool(Tool):
    name = "get_financial_indicators"
    description = (
        "获取个股财务分析指标（ROE、ROA、毛利率、净利率、资产负债率、每股收益、每股净资产等）"
        "的历史序列。用于盈利质量与财务健康评估。数据源：akshare（新浪）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "start_year": {"type": "string", "description": "起始年份，如 2020，默认近 5 年"},
            "limit": {"type": "integer", "description": "返回最近的报告期行数，默认 12"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", start_year: str = "", limit: int = 12, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        if not start_year:
            start_year = str(date.today().year - 5)
        try:
            rows = ak.call(
                "stock_financial_analysis_indicator", category="fundamental",
                limit=int(limit), tail=True, symbol=code, start_year=str(start_year),
            )
        except (ProviderError, Exception) as e:
            return _err(symbol, "financial_indicators", e)
        return _ok(symbol, "financial_indicators", rows, rows=len(rows))


class GetValuationTool(Tool):
    name = "get_valuation"
    description = (
        "获取个股估值指标（PE、PB、PEG、股息率、总市值/流通市值）的历史序列与最新快照，"
        "并附带公司基础信息（所属行业、上市日期）。用于横向/纵向估值定位。"
        "数据源：akshare（东财）；个股基础信息缺失时自动降级 baostock。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "估值序列返回最近行数，默认 30"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 30, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        info: Any = None
        try:
            info_rows = ak.call("stock_individual_info_em", category="fundamental", symbol=code)
            info = {str(r.get("item")): r.get("value") for r in info_rows if "item" in r}
        except Exception as e:
            logger.info(f"individual_info 获取失败 {code}: {e}")
        if not info:
            # 东财限流/断连或返回空时，降级 baostock 基础信息（自带 30 天缓存）
            info = self._fallback_info(symbol, code)
        try:
            series = ak.call(
                "stock_value_em", category="fundamental",
                limit=int(limit), tail=True, symbol=code,
            )
        except (ProviderError, Exception) as e:
            if info is None:
                return _err(symbol, "valuation", e)
            series = []
        latest = series[-1] if series else None
        return _ok(symbol, "valuation", {"info": info, "series": series, "latest": latest}, rows=len(series))

    @staticmethod
    def _fallback_info(symbol: str, code: str) -> dict[str, Any] | None:
        """东财个股信息不可用时的 baostock 降级：行业/简称/上市时间。

        字段名与东财 stock_individual_info_em 的 item 键对齐，前端渲染无差异；
        标注"数据来源"便于面板展示与 Agent 来源标注。
        """
        try:
            from ..market.providers.baostock_provider import BaostockProvider
            fb = BaostockProvider().fetch_fundamentals(symbol)
        except Exception as e:
            logger.info(f"baostock 基础信息降级失败 {code}: {e}")
            return None
        if not fb or not fb.get("code_name"):
            return None
        info = {
            "股票代码": fb.get("symbol") or code,
            "股票简称": fb.get("code_name"),
            "行业": fb.get("industry"),
            "上市时间": fb.get("ipo_date"),
            "数据来源": "baostock（东财接口暂不可用）",
        }
        return {k: v for k, v in info.items() if v not in ("", None)}


class GetEarningsForecastTool(Tool):
    name = "get_earnings_forecast"
    description = (
        "获取个股机构盈利预测（未来年度营收/净利润/EPS 一致预期与预测机构数）。"
        "用于成长预期与目标价参考。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            # 东财 per-symbol 接口（stock_profit_forecast_em(symbol=...)）在当前 akshare 版本已失效（返回 None），
            # 改为拉取全市场预测表（无参数，整表缓存）后按代码客户端过滤。
            all_rows = ak.call("stock_profit_forecast_em", category="fundamental")
        except (ProviderError, Exception) as e:
            return _err(symbol, "earnings_forecast", e)
        rows = [
            r for r in all_rows
            if str(r.get("代码") or r.get("股票代码") or r.get("code") or "").strip() == code
        ]
        if not rows:
            return _err(symbol, "earnings_forecast", ProviderError(f"未找到 {code} 的盈利预测数据"))
        return _ok(symbol, "earnings_forecast", rows, rows=len(rows))


class GetShareholdersTool(Tool):
    name = "get_shareholders"
    description = (
        "获取个股股东结构：十大流通股东及其持股变动，以及股东户数变化趋势（户数下降通常代表筹码集中）。"
        "数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "date": {"type": "string", "description": "报告期 YYYYMMDD，默认最近一个季度末"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", date: str = "", **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        prefixed = _prefixed(symbol)
        # 报告期候选：显式指定优先，否则按最近多个季度末依次回退（披露滞后时最近报告期无数据）。
        date_candidates = [date] if date else _quarter_ends_desc(5)
        top10: Any = []
        holders_trend: Any = []
        report_date = date_candidates[0] if date_candidates else _last_quarter_end()
        errs = []
        for d in date_candidates:
            try:
                rows = ak.call(
                    "stock_gdfx_top_10_em", category="fundamental",
                    symbol=prefixed, date=d,
                )
            except Exception as e:
                errs.append(f"top10@{d}:{e}")
                continue
            if rows:
                top10 = rows
                report_date = d
                break
        try:
            holders_trend = ak.call(
                "stock_zh_a_gdhs_detail_em", category="fundamental",
                limit=8, tail=True, symbol=code,
            )
        except Exception as e:
            errs.append(f"gdhs:{e}")
        if not top10 and not holders_trend:
            return _err(symbol, "shareholders", ProviderError("; ".join(errs) or "无数据"))
        return _ok(
            symbol, "shareholders",
            {"top10": top10, "holders_trend": holders_trend, "report_date": report_date},
        )


class GetDividendsTool(Tool):
    name = "get_dividends"
    description = (
        "获取个股历史分红送配明细（每股分红、送转比例、股息率、除权除息日）。"
        "用于评估股东回报与分红稳定性。数据源：akshare（东财）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "limit": {"type": "integer", "description": "返回最近记录数，默认 15"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", limit: int = 15, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        try:
            rows = ak.call("stock_fhps_detail_em", category="fundamental", symbol=code)
        except (ProviderError, Exception) as e:
            return _err(symbol, "dividends", e)
        if isinstance(rows, list) and len(rows) > int(limit):
            rows = rows[: int(limit)]
        return _ok(symbol, "dividends", rows, rows=len(rows))


class ComparePeersTool(Tool):
    name = "compare_peers"
    description = (
        "同业对比：定位个股所属行业，返回该行业成分股及其最新价、涨跌幅、市盈率、总市值等快照，"
        "用于横向估值与强弱对比。数据源：akshare（东财行业板块，失败时自动降级巨潮+新浪行业板块）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "股票代码"},
            "top": {"type": "integer", "description": "返回成分股数量上限（按市值/默认排序），默认 20"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", top: int = 20, **kwargs: Any) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        code = strip_prefix(symbol)
        # 主源：东财行业板块（个股信息定位行业 -> 板块成分股）
        try:
            industry = self._east_industry(code)
            if industry:
                peers = ak.call(
                    "stock_board_industry_cons_em", category="realtime",
                    limit=int(top), symbol=str(industry),
                )
                if peers:
                    return _ok(
                        symbol, "peers", {"industry": industry, "peers": peers},
                        industry=industry, source="eastmoney", rows=len(peers),
                    )
        except Exception as e:  # noqa: BLE001
            logger.info(f"compare_peers 主源失败 {code}: {e}")
        # 备用源：巨潮取所属行业（证监会分类）+ 新浪行业板块成分股
        try:
            data, ind = self._peers_fallback(code, int(top))
            return _ok(symbol, "peers", data, industry=ind, source="sina", rows=len(data.get("peers") or []))
        except (ProviderError, Exception) as e:
            return _err(symbol, "peers", e)

    @staticmethod
    def _east_industry(code: str) -> str | None:
        """东财个股信息定位所属（东财）行业板块名。"""
        info_rows = ak.call("stock_individual_info_em", category="fundamental", symbol=code)
        for r in info_rows:
            if str(r.get("item")) == "行业":
                return r.get("value")
        return None

    @staticmethod
    def _peers_fallback(code: str, top: int) -> tuple[dict, str]:
        """降级方案：巨潮取证监会行业分类 -> 新浪同行业板块定位成分股快照。

        新浪行业分类即证监会行业分类，与巨潮 ``所属行业`` 名称一致，可精确匹配。
        """
        prof = ak.call("stock_profile_cninfo", category="fundamental", symbol=code)
        industry = None
        if prof:
            industry = prof[0].get("所属行业")
        if not industry:
            raise ProviderError("无法确定所属行业")
        sectors = ak.call("stock_sector_spot", category="realtime", indicator="行业")
        label = None
        for s in sectors:
            if str(s.get("板块")).strip() == str(industry).strip():
                label = s.get("label")
                break
        if not label:
            raise ProviderError(f"未找到行业「{industry}」对应的新浪板块")
        raw = ak.call("stock_sector_detail", category="realtime", sector=str(label))
        # 按总市值降序取前 top（突出行业龙头，而非新浪默认的代码顺序）
        try:
            raw = sorted(raw, key=lambda x: float(x.get("mktcap") or 0), reverse=True)
        except Exception:  # noqa: BLE001
            pass
        raw = raw[: int(top)]
        peers = ak.rename_records(
            raw,
            {
                "code": "代码", "name": "名称", "trade": "最新价", "pricechange": "涨跌额",
                "changepercent": "涨跌幅", "open": "开盘价", "high": "最高价", "low": "最低价",
                "volume": "成交量", "amount": "成交额", "per": "市盈率", "pb": "市净率",
                "mktcap": "总市值", "nmc": "流通市值", "turnoverratio": "换手率",
            },
            drop=["symbol", "buy", "sell", "settlement", "ticktime"],
        )
        return {"industry": industry, "peers": peers}, str(industry)


def register_fundamental_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册基本面分析工具组。"""
    if on_event is not None:
        set_event_callback(on_event)
    if workspace is not None:
        try:
            ak.init_cache(workspace)
        except Exception as e:
            logger.warning(f"akshare 缓存初始化失败: {e}")
    registry.register(GetFinancialsTool())
    registry.register(GetFinancialIndicatorsTool())
    registry.register(GetValuationTool())
    registry.register(GetEarningsForecastTool())
    registry.register(GetShareholdersTool())
    registry.register(GetDividendsTool())
    registry.register(ComparePeersTool())
