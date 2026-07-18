"""行情量化工具组（quant）：供 Agent 按需拉取行情、计算指标、产出划线/标记/信号。

设计（同 database/tools.py 的 _emit 模式）：
- 读类工具：get_kline / get_indicators / detect_levels / fetch_history / list_symbols
  从 providers 按需拉取历史，写入 market/state 上下文。
- 写类工具：draw_line / add_annotation / emit_signal / clear_analysis
  产出结构化 analysis_result 事件（含 groupId），经 _emit 按 session 路由到
  /ws/chat，同时 publish 到行情广播总线，并落库到 market.db。

护栏：坐标/参数做基本校验；emit_signal 强制附免责声明；禁止收益承诺。
"""
from __future__ import annotations

import itertools
import json
import logging
import time
from typing import Any, Callable

from ..tool.base import Tool
from ..tool.registry import ToolRegistry
from . import state as market_state
from . import indicators as market_indicators
from . import events as market_events
from .providers import ProviderError, available_providers
from .providers import list_symbols as providers_list_symbols
from .store import get_market_store

logger = logging.getLogger(__name__)

# 模块级递增计数器，确保同一毫秒内生成的 ID 也不重复
_id_counter = itertools.count()

# Agent 事件回调（fallback：无 session 上下文时）
_on_market_event: Callable[[dict[str, Any]], None] | None = None

_DISCLAIMER = "本内容为基于技术分析的观点，仅供研究参考，不构成任何投资建议，市场有风险。"

_VALID_LINE_KINDS = {
    "hline", "vline", "trendline", "segment", "ray",
    "channel", "parallel",
    "fibonacci", "fibext",
    "straightLine",
    "rect", "circle", "zone", "measure",
    "supply", "demand", "orderblock", "fvg",
    "position", "trade",
    "annotation",
}
_VALID_DIRECTIONS = {"long", "short", "neutral", "watch"}

DEFAULT_GROUP_ID = "agent-analysis"

# 知名 A 股指数裸代码 → 市场映射。
# 解决 detect_market 对上证系列指数裸代码（000xxx）误判为 SZ 的问题：
# 000001 既是"上证指数"（sh.000001）也是"平安银行"（sz.000001），裸代码有歧义。
# 在指数工具语境下强制按指数市场路由；深证系列（399xxx）detect_market 已能正确判定，
# 一并列出以保证完整性。
_INDEX_MARKET_MAP: dict[str, str] = {
    # 上证系列指数（baostock 代码 sh.000xxx）
    "000001": "SH",  # 上证综指
    "000002": "SH",  # 上证A股指数
    "000003": "SH",  # 上证B股指数
    "000010": "SH",  # 上证180
    "000016": "SH",  # 上证50
    "000132": "SH",  # 上证100
    "000300": "SH",  # 沪深300
    "000688": "SH",  # 科创50
    "000852": "SH",  # 中证1000
    "000905": "SH",  # 中证500
    # 深证系列指数（baostock 代码 sz.399xxx）
    "399001": "SZ",  # 深证成指
    "399002": "SZ",  # 深证成指R
    "399005": "SZ",  # 中小板指
    "399006": "SZ",  # 创业板指
    "399012": "SZ",  # 创业板50
    "399017": "SZ",  # 中盘指数
    "399300": "SZ",  # 大盘指数
    "399311": "SZ",  # 国证1000
}


def set_market_event_callback(cb: Callable[[dict[str, Any]], None] | None) -> None:
    """设置行情工具事件回调（由 chat WebSocket handler 注册）。"""
    global _on_market_event
    _on_market_event = cb


def _emit(event: dict[str, Any]) -> None:
    """发射行情工具事件：按 session 路由到 /ws/chat，并广播到 /ws/market。

    自动标准化 symbol 为裸代码（strip_prefix），确保 SH600519 / 600519
    产出的事件 symbol 一致，前端能正确匹配 activeKey。
    """
    from .providers.base import strip_prefix
    if "symbol" in event and event["symbol"]:
        event["symbol"] = strip_prefix(str(event["symbol"]))
    try:
        market_events.publish(event)
    except Exception:
        pass
    from ..core import get_event_hub, session_context

    sid = session_context.get_current()
    if sid:
        get_event_hub().emit(sid, event)
        return
    if _on_market_event:
        try:
            _on_market_event(event)
        except Exception:
            pass


def _normalize_ts_ms(ts: Any) -> int:
    """将 LLM 传入的时间戳统一为毫秒。

    图表与 bars 均使用毫秒时间戳；LLM 有时传秒级（10 位）时间戳，
    若不修正，划线会落到 1970 年附近而不可见（联动"失效"的常见根因）。
    规则：小于 1e12 视为秒级，乘 1000 转毫秒。
    """
    v = int(ts)
    if 0 < v < 1_000_000_000_000:
        v *= 1000
    return v


def _ensure_context(
    symbol: str,
    period: str,
    adjust: str = "qfq",
    auto_fetch: bool = True,
) -> market_state.SymbolContext | None:
    """获取或创建 SymbolContext；auto_fetch 时若为空自动尝试一次 refresh。

    symbol 会标准化为裸代码，确保与前端 activeKey 一致。
    自动拉取成功后广播 market_snapshot，确保前端面板同步收到 K 线数据。
    """
    from .providers.base import detect_market, strip_prefix
    symbol = strip_prefix(symbol)
    m = detect_market(symbol)
    ctx = market_state.get_or_create(symbol, m, period, adjust=adjust or "qfq")
    if auto_fetch and not ctx.bars:
        try:
            snap = ctx.refresh()
            # 自动拉取成功 → 广播 market_snapshot 到前端面板
            if ctx.bars:
                _emit({"type": "market_snapshot", **snap})
        except Exception as e:
            logger.warning(f"auto_fetch 失败 {symbol}:{period}: {e}")
    return ctx


