"""个股资金流向数据获取：东财 push2his 接口 httpx 直抓。

替代 akshare ``stock_individual_fund_flow``：akshare 仅带 User-Agent 且用 requests，
易被东财限流（Connection aborted / RemoteDisconnected）。本模块用 httpx 连接池 +
完整浏览器 headers（Referer/Origin）直抓同一接口，实测稳定 0.1s 级响应。

设计要点（与 news/crawlers.py、akshare_client.py 对齐）：
- SQLite 磁盘缓存（fund_flow_cache.db，TTL 10 分钟）降低外部请求频次
- 单飞行：同一 secid 并发请求合并为一次抓取
- 陈旧兜底：抓取失败时回退过期缓存（不限 TTL），宁可数据陈旧也不中断分析
- 多 CDN 节点轮询：主域名 + 数字前缀节点，平时分散请求降低单节点被限概率
- 限流识别：403/429/503 + RemoteDisconnected → 退避重试，并进入冷却期
- 限流冷却期：触发限流后暂停外部请求（默认 5 分钟），期间直接用陈旧缓存，
  避免持续触发东财 IP 级惩罚，给服务端恢复时间

返回字段与东财原 schema 一致（``主力净流入-净额`` 等），下游 sentiment 解析零改动。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import time
from threading import Lock
from typing import Any

import httpx

from .base import ProviderError, detect_market, strip_prefix

logger = logging.getLogger(__name__)

# ── 东财 push2his 接口 ────────────────────────────────────────

_EM_FFLOW_PATH = "/api/qt/stock/fflow/daykline/get"

# CDN 节点轮询：主域名 + 数字前缀节点，平时分散请求降低单节点被限概率。
# 注：东财对高频请求做 IP 级限流（覆盖所有子域），节点轮询用于平时负载分散，
# 真正触发限流后靠冷却期 + 陈旧缓存兜底。
_EM_NODES = (
    "https://push2his.eastmoney.com",
    "https://1.push2his.eastmoney.com",
    "https://16.push2his.eastmoney.com",
    "https://33.push2his.eastmoney.com",
    "https://90.push2his.eastmoney.com",
)

# secid 前缀：sh=1, sz=0, bj=0（与 akshare market_map 一致）
_SECID_PREFIX = {"sh": "1", "sz": "0", "bj": "0"}

# klines 每行按逗号分隔的字段顺序（与 akshare stock_individual_fund_flow 列名对齐）
_KLINE_FIELDS = (
    "日期", "主力净流入-净额", "小单净流入-净额", "中单净流入-净额",
    "大单净流入-净额", "超大单净流入-净额", "主力净流入-净占比",
    "小单净流入-净占比", "中单净流入-净占比", "大单净流入-净占比",
    "超大单净流入-净占比", "收盘价", "涨跌幅",
)

# 完整浏览器 headers —— Referer/Origin 是绕过东财反爬的关键
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://data.eastmoney.com/zjlx/detail.html",
    "Origin": "https://data.eastmoney.com",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

# ── SQLite 缓存（与 news_cache / akshare_cache 同构 KV）──────

_CACHE: _FundFlowCache | None = None
_CACHE_LOCK = Lock()
_TTL = int(os.getenv("FUND_FLOW_CACHE_TTL", "600"))  # 10 分钟，与项目统一

# 限流冷却期：检测到限流后暂停外部请求一段时间，避免持续触发惩罚，
# 冷却期内直接用陈旧缓存兜底。东财 IP 限流是临时惩罚，冷却期给服务端恢复时间。
_RATE_LIMIT_COOLDOWN = float(os.getenv("FUND_FLOW_RATE_LIMIT_COOLDOWN", "300"))  # 5 分钟
_rate_limited_until: float = 0.0


def _in_cooldown() -> bool:
    """是否处于限流冷却期（此时不应再请求东财）。"""
    return time.time() < _rate_limited_until


def _enter_cooldown() -> None:
    global _rate_limited_until
    _rate_limited_until = time.time() + _RATE_LIMIT_COOLDOWN
    logger.warning(
        f"东财资金流向触发限流，进入 {_RATE_LIMIT_COOLDOWN:.0f}s 冷却期，期间用陈旧缓存兜底"
    )


class _FundFlowCache:
    """极简 SQLite KV 缓存：key -> (payload_json, created_ts)。"""

    def __init__(self, db_path: str) -> None:
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self._path = db_path
        self._lock = Lock()
        self._init_db()

    def _init_db(self) -> None:
        try:
            with sqlite3.connect(self._path) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS fund_flow_cache ("
                    "k TEXT PRIMARY KEY, payload TEXT, created REAL)"
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"fund_flow 缓存初始化失败: {e}")

    def get(self, key: str, ttl: int) -> list[dict] | None:
        try:
            with self._lock, sqlite3.connect(self._path) as conn:
                row = conn.execute(
                    "SELECT payload, created FROM fund_flow_cache WHERE k=?", (key,)
                ).fetchone()
            if not row:
                return None
            payload, created = row
            if time.time() - float(created) > ttl:
                return None
            return json.loads(payload)
        except Exception:
            return None

    def get_stale(self, key: str) -> list[dict] | None:
        """返回过期缓存（陈旧兜底用，不限 TTL）。"""
        try:
            with self._lock, sqlite3.connect(self._path) as conn:
                row = conn.execute(
                    "SELECT payload FROM fund_flow_cache WHERE k=?", (key,)
                ).fetchone()
            return json.loads(row[0]) if row else None
        except Exception:
            return None

    def put(self, key: str, value: list[dict]) -> None:
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except Exception:
            return
        try:
            with self._lock, sqlite3.connect(self._path) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO fund_flow_cache(k, payload, created) "
                    "VALUES (?,?,?)",
                    (key, payload, time.time()),
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"fund_flow 缓存写入失败: {e}")


def _get_cache() -> _FundFlowCache | None:
    global _CACHE
    if _CACHE is not None:
        return _CACHE
    with _CACHE_LOCK:
        if _CACHE is None:
            workspace = os.getenv("WORKSPACE_DIR") or os.getcwd()
            db_path = os.path.join(workspace, "databases", "fund_flow_cache.db")
            _CACHE = _FundFlowCache(db_path)
    return _CACHE


def _cache_key(secid: str) -> str:
    return hashlib.md5(f"fflow|{secid}".encode("utf-8")).hexdigest()


# ── 单飞行：同一 secid 并发请求串行化 ─────────────────────────

_key_locks: dict[str, Lock] = {}
_key_locks_guard = Lock()


def _key_lock(key: str) -> Lock:
    with _key_locks_guard:
        lock = _key_locks.get(key)
        if lock is None:
            lock = Lock()
            _key_locks[key] = lock
        return lock


# ── httpx 连接池（模块级复用）─────────────────────────────────

_http_client: httpx.Client | None = None


def _get_http_client() -> httpx.Client:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.Client(
            headers=_HEADERS,
            timeout=httpx.Timeout(connect=8.0, read=12.0, write=5.0, pool=5.0),
            follow_redirects=True,
            http2=False,
        )
    return _http_client


# ── 核心抓取 ──────────────────────────────────────────────────

def _build_secid(symbol: str) -> str:
    """股票代码 → 东财 secid（如 SH600519 → 1.600519）。"""
    code = strip_prefix(symbol)
    market = detect_market(symbol).lower()
    prefix = _SECID_PREFIX.get(market, "1")
    return f"{prefix}.{code}"


def _parse_klines(klines: list[str]) -> list[dict]:
    """解析东财 klines 字符串列表 → dict 列表，字段名与 akshare 对齐。"""
    rows: list[dict] = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < len(_KLINE_FIELDS):
            continue
        row: dict[str, Any] = {}
        for field, raw in zip(_KLINE_FIELDS, parts):
            if field == "日期":
                row[field] = raw
            else:
                try:
                    row[field] = float(raw)
                except (TypeError, ValueError):
                    row[field] = None
        rows.append(row)
    return rows


def _fetch_from_em(secid: str) -> list[dict]:
    """多 CDN 节点轮询请求东财 push2his 接口，带限流退避与冷却。

    每个节点最多重试 2 次，失败换下一节点；任一节点命中即返回。
    检测到限流信号（403/429/503 或连接被断开）时进入冷却期。

    Raises:
        ProviderError: 所有节点重试耗尽仍失败时抛出，由上层兜底。
    """
    params = {
        "lmt": "0",
        "klt": "101",
        "secid": secid,
        "fields1": "f1,f2,f3,f7",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
        "ut": "b2884a393a59ad64002292a3e90d46a5",
        "_": str(int(time.time() * 1000)),
    }
    last_err: Exception | None = None
    rate_limited = False
    for node in _EM_NODES:
        url = node + _EM_FFLOW_PATH
        for attempt in range(2):
            try:
                client = _get_http_client()
                resp = client.get(url, params=params)
                if resp.status_code in (403, 429, 503):
                    last_err = ProviderError(f"东财限流 HTTP {resp.status_code}")
                    rate_limited = True
                    time.sleep(1.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                klines = data.get("data", {}).get("klines") or []
                if not klines:
                    raise ProviderError(f"东财返回空 klines（secid={secid}）")
                return _parse_klines(klines)
            except (httpx.HTTPError, ProviderError) as e:
                last_err = e
                msg = str(e).lower()
                if "disconnect" in msg or "closed" in msg or "reset" in msg:
                    rate_limited = True
                if attempt < 1:
                    time.sleep(1.0 * (attempt + 1))
    if rate_limited:
        _enter_cooldown()
    raise ProviderError(f"东财资金流向抓取失败: {last_err}")


def fetch_individual_fund_flow(symbol: str) -> list[dict]:
    """获取个股资金流向（历史多日），返回东财 schema dict 列表。

    带缓存 + 单飞行 + 陈旧兜底：限流/网络失败时若有旧缓存则返回旧值，
    完全无缓存才抛 ``ProviderError``，由工具层降级。

    Returns:
        list[dict]：每条含 ``日期/主力净流入-净额/超大单净流入-净额/大单净流入-净额/
        换手率(无)/收盘价/涨跌幅`` 等字段，按日期升序。
    """
    secid = _build_secid(symbol)
    key = _cache_key(secid)
    cache = _get_cache()

    if cache is not None:
        cached = cache.get(key, _TTL)
        if cached is not None:
            return cached

    lock = _key_lock(key)
    with lock:
        # 双重检查：等锁期间可能已被其他线程填充
        if cache is not None:
            cached = cache.get(key, _TTL)
            if cached is not None:
                return cached
        # 限流冷却期：不请求东财，直接用陈旧缓存兜底，避免持续触发限流惩罚
        if _in_cooldown():
            if cache is not None:
                stale = cache.get_stale(key)
                if stale is not None:
                    logger.info(f"东财限流冷却期内，返回 {secid} 陈旧缓存")
                    return stale
            raise ProviderError(f"东财限流冷却期内且无可用缓存（secid={secid}）")
        try:
            rows = _fetch_from_em(secid)
        except Exception as e:
            # 陈旧兜底：抓取失败时回退过期缓存（不限 TTL，宁可数据陈旧也不中断）
            if cache is not None:
                stale = cache.get_stale(key)
                if stale is not None:
                    logger.warning(f"东财资金流向 {secid} 抓取失败，返回陈旧缓存: {e}")
                    return stale
            raise
        if cache is not None and rows:
            cache.put(key, rows)
        return rows
