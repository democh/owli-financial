"""基础技术指标 + 客观解读。

MA/EMA/RSI/MACD/BOLL/ATR/KDJ + 新增 CCI/OBV/VWAP/StochRSI。
优先使用 talib（更快、更精准），未安装时回退纯 Python 实现，接口一致。
"""
from __future__ import annotations

from typing import Any

try:  # pragma: no cover
    import numpy as _np  # type: ignore

    _HAS_NUMPY = True
except Exception:  # pragma: no cover
    _np = None  # type: ignore
    _HAS_NUMPY = False

try:  # pragma: no cover
    import talib as _talib  # type: ignore

    _HAS_TALIB = True
except Exception:  # pragma: no cover
    _talib = None  # type: ignore
    _HAS_TALIB = False


# ── 纯 Python 兜底实现 ─────────────────────────────────────────

def _sma(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def _ema_series(values: list[float], period: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (period + 1)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def _ema(values: list[float], period: int) -> float | None:
    if len(values) < period:
        return None
    return _ema_series(values, period)[-1]


def _rsi(values: list[float], period: int = 14) -> float | None:
    if len(values) <= period:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(-period, 0):
        diff = values[i] - values[i - 1]
        if diff >= 0:
            gains += diff
        else:
            losses -= diff
    avg_gain = gains / period
    avg_loss = losses / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1 + rs))


def _macd(values: list[float]) -> dict[str, float] | None:
    if len(values) < 26:
        return None
    ema12 = _ema_series(values, 12)
    ema26 = _ema_series(values, 26)
    n = min(len(ema12), len(ema26))
    dif_series = [ema12[-n + i] - ema26[-n + i] for i in range(n)]
    dea_series = _ema_series(dif_series, 9)
    dif = dif_series[-1]
    dea = dea_series[-1]
    return {"dif": dif, "dea": dea, "macd": (dif - dea) * 2}