def _resolve_index_market(symbol: str) -> str:
    """解析指数代码对应的市场，解决 000xxx 裸代码市场歧义。

    解析优先级：
    1. 带前缀（SH/SZ/sh./sz.）直接用前缀市场
    2. _INDEX_MARKET_MAP 知名指数映射表
    3. baostock_stocks 全量代码缓存表（type=index 的 market 字段）
    4. 回退 detect_market（399xxx 正确，000xxx 可能误判）

    这样 ``get_index_kline("000001")`` 能正确路由到 sh.000001（上证指数），
    而不是被 detect_market 误判为 SZ 拼成 sz.000001（拉空）。
    """
    from .providers import lookup_stock_meta
    from .providers.base import detect_market, strip_prefix

    s = (symbol or "").strip().upper()
    # 1. 带前缀
    if s.startswith("SH.") or (s.startswith("SH") and len(s) > 2 and s[2].isdigit()):
        return "SH"
    if s.startswith("SZ.") or (s.startswith("SZ") and len(s) > 2 and s[2].isdigit()):
        return "SZ"
    pure = strip_prefix(symbol)
    # 2. 知名指数映射表
    if pure in _INDEX_MARKET_MAP:
        return _INDEX_MARKET_MAP[pure]
    # 3. 全量代码缓存表
    meta = lookup_stock_meta(pure)
    if meta and meta.get("type") == "index" and meta.get("market"):
        return meta["market"]
    # 4. 回退 detect_market
    return detect_market(pure)


class GetKlineTool(Tool):
    name = "get_kline"
    description = (
        "读取指定标的的 K 线数据（OHLCV）。首次调用会自动通过 provider 按需拉取历史。"
        "返回最近 count 根 Bar（含未收线的当前 Bar）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码，如 600519 / SH600519"},
            "period": {"type": "string", "description": "周期：1m/5m/15m/30m/60m/1d/1w/1M，默认 1d"},
            "count": {"type": "integer", "description": "返回的 Bar 数量，默认 240"},
            "adjust": {"type": "string", "description": "复权：qfq/hfq/none，默认 qfq"},
        },
        "required": ["symbol"],
    }

    def run(
        self, symbol: str = "", period: str = "1d", count: int = 240,
        adjust: str = "qfq", **kwargs: Any,
    ) -> str:
        ctx = _ensure_context(symbol, period, adjust=adjust)
        if ctx is None or not ctx.bars:
            return json.dumps({
                "success": False,
                "detail": f"未能获取 {symbol}:{period} 的行情，可能所有 provider 不可用或标的错误。",
                "known": market_state.list_symbols(),
                "available_providers": available_providers(),
            }, ensure_ascii=False)
        return json.dumps({"success": True, **ctx.snapshot(count)}, ensure_ascii=False)


class GetIndexKlineTool(Tool):
    name = "get_index_kline"
    description = (
        "读取指定指数的 K 线数据（OHLCV），数据源 baostock（sh.000xxx / sz.399xxx）。"
        "支持上证综指(000001)、沪深300(000300)、上证50(000016)、科创50(000688)、"
        "中证500(000905)、深证成指(399001)、创业板指(399006)等。"
        "裸代码 000001 在指数语境下指上证指数（非平安银行）。"
        "baostock 指数仅支持日/周/月线，不支持分钟线。返回最近 count 根 Bar。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {
                "type": "string",
                "description": "指数代码，如 000001(上证综指) / 000300(沪深300) / 000016(上证50) / 000688(科创50) / 399001(深证成指) / 399006(创业板指)",
            },
            "period": {"type": "string", "description": "周期：1d/1w/1M，默认 1d（baostock 指数不支持分钟线）"},
            "count": {"type": "integer", "description": "返回的 Bar 数量，默认 240"},
        },
        "required": ["symbol"],
    }

    def run(
        self, symbol: str = "", period: str = "1d", count: int = 240,
        **kwargs: Any,
    ) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        from .providers.base import strip_prefix
        m = _resolve_index_market(symbol)
        if not m:
            return json.dumps({
                "success": False,
                "detail": f"无法解析指数 {symbol} 的市场，请使用带前缀代码（如 SH000001）或调用 list_indices 查询。",
            }, ensure_ascii=False)
        pure = strip_prefix(symbol)
        # 指数无除权概念，强制 none 避免 baostock adjustflag 异常
        ctx = market_state.get_or_create(pure, m, period, adjust="none")
        if not ctx.bars:
            try:
                snap = ctx.refresh()
                if ctx.bars:
                    _emit({"type": "market_snapshot", **snap})
            except Exception as e:
                logger.warning(f"get_index_kline 拉取失败 {pure}:{period}: {e}")
        if not ctx.bars:
            return json.dumps({
                "success": False,
                "detail": f"未能获取指数 {pure}:{period} 的行情，可能代码错误或 baostock 不可用。",
                "available_providers": available_providers(),
            }, ensure_ascii=False)
        return json.dumps({"success": True, **ctx.snapshot(count)}, ensure_ascii=False)


class GetIndicatorsTool(Tool):
    name = "get_indicators"
    description = (
        "计算并返回指定标的的技术指标快照：MA/EMA/MACD/RSI/BOLL/ATR/KDJ + 关键位 + patterns/structure/mtf。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "adjust": {"type": "string", "description": "复权：qfq/hfq/none，默认 qfq"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", period: str = "1d", adjust: str = "qfq", **kwargs: Any) -> str:
        ctx = _ensure_context(symbol, period, adjust=adjust)
        if ctx is None or not ctx.bars:
            return json.dumps({"success": False, "detail": f"无 {symbol}:{period} 行情数据"}, ensure_ascii=False)
        return json.dumps({
            "success": True,
            "symbol": symbol,
            "period": period,
            "indicators": ctx.indicators,
            "levels": ctx.levels,
            "interpret": ctx.interpret,
            "patterns": ctx.patterns,
            "structure": ctx.structure,
            "mtf": ctx.mtf,
        }, ensure_ascii=False)


