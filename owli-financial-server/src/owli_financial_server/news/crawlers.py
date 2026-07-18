"""多源财经新闻爬虫：东方财富（JSON API）+ 新浪财经（HTML 爬虫）。

设计原则（与 tool/web_search.py 对齐）：
- httpx 优先（快 10-20x），失败自动降级 scrapling StealthyFetcher（反爬/JS 渲染）
- SQLite 磁盘缓存减少外部请求频次（TTL 10 分钟，与项目统一）
- 统一输出 schema：{title, url, source, time, summary}
- 多源聚合：单源失败不影响其他源，返回已成功部分 + 错误信息
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import quote

import httpx
import chardet

logger = logging.getLogger(__name__)


# ── SQLite 磁盘缓存 ──────────────────────────────────────────

_NEWS_CACHE: _NewsCache | None = None
_NEWS_CACHE_LOCK = Lock()
_NEWS_CACHE_TTL = int(os.getenv("NEWS_CACHE_TTL", "600"))


class _NewsCache:
    """极简 SQLite KV 缓存，与 akshare/web_cache 同构。"""

    def __init__(self, workspace_root: Path | str) -> None:
        d = Path(workspace_root) / "databases"
        d.mkdir(parents=True, exist_ok=True)
        self._path = d / "news_cache.db"
        self._lock = Lock()
        self._init_db()

    def _init_db(self) -> None:
        try:
            with sqlite3.connect(str(self._path)) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS news_cache ("
                    "k TEXT PRIMARY KEY, payload TEXT, created REAL)"
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"news 缓存初始化失败: {e}")

    def get(self, key: str, ttl: int) -> Any | None:
        try:
            with self._lock, sqlite3.connect(str(self._path)) as conn:
                row = conn.execute(
                    "SELECT payload, created FROM news_cache WHERE k=?", (key,)
                ).fetchone()
            if not row:
                return None
            payload, created = row
            if time.time() - float(created) > ttl:
                return None
            return json.loads(payload)
        except Exception:
            return None

    def put(self, key: str, value: Any) -> None:
        try:
            payload = json.dumps(value, ensure_ascii=False)
        except Exception:
            return
        try:
            with self._lock, sqlite3.connect(str(self._path)) as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO news_cache(k, payload, created) VALUES (?,?,?)",
                    (key, payload, time.time()),
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"news 缓存写入失败: {e}")


def init_news_cache(workspace_root: Path | str) -> _NewsCache:
    global _NEWS_CACHE
    with _NEWS_CACHE_LOCK:
        _NEWS_CACHE = _NewsCache(workspace_root)
    return _NEWS_CACHE


def _cache_get(ns: str, raw: str) -> Any | None:
    c = _NEWS_CACHE
    if c is None:
        return None
    return c.get(_cache_key(ns, raw), _NEWS_CACHE_TTL)


def _cache_put(ns: str, raw: str, value: Any) -> None:
    c = _NEWS_CACHE
    if c is not None:
        c.put(_cache_key(ns, raw), value)


def _cache_key(ns: str, raw: str) -> str:
    return hashlib.md5(f"{ns}|{raw}".encode("utf-8")).hexdigest()


# ── httpx 连接池（模块级复用）─────────────────────────────────

_HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate, br",
}

_http_client: httpx.Client | None = None


def _get_http_client() -> httpx.Client:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.Client(
            headers=_HTTP_HEADERS,
            timeout=httpx.Timeout(connect=8.0, read=15.0, write=5.0, pool=5.0),
            follow_redirects=True,
            max_redirects=5,
            http2=False,
        )
    return _http_client


# ── StealthyFetcher 配置 ──────────────────────────────────────

_STEALTHY_KWARGS: dict[str, Any] = {
    "headless": True,
    "locale": "zh-CN",
    "timezone_id": "Asia/Shanghai",
    "real_chrome": True,
    "hide_canvas": True,
    "block_ads": True,
    "timeout": 25_000,
    "google_search": False,
    "extra_headers": {"Referer": "https://finance.sina.com.cn/"},
}


# ── 编码处理 ──────────────────────────────────────────────────

def _decode_html(raw: bytes, content_type: str) -> str:
    """智能解码 HTML 原始字节（中文网站常用 GBK/GB2312）。"""
    # 1. meta charset
    head = raw[:4096]
    m = re.search(rb'<meta[^>]+charset=["\']?([^"\';\s>]+)', head, re.IGNORECASE)
    if m:
        enc = m.group(1).decode('ascii', errors='ignore').strip().lower()
        if enc in ('gb2312',):
            enc = 'gbk'
        try:
            return raw.decode(enc, errors='replace')
        except (UnicodeDecodeError, LookupError):
            pass
    # 2. HTTP header charset
    ct_match = re.search(r'charset=([^\s;]+)', content_type, re.IGNORECASE)
    if ct_match:
        enc = ct_match.group(1).strip().lower()
        if enc in ('gb2312',):
            enc = 'gbk'
        try:
            return raw.decode(enc, errors='replace')
        except (UnicodeDecodeError, LookupError):
            pass
    # 3. chardet
    detection = chardet.detect(raw[:8192])
    if detection and detection.get('encoding') and detection.get('confidence', 0) > 0.5:
        enc = detection['encoding'].lower()
        if enc in ('gb2312',):
            enc = 'gbk'
        try:
            return raw.decode(enc, errors='replace')
        except (UnicodeDecodeError, LookupError):
            pass
    # 4. fallback utf-8 → gbk
    try:
        return raw.decode('utf-8', errors='replace')
    except Exception:
        return raw.decode('gbk', errors='replace')


def _clean_text(text: str) -> str:
    """清理文本：去标签、压缩空白、移除控制字符。"""
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('\ufffd', '')
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


# ── 统一新闻条目 schema ───────────────────────────────────────

def _normalize_item(
    title: str = "",
    url: str = "",
    source: str = "",
    time_str: str = "",
    summary: str = "",
    code: str = "",
    name: str = "",
) -> dict[str, str]:
    """归一化新闻条目，统一输出字段。"""
    return {
        "标题": _clean_text(title)[:200] if title else "",
        "链接": url.strip() if url else "",
        "来源": _clean_text(source)[:50] if source else "",
        "时间": _clean_text(time_str)[:30] if time_str else "",
        "摘要": _clean_text(summary)[:500] if summary else "",
        "代码": code,
        "名称": name,
    }


# ═══════════════════════════════════════════════════════════════
# 东方财富爬虫（JSONP 搜索 API，httpx 直调）
# ═══════════════════════════════════════════════════════════════

_EM_SEARCH_API = "https://search-api-web.eastmoney.com/search/jsonp"


def _em_search(keyword: str, limit: int = 20) -> list[dict]:
    """东方财富搜索 API（JSONP），按关键词搜索新闻文章。

    使用 cmsArticleWebOld 类型搜索东方财富财经文章，返回统一 schema 的新闻列表。
    JSONP 回调用正则剥离后解析 JSON。
    """
    if not keyword:
        return []
    inner_param = {
        "uid": "",
        "keyword": keyword,
        "type": ["cmsArticleWebOld"],
        "client": "web",
        "clientType": "web",
        "clientVersion": "curr",
        "param": {
            "cmsArticleWebOld": {
                "searchScope": "default",
                "sort": "default",
                "pageIndex": 1,
                "pageSize": min(limit, 50),
                "preTag": "",
                "postTag": "",
            }
        },
    }
    params = {
        "cb": "jQuery_callback",
        "param": json.dumps(inner_param, ensure_ascii=False),
        "_": str(int(time.time() * 1000)),
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Referer": "https://so.eastmoney.com/",
        "Accept": "*/*",
    }
    try:
        client = _get_http_client()
        resp = client.get(_EM_SEARCH_API, params=params, headers=headers, timeout=12.0)
        if resp.status_code in (403, 429, 503):
            logger.debug(f"东财搜索 API 被拦截: HTTP {resp.status_code}")
            return []
        resp.raise_for_status()
        # 剥离 JSONP 回调包裹：jQuery_callback({...})
        text = resp.text
        json_str = re.sub(r'^jQuery_callback\(', '', text).rstrip(')')
        data = json.loads(json_str)
    except Exception as e:
        logger.debug(f"东财搜索 API 请求失败 (keyword={keyword}): {e}")
        return []

    articles = data.get("result", {}).get("cmsArticleWebOld", [])
    if not isinstance(articles, list):
        return []

    results: list[dict] = []
    for item in articles:
        if not isinstance(item, dict):
            continue
        title = _clean_text(str(item.get("title", "")))
        if not title or len(title) < 4:
            continue
        # 构造文章 URL
        code = str(item.get("code", ""))
        url = item.get("url") or f"http://finance.eastmoney.com/a/{code}.html" if code else ""
        results.append(_normalize_item(
            title=title,
            url=str(url),
            source=str(item.get("mediaName", "")),
            time_str=str(item.get("date", "")),
            summary=_clean_text(str(item.get("content", "")))[:500],
        ))
    return results[:limit]


def fetch_em_stock_news(code: str = "", name: str = "", limit: int = 20) -> list[dict]:
    """东方财富：个股新闻（JSONP 搜索 API，按名称或代码搜索）。"""
    keyword = name or code
    if not keyword:
        return []
    rows = _em_search(keyword, limit)
    for r in rows:
        if code:
            r["代码"] = code
        if name:
            r["名称"] = name
    return rows


def fetch_em_finance_news(limit: int = 20) -> list[dict]:
    """东方财富：财经要闻/宏观新闻（JSONP 搜索 API，按宏观关键词搜索）。"""
    # 搜索多个宏观关键词，聚合结果
    keywords = ["宏观政策", "财经要闻"]
    all_rows: list[dict] = []
    for kw in keywords:
        rows = _em_search(kw, limit)
        all_rows.extend(rows)
        if len(all_rows) >= limit:
            break
    # 去重
    seen: set[str] = set()
    deduped: list[dict] = []
    for r in all_rows:
        t = r.get("标题", "")
        if t and t not in seen:
            seen.add(t)
            deduped.append(r)
    return deduped[:limit]


def fetch_em_industry_news(keyword: str = "", limit: int = 20) -> list[dict]:
    """东方财富：行业新闻（JSONP 搜索 API，按行业关键词搜索）。"""
    if keyword:
        return _em_search(keyword, limit)
    # 无关键词时搜索通用行业新闻
    return _em_search("行业新闻", limit)


# ═══════════════════════════════════════════════════════════════
# 新浪财经爬虫（HTML 页面，httpx 优先 + scrapling 降级）
# ═══════════════════════════════════════════════════════════════

_SINA_SEARCH_URL = "https://search.sina.com.cn/"
_SINA_FINANCE_ROLL_URL = "https://finance.sina.com.cn/roll/index.d.html"


def _sina_fetch_html(url: str, use_browser: bool = False) -> str:
    """获取新浪页面 HTML：httpx 优先，失败降级 StealthyFetcher。"""
    if not use_browser:
        try:
            client = _get_http_client()
            resp = client.get(url, timeout=12.0)
            if resp.status_code in (403, 429, 503):
                logger.debug(f"新浪 httpx 被拦截: HTTP {resp.status_code}")
            else:
                resp.raise_for_status()
                content_type = resp.headers.get("content-type", "")
                if "text/html" in content_type or "application/xhtml" in content_type or not content_type:
                    return _decode_html(resp.content, content_type)
        except Exception as e:
            logger.debug(f"新浪 httpx 获取失败: {e}")

    # 降级浏览器
    try:
        from scrapling import StealthyFetcher
        resp = StealthyFetcher.fetch(url, network_idle=True, **_STEALTHY_KWARGS)
        # scrapling 返回的对象有 .html 或 .body 属性
        html = getattr(resp, "html", None) or getattr(resp, "body", None) or str(resp)
        return html if isinstance(html, str) else str(html)
    except Exception as e:
        logger.debug(f"新浪 scrapling 降级失败: {e}")
        return ""


def _parse_sina_search(html: str, keyword: str = "") -> list[dict]:
    """解析新浪搜索结果 HTML。"""
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    # 新浪搜索结果：<div class="box-result">...<h2><a href="url">title</a></h2>...<p class="content">snippet</p>...<span class="time">...</span>...
    # 兼容多种选择器
    blocks = re.findall(
        r'<div[^>]*class="[^"]*box-result[^"]*"[^>]*>(.*?)</div>\s*(?=<div[^>]*class="[^"]*box-result|</div>\s*$)',
        html, re.DOTALL
    )
    if not blocks:
        # 回退：按 h2 标签分割
        blocks = re.split(r'<h2>', html)
        blocks = [b for b in blocks if len(b) > 50]

    for block in blocks:
        # 提取标题和链接
        title_match = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not title_match:
            title_match = re.search(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.DOTALL)
        if not title_match:
            continue
        url = title_match.group(1).strip()
        title = _clean_text(title_match.group(2))
        if not title or len(title) < 4:
            continue
        # 过滤广告/推广
        if any(kw in title for kw in ("广告", "推广", "商业推广")):
            continue
        # 提取摘要
        snippet = ""
        snippet_match = re.search(r'<p[^>]*class="[^"]*content[^"]*"[^>]*>(.*?)</p>', block, re.DOTALL)
        if snippet_match:
            snippet = _clean_text(snippet_match.group(1))
        if not snippet:
            # 回退取所有 p 标签
            p_matches = re.findall(r'<p[^>]*>(.*?)</p>', block, re.DOTALL)
            for p in p_matches:
                t = _clean_text(p)
                if t and len(t) > 10 and t != title:
                    snippet = t
                    break
        # 提取时间
        time_str = ""
        time_match = re.search(r'<span[^>]*class="[^"]*time[^"]*"[^>]*>(.*?)</span>', block, re.DOTALL)
        if time_match:
            time_str = _clean_text(time_match.group(1))
        if not time_str:
            # 回退：匹配日期模式
            time_match2 = re.search(r'(\d{4}-\d{2}-\d{2}[\s\d:]+)', block)
            if time_match2:
                time_str = time_match2.group(1).strip()
        # 提取来源
        source = ""
        source_match = re.search(r'<a[^>]*class="[^"]*source[^"]*"[^>]*>(.*?)</a>', block, re.DOTALL)
        if source_match:
            source = _clean_text(source_match.group(1))

        results.append(_normalize_item(
            title=title, url=url, source=source or "新浪财经",
            time_str=time_str, summary=snippet,
        ))
    return results


def _parse_sina_roll(html: str) -> list[dict]:
    """解析新浪财经滚动新闻 HTML。"""
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    # 滚动新闻列表：<li>...<a href="url">title</a>...<span>时间</span>...</li>
    # 或 <a href="url" target="_blank">title</a> 时间
    items = re.findall(
        r'<a[^>]+href="(https?://[^"]+)"[^>]*target="_blank"[^>]*>(.*?)</a>[^<]*(?:<[^>]*>)?[^<]*?(\d{2}:\d{2})',
        html, re.DOTALL
    )
    for url, title, time_str in items:
        title = _clean_text(title)
        if not title or len(title) < 4:
            continue
        if any(kw in title for kw in ("广告", "推广", "专题", "导航", "更多")):
            continue
        results.append(_normalize_item(
            title=title, url=url, source="新浪财经", time_str=time_str,
        ))
    if not items:
        # 回退：简单的 a 标签 + 日期
        pattern = re.findall(
            r'<a[^>]+href="(https?://finance\.sina[^"]+)"[^>]*>(.*?)</a>.*?(\d{4}[-/]\d{2}[-/]\d{2}[\s\d:]+)',
            html, re.DOTALL
        )
        for url, title, time_str in pattern:
            title = _clean_text(title)
            if not title or len(title) < 4:
                continue
            results.append(_normalize_item(
                title=title, url=url, source="新浪财经", time_str=time_str.strip(),
            ))
    return results


def _sina_search_page_action(page):
    """等待新浪搜索结果加载（SPA 页面需 JS 渲染）。"""
    try:
        # 等待搜索结果容器出现
        page.wait_for_selector("div.box-result, div.result, .search-result, .news-list", timeout=12000)
    except Exception:
        logger.debug("新浪搜索结果容器未找到，尝试继续解析")
    time.sleep(0.5)


def fetch_sina_stock_news(keyword: str, limit: int = 20) -> list[dict]:
    """新浪财经：按关键词搜索新闻（SPA 页面，使用 scrapling 浏览器渲染）。

    新浪搜索已改为 SPA，httpx 只能获取空壳 HTML，必须用 StealthyFetcher 渲染。
    """
    if not keyword:
        return []
    url = f"{_SINA_SEARCH_URL}?q={quote(keyword)}&tp=news"
    try:
        from scrapling import StealthyFetcher
        resp = StealthyFetcher.fetch(
            url,
            page_action=_sina_search_page_action,
            network_idle=True,
            **_STEALTHY_KWARGS,
        )
        # scrapling 返回的对象支持 css/find_all
        html = getattr(resp, "html", None) or str(resp)
        rows = _parse_sina_search(html, keyword)
        return rows[:limit]
    except Exception as e:
        logger.debug(f"新浪搜索（浏览器渲染）失败: {e}")
        return []


def fetch_sina_finance_news(limit: int = 20) -> list[dict]:
    """新浪财经：滚动财经要闻。"""
    html = _sina_fetch_html(_SINA_FINANCE_ROLL_URL)
    rows = _parse_sina_roll(html)
    if not rows:
        html = _sina_fetch_html(_SINA_FINANCE_ROLL_URL, use_browser=True)
        rows = _parse_sina_roll(html)
    return rows[:limit]


# ═══════════════════════════════════════════════════════════════
# 统一多源聚合入口
# ═══════════════════════════════════════════════════════════════

def fetch_stock_news(
    code: str = "", name: str = "", limit: int = 20,
) -> tuple[list[dict], list[str]]:
    """个股新闻多源聚合：东财（按名称/代码搜索）+ 新浪（按名称/代码搜索）。

    Returns:
        (聚合新闻列表, 数据源列表)
    """
    all_news: list[dict] = []
    sources: list[str] = []

    # 东财：按名称或代码搜索（JSONP 搜索 API）
    try:
        rows = fetch_em_stock_news(code=code, name=name, limit=limit)
        if rows:
            all_news.extend(rows)
            sources.append("东方财富")
    except Exception as e:
        logger.debug(f"东财个股新闻获取失败: {e}")

    # 新浪：按名称或代码搜索（SPA 页面，需浏览器渲染）
    sina_keyword = name or code or ""
    if sina_keyword:
        try:
            rows = fetch_sina_stock_news(sina_keyword, limit)
            if rows:
                all_news.extend(rows)
                sources.append("新浪财经")
        except Exception as e:
            logger.debug(f"新浪个股新闻获取失败: {e}")

    # 同花顺：按代码爬取个股新闻页（stockpage.10jqka.com.cn/{code}/news/）
    if code:
        try:
            rows = fetch_ths_stock_news(code=code, name=name, limit=limit)
            if rows:
                all_news.extend(rows)
                sources.append("同花顺")
        except Exception as e:
            logger.debug(f"同花顺个股新闻获取失败: {e}")

    return _dedupe_and_mix(all_news, limit), sources


def fetch_industry_news(
    keyword: str = "", limit: int = 20,
) -> tuple[list[dict], list[str]]:
    """行业新闻多源聚合：东财行业搜索 + 新浪搜索。

    Args:
        keyword: 行业关键词（如"半导体"、"新能源"），为空时返回通用行业新闻。
        limit: 返回条数上限。
    """
    all_news: list[dict] = []
    sources: list[str] = []

    # 东财：按行业关键词搜索（JSONP 搜索 API）
    try:
        rows = fetch_em_industry_news(keyword=keyword, limit=limit)
        if rows:
            all_news.extend(rows)
            sources.append("东方财富")
    except Exception as e:
        logger.debug(f"东财行业新闻获取失败: {e}")

    # 新浪：按行业关键词搜索（SPA 页面，需浏览器渲染）
    sina_keyword = keyword or "行业新闻"
    try:
        rows = fetch_sina_stock_news(sina_keyword, limit)
        if rows:
            all_news.extend(rows)
            sources.append("新浪财经")
    except Exception as e:
        logger.debug(f"新浪行业新闻获取失败: {e}")

    # 同花顺：财经要闻（作为行业新闻补充）
    try:
        rows = fetch_ths_finance_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("同花顺")
    except Exception as e:
        logger.debug(f"同花顺行业新闻获取失败: {e}")

    return _dedupe_and_mix(all_news, limit), sources


def fetch_macro_news(limit: int = 20) -> tuple[list[dict], list[str]]:
    """宏观与政策新闻多源聚合：东财要闻 + 新浪滚动财经。"""
    all_news: list[dict] = []
    sources: list[str] = []

    # 东财：财经要闻
    try:
        rows = fetch_em_finance_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("东方财富")
    except Exception as e:
        logger.debug(f"东财宏观新闻获取失败: {e}")

    # 新浪：滚动财经
    try:
        rows = fetch_sina_finance_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("新浪财经")
    except Exception as e:
        logger.debug(f"新浪宏观新闻获取失败: {e}")

    # 财联社：实时电报
    try:
        rows = fetch_cls_telegraph(limit)
        if rows:
            all_news.extend(rows)
            sources.append("财联社")
    except Exception as e:
        logger.debug(f"财联社电报获取失败: {e}")

    # 网易财经：股票频道
    try:
        rows = fetch_netease_finance_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("网易财经")
    except Exception as e:
        logger.debug(f"网易财经新闻获取失败: {e}")

    # 腾讯财经：财经新闻
    try:
        rows = fetch_tencent_finance_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("腾讯财经")
    except Exception as e:
        logger.debug(f"腾讯财经新闻获取失败: {e}")

    # 雪球：热门动态
    try:
        rows = fetch_xueqiu_hot_news(limit)
        if rows:
            all_news.extend(rows)
            sources.append("雪球")
    except Exception as e:
        logger.debug(f"雪球热门动态获取失败: {e}")

    return _dedupe_and_mix(all_news, limit), sources


def _dedupe_and_mix(all_news: list[dict], limit: int) -> list[dict]:
    """去重 + 按来源轮询混合，确保每个数据源都有代表。

    避免单个源（如东财）占满 limit 名额导致其他源被截断丢弃。
    """
    # 按来源分组（保持各源内部顺序）
    by_source: dict[str, list[dict]] = {}
    for item in all_news:
        src = item.get("来源", "") or "其他"
        by_source.setdefault(src, []).append(item)

    mixed: list[dict] = []
    seen: set[str] = set()
    # 轮询：每轮从每个源取1条，直到达到 limit 或所有源耗尽
    while len(mixed) < limit:
        progressed = False
        for src in list(by_source.keys()):
            items = by_source[src]
            if not items:
                del by_source[src]
                continue
            item = items.pop(0)
            t = item.get("标题", "")
            if t and t not in seen:
                seen.add(t)
                mixed.append(item)
                progressed = True
                if len(mixed) >= limit:
                    break
        if not progressed:
            break
    return mixed


# ═══════════════════════════════════════════════════════════════
# 财联社爬虫（scrapling 渲染电报页，旧 API 已下线需签名认证）
# ═══════════════════════════════════════════════════════════════

_CLS_TELEGRAPH_URL = "https://m.cls.cn/telegraph"


def _cls_page_action(page):
    """等待财联社电报页加载。"""
    try:
        page.wait_for_selector(".telegraph-item, .cls-telegraph, .timeline-item", timeout=12000)
    except Exception:
        pass
    time.sleep(1)


def _parse_cls_telegraph(html: str, limit: int = 20) -> list[dict]:
    """解析财联社电报页渲染后的 HTML。

    财联社电报格式特征：
    - 时间戳：HH:MM
    - 标题：【标题内容】
    - 正文：财联社X月X日电，正文...
    """
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    # 提取【标题】
    titles = re.findall(r'【([^】]{4,100})】', html)
    # 提取时间 HH:MM
    times = re.findall(r'\b(\d{2}:\d{2})\b', html)
    # 提取"财联社X月X日电"后的正文
    bodies = re.findall(r'财联社\d+月\d+日电[，,]?\s*([^<"]{10,500})', html)

    count = min(len(titles), limit)
    for i in range(count):
        title = titles[i] if i < len(titles) else ""
        time_str = times[i] if i < len(times) else ""
        summary = bodies[i] if i < len(bodies) else ""
        if not title:
            continue
        results.append(_normalize_item(
            title=title,
            url="",
            source="财联社",
            time_str=time_str,
            summary=summary[:300],
        ))
    return results


def fetch_cls_telegraph(limit: int = 20) -> list[dict]:
    """财联社：7x24小时实时电报（scrapling 渲染 SPA 页面）。

    财联社网站已迁移到 Next.js 架构，旧 API（/nodeapi/telegraphList）
    已下线，新 v3 API 需签名认证，只能用 scrapling 浏览器渲染获取。
    """
    try:
        from scrapling import StealthyFetcher
        resp = StealthyFetcher.fetch(
            _CLS_TELEGRAPH_URL,
            page_action=_cls_page_action,
            network_idle=True,
            **_STEALTHY_KWARGS,
        )
        html = getattr(resp, "html", None) or getattr(resp, "body", None) or ""
        if not isinstance(html, str):
            html = html.decode('utf-8', errors='replace') if isinstance(html, bytes) else str(html)
        rows = _parse_cls_telegraph(html, limit)
        return rows[:limit]
    except Exception as e:
        logger.debug(f"财联社电报获取失败: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# 同花顺财经爬虫（httpx 爬取个股新闻页 + 财经要闻页）
# ═══════════════════════════════════════════════════════════════

_THS_STOCK_NEWS_URL = "http://stockpage.10jqka.com.cn/{code}/news/"
_THS_FINANCE_NEWS_URL = "http://news.10jqka.com.cn/today_list/"

# 常见新闻来源特征词（用于分离标题与来源）
_THS_SOURCES = (
    "北京商报|同花顺iNews|大河财立方|南方都市报|中国商报|21世纪经济报道|"
    "上海证券报|中国证券报|证券日报|财经网|新快报|时代周报|金融投资报|"
    "中国证券网|金投网|财闻|CfetsOnline|发布|中国新闻网|新华财经|"
    "澎湃新闻|界面新闻|第一财经|每日经济新闻|经济观察报|证券时报|"
    "北京青年报|新京报|国际金融报|21世纪经济|21财经|中国基金报|"
    "财联社|华尔街见闻|格隆汇|智通财经|大河报|郑州晚报|证券市场周刊"
)


def _parse_ths_stock_news(html: str, code: str = "", name: str = "", limit: int = 20) -> list[dict]:
    """解析同花顺个股新闻页 HTML。

    页面中 <a> 标签格式：
    <a href="https://news.10jqka.com.cn/yyyymmdd/cXXX.shtml">标题+来源+时间</a>
    例："浦发银行被罚215万元北京商报12小时前"
    """
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    pattern = re.compile(
        r'<a[^>]+href="(https?://news\.10jqka\.com\.cn/\d+/c\d+\.shtml)"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    for url, content in pattern.findall(html):
        text = _clean_text(content)
        if not text or len(text) < 6:
            continue
        # 分离时间（XX小时前/昨天 XX:XX/XX-XX XX:XX）
        time_str = ""
        time_match = re.search(
            r'(\d+小时前|昨天\s*\d{2}:\d{2}|\d{2}-\d{2}\s*\d{2}:\d{2}|\d+天前|\d{4}-\d{2}-\d{2})',
            text,
        )
        if time_match:
            time_str = time_match.group(1)
            text = (text[:time_match.start()] + text[time_match.end():]).strip()
        # 分离来源
        source = ""
        source_match = re.search(_THS_SOURCES, text)
        if source_match:
            source = source_match.group(0)
            title = text[:source_match.start()].strip()
        else:
            title = text
        if not title or len(title) < 4:
            continue
        if any(kw in title for kw in ("广告", "推广", "专题", "导航", "更多")):
            continue
        results.append(_normalize_item(
            title=title, url=url, source=source or "同花顺",
            time_str=time_str, code=code, name=name,
        ))
    return results[:limit]


def fetch_ths_stock_news(code: str = "", name: str = "", limit: int = 20) -> list[dict]:
    """同花顺：个股新闻（httpx 爬取 stockpage.10jqka.com.cn/{code}/news/）。"""
    if not code:
        return []
    url = _THS_STOCK_NEWS_URL.format(code=code)
    try:
        client = _get_http_client()
        resp = client.get(url, timeout=12.0)
        if resp.status_code in (403, 429, 503):
            logger.debug(f"同花顺个股新闻被拦截: HTTP {resp.status_code}")
            return []
        resp.raise_for_status()
        rows = _parse_ths_stock_news(resp.text, code=code, name=name, limit=limit)
        return rows
    except Exception as e:
        logger.debug(f"同花顺个股新闻获取失败 (code={code}): {e}")
        return []


def _parse_ths_finance_news(html: str, limit: int = 20) -> list[dict]:
    """解析同花顺财经要闻页 HTML（GBK 编码）。

    页面中新闻链接格式与个股新闻一致：
    <a href="http://news.10jqka.com.cn/yyyymmdd/cXXX.shtml">标题</a>
    导航链接没有日期路径，用此特征区分。
    """
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    seen_urls: set[str] = set()
    # 只匹配新闻文章链接（含日期路径 cXXX.shtml）
    pattern = re.compile(
        r'<a[^>]+href="(https?://news\.10jqka\.com\.cn/\d+/c\d+\.shtml)"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    for url, content in pattern.findall(html):
        if url in seen_urls:
            continue
        title = _clean_text(content)
        if not title or len(title) < 4 or len(title) > 80:
            # 过滤太短（导航）和太长（摘要）的文本
            continue
        if any(kw in title for kw in ("广告", "推广", "专题", "导航", "更多", "网站地图")):
            continue
        seen_urls.add(url)
        results.append(_normalize_item(title=title, url=url, source="同花顺"))
        if len(results) >= limit:
            break
    return results[:limit]


def fetch_ths_finance_news(limit: int = 20) -> list[dict]:
    """同花顺：财经要闻（httpx 爬取 news.10jqka.com.cn/today_list/，GBK 编码）。"""
    try:
        client = _get_http_client()
        resp = client.get(_THS_FINANCE_NEWS_URL, timeout=12.0)
        if resp.status_code in (403, 429, 503):
            logger.debug(f"同花顺财经要闻被拦截: HTTP {resp.status_code}")
            return []
        resp.raise_for_status()
        html = _decode_html(resp.content, resp.headers.get("content-type", ""))
        rows = _parse_ths_finance_news(html, limit)
        return rows
    except Exception as e:
        logger.debug(f"同花顺财经要闻获取失败: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# 网易财经爬虫（httpx 爬取股票频道，quotes.money.163.com 已下线）
# ═══════════════════════════════════════════════════════════════

_NETEASE_STOCK_URL = "https://money.163.com/stock/"


def _parse_netease_news(html: str, limit: int = 20) -> list[dict]:
    """解析网易财经股票频道 HTML。

    网易新闻链接格式：
    - https://www.163.com/dy/article/XXX.html
    - https://money.163.com/XX/XXXXXXXX/XXXXXXXXXX.html
    """
    if not html or len(html) < 100:
        return []
    results: list[dict] = []
    seen_urls: set[str] = set()
    pattern = re.compile(
        r'href="(https?://(?:www\.163\.com/dy/article/[^"]+|money\.163\.com/[^"]+\.html))"[^>]*>(.*?)</a>',
        re.DOTALL,
    )
    for url, content in pattern.findall(html):
        if url in seen_urls:
            continue
        title = _clean_text(content)
        if not title or len(title) < 8:
            continue
        if any(kw in title for kw in ("广告", "推广", "专题", "导航", "更多", "网易首页")):
            continue
        seen_urls.add(url)
        results.append(_normalize_item(title=title, url=url, source="网易财经"))
        if len(results) >= limit:
            break
    return results[:limit]


def fetch_netease_finance_news(limit: int = 20) -> list[dict]:
    """网易财经：股票频道要闻（httpx 爬取 money.163.com/stock/）。

    网易 quotes.money.163.com 接口已返回 502，改用股票频道首页。
    """
    try:
        client = _get_http_client()
        resp = client.get(_NETEASE_STOCK_URL, timeout=12.0)
        if resp.status_code in (403, 429, 503):
            logger.debug(f"网易财经被拦截: HTTP {resp.status_code}")
            return []
        resp.raise_for_status()
        rows = _parse_netease_news(resp.text, limit)
        return rows
    except Exception as e:
        logger.debug(f"网易财经新闻获取失败: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# 腾讯财经爬虫（scrapling 渲染 + page_action JS 提取）
# ═══════════════════════════════════════════════════════════════

_TENCENT_FINANCE_URL = "https://news.qq.com/ch/finance"

# 腾讯新闻常见来源特征词
_TENCENT_SOURCES = (
    "红星新闻|新京报|腾讯财经|向善财观|雷达Finance|第一财经|"
    "每日经济新闻|经济观察报|证券时报|中国证券报|21世纪经济报道|"
    "界面新闻|澎湃新闻|财联社|华尔街见闻|中国新闻网|新华社|"
    "人民日报|央视新闻|证券日报|上海证券报|中国基金报|"
    "格隆汇|智通财经|国际金融报|中国经济网|中国网财经|"
    "北京商报|大河财立方|南方都市报|中国商报|金融投资报|"
    "南方财经|广州日报|北京青年报|潇湘晨报|上游新闻|"
    "九派新闻|极目新闻|南方周末|财经杂志|凤凰网财经"
)


def _tencent_page_action(page):
    """等待腾讯新闻频道页加载后用 JS 提取新闻数据。

    腾讯新闻是 SPA，新闻列表通过 AJAX 动态加载。
    页面 DOM 中 <a> 标签的 text 属性为空，需要用 innerText 获取。
    用 JS 提取新闻链接和文本，写入自定义元素供 scrapling 读取。
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=10000)
    except Exception:
        pass
    time.sleep(5)
    # 滚动触发懒加载
    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight / 2)")
    except Exception:
        pass
    time.sleep(3)
    try:
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    except Exception:
        pass
    time.sleep(3)
    # 用 JS 提取新闻数据写入自定义元素
    try:
        page.evaluate("""
            () => {
                const links = document.querySelectorAll('a');
                const results = [];
                for (const a of links) {
                    const text = (a.innerText || a.textContent || '').trim();
                    const href = a.href || '';
                    if (text && text.length > 8 && text.length < 200
                        && href && href.includes('news.qq.com/rain/a/')) {
                        results.push(text + '|||' + href);
                    }
                }
                const unique = [...new Set(results)];
                const div = document.createElement('div');
                div.id = 'extracted-news';
                div.textContent = unique.join('###');
                document.body.appendChild(div);
            }
        """)
    except Exception:
        pass
    time.sleep(1)


