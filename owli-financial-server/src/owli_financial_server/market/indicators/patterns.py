"""K 线形态识别：talib 全量 CDL* 函数聚合。

未安装 talib 时返回空列表，不影响主流程。返回结构：
[{ts, name, direction: bullish|bearish|neutral, strength: 1-3}]
"""
from __future__ import annotations

from typing import Any

try:  # pragma: no cover
    import numpy as _np  # type: ignore
    import talib as _talib  # type: ignore
    from talib import abstract as _abstract  # type: ignore

    _HAS_TALIB = True
except Exception:  # pragma: no cover
    _np = None  # type: ignore
    _talib = None  # type: ignore
    _abstract = None  # type: ignore
    _HAS_TALIB = False


# 中文名简表（未列出者用英文原名）
_CN_NAMES: dict[str, str] = {
    "CDL2CROWS": "两只乌鸦",
    "CDL3BLACKCROWS": "三只乌鸦",
    "CDL3INSIDE": "三内部形态",
    "CDL3LINESTRIKE": "三线打击",
    "CDL3OUTSIDE": "三外部形态",
    "CDL3STARSINSOUTH": "南方三星",
    "CDL3WHITESOLDIERS": "三白兵",
    "CDLABANDONEDBABY": "弃婴",
    "CDLADVANCEBLOCK": "推进受阻",
    "CDLBELTHOLD": "捉腰带线",
    "CDLBREAKAWAY": "脱离",
    "CDLCLOSINGMARUBOZU": "收盘光头光脚",
    "CDLCONCEALBABYSWALL": "藏婴吞没",
    "CDLCOUNTERATTACK": "反击线",
    "CDLDARKCLOUDCOVER": "乌云盖顶",
    "CDLDOJI": "十字线",
    "CDLDOJISTAR": "十字星",
    "CDLDRAGONFLYDOJI": "蜻蜓十字",
    "CDLENGULFING": "吞没",
    "CDLEVENINGDOJISTAR": "黄昏十字星",
    "CDLEVENINGSTAR": "黄昏之星",
    "CDLGRAVESTONEDOJI": "墓碑十字",
    "CDLHAMMER": "锤子线",
    "CDLHANGINGMAN": "上吊线",
    "CDLHARAMI": "孕线",
    "CDLHARAMICROSS": "十字孕线",
    "CDLHIGHWAVE": "长脚十字",
    "CDLHIKKAKE": "陷阱",
    "CDLHOMINGPIGEON": "家鸽",
    "CDLIDENTICAL3CROWS": "三胞胎乌鸦",
    "CDLINNECK": "颈内线",
    "CDLINVERTEDHAMMER": "倒锤子",
    "CDLKICKING": "反冲形态",
    "CDLLONGLEGGEDDOJI": "长脚十字",
    "CDLLONGLINE": "长实体",
    "CDLMARUBOZU": "光头光脚",
    "CDLMATCHINGLOW": "相同低价",
    "CDLMORNINGDOJISTAR": "早晨十字星",
    "CDLMORNINGSTAR": "早晨之星",
    "CDLONNECK": "颈上线",
    "CDLPIERCING": "刺透形态",
    "CDLRICKSHAWMAN": "黄包车夫",
    "CDLSHOOTINGSTAR": "流星",
    "CDLSHORTLINE": "短实体",
    "CDLSPINNINGTOP": "陀螺",
    "CDLSTALLEDPATTERN": "停顿形态",
    "CDLSTICKSANDWICH": "条形三明治",
    "CDLTAKURI": "探水竿",
    "CDLTASUKIGAP": "跳空并列阴阳线",
    "CDLTHRUSTING": "插入",
    "CDLTRISTAR": "三星",
    "CDLUNIQUE3RIVER": "奇特三河床",
    "CDLUPSIDEGAP2CROWS": "向上跳空两只乌鸦",
    "CDLXSIDEGAP3METHODS": "跳空三法",
}


def detect_patterns(bars: list[dict[str, Any]], lookback: int = 60) -> list[dict[str, Any]]:
    """检测所有 talib CDL* 形态并返回命中列表。lookback 控制只返回近 N 根内的结果。"""
    if not _HAS_TALIB or not bars or len(bars) < 5:
        return []
    opens = _np.array([float(b["open"]) for b in bars], dtype=float)
    highs = _np.array([float(b["high"]) for b in bars], dtype=float)
    lows = _np.array([float(b["low"]) for b in bars], dtype=float)
    closes = _np.array([float(b["close"]) for b in bars], dtype=float)
    ts_list = [int(b.get("ts", 0)) for b in bars]

    # 收集所有 CDL* 函数
    fn_names: list[str] = []
    try:
        for name in _talib.get_function_groups().get("Pattern Recognition", []):
            fn_names.append(name)
    except Exception:
        fn_names = [n for n in dir(_talib) if n.startswith("CDL")]

    results: list[dict[str, Any]] = []
    for name in fn_names:
        fn = getattr(_talib, name, None)
        if fn is None:
            continue
        try:
            arr = fn(opens, highs, lows, closes)
        except Exception:
            continue
        # 只记录非零值（|>=100| 表明强烈信号，|100| bullish, |-100| bearish）
        for i, v in enumerate(arr):
            if v == 0 or v != v:  # NaN 或 0 跳过
                continue
            direction = "bullish" if v > 0 else "bearish"
            strength = 3 if abs(v) >= 200 else 2 if abs(v) >= 100 else 1
            results.append({
                "ts": ts_list[i],
                "name": _CN_NAMES.get(name, name),
                "code": name,
                "direction": direction,
                "strength": strength,
            })
    # 只保留近 lookback 根内命中（避免过多噪声），按时间升序
    if bars:
        min_ts = ts_list[max(0, len(ts_list) - lookback)]
        results = [r for r in results if r["ts"] >= min_ts]
    results.sort(key=lambda r: r["ts"])
    return results