class DetectLevelsTool(Tool):
    name = "detect_levels"
    description = "检测指定标的近段的支撑位与压力位（摆动高低点 + 结构位）。"
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "adjust": {"type": "string", "description": "复权：qfq/hfq/none，默认 qfq"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", period: str = "1d", adjust: str = "qfq", **kwargs: Any) -> str:
        ctx = _ensure_context(symbol, period, adjust=adjust)
        if ctx is None or not ctx.bars:
            return json.dumps({"success": False, "detail": f"无 {symbol}:{period} 行情数据"}, ensure_ascii=False)
        levels = market_indicators.detect_levels(ctx.bars)
        return json.dumps({
            "success": True, "symbol": symbol, "period": period,
            "levels": levels, "structure": ctx.structure,
        }, ensure_ascii=False)


class FetchHistoryTool(Tool):
    name = "fetch_history"
    description = (
        "按需拉取指定标的的历史 K 线并写入行情上下文。"
        "支持指定时间区间、复权方式与 provider 偏好；广播 market_snapshot 到面板。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期：1m/5m/15m/30m/60m/1d/1w/1M，默认 1d"},
            "start": {"type": "string", "description": "起始日期 YYYY-MM-DD，缺省按 provider 默认"},
            "end": {"type": "string", "description": "结束日期 YYYY-MM-DD，缺省今天"},
            "adjust": {"type": "string", "description": "复权：qfq/hfq/none，默认 qfq"},
            "provider": {"type": "string", "description": "指定 provider：baostock，缺省自动路由"},
            "force": {"type": "boolean", "description": "强制刷新，忽略 TTL 缓存"},
        },
        "required": ["symbol"],
    }

    def run(
        self, symbol: str = "", period: str = "1d",
        start: str = "", end: str = "", adjust: str = "qfq",
        provider: str = "", force: bool = False, **kwargs: Any,
    ) -> str:
        ctx = _ensure_context(symbol, period, adjust=adjust, auto_fetch=False)
        if ctx is None:
            return json.dumps({"success": False, "detail": "上下文创建失败"}, ensure_ascii=False)
        try:
            snap = ctx.refresh(
                force=bool(force),
                start=start or None,
                end=end or None,
                provider=provider or None,
            )
        except ProviderError as e:
            return json.dumps({"success": False, "detail": str(e)}, ensure_ascii=False)
        # 广播首屏快照到 /ws/market
        try:
            _emit({"type": "market_snapshot", **snap})
        except Exception:
            pass
        return json.dumps({
            "success": True,
            "symbol": symbol, "period": period, "adjust": ctx.adjust,
            "bars_count": len(ctx.bars),
            "source": ctx.source,
            "indicators": ctx.indicators,
            "levels": ctx.levels,
        }, ensure_ascii=False)


class ListSymbolsTool(Tool):
    name = "list_symbols"
    description = (
        "按市场/关键词/类型搜索标的。通过 baostock 全量代码缓存（SQLite）毫秒级查询。"
        "提供股票名称时（如'北方稀土'、'贵州茅台'）使用 keyword 参数查询，返回结果包含 symbol（裸代码如 600111）、"
        "market（如 SH）、name（中文名）、type（stock/index/etf）。"
        "type=index 只查指数；type=etf 只查 ETF。用于 Agent 主动查找可分析的标的。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "market": {"type": "string", "description": "市场：SH/SZ/BJ/HK/US，缺省不过滤"},
            "keyword": {"type": "string", "description": "关键词：代码或名称片段"},
            "type": {"type": "string", "description": "标的类型：stock/index/etf，缺省不过滤"},
            "provider": {"type": "string", "description": "偏好 provider"},
        },
    }

    def run(
        self, market: str = "", keyword: str = "", type: str = "",
        provider: str = "", **kwargs: Any,
    ) -> str:
        try:
            symbols = providers_list_symbols(
                market=market, keyword=keyword, type=type, prefer=provider or None,
            )
        except Exception as e:
            return json.dumps({"success": False, "detail": str(e)}, ensure_ascii=False)
        return json.dumps({
            "success": True, "count": len(symbols), "symbols": symbols[:200],
        }, ensure_ascii=False)


class ListIndicesTool(Tool):
    name = "list_indices"
    description = (
        "列出可分析的指数代码（数据源 baostock 全量代码缓存，type=index）。"
        "支持按关键词过滤（代码或名称，如 '上证'、'沪深300'、'创业板'、'科创'）。"
        "返回 [{symbol, market, name, type}]。用于查找指数代码后调用 get_index_kline。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "keyword": {"type": "string", "description": "关键词：代码或名称片段，如 '上证' / '沪深300' / '创业板'"},
            "market": {"type": "string", "description": "市场：SH/SZ，缺省不过滤"},
        },
    }

    def run(
        self, keyword: str = "", market: str = "", **kwargs: Any,
    ) -> str:
        try:
            symbols = providers_list_symbols(
                market=market, keyword=keyword, type="index",
            )
        except Exception as e:
            return json.dumps({"success": False, "detail": str(e)}, ensure_ascii=False)
        return json.dumps({
            "success": True, "count": len(symbols), "symbols": symbols[:200],
        }, ensure_ascii=False)