def _parse_tencent_scrapling(resp, limit: int = 20) -> list[dict]:
    """解析 scrapling 渲染后的腾讯新闻数据。

    新闻数据格式（由 page_action JS 提取）：
    标题+来源+时间|||https://news.qq.com/rain/a/XXX
    多条用 ### 分隔。
    """
    results: list[dict] = []
    try:
        extracted = resp.css("#extracted-news")
        if not extracted:
            return results
        text = extracted[0].text or ""
        text = re.sub(r"<[^>]+>", "", str(text)).strip()
        if not text:
            return results

        items = text.split("###")
        for item in items:
            parts = item.split("|||")
            content = parts[0].strip() if parts else ""
            url = parts[1].strip() if len(parts) > 1 else ""

            if not url or "news.qq.com/rain/a/" not in url:
                continue

            # 清理内容中的换行
            content = re.sub(r"\s+", " ", content).strip()

            # 提取时间（XX小时前/XX分钟前/昨天/今天/XX天前）
            time_str = ""
            time_match = re.search(
                r"(\d+小时前|\d+分钟前|昨天|今天|\d+天前)", content
            )
            if time_match:
                time_str = time_match.group(1)
                content = (content[:time_match.start()] + content[time_match.end():]).strip()

            # 提取来源
            source = ""
            source_match = re.search(_TENCENT_SOURCES, content)
            if source_match:
                source = source_match.group(0)
                content = (content[:source_match.start()] + content[source_match.end():]).strip()

            # 去掉"热点精选"等前缀
            content = re.sub(r"^(热点精选|热点|精选|推荐)\s*", "", content).strip()

            title = content.strip()
            if not title or len(title) < 6:
                continue
            # 过滤广告/推广
            if any(kw in title for kw in ("广告", "推广", "了解详情", "安装电脑版", "内容更精彩")):
                continue

            results.append(_normalize_item(
                title=title, url=url,
                source=source or "腾讯财经", time_str=time_str,
            ))
            if len(results) >= limit:
                break
    except Exception as e:
        logger.debug(f"腾讯新闻解析失败: {e}")
    return results


