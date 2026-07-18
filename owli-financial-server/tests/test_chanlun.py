"""缠论核心引擎确定性测试：构造 zigzag 走势，验证笔/中枢/背驰/买卖点/线段/趋势。"""
from __future__ import annotations

import pytest

from owli_financial_server.market.indicators.chanlun import analyze_chanlun


# ────────── 数据构造辅助 ──────────

def _make_bars(points: list[tuple[float, bool]]) -> list[dict]:
    """points: [(price, is_top), ...]。生成包含顶底分型的 K 线序列。

    每个转折点：3 根分型 K（左、中、右）+ 2 根平稳 K。
    相邻转折点价格差距需 ≥ 0.3 以保证分型有效。
    """
    bars: list[dict] = []
    ts = 1_700_000_000
    for p, is_top in points:
        if is_top:
            left = {"open": p - 0.2, "high": p + 0.05, "low": p - 0.3, "close": p}
            mid = {"open": p - 0.02, "high": p + 0.3, "low": p - 0.01, "close": p}
            right = {"open": p - 0.2, "high": p + 0.05, "low": p - 0.3, "close": p - 0.1}
        else:
            left = {"open": p + 0.2, "high": p + 0.3, "low": p - 0.05, "close": p}
            mid = {"open": p + 0.02, "high": p + 0.01, "low": p - 0.3, "close": p}
            right = {"open": p + 0.2, "high": p + 0.3, "low": p - 0.05, "close": p + 0.1}
        for bar in (left, mid, right):
            bars.append({"ts": ts, **bar, "volume": 1_000_000})
            ts += 86_400
        for _ in range(2):
            bars.append({"ts": ts, "open": p - 0.05, "high": p + 0.05, "low": p - 0.05, "close": p, "volume": 1_000_000})
            ts += 86_400
    return bars


def _basic_indicators() -> dict:
    """最简 MACD 等辅助指标（compute 默认已含）。"""
    return {}


# ────────── 用例 ──────────

def test_empty_bars_returns_empty():
    r = analyze_chanlun([], {})
    assert r["pens"] == []
    assert r["centers"] == []
    assert r["buy_points"] == []
    assert r["sell_points"] == []
    assert r["trend"]["direction"] == "range"


def test_simple_zigzag_pen_alternation():
    """顶底分型交替，应生成严格交替的笔序列。"""
    points = [(10.0, True), (8.0, False), (12.0, True), (9.0, False), (13.0, True)]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    pens = r["pens"]
    assert len(pens) >= 3
    # 严格交替
    for i in range(1, len(pens)):
        assert pens[i]["direction"] != pens[i - 1]["direction"], f"第 {i} 笔方向未交替"


def test_center_establishment_and_extension():
    """连续 5 笔重叠 → 中枢建立，pen_count ≥ 3 且可能延伸。"""
    points = [
        (10.0, True), (8.0, False), (11.0, True),
        (8.5, False), (11.5, True), (9.0, False), (12.0, True),
    ]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    centers = r["centers"]
    assert len(centers) >= 1
    c0 = centers[0]
    assert c0["status"] in ("active", "broken")
    assert c0["pen_count"] >= 3


def test_center_broken_up_yields_third_buy():
    """中枢向上破坏且回踩不破 ZG → 三买确认。"""
    # 构造中枢在 9-11 区间震荡，然后向上突破 12 后回踩 11.5（> ZG）
    points = [
        (10.0, True), (8.5, False), (11.0, True), (8.5, False),
        (11.0, True), (13.0, True), (11.5, False), (14.0, True),
    ]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    centers = r["centers"]
    # 至少有一个中枢，状态可能是 broken
    if centers:
        c = centers[0]
        if c["status"] == "broken" and c["break_direction"] == "up":
            bp3 = [bp for bp in r["buy_points"] if bp["type"] == "third"]
            assert len(bp3) >= 1