def _boll(values: list[float], period: int = 20, mult: float = 2.0) -> dict[str, float] | None:
    if len(values) < period:
        return None
    window = values[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    std = var ** 0.5
    return {"mid": mid, "upper": mid + mult * std, "lower": mid - mult * std}


def _atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float | None:
    if len(closes) <= period:
        return None
    trs = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    return sum(trs[-period:]) / period


def _kdj(
    highs: list[float], lows: list[float], closes: list[float],
    n: int = 9,
) -> dict[str, float] | None:
    if len(closes) < n:
        return None
    k, d = 50.0, 50.0
    start = max(1, len(closes) - 60)
    for i in range(start, len(closes) + 1):
        window_h = highs[max(0, i - n):i]
        window_l = lows[max(0, i - n):i]
        c = closes[i - 1]
        hh = max(window_h)
        ll = min(window_l)
        rsv = 50.0 if hh == ll else (c - ll) / (hh - ll) * 100
        k = 2 / 3 * k + 1 / 3 * rsv
        d = 2 / 3 * d + 1 / 3 * k
    j = 3 * k - 2 * d
    return {"k": k, "d": d, "j": j}


def _cci(highs: list[float], lows: list[float], closes: list[float], period: int = 20) -> float | None:
    if len(closes) < period:
        return None
    tp = [(highs[i] + lows[i] + closes[i]) / 3 for i in range(len(closes))]
    window = tp[-period:]
    sma = sum(window) / period
    mad = sum(abs(x - sma) for x in window) / period
    if mad == 0:
        return 0.0
    return (tp[-1] - sma) / (0.015 * mad)


def _obv(closes: list[float], volumes: list[float]) -> float | None:
    if len(closes) < 2 or len(volumes) < 2:
        return None
    obv = 0.0
    for i in range(1, len(closes)):
        if closes[i] > closes[i - 1]:
            obv += volumes[i]
        elif closes[i] < closes[i - 1]:
            obv -= volumes[i]
    return obv


def _vwap(highs: list[float], lows: list[float], closes: list[float], volumes: list[float]) -> float | None:
    if not closes or sum(volumes) == 0:
        return None
    num = 0.0
    den = 0.0
    for i in range(len(closes)):
        tp = (highs[i] + lows[i] + closes[i]) / 3
        num += tp * volumes[i]
        den += volumes[i]
    return num / den if den else None


def _donchian_channel(highs: list[float], lows: list[float], period: int = 20) -> dict[str, float] | None:
    """唐奇安通道：N 周期最高/最低价构成的通道。"""
    if len(highs) < period or len(lows) < period:
        return None
    upper = max(highs[-period:])
    lower = min(lows[-period:])
    return {"upper": upper, "lower": lower, "mid": (upper + lower) / 2}


def _bandwidth(closes: list[float], period: int = 20, mult: float = 2.0) -> dict[str, Any] | None:
    """布林带宽 + 收缩判断：带宽收窄至阈值以下视为 squeeze。"""
    boll = _boll(closes, period, mult)
    if not boll or not boll["mid"]:
        return None
    bw = (boll["upper"] - boll["lower"]) / boll["mid"]
    threshold = 0.05
    return {"bandwidth": round(bw, 6), "squeeze": bw < threshold, "threshold": threshold}


def _detect_rsi_divergence(
    bars: list[dict[str, Any]], closes: list[float], lookback: int = 30,
) -> dict[str, Any] | None:
    """RSI 背离检测：价格创新低/高但 RSI 未创新低/高。

    返回 {type: 'bull_div'|'bear_div'|None, price_low1, price_low2, rsi_low1, rsi_low2}。
    """
    if len(closes) < lookback + 14:
        return None
    seg = closes[-lookback:]
    seg_bars = bars[-lookback:]
    # 找两个最低点
    lows_idx = sorted(range(len(seg)), key=lambda i: seg[i])[:4]
    lows_idx.sort()
    if len(lows_idx) < 2:
        return None
    idx1 = lows_idx[0]
    idx2 = lows_idx[-1]
    if idx2 - idx1 < 5:  # 两个低点太近，跳过
        return None
    price_low1 = seg[idx1]
    price_low2 = seg[idx2]
    rsi1 = _rsi(closes[:len(closes) - lookback + idx1 + 1], 14)
    rsi2 = _rsi(closes[:len(closes) - lookback + idx2 + 1], 14)
    if rsi1 is None or rsi2 is None:
        return None
    # 底背离：价格创新低但 RSI 未创新低
    if price_low2 < price_low1 and rsi2 > rsi1:
        ts1 = int(seg_bars[idx1].get("ts", 0))
        ts2 = int(seg_bars[idx2].get("ts", 0))
        return {
            "type": "bull_div",
            "price_low1": price_low1, "price_low2": price_low2,
            "rsi_low1": rsi1, "rsi_low2": rsi2,
            "ts1": ts1, "ts2": ts2,
        }
    # 顶背离：价格创新高但 RSI 未创新高
    highs_idx = sorted(range(len(seg)), key=lambda i: seg[i], reverse=True)[:4]
    highs_idx.sort()
    if len(highs_idx) >= 2:
        h_idx1 = highs_idx[0]
        h_idx2 = highs_idx[-1]
        if h_idx2 - h_idx1 >= 5:
            price_hi1 = seg[h_idx1]
            price_hi2 = seg[h_idx2]
            rhi1 = _rsi(closes[:len(closes) - lookback + h_idx1 + 1], 14)
            rhi2 = _rsi(closes[:len(closes) - lookback + h_idx2 + 1], 14)
            if rhi1 and rhi2 and price_hi2 > price_hi1 and rhi2 < rhi1:
                ts1 = int(seg_bars[h_idx1].get("ts", 0))
                ts2 = int(seg_bars[h_idx2].get("ts", 0))
                return {
                    "type": "bear_div",
                    "price_low1": price_hi1, "price_low2": price_hi2,
                    "rsi_low1": rhi1, "rsi_low2": rhi2,
                    "ts1": ts1, "ts2": ts2,
                }
    return {"type": None, "price_low1": 0, "price_low2": 0, "rsi_low1": 0, "rsi_low2": 0}


def _stoch_rsi(closes: list[float], period: int = 14, k: int = 3, d: int = 3) -> dict[str, float] | None:
    """StochRSI：RSI 序列在近 period 上的 Stochastic 映射，输出 %K/%D。"""
    if len(closes) < period * 2:
        return None
    rsi_series: list[float] = []
    # 简化：滑动窗口计算 rsi 序列
    for i in range(period, len(closes) + 1):
        r = _rsi(closes[:i], period)
        if r is not None:
            rsi_series.append(r)
    if len(rsi_series) < period:
        return None
    win = rsi_series[-period:]
    lo = min(win)
    hi = max(win)
    if hi == lo:
        return {"k": 50.0, "d": 50.0}
    kv = (rsi_series[-1] - lo) / (hi - lo) * 100
    # 简单 SMA 平滑
    ks = [((r - min(rsi_series[max(0, i - period + 1):i + 1])) /
          (max(rsi_series[max(0, i - period + 1):i + 1]) - min(rsi_series[max(0, i - period + 1):i + 1]) or 1) * 100)
         for i, r in enumerate(rsi_series[-max(k, d):])]
    dv = sum(ks[-d:]) / min(d, len(ks)) if ks else kv
    return {"k": kv, "d": dv}


# ── talib 快速路径 ─────────────────────────────────────────

def _compute_talib(highs: list[float], lows: list[float], closes: list[float], volumes: list[float], bars_raw: list[dict[str, Any]] | None = None) -> dict[str, Any]:  # pragma: no cover
    c = _np.array(closes, dtype=float)
    h = _np.array(highs, dtype=float)
    low = _np.array(lows, dtype=float)
    v = _np.array(volumes, dtype=float)

    def _last(arr) -> float | None:
        if arr is None or len(arr) == 0:
            return None
        val = arr[-1]
        return None if val != val else float(val)

    ind: dict[str, Any] = {}
    ind["ma"] = {p: _last(_talib.SMA(c, timeperiod=p)) for p in (5, 10, 20, 60)}
    ind["ema"] = {12: _last(_talib.EMA(c, timeperiod=12)), 26: _last(_talib.EMA(c, timeperiod=26))}
    ind["rsi"] = _last(_talib.RSI(c, timeperiod=14))
    dif, dea, hist = _talib.MACD(c, fastperiod=12, slowperiod=26, signalperiod=9)
    ind["macd"] = {"dif": _last(dif), "dea": _last(dea), "macd": (_last(hist) or 0.0) * 2}
    up, mid, lo = _talib.BBANDS(c, timeperiod=20, nbdevup=2, nbdevdn=2)
    ind["boll"] = {"upper": _last(up), "mid": _last(mid), "lower": _last(lo)}
    ind["atr"] = _last(_talib.ATR(h, low, c, timeperiod=14))
    k, d = _talib.STOCH(h, low, c, fastk_period=9, slowk_period=3, slowd_period=3)
    kv, dv = _last(k), _last(d)
    ind["kdj"] = {"k": kv, "d": dv, "j": 3 * kv - 2 * dv} if kv is not None and dv is not None else None
    ind["cci"] = _last(_talib.CCI(h, low, c, timeperiod=20))
    ind["obv"] = _last(_talib.OBV(c, v)) if len(v) == len(c) else None
    # StochRSI
    try:
        fk, fd = _talib.STOCHRSI(c, timeperiod=14, fastk_period=3, fastd_period=3)
        kv2, dv2 = _last(fk), _last(fd)
        if kv2 is not None and dv2 is not None:
            ind["stochRsi"] = {"k": kv2, "d": dv2}
    except Exception:
        pass
    # 唐奇安通道
    try:
        ind["donchian"] = {"upper": float(max(highs[-20:])), "lower": float(min(lows[-20:])),
                           "mid": (float(max(highs[-20:])) + float(min(lows[-20:]))) / 2}
    except Exception:
        ind["donchian"] = None
    # 布林带宽
    if ind.get("boll"):
        bw = (ind["boll"]["upper"] - ind["boll"]["lower"]) / ind["boll"]["mid"] if ind["boll"]["mid"] else 0
        ind["bandwidth"] = {"bandwidth": round(bw, 6), "squeeze": bw < 0.05, "threshold": 0.05}
    else:
        ind["bandwidth"] = None
    # TA-Lib 全量指标
    try:
        from .talib_full import compute_all_talib
        full = compute_all_talib(bars_raw)  # type: ignore
        if full:
            ind["talib_full"] = full
            for group, funcs in full.items():
                for fname, val in funcs.items():
                    key = f"talib_{fname.lower()}"
                    if key not in ind:
                        ind[key] = val
    except Exception:
        pass
    return ind


def compute(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """基于 OHLCV 序列计算指标集合。"""
    if not bars:
        return {}
    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    volumes = [float(b.get("volume", 0)) for b in bars]

    if _HAS_TALIB and _HAS_NUMPY and len(closes) >= 26:
        return _compute_talib(highs, lows, closes, volumes, bars)

    ind: dict[str, Any] = {}
    ind["ma"] = {p: _sma(closes, p) for p in (5, 10, 20, 60)}
    ind["ema"] = {12: _ema(closes, 12), 26: _ema(closes, 26)}
    ind["rsi"] = _rsi(closes, 14)
    ind["macd"] = _macd(closes)
    ind["boll"] = _boll(closes, 20, 2.0)
    ind["atr"] = _atr(highs, lows, closes, 14)
    ind["kdj"] = _kdj(highs, lows, closes)
    ind["cci"] = _cci(highs, lows, closes, 20)
    ind["obv"] = _obv(closes, volumes) if len(volumes) == len(closes) else None
    ind["vwap"] = _vwap(highs, lows, closes, volumes) if len(volumes) == len(closes) else None
    sr = _stoch_rsi(closes)
    if sr:
        ind["stochRsi"] = sr
    ind["donchian"] = _donchian_channel(highs, lows, 20)
    ind["bandwidth"] = _bandwidth(closes, 20, 2.0)
    ind["divergence"] = _detect_rsi_divergence(bars, closes, 30)
    return ind


# ── 支撑压力检测（保持向后兼容） ─────────────────────────

def detect_levels(bars: list[dict[str, Any]], lookback: int = 150) -> dict[str, Any]:
    """支撑/压力检测：摆动高低点聚类 + 强度评分 + 距离百分比。"""
    if not bars:
        return {"support": [], "resistance": [], "supportZones": [], "resistanceZones": []}
    window = bars[-lookback:]
    highs = [float(b["high"]) for b in window]
    lows = [float(b["low"]) for b in window]
    closes = [float(b["close"]) for b in window]
    last = closes[-1]

    atr = _atr(highs, lows, closes, 14) or (last * 0.005)
    tol = max(atr * 0.6, last * 0.003) if last else atr

    swing_high: list[float] = []
    swing_low: list[float] = []
    for i in range(2, len(window) - 2):
        h = highs[i]
        l = lows[i]
        if h >= highs[i - 1] and h >= highs[i - 2] and h >= highs[i + 1] and h >= highs[i + 2]:
            swing_high.append(h)
        if l <= lows[i - 1] and l <= lows[i - 2] and l <= lows[i + 1] and l <= lows[i + 2]:
            swing_low.append(l)

    def _cluster(prices: list[float]) -> list[dict[str, Any]]:
        if not prices:
            return []
        pts = sorted(prices)
        groups: list[list[float]] = [[pts[0]]]
        for p in pts[1:]:
            if abs(p - groups[-1][-1]) <= tol:
                groups[-1].append(p)
            else:
                groups.append([p])
        zones: list[dict[str, Any]] = []
        for g in groups:
            price = round(sum(g) / len(g), 4)
            touches = len(g)
            dist = round((price - last) / last * 100, 2) if last else 0.0
            zones.append({
                "price": price,
                "touches": touches,
                "strength": min(5, touches),
                "distancePct": dist,
            })
        return zones

    sup_zones = [z for z in _cluster(swing_low) if z["price"] < last]
    res_zones = [z for z in _cluster(swing_high) if z["price"] > last]
    sup_zones.sort(key=lambda z: -z["price"])
    res_zones.sort(key=lambda z: z["price"])
    sup_zones = sup_zones[:4]
    res_zones = res_zones[:4]

    support = [z["price"] for z in sup_zones]
    resistance = [z["price"] for z in res_zones]
    if not resistance and highs:
        resistance = [round(max(highs), 4)]
    if not support and lows:
        support = [round(min(lows), 4)]
    return {
        "support": support,
        "resistance": resistance,
        "supportZones": sup_zones,
        "resistanceZones": res_zones,
        "last": last,
    }


# ── 客观解读 ─────────────────────────────────────────

def _kdj_series(
    highs: list[float], lows: list[float], closes: list[float], n: int = 9,
) -> list[tuple[float, float, float]]:
    if len(closes) < n:
        return []
    k, d = 50.0, 50.0
    out: list[tuple[float, float, float]] = []
    for i in range(1, len(closes) + 1):
        window_h = highs[max(0, i - n):i]
        window_l = lows[max(0, i - n):i]
        c = closes[i - 1]
        hh = max(window_h)
        ll = min(window_l)
        rsv = 50.0 if hh == ll else (c - ll) / (hh - ll) * 100
        k = 2 / 3 * k + 1 / 3 * rsv
        d = 2 / 3 * d + 1 / 3 * k
        out.append((k, d, 3 * k - 2 * d))
    return out


def interpret(bars: list[dict[str, Any]]) -> dict[str, Any]:
    """客观状态描述（金叉/死叉/超买超卖/排列）。"""
    if not bars or len(bars) < 26:
        return {}
    closes = [float(b["close"]) for b in bars]
    highs = [float(b["high"]) for b in bars]
    lows = [float(b["low"]) for b in bars]
    out: dict[str, Any] = {}

    ema12 = _ema_series(closes, 12)
    ema26 = _ema_series(closes, 26)
    n = min(len(ema12), len(ema26))
    if n >= 2:
        dif = [ema12[-n + i] - ema26[-n + i] for i in range(n)]
        dea = _ema_series(dif, 9)
        if len(dif) >= 2 and len(dea) >= 2:
            prev = dif[-2] - dea[-2]
            curr = dif[-1] - dea[-1]
            if prev <= 0 < curr:
                cross, text = "golden", "MACD金叉"
            elif prev >= 0 > curr:
                cross, text = "dead", "MACD死叉"
            else:
                cross = "none"
                text = "MACD红柱" if curr >= 0 else "MACD绿柱"
            out["macd"] = {"cross": cross, "hist": "red" if curr >= 0 else "green", "text": text}

    rsi = _rsi(closes, 14)
    if rsi is not None:
        if rsi > 70:
            state, text = "overbought", f"RSI超买({rsi:.0f})"
        elif rsi < 30:
            state, text = "oversold", f"RSI超卖({rsi:.0f})"
        else:
            state, text = "neutral", f"RSI中性({rsi:.0f})"
        out["rsi"] = {"state": state, "value": round(rsi, 1), "text": text}

    kseries = _kdj_series(highs, lows, closes)
    if len(kseries) >= 2:
        k0, d0, _ = kseries[-2]
        k1, d1, j1 = kseries[-1]
        if k0 <= d0 and k1 > d1:
            cross, text = "golden", "KDJ金叉"
        elif k0 >= d0 and k1 < d1:
            cross, text = "dead", "KDJ死叉"
        else:
            cross = "none"
            text = "KDJ超买" if j1 > 100 else "KDJ超卖" if j1 < 0 else "KDJ中性"
        state = "overbought" if j1 > 100 else "oversold" if j1 < 0 else "neutral"
        out["kdj"] = {"cross": cross, "state": state, "text": text}

    boll = _boll(closes, 20, 2.0)
    if boll:
        last = closes[-1]
        if last >= boll["upper"]:
            pos, text = "above_upper", "触及BOLL上轨"
        elif last <= boll["lower"]:
            pos, text = "below_lower", "触及BOLL下轨"
        else:
            pos, text = "middle", "BOLL中轨区间"
        bandwidth = (boll["upper"] - boll["lower"]) / boll["mid"] * 100 if boll["mid"] else 0.0
        out["boll"] = {"position": pos, "bandwidth": round(bandwidth, 2), "text": text}

    ma5 = _sma(closes, 5)
    ma10 = _sma(closes, 10)
    ma20 = _sma(closes, 20)
    if ma5 and ma10 and ma20:
        if ma5 > ma10 > ma20:
            align, text = "bull", "均线多头排列"
        elif ma5 < ma10 < ma20:
            align, text = "bear", "均线空头排列"
        else:
            align, text = "mixed", "均线纠缠"
        out["ma"] = {"alignment": align, "text": text}

    return out