class DrawLineTool(Tool):
    name = "draw_line"
    description = (
        "在 K 线图上绘制技术分析线型。支持趋势线、支撑/阻力水平线、通道线、斐波那契回撤、射线、矩形区间等。"
        "points 为 [{ts, price}, ...] 坐标点。groupId 用于按策略分组划线（默认 agent-analysis）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "kind": {
                "type": "string",
                "description": (
                    "线型：hline | vline | trendline/segment | ray | channel | parallel | "
                    "fibonacci | straightLine | rect | circle | zone | supply | demand | orderblock | fvg"
                ),
            },
            "points": {"type": "array", "description": "坐标点 [{ts,price}]", "items": {"type": "object"}},
            "style": {"type": "object", "description": "样式：{color,width,dash}"},
            "label": {"type": "string", "description": "标注文字"},
            "groupId": {"type": "string", "description": "分组 ID，用于按策略分组显隐；默认 agent-analysis"},
        },
        "required": ["symbol", "kind", "points"],
    }

    def run(
        self, symbol: str = "", period: str = "1d", kind: str = "",
        points: list | None = None, style: dict | None = None, label: str = "",
        groupId: str = "", **kwargs: Any,
    ) -> str:
        kind = (kind or "").lower().strip()
        if kind not in _VALID_LINE_KINDS:
            return json.dumps({
                "success": False,
                "detail": f"非法线型 {kind}，可选：{sorted(_VALID_LINE_KINDS)}",
            }, ensure_ascii=False)
        pts = points or []
        if not isinstance(pts, list) or not pts:
            return json.dumps({"success": False, "detail": "points 不能为空"}, ensure_ascii=False)
        norm_pts = []
        for p in pts:
            if not isinstance(p, dict) or "ts" not in p or "price" not in p:
                return json.dumps({"success": False, "detail": "每个 point 需含 ts 与 price"}, ensure_ascii=False)
            norm_pts.append({"ts": _normalize_ts_ms(p["ts"]), "price": float(p["price"])})

        gid = (groupId or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID
        drawing = {
            "id": f"dl-{int(time.time() * 1000)}-{next(_id_counter)}",
            "kind": kind,
            "points": norm_pts,
            "style": style or {},
            "label": label,
            "groupId": gid,
        }
        ts = norm_pts[-1]["ts"]
        try:
            get_market_store().save_analysis(
                symbol, period, ts, drawings=[drawing], narrative=label, group_id=gid,
            )
        except Exception as e:
            logger.warning(f"save_analysis 失败: {e}")

        _emit({
            "type": "analysis_result",
            "symbol": symbol,
            "period": period,
            "ts": ts,
            "groupId": gid,
            "drawings": [drawing],
        })
        return json.dumps({"success": True, "drawing": drawing}, ensure_ascii=False)


class AddAnnotationTool(Tool):
    name = "add_annotation"
    description = "在 K 线图指定位置添加买卖点/文字标记，可按 groupId 分组。"
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "ts": {"type": "integer", "description": "毫秒时间戳"},
            "price": {"type": "number", "description": "价格坐标"},
            "text": {"type": "string", "description": "标记文字"},
            "marker": {"type": "string", "description": "标记类型：buy/sell/note"},
            "groupId": {"type": "string", "description": "分组 ID"},
        },
        "required": ["symbol", "ts", "price", "text"],
    }

    def run(
        self, symbol: str = "", period: str = "1d", ts: int = 0,
        price: float = 0.0, text: str = "", marker: str = "note",
        groupId: str = "", **kwargs: Any,
    ) -> str:
        gid = (groupId or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID
        ts_ms = _normalize_ts_ms(ts)
        annotation = {
            "id": f"an-{int(time.time() * 1000)}-{next(_id_counter)}",
            "ts": ts_ms,
            "price": float(price),
            "text": text,
            "marker": marker,
            "groupId": gid,
        }
        try:
            get_market_store().save_analysis(
                symbol, period, ts_ms, annotations=[annotation], narrative=text, group_id=gid,
            )
        except Exception as e:
            logger.warning(f"save_analysis(annotation) 失败: {e}")

        _emit({
            "type": "analysis_result",
            "symbol": symbol, "period": period, "ts": ts_ms,
            "groupId": gid,
            "annotations": [annotation],
        })
        return json.dumps({"success": True, "annotation": annotation}, ensure_ascii=False)


class EmitSignalTool(Tool):
    name = "emit_signal"
    description = (
        "产出一个交易研判信号（方向/置信度/时间跨度/依据/关键位/入场/止损/目标）。"
        "提供 entry/stopLoss/takeProfit 时系统自动计算风险回报比(R:R)。"
        "系统会自动附加免责声明，并基于多周期指标自动补充 mtf 共振上下文。"
        "fundamentalNote 可携带基本面/消息面补充依据（如估值、研报评级、宏观背景）。"
        "禁止任何收益承诺。rationale 建议用 Markdown 结构化输出（小标题/要点/关键位表格）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "direction": {"type": "string", "description": "方向：long/short/neutral/watch"},
            "confidence": {"type": "number", "description": "置信度 0~1"},
            "horizon": {"type": "string", "description": "时间跨度，如 intraday/short/mid"},
            "rationale": {"type": "string", "description": "研判依据（技术面，建议 Markdown 结构化）"},
            "fundamentalNote": {"type": "string", "description": "基本面/消息面补充依据（估值、研报、宏观等，可选）"},
            "keyLevels": {"type": "array", "description": "关键价位数组", "items": {"type": "number"}},
            "entry": {"type": "number", "description": "建议入场价（可选）"},
            "stopLoss": {"type": "number", "description": "止损价（可选）"},
            "takeProfit": {"type": "array", "description": "目标位数组（可选）", "items": {"type": "number"}},
            "groupId": {"type": "string", "description": "分组 ID"},
        },
        "required": ["symbol", "direction", "confidence", "rationale"],
    }

    def run(
        self, symbol: str = "", period: str = "1d", direction: str = "",
        confidence: float = 0.0, horizon: str = "short",
        rationale: str = "", keyLevels: list | None = None,
        entry: Any = None, stopLoss: Any = None, takeProfit: Any = None,
        groupId: str = "", fundamentalNote: str = "", **kwargs: Any,
    ) -> str:
        direction = (direction or "").lower().strip()
        if direction not in _VALID_DIRECTIONS:
            return json.dumps({
                "success": False,
                "detail": f"非法方向 {direction}，可选：{sorted(_VALID_DIRECTIONS)}",
            }, ensure_ascii=False)
        try:
            conf = max(0.0, min(1.0, float(confidence)))
        except (TypeError, ValueError):
            conf = 0.0
        levels = [float(x) for x in (keyLevels or []) if isinstance(x, (int, float))]

        def _num(v: Any) -> float | None:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        entry_v = _num(entry)
        stop_v = _num(stopLoss)
        if isinstance(takeProfit, (int, float)):
            tps = [float(takeProfit)]
        else:
            tps = [float(x) for x in (takeProfit or []) if isinstance(x, (int, float))]

        risk_reward: float | None = None
        if entry_v is not None and stop_v is not None and tps:
            risk = abs(entry_v - stop_v)
            reward = abs(tps[0] - entry_v)
            if risk > 0:
                risk_reward = round(reward / risk, 2)

        ctx = market_state.get(symbol, period)
        ts = int(ctx.bars[-1]["ts"]) if (ctx and ctx.bars) else int(time.time() * 1000)
        gid = (groupId or DEFAULT_GROUP_ID).strip() or DEFAULT_GROUP_ID

        # 自动补充多周期共振上下文（从已计算的 mtf 指标提取）
        mtf_resonance: dict[str, Any] | None = None
        if ctx and ctx.indicators:
            mtf = ctx.indicators.get("mtf") or {}
            if mtf:
                mtf_resonance = {}
                for tf, snap in mtf.items():
                    if isinstance(snap, dict):
                        mtf_resonance[tf] = snap.get("trend") or snap.get("bias") or snap.get("interpret")
                mtf_resonance = {k: v for k, v in mtf_resonance.items() if v is not None} or None

        signal = {
            "symbol": symbol, "period": period, "ts": ts,
            "direction": direction, "confidence": conf, "horizon": horizon,
            "rationale": rationale, "keyLevels": levels,
            "fundamentalNote": (fundamentalNote or "").strip() or None,
            "mtfResonance": mtf_resonance,
            "entry": entry_v, "stopLoss": stop_v, "takeProfit": tps,
            "riskReward": risk_reward,
            "groupId": gid,
            "disclaimer": _DISCLAIMER,
        }
        try:
            get_market_store().save_signal(
                symbol, period, ts, direction, conf, horizon, rationale, levels,
                entry=entry_v, stop_loss=stop_v, take_profit=tps, risk_reward=risk_reward,
            )
        except Exception as e:
            logger.warning(f"save_signal 失败: {e}")

        _emit({
            "type": "analysis_result",
            "symbol": symbol, "period": period, "ts": ts,
            "groupId": gid,
            "signal": signal,
        })
        return json.dumps({"success": True, "signal": signal}, ensure_ascii=False)