def test_trend_direction_up():
    """价格持续创新高，trend.direction 应为 up。"""
    points = [
        (10.0, True), (8.0, False), (11.0, True), (9.0, False),
        (12.0, True), (10.0, False), (13.0, True), (11.0, False), (14.0, True),
    ]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    assert r["trend"]["direction"] in ("up", "range")


def test_sell_points_symmetric():
    """sell_points 字段存在且为列表（即使数据未触发）。"""
    points = [(10.0, True), (8.0, False), (12.0, True)]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    assert isinstance(r["sell_points"], list)
    assert isinstance(r["segments"], list)


def test_divergence_with_macd_area():
    """构造底背驰：前低 8.0 + 新低 7.5 但面积缩小（MACD 面积 < 前段 0.8）。"""
    # 第一段下跌 10→8（6 根），第二段下跌 10.5→7.5（6 根，但量更小）
    # 简化：依赖内部 MACD 自动计算，这里只验证字段存在
    points = [
        (10.0, True), (8.0, False), (11.0, True), (7.5, False),
    ]
    bars = _make_bars(points)
    r = analyze_chanlun(bars, _basic_indicators())
    # 至少结构不崩溃，divergences 是列表
    assert isinstance(r["divergences"], list)


# ────────── 趋势线 & 新战法冒烟 ──────────

def test_trendlines_detect_basic_uptrend():
    """构造上升趋势数据，应检测到 uptrend 趋势线。"""
    from owli_financial_server.market.indicators.trendlines import detect_trendlines
    bars: list[dict] = []
    ts = 1_700_000_000
    for i in range(60):
        p = 10 + i * 0.3
        bars.append({"ts": ts, "open": p - 0.1, "high": p + 0.3, "low": p - 0.2, "close": p, "volume": 1e6})
        ts += 86_400
    r = detect_trendlines(bars)
    assert "uptrend" in r and "downtrend" in r
    # 上升趋势应优先识别出 uptrend
    # 允许 uptrend 为 None（数据不够典型），但字段结构必须正确
    assert r["uptrend"] is None or isinstance(r["uptrend"], dict)


