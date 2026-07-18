"""个股情绪分析评分与解读测试（纯函数，无网络依赖）。"""
from __future__ import annotations

from owli_financial_server.analysis.sentiment import (
    _build_dimension_interpretations,
    _clamp_score,
    _classify_news_sentiment,
    _compute_sentiment_summary,
    _detect_signals,
    _fmt_money,
    _grade,
)


# ── 构造辅助 ──

def _fund_flow(**over):
    base = {
        "main_net": None, "main_net_pct": None,
        "huge_order_net": None, "big_order_net": None,
        "turnover_rate": None, "avg_turnover_5d": None,
        "consecutive_days": 0, "trend": "neutral",
        "total_5d_main_net": None, "recent": [],
    }
    base.update(over)
    return base


def _volume_price(**over):
    base = {
        "close": 10.0, "change_pct": None, "change_5d_pct": None,
        "volume_ratio": None, "consecutive_up": 0, "consecutive_down": 0,
        "limit_up_count": 0, "limit_down_count": 0,
    }
    base.update(over)
    return base


def _news(**over):
    base = {
        "total": 0, "positive": 0, "negative": 0, "neutral": 0,
        "score": 0, "hot_keywords": [], "recent": [],
    }
    base.update(over)
    return base


def _dt(**over):
    base = {
        "listed": False, "recent_count": 0, "net_buy": None,
        "buy_amount": None, "sell_amount": None,
        "latest_date": None, "reason": None, "recent": [],
    }
    base.update(over)
    return base


def _dim(summary, key):
    return next(d for d in summary["dimensions"] if d["key"] == key)


# ── 基础工具函数 ──

def test_grade_boundaries():
    assert _grade(70) == "情绪亢奋"
    assert _grade(55) == "情绪偏热"
    assert _grade(40) == "情绪中性"
    assert _grade(25) == "情绪偏冷"
    assert _grade(24.9) == "情绪冰点"


def test_clamp_score():
    assert _clamp_score(120) == 100
    assert _clamp_score(-5) == 0
    assert _clamp_score(48.3) == 48.3


def test_fmt_money():
    assert _fmt_money(1.13e8) == "1.13亿"
    assert _fmt_money(-11475000) == "-1147.50万"
    assert _fmt_money(None) == "—"


def test_classify_news_sentiment():
    assert _classify_news_sentiment("公司业绩预增，中标大额订单") == "positive"
    assert _classify_news_sentiment("涉嫌违规被立案调查") == "negative"
    assert _classify_news_sentiment("公司发布日常经营公告") == "neutral"


# ── 评分体系 ──

def test_unlisted_dragon_tiger_not_penalized():
    """核心修复：龙虎榜未上榜不再压分，权重让渡，coverage=0.85。"""
    ff = _fund_flow(main_net=-11475000.0, trend="outflow",
                    consecutive_days=1, avg_turnover_5d=1.74,
                    total_5d_main_net=-11475000.0)
    vp = _volume_price(change_pct=-0.71, change_5d_pct=3.86,
                       volume_ratio=1.18, consecutive_up=3)
    ns = _news(total=20, positive=8, negative=0, neutral=12, score=0.4)
    dt = _dt()  # 未上榜

    s = _compute_sentiment_summary(ff, vp, dt, ns)

    assert s["coverage"] == 0.85
    assert _dim(s, "dragon_tiger")["available"] is False
    assert _dim(s, "dragon_tiger")["score"] is None
    # 维度分：资金 31.0 / 量价 53.9 / 舆情 66.0
    assert _dim(s, "fund_flow")["score"] == 31.0
    assert abs(_dim(s, "volume_price")["score"] - 53.9) < 0.1
    assert _dim(s, "news_sentiment")["score"] == 66.0
    # 综合 = (31*35 + 53.87*25 + 66*25) / 85 ≈ 48.0
    assert abs(s["score"] - 48.0) < 0.2
    assert s["grade"] == "情绪中性"
    # 得分理由非空且带分值
    assert any("-15" in r for r in _dim(s, "fund_flow")["reasons"])