class ClearAnalysisTool(Tool):
    name = "clear_analysis"
    description = (
        "清空 K 线图上的历史划线与标记。可指定 groupId 按分组清空（不指定则清空全部）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "groupId": {"type": "string", "description": "分组 ID，不填则清空全部"},
        },
        "required": ["symbol"],
    }

    def run(
        self, symbol: str = "", period: str = "1d",
        groupId: str = "", **kwargs: Any,
    ) -> str:
        _emit({
            "type": "analysis_clear",
            "symbol": symbol, "period": period,
            "groupId": (groupId or "").strip() or None,
        })
        return json.dumps({
            "success": True,
            "cleared": f"{symbol}:{period}",
            "groupId": groupId or "*",
        }, ensure_ascii=False)


class RunStrategyTool(Tool):
    name = "run_strategy"
    description = (
        "执行一个声明式策略（DSL YAML），返回规则引擎输出的 facts（事实卡）、drawings（划线）及 signal。"
        "facts 可供后续 LLM 合成叙述使用。drawings 会自动落图到图表。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "strategy_name": {"type": "string", "description": "策略名称（workspace/strategies/ 下 yaml 文件名，或内置 preset 名）"},
            "params": {"type": "object", "description": "覆盖策略 inputs 的参数"},
            "adjust": {"type": "string", "description": "复权方式：qfq/hfq/none，默认 qfq"},
        },
        "required": ["symbol", "strategy_name"],
    }

    def run(
        self, symbol: str = "", period: str = "1d",
        strategy_name: str = "", params: dict | None = None,
        adjust: str = "qfq", **kwargs: Any,
    ) -> str:
        if not symbol or not strategy_name:
            return json.dumps({"success": False, "detail": "symbol 和 strategy_name 必填"}, ensure_ascii=False)
        try:
            from .strategies.engine import load_and_run
            from .strategies.dsl import ensure_presets_installed
        except Exception as e:
            return json.dumps({"success": False, "detail": f"策略引擎未就绪: {e}"}, ensure_ascii=False)
        # 确保 preset 已安装
        try:
            ws = get_market_store()._db_path.parent.parent if hasattr(get_market_store(), '_db_path') else None
            if ws:
                ensure_presets_installed(str(ws))
        except Exception:
            pass
        try:
            result = load_and_run(
                workspace=str(get_market_store()._db_path.parent.parent) if hasattr(get_market_store(), '_db_path') else ".",
                symbol=symbol,
                period=period,
                strategy_name=strategy_name,
                params=params,
                adjust=adjust or "qfq",
            )
        except FileNotFoundError:
            return json.dumps({"success": False, "detail": f"策略 {strategy_name} 不存在"}, ensure_ascii=False)
        except Exception as e:
            return json.dumps({"success": False, "detail": f"策略执行失败: {e}"}, ensure_ascii=False)

        if not result.get("success"):
            return json.dumps(result, ensure_ascii=False)

        # 落图 + 事件
        drawings = result.get("drawings") or []
        group_id = result.get("groupId", f"strategy:{strategy_name}")
        if drawings:
            try:
                get_market_store().save_analysis(
                    symbol, period, int(time.time() * 1000),
                    drawings=drawings,
                    narrative=f"策略 {strategy_name} 执行",
                    group_id=group_id,
                    strategy=strategy_name,
                )
            except Exception as e:
                logger.warning(f"策略划线落库失败: {e}")
            _emit({
                "type": "analysis_result",
                "symbol": symbol,
                "period": period,
                "groupId": group_id,
                "drawings": drawings,
            })

        # 保存执行记录
        try:
            get_market_store().save_strategy_run(
                symbol=symbol,
                period=period,
                strategy=strategy_name,
                facts=result.get("facts") or {},
                drawings=drawings,
                signal=result.get("signal"),
                source="rule",
            )
        except Exception as e:
            logger.debug(f"save_strategy_run 失败: {e}")

        return json.dumps({
            "success": True,
            "strategy": strategy_name,
            "facts": result.get("facts"),
            "signal": result.get("signal"),
            "drawings_count": len(drawings),
            "groupId": group_id,
            "llm_hint": result.get("llm_hint"),
        }, ensure_ascii=False, default=str)