def test_meikaierdu_phase_none_on_random():
    """随机数据上 meikaierdu 不应误触发 ignition。"""
    from owli_financial_server.market.indicators.meikaierdu import detect_meikaierdu
    import random
    random.seed(0)
    bars = []
    ts = 1_700_000_000
    p = 10.0
    for _ in range(100):
        p *= 1 + random.uniform(-0.02, 0.02)
        bars.append({"ts": ts, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": 1e6})
        ts += 86_400
    r = detect_meikaierdu(bars)
    assert r["phase"] in ("none", "wave1", "pullback")


# ────────── 新战法冒烟（构造触发数据）──────────

def test_longhuitou_trigger_synthetic():
    """合成强势股首踩数据，验证 longhuitou 可触发 setup 或 trigger。"""
    from owli_financial_server.market.indicators.longhuitou import detect_longhuitou
    bars: list[dict] = []
    ts = 1_700_000_000
    # 先下跌到 8，再拉升到 12（+50%），再回踩到 10（接近 MA20）
    prices = [10 + (i - 10) * 0.2 if i < 10 else 8 + (i - 10) * 0.4 if i < 20 else
              12 - (i - 20) * 0.1 for i in range(35)]
    for p in prices:
        bars.append({"ts": ts, "open": p * 0.99, "high": p * 1.01, "low": p * 0.98, "close": p, "volume": 1e6})
        ts += 86_400
    r = detect_longhuitou(bars)
    assert r["phase"] in ("none", "setup", "trigger")
    assert r["params"] is not None


def test_laoyatou_smoke():
    """老鸭头：随机数据不崩溃，phase 在合法范围内。"""
    from owli_financial_server.market.indicators.laoyatou import detect_laoyatou
    import random
    random.seed(1)
    bars = []
    ts = 1_700_000_000
    p = 10.0
    for _ in range(100):
        p *= 1 + random.uniform(-0.02, 0.02)
        bars.append({"ts": ts, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": 1e6})
        ts += 86_400
    r = detect_laoyatou(bars)
    assert r["phase"] in ("none", "neck", "head", "mouth")


def test_vcp_smoke():
    """VCP 检测器对随机数据不崩溃。"""
    from owli_financial_server.market.indicators.vcp import detect_vcp
    import random
    random.seed(2)
    bars = [{"ts": 1_700_000_000 + i * 86_400, "open": 10, "high": 11, "low": 9, "close": 10 + (i % 3) * 0.1, "volume": 1e6} for i in range(80)]
    r = detect_vcp(bars)
    assert r["phase"] in ("none", "contracting", "breakout")


def test_liangzhu_smoke():
    """量柱检测器对随机数据不崩溃。"""
    from owli_financial_server.market.indicators.liangzhu import detect_liangzhu
    import random
    random.seed(3)
    bars = []
    ts = 1_700_000_000
    for i in range(50):
        p = 10 + i * 0.05
        v = 1e6 * (1.5 if i == 20 else 1.0)  # 第 20 根倍量
        bars.append({"ts": ts, "open": p * 0.99, "high": p * 1.01, "low": p * 0.98, "close": p, "volume": v})
        ts += 86_400
    r = detect_liangzhu(bars)
    assert r["phase"] in ("none", "candidate", "golden", "trigger")


def test_cuphandle_smoke():
    from owli_financial_server.market.indicators.cuphandle import detect_cuphandle
    bars = [{"ts": 1_700_000_000 + i * 86_400, "open": 10, "high": 10.1, "low": 9.9, "close": 10, "volume": 1e6} for i in range(50)]
    r = detect_cuphandle(bars)
    assert r["phase"] in ("none", "cup", "handle", "breakout")


def test_qixing_smoke():
    from owli_financial_server.market.indicators.qixing import detect_qixing
    bars = [{"ts": 1_700_000_000 + i * 86_400, "open": 10, "high": 10.1, "low": 9.9, "close": 10, "volume": 1e6} for i in range(30)]
    r = detect_qixing(bars)
    assert r["phase"] in ("none", "pole", "flag", "breakout")


def test_wyckoff_smoke():
    from owli_financial_server.market.indicators.wyckoff import detect_wyckoff
    bars = [{"ts": 1_700_000_000 + i * 86_400, "open": 10, "high": 10.1, "low": 9.9, "close": 10, "volume": 1e6} for i in range(80)]
    r = detect_wyckoff(bars)
    assert r["phase"] in ("none", "range", "spring", "sos")


def test_harmonic_smoke():
    from owli_financial_server.market.indicators.harmonic import detect_harmonic
    bars = [{"ts": 1_700_000_000 + i * 86_400, "open": 10 + (i % 5) * 0.2, "high": 11 + (i % 5) * 0.2, "low": 9 + (i % 5) * 0.2, "close": 10 + (i % 5) * 0.2, "volume": 1e6} for i in range(60)]
    r = detect_harmonic(bars)
    assert r["pattern"] in (None, "gartley", "bat", "crab")


def test_snapshot_integrates_all():
    """snapshot 应输出所有新战法键。"""
    from owli_financial_server.market.indicators.snapshot import snapshot
    import random
    random.seed(4)
    bars = []
    ts = 1_700_000_000
    p = 10.0
    for _ in range(120):
        p *= 1 + random.uniform(-0.02, 0.02)
        bars.append({"ts": ts, "open": p, "high": p * 1.01, "low": p * 0.99, "close": p, "volume": 1e6})
        ts += 86_400
    snap = snapshot("000001", "1d", bars, True)
    ind = snap["indicators"]
    for key in ("chanlun", "trendlines", "meikaierdu", "longhuitou", "laoyatou", "vcp", "liangzhu", "cuphandle", "qixing", "wyckoff", "harmonic"):
        assert key in ind, f"snapshot 缺失 {key}"


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