def fetch_tencent_finance_news(limit: int = 20) -> list[dict]:
    """腾讯财经：财经新闻（scrapling 渲染 + page_action JS 提取）。

    腾讯新闻频道页 news.qq.com/ch/finance 是 SPA，
    r.inews.qq.com API 不稳定返回空数据，
    proxy.finance.qq.com 个股新闻 API 参数错误。
    改用 scrapling 渲染页面 + page_action 执行 JS 提取新闻链接。
    """
    try:
        from scrapling import StealthyFetcher
        resp = StealthyFetcher.fetch(
            _TENCENT_FINANCE_URL,
            page_action=_tencent_page_action,
            headless=True,
            real_chrome=True,
            hide_canvas=True,
            block_ads=False,
            timeout=60000,
            google_search=False,
            extra_headers={"Referer": "https://news.qq.com/"},
        )
        rows = _parse_tencent_scrapling(resp, limit)
        return rows
    except Exception as e:
        logger.debug(f"腾讯财经新闻获取失败: {e}")
        return []


# ═══════════════════════════════════════════════════════════════
# 雪球网爬虫（scrapling 获取 cookie + httpx 调用热门动态 API）
# ═══════════════════════════════════════════════════════════════

_XUEQIU_HOME_URL = "https://xueqiu.com/"
_XUEQIU_TIMELINE_API = "https://xueqiu.com/v4/statuses/public_timeline_by_category.json"