class ApplyPlaybookTool(Tool):
    name = "apply_drawing_playbook"
    description = (
        "一键执行划线剧本（playbook），批量生成一组技术分析划线。"
        "可用 playbook：smc（SMC 供需/BOS/FVG）、levels（支撑压力位）、trend（均线+趋势线）、"
        "fib（斐波那契回撤）、patterns（K 线形态标注）、chanlun（缠论中枢+一/二/三买点+笔段）。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "playbook": {"type": "string", "description": "剧本名: smc / levels / trend / fib / patterns / chanlun"},
            "adjust": {"type": "string", "description": "复权方式，默认 qfq"},
        },
        "required": ["symbol", "playbook"],
    }

    def run(
        self, symbol: str = "", period: str = "1d",
        playbook: str = "", adjust: str = "qfq", **kwargs: Any,
    ) -> str:
        if not symbol or not playbook:
            return json.dumps({"success": False, "detail": "symbol 和 playbook 必填"}, ensure_ascii=False)
        try:
            from .strategies.playbooks import apply_playbook, list_playbooks
        except Exception as e:
            return json.dumps({"success": False, "detail": f"playbooks 模块未就绪: {e}"}, ensure_ascii=False)

        available = list_playbooks()
        if playbook not in available:
            return json.dumps({
                "success": False,
                "detail": f"未知 playbook: {playbook}，可用: {list(available.keys())}",
            }, ensure_ascii=False)

        try:
            result = apply_playbook(
                symbol=symbol, period=period, playbook=playbook, adjust=adjust or "qfq",
            )
        except Exception as e:
            return json.dumps({"success": False, "detail": f"playbook 执行失败: {e}"}, ensure_ascii=False)

        drawings = result.get("drawings") or []
        group_id = result.get("groupId", f"playbook:{playbook}")

        if drawings:
            try:
                get_market_store().save_analysis(
                    symbol, period, int(time.time() * 1000),
                    drawings=drawings,
                    narrative=f"Playbook {playbook}",
                    group_id=group_id,
                )
            except Exception as e:
                logger.warning(f"playbook 划线落库失败: {e}")
            _emit({
                "type": "analysis_result",
                "symbol": symbol,
                "period": period,
                "groupId": group_id,
                "drawings": drawings,
            })

        return json.dumps({
            "success": True,
            "playbook": playbook,
            "drawings_count": len(drawings),
            "groupId": group_id,
        }, ensure_ascii=False)


class AnnotatePatternsTool(Tool):
    name = "annotate_patterns"
    description = (
        "识别并标注 K 线形态到图表：自动在对应 K 线位置添加买卖标记或区域高亮。"
        "单根形态（锤子线、十字星等）显示为箭头标记，多根形态（吞没、早晨之星等）显示为彩色区域。"
        "支持按强度、方向过滤。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "min_strength": {"type": "integer", "description": "最小强度 1-3，默认 2（只显示中强以上信号）"},
            "direction": {"type": "string", "description": "方向过滤：bullish/bearish/all，默认 all"},
            "adjust": {"type": "string", "description": "复权方式，默认 qfq"},
        },
        "required": ["symbol"],
    }

    def run(
        self, symbol: str = "", period: str = "1d",
        min_strength: Any = 2, direction: str = "all",
        adjust: str = "qfq", **kwargs: Any,
    ) -> str:
        if not symbol:
            return json.dumps({"success": False, "detail": "symbol 必填"}, ensure_ascii=False)
        try:
            strength_val = max(1, min(3, int(min_strength)))
        except (TypeError, ValueError):
            strength_val = 2

        ctx = _ensure_context(symbol, period, adjust=adjust or "qfq")
        if not ctx or not ctx.bars:
            return json.dumps({"success": False, "detail": "无法拉取行情数据"}, ensure_ascii=False)

        # 确保 indicators 包含 patterns
        if not ctx.indicators.get("patterns"):
            from .indicators.patterns import detect_patterns
            ctx.indicators["patterns"] = detect_patterns(ctx.bars)

        from .strategies.playbooks import _patterns_drawings
        gid = "playbook:patterns"
        direction_filter = (direction or "all").lower().strip() or None
        drawings = _patterns_drawings(ctx, gid, min_strength=strength_val, direction_filter=direction_filter)

        patterns_found = len(ctx.indicators.get("patterns") or [])

        if drawings:
            try:
                get_market_store().save_analysis(
                    symbol, period, int(time.time() * 1000),
                    drawings=drawings,
                    narrative=f"形态标注 (strength>={strength_val})",
                    group_id=gid,
                )
            except Exception as e:
                logger.warning(f"形态标注落库失败: {e}")
            _emit({
                "type": "analysis_result",
                "symbol": symbol,
                "period": period,
                "groupId": gid,
                "drawings": drawings,
            })

        return json.dumps({
            "success": True,
            "patterns_found": patterns_found,
            "annotated_count": len(drawings),
            "groupId": gid,
            "min_strength": strength_val,
            "direction": direction_filter or "all",
        }, ensure_ascii=False)