def test_all_dims_available_full_coverage():
    ff = _fund_flow(main_net=5e7, trend="inflow", consecutive_days=3,
                    huge_order_net=3e7, big_order_net=2e7, avg_turnover_5d=5.0)
    vp = _volume_price(change_pct=3.2, volume_ratio=2.0, consecutive_up=3)
    ns = _news(total=10, positive=6, negative=1, neutral=3, score=0.5)
    dt = _dt(listed=True, recent_count=2, net_buy=8e7)

    s = _compute_sentiment_summary(ff, vp, dt, ns)
    assert s["coverage"] == 1.0
    assert all(d["available"] for d in s["dimensions"])
    # 龙虎榜：50 + 20(净买入) + 10(多次上榜) = 80
    assert _dim(s, "dragon_tiger")["score"] == 80.0
    # 资金面明显偏多：50+15+12+8+3 = 88
    assert _dim(s, "fund_flow")["score"] == 88.0
    assert s["score"] > 55
    assert "龙虎榜净买入" in s["tags"]
    assert "大单超大单齐流入" in s["tags"]


def test_missing_all_dims_falls_back_neutral():
    s = _compute_sentiment_summary(None, None, None, None)
    assert s["score"] == 50.0
    assert s["coverage"] == 0.0
    assert s["grade"] == "情绪中性"
    assert all(not d["available"] for d in s["dimensions"])
    assert all(d["reasons"] for d in s["dimensions"])


def test_news_zero_total_excluded():
    ns = _news(total=0)
    s = _compute_sentiment_summary(_fund_flow(), _volume_price(), _dt(), ns)
    assert _dim(s, "news_sentiment")["available"] is False
    # 可用维度=资金(35)+量价(25)，空新闻与未上榜龙虎榜均不参与
    assert s["coverage"] == 0.6


def test_dimension_scores_within_bounds():
    """极端输入下所有维度分都在 0-100 内。"""
    ff = _fund_flow(main_net=-9e8, trend="outflow", consecutive_days=10,
                    huge_order_net=-5e8, big_order_net=-4e8, avg_turnover_5d=20.0)
    vp = _volume_price(change_pct=-20.0, volume_ratio=6.0,
                       consecutive_down=10, limit_down_count=5)
    ns = _news(total=10, positive=0, negative=10, neutral=0, score=-1.0)
    dt = _dt(listed=True, recent_count=1, net_buy=-9e8)
    s = _compute_sentiment_summary(ff, vp, dt, ns)
    for d in s["dimensions"]:
        if d["available"]:
            assert 0 <= d["score"] <= 100
    assert 0 <= s["score"] <= 100
    assert s["grade"] == "情绪冰点"


def test_tags_deduplicated_and_compatible():
    ff = _fund_flow(main_net=1e7, trend="inflow", consecutive_days=4,
                    huge_order_net=5e6, big_order_net=3e6, avg_turnover_5d=9.0)
    vp = _volume_price(change_pct=9.9, volume_ratio=3.5, consecutive_up=4,
                       limit_up_count=2)
    ns = _news(total=10, positive=6, negative=1, neutral=3, score=0.5)
    s = _compute_sentiment_summary(ff, vp, None, ns)
    tags = s["tags"]
    assert len(tags) == len(set(tags))
    for expected in ("主力净流入", "连续4日净流入", "大单超大单齐流入",
                     "高换手", "涨停", "巨量", "连涨4日", "近期2次涨停", "舆情偏多"):
        assert expected in tags


# ── 背离 / 共振检测 ──

def test_divergence_price_up_fund_out():
    ff = _fund_flow(main_net=-1e7, trend="outflow", consecutive_days=2)
    vp = _volume_price(change_pct=1.5, consecutive_up=3)
    signals = _detect_signals(ff, vp, None, None)
    assert any("获利了结" in s for s in signals)


def test_divergence_volume_stagnation():
    vp = _volume_price(change_pct=0.3, volume_ratio=2.5)
    signals = _detect_signals(None, vp, None, None)
    assert any("放量滞涨" in s for s in signals)


def test_divergence_warm_news_cold_money():
    ff = _fund_flow(main_net=-1e7, trend="outflow", consecutive_days=1)
    ns = _news(total=10, positive=6, negative=1, neutral=3, score=0.5)
    signals = _detect_signals(ff, None, None, ns)
    assert any("利好兑现" in s for s in signals)


