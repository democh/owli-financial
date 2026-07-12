"""akshare 薄封装层：为基本面/宏观/研报工具组提供统一数据访问。

设计目标：
- 懒加载 akshare（未安装时抛结构化错误，工具层降级到 web_search）。
- 统一超时 + 单次重试 + 异常归一化（复用 ``ProviderError`` 语义）。
- SQLite 磁盘缓存：按 ``(func_name, params)`` 键存储序列化记录，分接口类别 TTL。
- DataFrame -> JSON-safe records 的统一序列化（NaN/时间戳/numpy 标量处理）。

对外主入口：
- ``call(func_name, category, limit=..., **params) -> list[dict]``
- ``call_scalar_df(...)`` 及 ``df_to_records`` 等辅助函数
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from pathlib import Path
from threading import Lock
from typing import Any

from .base import ProviderError

logger = logging.getLogger(__name__)

# ── akshare 懒加载 ──────────────────────────────────────────
_ak: Any = None
_ak_import_failed = False


class AkshareUnavailable(ProviderError):
    """akshare 未安装或数据接口不可用。工具层应捕获并提示降级到 web_search。"""


def friendly_message(e: Exception) -> str:
    """把底层异常归一化为面向用户的中文提示（供前端面板与 Agent 展示）。"""
    s = str(e).lower()
    if isinstance(e, AkshareUnavailable):
        return "数据源（akshare）暂不可用，请稍后重试或改用对话检索。"
    if "timeout" in s or "超时" in s:
        return "数据源响应超时，行情接口暂时拥堵，请稍后重试。"
    if any(k in s for k in ("connection", "aborted", "remotedisconnect", "连接", "refused", "reset")):
        return "数据源连接失败（东方财富等行情接口暂时不可用，可能被限流或网络波动），请稍后重试。"
    if "未找到" in s or "no data" in s or "无数据" in s or "empty" in s:
        return "该标的/指标暂无可用数据，可更换标的或稍后再试。"
    return "数据获取失败，请稍后重试。"


def _get_akshare() -> Any:
    """懒加载 akshare 模块。未安装时抛 AkshareUnavailable。"""
    global _ak, _ak_import_failed
    if _ak is not None:
        return _ak
    if _ak_import_failed:
        raise AkshareUnavailable("akshare 未安装，无法拉取基本面/宏观/研报数据")
    try:
        import akshare as ak  # type: ignore
        _ak = ak
        return _ak
    except Exception as e:  # pragma: no cover
        _ak_import_failed = True
        raise AkshareUnavailable(f"akshare 导入失败: {e}") from e


# ── TTL 分类（秒），可经 .env 覆盖 ───────────────────────────
def _ttl_for(category: str) -> int:
    # 默认统一为 10 分钟（600 秒）；各类别可经 .env 单独覆盖。
    defaults = {
        "fundamental": int(os.getenv("FUNDAMENTAL_CACHE_TTL", "600")),
        "macro": int(os.getenv("MACRO_CACHE_TTL", "600")),
        "research": int(os.getenv("RESEARCH_CACHE_TTL", "600")),
        "realtime": int(os.getenv("REALTIME_CACHE_TTL", "600")),
    }
    return defaults.get(category, 600)


# 单次 akshare 调用超时（秒）
_AK_TIMEOUT = float(os.getenv("AKSHARE_TIMEOUT", "20"))
# 全局共享线程池（daemon），用于给 akshare 阻塞调用套超时
_POOL: ThreadPoolExecutor | None = None
_POOL_LOCK = Lock()


def _get_pool() -> ThreadPoolExecutor:
    global _POOL
    if _POOL is None:
        with _POOL_LOCK:
            if _POOL is None:
                _POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="akshare")
    return _POOL


def is_enabled() -> bool:
    """akshare 是否启用（可经 AKSHARE_ENABLED=false 关闭）。"""
    v = os.getenv("AKSHARE_ENABLED")
    if v is None:
        return True
    return v.strip().lower() in {"1", "true", "yes", "on"}


# ── JSON-safe 序列化 ────────────────────────────────────────
def _json_safe(value: Any) -> Any:
    """把 numpy/pandas 标量、NaN、时间戳转换为 JSON 可序列化的原生类型。"""
    # None / 原生类型快速路径
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    # numpy 标量
    try:
        import numpy as _np  # type: ignore
        if isinstance(value, _np.generic):
            v = value.item()
            if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                return None
            return v
    except Exception:
        pass
    # pandas Timestamp / NaT
    try:
        import pandas as _pd  # type: ignore
        if value is _pd.NaT:
            return None
        if isinstance(value, _pd.Timestamp):
            return value.strftime("%Y-%m-%d")
    except Exception:
        pass
    # datetime/date
    try:
        from datetime import date, datetime
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
    except Exception:
        pass
    # 兜底：转字符串
    try:
        s = str(value)
        return None if s in ("nan", "NaN", "NaT", "None") else s
    except Exception:
        return None


def df_to_records(df: Any, limit: int | None = None, columns: list[str] | None = None) -> list[dict]:
    """DataFrame -> JSON-safe records（list[dict]）。

    - ``columns`` 指定时仅保留这些列（存在的）。
    - ``limit`` 限制返回行数（取尾部/头部由调用方在 df 层面处理）。
    """
    if df is None:
        return []
    try:
        import pandas as _pd  # type: ignore
    except Exception:
        return []
    if not isinstance(df, _pd.DataFrame):
        # 有的 akshare 接口返回 Series
        try:
            df = df.to_frame()
        except Exception:
            return []
    if df.empty:
        return []
    work = df
    if columns:
        keep = [c for c in columns if c in work.columns]
        if keep:
            work = work[keep]
    if limit is not None and limit > 0:
        work = work.head(limit)
    records: list[dict] = []
    for _, row in work.iterrows():
        rec = {str(k): _json_safe(v) for k, v in row.items()}
        records.append(rec)
    return records


# ── SQLite 磁盘缓存 ─────────────────────────────────────────
class _AkCache:
    """极简 SQLite KV 缓存：key -> (payload_json, created_ts)。"""

    def __init__(self, workspace_root: Path | str) -> None:
        d = Path(workspace_root) / "databases"
        d.mkdir(parents=True, exist_ok=True)
        self._path = d / "akshare_cache.db"
        self._lock = Lock()
        self._init_db()

    def _init_db(self) -> None:
        try:
            with sqlite3.connect(str(self._path)) as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS ak_cache ("
                    "k TEXT PRIMARY KEY, payload TEXT, created REAL)"
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"akshare 缓存初始化失败: {e}")

    def get(self, key: str, ttl: int) -> Any | None:
        try:
            with self._lock, sqlite3.connect(str(self._path)) as conn:
                row = conn.execute(
                    "SELECT payload, created FROM ak_cache WHERE k=?", (key,)
                ).fetchone()
            if not row:
                return None
            payload, created = row
            if time.time() - float(created) > ttl:
                return None
            return json.loads(payload)
        except Exception:
            return None

    def get_stale(self, key: str) -> Any | None:
        """忽略 TTL 读取缓存（用于抓取失败时的陈旧兜底）。命中则返回旧值，否则 None。"""
        try:
            with self._lock, sqlite3.connect(str(self._path)) as conn:
                row = conn.execute(
                    "SELECT payload FROM ak_cache WHERE k=?", (key,)
                ).fetchone()
            if not row:
                return None
            return json.loads(row[0])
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
                    "INSERT OR REPLACE INTO ak_cache(k, payload, created) VALUES (?,?,?)",
                    (key, payload, time.time()),
                )
                conn.commit()
        except Exception as e:  # pragma: no cover
            logger.warning(f"akshare 缓存写入失败: {e}")


_CACHE: _AkCache | None = None
_CACHE_LOCK = Lock()


def init_cache(workspace_root: Path | str) -> _AkCache:
    global _CACHE
    with _CACHE_LOCK:
        _CACHE = _AkCache(workspace_root)
    return _CACHE


def _get_cache() -> _AkCache | None:
    return _CACHE


def _cache_key(func_name: str, params: dict) -> str:
    raw = func_name + "|" + json.dumps(params, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


# ── 单飞行（single-flight）：合并并发的相同请求，避免重复抓取加剧限流 ──
_KEY_LOCKS: dict[str, Lock] = {}
_KEY_LOCKS_GUARD = Lock()


def _key_lock(key: str) -> Lock:
    with _KEY_LOCKS_GUARD:
        lk = _KEY_LOCKS.get(key)
        if lk is None:
            lk = Lock()
            _KEY_LOCKS[key] = lk
        return lk


# ── 核心调用入口 ────────────────────────────────────────────

def _is_conn_aborted(e: Exception) -> bool:
    """判断是否为连接被服务端主动断开（限流/封禁），此类错误需要更长退避。"""
    s = str(e).lower()
    return any(k in s for k in ("aborted", "remotedisconnect", "connectionreset", "reset by peer", "broken pipe"))


def _backoff_seconds(attempt: int, e: Exception | None) -> float:
    """根据错误类型与重试次数计算退避时间。

    - 连接被断开（限流）：指数退避 2s → 5s → 10s，给服务端恢复时间
    - 其他错误（超时/数据异常）：线性退避 0.5s → 1.0s → 1.5s
    """
    if e is not None and _is_conn_aborted(e):
        table = [2.0, 5.0, 10.0]
        return table[min(attempt, len(table) - 1)]
    return 0.5 * (attempt + 1)


def call_df(func_name: str, category: str = "fundamental", _retry: int | None = None, **params: Any) -> Any:
    """调用 akshare 函数，返回原始 DataFrame（不缓存）。带超时 + 重试。

    工具层如需自定义切片/列筛选后再序列化，可用此函数。

    重试次数默认按类别自适应：实时快照（东财 push2 接口易被丢连接/限流）多重试一次，
    其余类别重试一次；重试间采用递增退避。
    连接被服务端断开（RemoteDisconnected）时使用更长指数退避（2s/5s/10s），
    避免高频重试加剧限流。
    """
    if not is_enabled():
        raise AkshareUnavailable("akshare 已被禁用（AKSHARE_ENABLED=false）")
    ak = _get_akshare()
    fn = getattr(ak, func_name, None)
    if fn is None or not callable(fn):
        raise AkshareUnavailable(f"akshare 无接口: {func_name}")

    retries = _retry if _retry is not None else (2 if category == "realtime" else 1)
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            future = _get_pool().submit(lambda: fn(**params))
            return future.result(timeout=_AK_TIMEOUT)
        except FuturesTimeout as e:
            last_err = e
            logger.warning(f"akshare {func_name} 超时（第 {attempt + 1} 次）")
        except Exception as e:
            last_err = e
            if _is_conn_aborted(e):
                logger.warning(f"akshare {func_name} 连接被断开（第 {attempt + 1}/{retries + 1} 次），疑似限流: {e}")
            else:
                logger.warning(f"akshare {func_name} 调用失败（第 {attempt + 1} 次）: {e}")
        if attempt < retries:
            delay = _backoff_seconds(attempt, last_err)
            time.sleep(delay)
    raise ProviderError(f"akshare {func_name} 调用失败: {last_err}")


def call(
    func_name: str,
    category: str = "fundamental",
    limit: int | None = None,
    columns: list[str] | None = None,
    tail: bool = False,
    **params: Any,
) -> list[dict]:
    """调用 akshare 函数并返回 JSON-safe records，带 SQLite 缓存。

    Args:
        func_name: akshare 函数名（如 "stock_financial_abstract"）。
        category: TTL 类别（fundamental/macro/research/realtime）。
        limit: 返回行数上限。
        columns: 仅保留指定列。
        tail: True 时取尾部 limit 行（如时间序列取最新），否则取头部。
        **params: 传给 akshare 函数的参数。

    Returns:
        list[dict]（已 JSON-safe）。

    缓存策略（降低 akshare 请求频次、避免限流）：
    1. 新鲜命中：命中 TTL 内缓存直接返回，不发请求。
    2. 单飞行：同一 key 的并发请求合并为一次抓取，其余等待后直接读缓存。
    3. 陈旧兜底：抓取失败（限流/网络）时，若有任意旧缓存则返回旧值（能无限延长兜底），
       宁可数据陈旧也不放大限流压力/中断分析；完全无缓存时才抛出。

    Raises:
        AkshareUnavailable / ProviderError：无任何可用缓存且抓取失败时抛出，工具层负责降级。
    """
    key = _cache_key(func_name, {**params, "_limit": limit, "_cols": columns, "_tail": tail})
    ttl = _ttl_for(category)
    cache = _get_cache()
    if cache is not None:
        cached = cache.get(key, ttl)
        if cached is not None:
            return cached

    # 单飞行：同一 key 的并发请求串行化，只抓取一次
    lock = _key_lock(key)
    with lock:
        # 双重检查：等锁期间可能已被其他线程填充
        if cache is not None:
            cached = cache.get(key, ttl)
            if cached is not None:
                return cached
        try:
            df = call_df(func_name, category=category, **params)
        except Exception as e:
            # 陈旧兜底：抓取失败时回退到过期缓存，避免限流/拖垮下游分析
            if cache is not None:
                stale = cache.get_stale(key)
                if stale is not None:
                    logger.warning(f"akshare {func_name} 抓取失败，返回陈旧缓存: {e}")
                    return stale
            raise
        # tail 语义：先取尾部行再序列化
        if tail and limit is not None and limit > 0:
            try:
                df = df.tail(limit)
                records = df_to_records(df, limit=None, columns=columns)
            except Exception:
                records = df_to_records(df, limit=limit, columns=columns)
        else:
            records = df_to_records(df, limit=limit, columns=columns)

        if cache is not None:
            cache.put(key, records)
        return records


# ── 多数据源回退（备用源）────────────────────────────────────
def rename_records(
    rows: list[dict],
    mapping: dict[str, str],
    drop: list[str] | set[str] | None = None,
) -> list[dict]:
    """按 ``mapping`` 重命名每条记录的键（保序），并可 ``drop`` 掉噪声列。

    用于把不同数据源（东财/同花顺/新浪/巨潮）的异构列名归一化为统一中文 schema，
    使前端面板在主源与备用源之间获得一致的字段展示。未在 mapping/drop 中的键原样保留。
    """
    drop_set = set(drop or [])
    out: list[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        nr: dict[str, Any] = {}
        for k, v in r.items():
            if k in drop_set:
                continue
            nr[mapping.get(k, k)] = v
        out.append(nr)
    return out


def call_first(
    specs: list[dict],
    category: str = "realtime",
    limit: int | None = None,
    tail: bool = False,
) -> tuple[list[dict], str]:
    """按顺序尝试多个数据源规格，返回首个「非空」结果 ``(records, source_func)``。

    每个 spec 支持字段：
    - ``func``    : akshare 函数名（必填）
    - ``params``  : 传给该函数的参数（默认 {}）
    - ``limit``   : 覆盖全局 limit（默认继承入参 limit）
    - ``tail``    : 覆盖全局 tail
    - ``columns`` : 仅保留指定列
    - ``adapter`` : Callable[[list[dict]], list[dict]]，对结果做列名归一/裁剪

    单个源复用 ``call()``（自带缓存 / 重试 / 陈旧兜底）。全部源失败或空结果时，
    抛出聚合了各源错误的 ``ProviderError``，工具层据此返回结构化错误并提示降级。
    """
    errors: list[str] = []
    for spec in specs:
        func = spec.get("func")
        if not func:
            continue
        try:
            rows = call(
                func,
                category=category,
                limit=spec.get("limit", limit),
                columns=spec.get("columns"),
                tail=bool(spec.get("tail", tail)),
                **spec.get("params", {}),
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"{func}: {e}")
            continue
        if rows:
            adapter = spec.get("adapter")
            if callable(adapter):
                try:
                    rows = adapter(rows)
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"数据源 {func} 结果适配失败: {e}")
            return rows, str(func)
        errors.append(f"{func}: 空结果")
    raise ProviderError("; ".join(errors) or "所有数据源均无数据")