def _round(v: Any, n: int = 4) -> float | None:
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


class AnalyzeSymbolTool(Tool):
    name = "analyze_symbol"
    description = (
        "一站式个股技术分析编排：单次调用聚合 K线摘要 + 核心指标(MA/MACD/RSI/BOLL/KDJ/ATR) + "
        "关键位 + 形态 patterns + SMC 结构 + 缠论 chanlun + 多周期共振 mtf，返回精炼研判上下文。"
        "read-only，不划线不落库。适合在正式研判前快速建立全局认知；"
        "随后可配合 apply_drawing_playbook 落图、emit_signal 产出信号。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "symbol": {"type": "string", "description": "标的代码"},
            "period": {"type": "string", "description": "周期，默认 1d"},
            "adjust": {"type": "string", "description": "复权：qfq/hfq/none，默认 qfq"},
        },
        "required": ["symbol"],
    }

    def run(self, symbol: str = "", period: str = "1d", adjust: str = "qfq", **kwargs: Any) -> str:
        ctx = _ensure_context(symbol, period, adjust=adjust)
        if ctx is None or not ctx.bars:
            return json.dumps({"success": False, "detail": f"无 {symbol}:{period} 行情数据"}, ensure_ascii=False)

        ind = ctx.indicators or {}
        last = ctx.bars[-1]
        ma = ind.get("ma") or {}
        macd = ind.get("macd") or {}
        boll = ind.get("boll") or {}
        kdj = ind.get("kdj") or {}
        structure = ind.get("structure") or {}
        chan = ind.get("chanlun") or {}
        mtf = ind.get("mtf") or {}
        lvl = ctx.levels or {}
        patterns = [
            p for p in (ind.get("patterns") or [])
            if int(p.get("strength", 1)) >= 2
        ][-6:]

        close = _round(last.get("close"))
        ma20 = _round(ma.get(20) if isinstance(ma, dict) else None, 2)
        ma60 = _round(ma.get(60) if isinstance(ma, dict) else None, 2)
        rsi = _round(ind.get("rsi"), 2)
        macd_hist = _round(macd.get("macd") if isinstance(macd, dict) else None, 4)

        # 多空 confluence 汇总（启发式，供 Agent 参考，非投资建议）
        bull: list[str] = []
        bear: list[str] = []
        if close is not None and ma20 is not None:
            (bull if close >= ma20 else bear).append(f"收盘{'站上' if close >= ma20 else '跌破'}MA20({ma20})")
        if ma20 is not None and ma60 is not None:
            (bull if ma20 >= ma60 else bear).append(f"MA20{'在' if ma20 >= ma60 else '低于'}MA60之{'上(多头排列)' if ma20 >= ma60 else '下(空头排列)'}")
        if macd_hist is not None:
            (bull if macd_hist >= 0 else bear).append(f"MACD柱{'翻红' if macd_hist >= 0 else '翻绿'}({macd_hist})")
        if rsi is not None:
            if rsi >= 70:
                bear.append(f"RSI超买({rsi})")
            elif rsi <= 30:
                bull.append(f"RSI超卖({rsi})")
        for bp in (chan.get("buy_points") or []):
            _name = {"first": "缠论一买", "second": "缠论二买", "third": "缠论三买"}.get(bp.get("type", ""), "缠论买点")
            bull.append(_name)
        for sp in (chan.get("sell_points") or []):
            _name = {"first": "缠论一卖", "second": "缠论二卖", "third": "缠论三卖"}.get(sp.get("type", ""), "缠论卖点")
            bear.append(_name)
        _trend_dir = ((chan.get("trend") or {}).get("direction"))
        if _trend_dir == "up":
            bull.append("缠论趋势向上")
        elif _trend_dir == "down":
            bear.append("缠论趋势向下")
        for dv in (chan.get("divergences") or []):
            (bull if dv.get("type") == "bull" else bear).append("底背驰" if dv.get("type") == "bull" else "顶背驰")
        # 梅开二度
        mk = ind.get("meikaierdu") or {}
        if mk.get("phase") == "ignition":
            bull.append(f"梅开二度再启动(量比{(mk.get('trigger') or {}).get('vol_ratio', '-')},评分{mk.get('score', 0)})")
        elif mk.get("phase") == "pullback" and (mk.get("pullback") or {}).get("ma20_held"):
            bull.append("梅开二度缩量回踩蓄势中")
        # 战法形态（trigger/breakout 类 → bull；中间态 → 关注提示）
        _pattern_phases = [
            ("longhuitou", "龙回头", {"trigger": "回踩企稳介入", "setup": "缩量回踩蓄势"}),
            ("laoyatou", "老鸭头", {"mouth": "鸭嘴张开起涨", "head": "鸭头回踩守MA60"}),
            ("vcp", "VCP波动收缩", {"breakout": "放量突破pivot", "contracting": "波动量能逐次收敛"}),
            ("liangzhu", "量柱黄金柱", {"trigger": "回踩柱顶企稳", "golden": "黄金柱确认"}),
            ("cuphandle", "杯柄形态", {"breakout": "放量突破柄沿", "handle": "柄部缩量整理"}),
            ("qixing", "旗形突破", {"breakout": "放量突破旗面上沿", "flag": "旗面缩量整理"}),
            ("wyckoff", "威科夫吸筹", {"sos": "SOS放量突破区间", "spring": "Spring假摔收回"}),
        ]
        for key, cname, phases in _pattern_phases:
            pd_ = ind.get(key) or {}
            ph = pd_.get("phase")
            if ph in phases:
                bull.append(f"{cname}:{phases[ph]}")
        hm = ind.get("harmonic") or {}
        if hm.get("pattern"):
            if hm.get("trigger") and hm.get("direction") == "bull":
                bull.append(f"谐波{hm['pattern']}:D点PRZ反转买入")
            elif hm.get("trigger") and hm.get("direction") == "bear":
                bear.append(f"谐波{hm['pattern']}:D点PRZ反转卖出")
            else:
                (bull if hm.get("direction") == "bull" else bear).append(f"谐波{hm['pattern']}:PRZ临近")
        for p in patterns:
            d = p.get("direction")
            if d == "bullish":
                bull.append(f"形态:{p.get('name', p.get('code'))}")
            elif d == "bearish":
                bear.append(f"形态:{p.get('name', p.get('code'))}")

        payload = {
            "success": True,
            "symbol": ctx.symbol,
            "period": period,
            "source": ctx.source,
            "bars_count": len(ctx.bars),
            "price": {
                "ts": int(last.get("ts", 0)),
                "open": _round(last.get("open")),
                "high": _round(last.get("high")),
                "low": _round(last.get("low")),
                "close": close,
                "volume": last.get("volume"),
            },
            "indicators": {
                "ma20": ma20, "ma60": ma60, "rsi": rsi,
                "macd": macd if isinstance(macd, dict) else None,
                "boll": boll if isinstance(boll, dict) else None,
                "kdj": kdj if isinstance(kdj, dict) else None,
                "atr": _round(ind.get("atr"), 4),
            },
            "levels": {
                "resistance": (lvl.get("resistanceZones") or [])[:3],
                "support": (lvl.get("supportZones") or [])[:3],
            },
            "patterns": patterns,
            "structure": {
                "bos": (structure.get("bos") or [])[-2:],
                "choch": (structure.get("choch") or [])[-2:],
                "orderBlocks": (structure.get("orderBlocks") or [])[-2:],
                "fvg": (structure.get("fvg") or [])[-2:],
            },
            "chanlun": {
                "centers": (chan.get("centers") or [])[-2:],
                "buy_points": chan.get("buy_points") or [],
                "sell_points": chan.get("sell_points") or [],
                "divergences": chan.get("divergences") or [],
                "trend": chan.get("trend") or {},
            },
            "meikaierdu": {
                "phase": mk.get("phase"),
                "neckline": mk.get("neckline"),
                "target": mk.get("target"),
                "score": mk.get("score"),
                "wave1": mk.get("wave1"),
                "pullback": mk.get("pullback"),
            },
            "trendlines": {
                "uptrend": ((ind.get("trendlines") or {}).get("uptrend")),
                "downtrend": ((ind.get("trendlines") or {}).get("downtrend")),
            },
            "battle_patterns": {
                key: {
                    "phase": (ind.get(key) or {}).get("phase"),
                    "stop": (ind.get(key) or {}).get("stop"),
                    "target": (ind.get(key) or {}).get("target"),
                    "trigger": (ind.get(key) or {}).get("trigger"),
                }
                for key in ("longhuitou", "laoyatou", "vcp", "liangzhu", "cuphandle", "qixing", "wyckoff")
            },
            "harmonic": {
                "pattern": hm.get("pattern"),
                "direction": hm.get("direction"),
                "prz": hm.get("prz"),
                "stop": hm.get("stop"),
                "target1": hm.get("target1"),
                "target2": hm.get("target2"),
            },
            "mtf": mtf,
            "interpret": ctx.interpret,
            "confluence": {"bull_factors": list(dict.fromkeys(bull)), "bear_factors": list(dict.fromkeys(bear))},
            "disclaimer": _DISCLAIMER,
        }
        return json.dumps(payload, ensure_ascii=False, default=str)