# 雪球 cookie 缓存（避免每次都用 scrapling 获取）
_xq_cookie_cache: dict[str, str] = {}
_xq_cookie_time: float = 0.0
_XQ_COOKIE_TTL = 3600  # cookie 有效期 1 小时


def _xueqiu_get_cookie() -> str:
    """用 scrapling 获取雪球 cookie（带缓存，TTL 1 小时）。"""
    global _xq_cookie_cache, _xq_cookie_time
    if _xq_cookie_cache and time.time() - _xq_cookie_time < _XQ_COOKIE_TTL:
        return "; ".join(f"{k}={v}" for k, v in _xq_cookie_cache.items())

    try:
        from scrapling import StealthyFetcher
        resp = StealthyFetcher.fetch(
            _XUEQIU_HOME_URL,
            headless=True,
            network_idle=True,
            real_chrome=True,
            hide_canvas=True,
            block_ads=True,
            timeout=30000,
            google_search=False,
        )
        cookies_list = getattr(resp, "cookies", None) or []
        cookie_dict: dict[str, str] = {}
        for c in cookies_list:
            if isinstance(c, dict):
                cookie_dict[c.get("name", "")] = c.get("value", "")
        if cookie_dict.get("xq_a_token"):
            _xq_cookie_cache = cookie_dict
            _xq_cookie_time = time.time()
            return "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
    except Exception as e:
        logger.debug(f"雪球 cookie 获取失败: {e}")
    return ""