def test_resonance_bullish():
    ff = _fund_flow(main_net=1e7, trend="inflow", consecutive_days=2)
    vp = _volume_price(change_pct=2.0, volume_ratio=1.8)
    ns = _news(total=10, positive=5, negative=2, neutral=3, score=0.3)
    signals = _detect_signals(ff, vp, None, ns)
    assert any("共振信号" in s and "多头" in s for s in signals)


def test_resonance_bearish():
    ff = _fund_flow(main_net=-1e7, trend="outflow", consecutive_days=2)
    vp = _volume_price(change_pct=-2.0, volume_ratio=1.8)
    ns = _news(total=10, positive=1, negative=6, neutral=3, score=-0.5)
    signals = _detect_signals(ff, vp, None, ns)
    assert any("共振信号" in s and "承压" in s for s in signals)


def test_no_signals_when_quiet():
    ff = _fund_flow(main_net=1e4, trend="inflow", consecutive_days=1)
    vp = _volume_price(change_pct=-0.5, volume_ratio=1.0)
    s = _compute_sentiment_summary(ff, vp, _dt(), _news())
    assert any("未见明显背离或共振" in p for p in s["report"])


# ── 解读生成 ──

def test_interpretations_attached_and_meaningful():
    ff = _fund_flow(main_net=-11475000.0, trend="outflow", consecutive_days=1,
                    avg_turnover_5d=1.74, total_5d_main_net=-11475000.0)
    vp = _volume_price(close=93.47, change_pct=-0.71, change_5d_pct=3.86,
                       volume_ratio=1.18, consecutive_up=3)
    dt = _dt()
    ns = _news(total=20, positive=8, negative=0, neutral=12, score=0.4,
               hot_keywords=[{"keyword": "合作", "count": 2, "sentiment": "positive"}])
    _build_dimension_interpretations(ff, vp, dt, ns)

    assert "净流出" in ff["interpretation"] and "1147.50万" in ff["interpretation"]
    assert "93.47" in vp["interpretation"]
    assert "已连续上涨3日" in vp["interpretation"]
    assert "未登上龙虎榜" in dt["interpretation"]
    assert "偏多" in ns["interpretation"] and "「合作」" in ns["interpretation"]


def test_interpretation_dragon_tiger_listed():
    dt = _dt(listed=True, recent_count=2, net_buy=5e7,
             latest_date="2026-07-15", reason="日涨幅偏离值达7%")
    _build_dimension_interpretations(None, None, dt, None)
    text = dt["interpretation"]
    assert "2次" in text and "2026-07-15" in text and "净买入" in text


def test_report_structure_complete():
    ff = _fund_flow(main_net=-11475000.0, trend="outflow", consecutive_days=1,
                    avg_turnover_5d=1.74)
    vp = _volume_price(change_pct=-0.71, volume_ratio=1.18, consecutive_up=3)
    ns = _news(total=20, positive=8, negative=0, neutral=12, score=0.4)
    dt = _dt()
    _build_dimension_interpretations(ff, vp, dt, ns)
    s = _compute_sentiment_summary(ff, vp, dt, ns)

    report = s["report"]
    assert isinstance(report, list) and len(report) >= 5
    assert "综合情绪评分" in report[0] and "覆盖率" in report[0]
    # 分维度展开
    assert any("资金面维度" in p for p in report)
    assert any("量价维度" in p for p in report)
    assert any("舆情维度" in p for p in report)
    # 未上榜龙虎榜说明
    assert any("龙虎榜维度" in p and "未上榜" in p for p in report)
    # 背离信号（价涨资退 + 舆情暖资金冷）
    assert any("获利了结" in p for p in report)
    assert any("利好兑现" in p for p in report)
    # 覆盖率 < 1 → 关注点提示
    assert any("关注点" in p for p in report)


def test_verdict_backward_compatible():
    """保留的一句话结论字段仍按原语义生成。"""
    ff = _fund_flow(main_net=1e7, trend="inflow", consecutive_days=1)
    vp = _volume_price(change_pct=1.2, volume_ratio=1.6)
    ns = _news(total=10, positive=6, negative=1, neutral=3, score=0.5)
    s = _compute_sentiment_summary(ff, vp, None, ns)
    assert "资金面主力净流入" in s["verdict"]
    assert "放量" in s["verdict"] and "上涨" in s["verdict"]
    assert "舆情偏多" in s["verdict"]