def _load_pattern_params(workspace: str) -> None:
    """从 workspace/pattern_params.yaml 加载战法检测器参数覆盖并全局生效。"""
    from pathlib import Path
    p = Path(workspace) / "pattern_params.yaml"
    if not p.exists():
        return
    try:
        import yaml
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        if isinstance(data, dict):
            from .indicators.snapshot import set_pattern_params
            set_pattern_params(data)
    except Exception as e:
        logger.warning(f"pattern_params.yaml 加载失败: {e}")


def register_market_tools(
    registry: ToolRegistry,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    workspace: str | None = None,
) -> None:
    """注册行情量化工具组到工具注册表。"""
    if on_event is not None:
        set_market_event_callback(on_event)
    if workspace is not None:
        try:
            get_market_store(workspace)
        except Exception as e:
            logger.warning(f"MarketStore 初始化失败: {e}")
        # 加载战法参数覆盖（workspace/pattern_params.yaml）
        _load_pattern_params(workspace)
    registry.register(GetKlineTool())
    registry.register(GetIndexKlineTool())
    registry.register(GetIndicatorsTool())
    registry.register(AnalyzeSymbolTool())
    registry.register(DetectLevelsTool())
    registry.register(FetchHistoryTool())
    registry.register(ListSymbolsTool())
    registry.register(ListIndicesTool())
    registry.register(RunStrategyTool())
    registry.register(ApplyPlaybookTool())
    registry.register(AnnotatePatternsTool())
    registry.register(DrawLineTool())
    registry.register(AddAnnotationTool())
    registry.register(EmitSignalTool())
    registry.register(ClearAnalysisTool())