def _parse_xueqiu_timeline(data: dict, limit: int = 20) -> list[dict]:
    """解析雪球热门动态 API 返回的 JSON 数据。

    雪球 API 返回的 list 中每项有 data 字段（JSON 字符串），需二次解析。
    data 中包含 title/text/description/target/created_at 等字段。
    """
    if not data:
        return []
    results: list[dict] = []
    items = data.get("list", [])
    if not isinstance(items, list):
        return []
    for item in items:
        if not isinstance(item, dict):
            continue
        data_str = item.get("data", "")
        if isinstance(data_str, str):
            try:
                data_obj = json.loads(data_str)
            except json.JSONDecodeError:
                continue
        elif isinstance(data_str, dict):
            data_obj = data_str
        else:
            continue

        title = _clean_text(str(data_obj.get("title", "") or data_obj.get("text", "")))
        if not title or len(title) < 4:
            continue
        # 雪球标题可能包含 HTML 标签
        title = re.sub(r'<[^>]+>', '', title)[:200]

        description = _clean_text(str(data_obj.get("description", "")))[:300]
        target = str(data_obj.get("target", "") or "")
        url = f"https://xueqiu.com{target}" if target else ""

        time_str = ""
        created_at = data_obj.get("created_at", 0)
        if created_at:
            try:
                import datetime
                dt = datetime.datetime.fromtimestamp(int(created_at) / 1000)
                time_str = dt.strftime("%Y-%m-%d %H:%M")
            except Exception:
                pass

        results.append(_normalize_item(
            title=title, url=url, source="雪球",
            time_str=time_str, summary=description,
        ))
        if len(results) >= limit:
            break
    return results[:limit]


def fetch_xueqiu_hot_news(limit: int = 20) -> list[dict]:
    """雪球：热门动态/今日话题（scrapling 获取 cookie + httpx 调用 API）。

    API: https://xueqiu.com/v4/statuses/public_timeline_by_category.json
    - category=0: 热门动态
    - category=6: 今日话题
    雪球 v5 API 需要特殊认证（403），v4 API 用 cookie 即可。
    """
    cookie = _xueqiu_get_cookie()
    if not cookie:
        return []

    results: list[dict] = []
    for category in ("0", "6"):
        try:
            client = _get_http_client()
            resp = client.get(
                _XUEQIU_TIMELINE_API,
                params={"category": category, "count": str(limit), "page": "1"},
                headers={"Cookie": cookie, "Referer": "https://xueqiu.com/"},
                timeout=12.0,
            )
            if resp.status_code != 200:
                continue
            data = resp.json()
            rows = _parse_xueqiu_timeline(data, limit)
            results.extend(rows)
            if len(results) >= limit:
                break
        except Exception as e:
            logger.debug(f"雪球热门动态获取失败 (category={category}): {e}")

    return results[:limit]
