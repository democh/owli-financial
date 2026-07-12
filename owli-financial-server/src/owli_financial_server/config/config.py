"""运行时配置：从环境变量加载 LLM 与 agent 参数。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv, set_key

# 延迟加载 .env：在 from_env() 中显式调用，避免模块导入时 CWD 不正确


@dataclass
class ModelConfig:
    """单个 LLM 模型的配置。"""
    api_key: str
    base_url: str
    model: str
    max_tokens: int | None = None
    temperature: float = 0.2

    @classmethod
    def from_env(cls, prefix: str = "") -> "ModelConfig":
        """从环境变量加载配置。

        Args:
            prefix: 环境变量前缀，如 "BROWSER_" 会读取 BROWSER_LLM_API_KEY 等
        """
        def _get(key: str, default: str = "") -> str:
            return os.getenv(f"{prefix}{key}", default) or os.getenv(key, default)

        def _opt_int(key: str) -> int | None:
            v = _get(key)
            return int(v) if v else None

        return cls(
            api_key=_get("LLM_API_KEY", ""),
            base_url=_get("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            model=_get("LLM_MODEL", "deepseek-v4-flash"),
            max_tokens=_opt_int("MAX_TOKENS"),
            temperature=float(_get("TEMPERATURE", "0.2")),
        )


def get_model_config(purpose: str = "default") -> ModelConfig:
    """获取指定用途的模型配置。

    支持的多模型用途：
    - "default": 默认模型（用于普通对话）
    - "planning": 规划模型（可选配置更强的模型）

    如果特定用途的配置不存在，自动 fallback 到默认配置。

    Args:
        purpose: 用途名称

    Returns:
        ModelConfig 实例
    """
    prefix_map = {
        "default": "",
        "planning": "PLANNING_",
        "router": "ROUTER_",
    }
    prefix = prefix_map.get(purpose, "")
    return ModelConfig.from_env(prefix)


@dataclass
class Config:
    api_key: str
    base_url: str
    model: str
    max_iterations: int = 20
    temperature: float = 0.2
    top_p: float | None = None
    max_tokens: int | None = None
    stream: bool = True
    enable_thinking: bool = False
    # Agent 行为参数
    context_token_threshold: int = 850_000
    keep_recent: int = 20
    loop_window: int = 4
    guardrails_interval: int = 5
    # 单条工具结果入栈上限（字符数），超长保留头尾摘要，避免单次结果撑爆上下文
    tool_result_max_chars: int = 6000
    # 历史工具轮保鲜窗口：仅最近 N 轮保留完整工具结果，更早的成对折叠为摘要
    tool_fold_window: int = 3
    # 安全策略
    allow_shell: bool = True
    shell_blacklist: list[str] = field(default_factory=lambda: [
        "rm -rf /", "rm -rf ~", "mkfs", "dd if=", "shutdown", "reboot",
        ":(){ :|:& };:",  # fork bomb
    ])
    # Human-in-the-Loop 配置
    hitl_mode: str = "risky"  # "all" | "risky" | "none"
    hitl_tools: list[str] = field(default_factory=lambda: [
        "run_shell", "write_file", "edit_file",
    ])
    # 自进化配置
    enable_evolution: bool = True
    evolution_reflect_min_tools: int = 2  # 最少工具调用数才触发反思
    evolution_analysis_interval: int = 24  # 深度分析间隔(小时)
    # LLM 超时配置
    llm_timeout: float = 120.0
    # 意图路由（LLM 语义识别层）配置
    intent_llm_enabled: bool = True  # 是否启用 LLM 意图兜底层
    intent_llm_timeout: float = 4.0  # LLM 意图分类超时（秒），超时降级为关键词
    intent_high_conf_threshold: int = 2  # 关键词高置信阈值（单组命中数 ≥ 此值即跳过 LLM）
    # Schema 裁剪配置
    schema_pruning_enabled: bool = True  # 是否启用自适应 Schema 裁剪
    schema_pruning_after_iteration: int = 2  # 几轮后开始裁剪未使用工具（前移以减少 token 消耗）
    # 推测性预执行配置
    speculative_enabled: bool = True  # 是否启用推测性预执行（streaming 模式下）
    # 分层上下文配置
    max_critical_messages: int = 8  # 保留的 CRITICAL 消息上限（超出后最早的降级为 HIGH）
    # 数据库配置
    sqlite_db_dir: str = "workspace/databases"
    db_allow_writes: bool = False
    # 行情量化配置
    market_default_provider: str = "baostock"
    market_cache_ttl_min: int = 60
    market_cache_ttl_day: int = 21600
    # akshare 结构化数据源（基本面/宏观/研报）配置
    akshare_enabled: bool = True
    fundamental_cache_ttl: int = 43200  # 财报/估值/股东（12h）
    macro_cache_ttl: int = 86400        # 宏观指标（24h）
    research_cache_ttl: int = 7200       # 研报/公告/新闻（2h）
    # 服务配置
    host: str = "127.0.0.1"
    port: int = 8000
    shell_timeout: int = 60
    kroki_url: str = "https://kroki.io"
    # Bug-28: 配置更新后标记是否需要重连
    needs_reconnect: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        # 显式加载 .env 文件：优先从项目根目录（基于 __file__ 推算）加载
        _project_root = Path(__file__).resolve().parent.parent.parent.parent
        _env_path = _project_root / ".env"
        load_dotenv(_env_path)
        # 同时尝试 CWD 下的 .env（开发模式）
        load_dotenv(override=False)

        def _opt_float(name: str) -> float | None:
            v = os.getenv(name)
            return float(v) if v else None

        def _opt_int(name: str) -> int | None:
            v = os.getenv(name)
            return int(v) if v else None

        def _bool(name: str, default: bool) -> bool:
            v = os.getenv(name)
            if v is None:
                return default
            return v.strip().lower() in {"1", "true", "yes", "on"}

        def _list(name: str, default: list[str]) -> list[str]:
            v = os.getenv(name)
            if v is None:
                return default
            return [x.strip() for x in v.split(",") if x.strip()]

        return cls(
            api_key=os.getenv("LLM_API_KEY", ""),
            base_url=os.getenv("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            model=os.getenv("LLM_MODEL", "deepseek-v4-flash"),
            max_iterations=int(os.getenv("MAX_ITERATIONS", "20")),
            temperature=float(os.getenv("TEMPERATURE", "0.2")),
            top_p=_opt_float("TOP_P"),
            max_tokens=_opt_int("MAX_TOKENS"),
            stream=_bool("STREAM", True),
            enable_thinking=_bool("ENABLE_THINKING", False),
            context_token_threshold=int(os.getenv("CONTEXT_TOKEN_THRESHOLD", "850000")),
            keep_recent=int(os.getenv("KEEP_RECENT", "20")),
            loop_window=int(os.getenv("LOOP_WINDOW", "4")),
            guardrails_interval=int(os.getenv("GUARDRAILS_INTERVAL", "5")),
            tool_result_max_chars=int(os.getenv("TOOL_RESULT_MAX_CHARS", "6000")),
            tool_fold_window=int(os.getenv("TOOL_FOLD_WINDOW", "3")),
            allow_shell=_bool("ALLOW_SHELL", True),
            shell_blacklist=_list("SHELL_BLACKLIST", [
                "rm -rf /", "rm -rf ~", "mkfs", "dd if=", "shutdown", "reboot",
                ":(){ :|:& };:",
            ]),
            hitl_mode=os.getenv("HITL_MODE", "risky"),
            hitl_tools=_list("HITL_TOOLS", ["run_shell", "write_file", "edit_file"]),
            enable_evolution=_bool("ENABLE_EVOLUTION", True),
            evolution_reflect_min_tools=int(os.getenv("EVOLUTION_REFLECT_MIN_TOOLS", "2")),
            evolution_analysis_interval=int(os.getenv("EVOLUTION_ANALYSIS_INTERVAL", "24")),
            llm_timeout=float(os.getenv("LLM_TIMEOUT", "120")),
            # 意图路由（LLM 语义识别层）
            intent_llm_enabled=_bool("INTENT_LLM_ENABLED", True),
            intent_llm_timeout=float(os.getenv("INTENT_LLM_TIMEOUT", "4.0")),
            intent_high_conf_threshold=int(os.getenv("INTENT_HIGH_CONF_THRESHOLD", "2")),
            # Schema 裁剪
            schema_pruning_enabled=_bool("SCHEMA_PRUNING_ENABLED", True),
            schema_pruning_after_iteration=int(os.getenv("SCHEMA_PRUNING_AFTER_ITERATION", "2")),
            # 推测性预执行
            speculative_enabled=_bool("SPECULATIVE_ENABLED", True),
            # CRITICAL 消息上限
            max_critical_messages=int(os.getenv("MAX_CRITICAL_MESSAGES", "8")),
            # 数据库
            sqlite_db_dir=os.getenv("SQLITE_DB_DIR", "workspace/databases"),
            db_allow_writes=_bool("DB_ALLOW_WRITES", False),
            # 行情量化
            market_default_provider=os.getenv("MARKET_DEFAULT_PROVIDER", "baostock"),
            market_cache_ttl_min=int(os.getenv("MARKET_CACHE_TTL_MIN", "600")),
            market_cache_ttl_day=int(os.getenv("MARKET_CACHE_TTL_DAY", "600")),
            # akshare 结构化数据源（默认统一 10 分钟 = 600s）
            akshare_enabled=_bool("AKSHARE_ENABLED", True),
            fundamental_cache_ttl=int(os.getenv("FUNDAMENTAL_CACHE_TTL", "600")),
            macro_cache_ttl=int(os.getenv("MACRO_CACHE_TTL", "600")),
            research_cache_ttl=int(os.getenv("RESEARCH_CACHE_TTL", "600")),
            # 服务
            host=os.getenv("HOST", "127.0.0.1"),
            port=int(os.getenv("PORT", "8000")),
            shell_timeout=int(os.getenv("SHELL_TIMEOUT", "60")),
            kroki_url=os.getenv("KROKI_URL", "https://kroki.io"),
        )

    # ── 运行时更新（前端 Settings 面板调用）──

    def to_settings(self) -> dict:
        """导出可安全发送到前端的配置（API key 掩码显示）。"""

        def _mask(key: str) -> str:
            """掩码 API key，仅显示最后 4 位。"""
            if not key or len(key) <= 4:
                return ""
            return "•" * (len(key) - 4) + key[-4:]

        return {
            "llm": {
                "api_key_masked": _mask(os.getenv("LLM_API_KEY", "")),
                "base_url": self.base_url,
                "model": self.model,
                "max_iterations": self.max_iterations,
                "temperature": self.temperature,
                "top_p": self.top_p,
                "max_tokens": self.max_tokens,
                "stream": self.stream,
                "enable_thinking": self.enable_thinking,
            },
            "agent": {
                "context_token_threshold": self.context_token_threshold,
                "keep_recent": self.keep_recent,
                "loop_window": self.loop_window,
                "guardrails_interval": self.guardrails_interval,
                "tool_result_max_chars": self.tool_result_max_chars,
                "tool_fold_window": self.tool_fold_window,
                "llm_timeout": self.llm_timeout,
            },
            "intent": {
                "intent_llm_enabled": self.intent_llm_enabled,
                "intent_llm_timeout": self.intent_llm_timeout,
                "intent_high_conf_threshold": self.intent_high_conf_threshold,
            },
            "context": {
                "schema_pruning_enabled": self.schema_pruning_enabled,
                "schema_pruning_after_iteration": self.schema_pruning_after_iteration,
                "speculative_enabled": self.speculative_enabled,
                "max_critical_messages": self.max_critical_messages,
            },
            "security": {
                "allow_shell": self.allow_shell,
                "shell_blacklist": ",".join(self.shell_blacklist),
            },
            "hitl": {
                "hitl_mode": self.hitl_mode,
                "hitl_tools": ",".join(self.hitl_tools),
            },
            "evolution": {
                "enable_evolution": self.enable_evolution,
                "evolution_reflect_min_tools": self.evolution_reflect_min_tools,
                "evolution_analysis_interval": self.evolution_analysis_interval,
            },
            "database": {
                "sqlite_db_dir": self.sqlite_db_dir,
                "db_allow_writes": self.db_allow_writes,
            },
            "market": {
                "market_default_provider": self.market_default_provider,
                "market_cache_ttl_min": self.market_cache_ttl_min,
                "market_cache_ttl_day": self.market_cache_ttl_day,
                "akshare_enabled": self.akshare_enabled,
                "fundamental_cache_ttl": self.fundamental_cache_ttl,
                "macro_cache_ttl": self.macro_cache_ttl,
                "research_cache_ttl": self.research_cache_ttl,
            },
            "service": {
                "host": self.host,
                "port": self.port,
                "shell_timeout": self.shell_timeout,
                "kroki_url": self.kroki_url,
            },
        }

    # Bug-28: 这些配置变更需要重连 WebSocket 才能生效
    _RECONNECT_KEYS = {
        "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "MAX_TOKENS", "TEMPERATURE",
    }

    def update(self, changes: dict) -> list[str]:
        """应用配置变更并持久化到 .env 文件。返回已更新的字段列表。

        Bug-28: 如果更新了需要重连的配置项，设置 needs_reconnect 标记。
        """
        updated: list[str] = []
        self.needs_reconnect = False  # 重置标记
        env_path = Path(os.getenv("DOTENV_PATH", ".env"))

        def _set(key: str, value: str) -> None:
            os.environ[key] = value
            # 确保 .env 文件存在
            if not env_path.exists():
                env_path.touch()
            set_key(str(env_path), key, value)

        def _to_bool(v: object) -> bool:
            if isinstance(v, bool):
                return v
            return str(v).strip().lower() in {"1", "true", "yes", "on"}

        def _to_list(v: object) -> list[str]:
            if isinstance(v, list):
                return [str(x).strip() for x in v if str(x).strip()]
            return [x.strip() for x in str(v).split(",") if x.strip()]

        _MAP: dict[str, tuple[str, object]] = {
            "LLM_BASE_URL": ("base_url", str),
            "LLM_MODEL": ("model", str),
            "MAX_ITERATIONS": ("max_iterations", int),
            "TEMPERATURE": ("temperature", float),
            "TOP_P": ("top_p", lambda v: float(v) if v not in (None, "", "null") else None),
            "MAX_TOKENS": ("max_tokens", lambda v: int(v) if v not in (None, "", "null") else None),
            "STREAM": ("stream", _to_bool),
            "ENABLE_THINKING": ("enable_thinking", _to_bool),
            "CONTEXT_TOKEN_THRESHOLD": ("context_token_threshold", int),
            "KEEP_RECENT": ("keep_recent", int),
            "LOOP_WINDOW": ("loop_window", int),
            "GUARDRAILS_INTERVAL": ("guardrails_interval", int),
            "TOOL_RESULT_MAX_CHARS": ("tool_result_max_chars", int),
            "TOOL_FOLD_WINDOW": ("tool_fold_window", int),
            "LLM_TIMEOUT": ("llm_timeout", float),
            # 意图路由
            "INTENT_LLM_ENABLED": ("intent_llm_enabled", _to_bool),
            "INTENT_LLM_TIMEOUT": ("intent_llm_timeout", float),
            "INTENT_HIGH_CONF_THRESHOLD": ("intent_high_conf_threshold", int),
            # 上下文治理
            "SCHEMA_PRUNING_ENABLED": ("schema_pruning_enabled", _to_bool),
            "SCHEMA_PRUNING_AFTER_ITERATION": ("schema_pruning_after_iteration", int),
            "SPECULATIVE_ENABLED": ("speculative_enabled", _to_bool),
            "MAX_CRITICAL_MESSAGES": ("max_critical_messages", int),
            "ALLOW_SHELL": ("allow_shell", _to_bool),
            "SHELL_BLACKLIST": ("shell_blacklist", _to_list),
            "HITL_MODE": ("hitl_mode", str),
            "HITL_TOOLS": ("hitl_tools", _to_list),
            "ENABLE_EVOLUTION": ("enable_evolution", _to_bool),
            "EVOLUTION_REFLECT_MIN_TOOLS": ("evolution_reflect_min_tools", int),
            "EVOLUTION_ANALYSIS_INTERVAL": ("evolution_analysis_interval", int),
            # 数据库
            "SQLITE_DB_DIR": ("sqlite_db_dir", str),
            "DB_ALLOW_WRITES": ("db_allow_writes", _to_bool),
            # 行情量化
            "MARKET_DEFAULT_PROVIDER": ("market_default_provider", str),
            "MARKET_CACHE_TTL_MIN": ("market_cache_ttl_min", int),
            "MARKET_CACHE_TTL_DAY": ("market_cache_ttl_day", int),
            # akshare 结构化数据源
            "AKSHARE_ENABLED": ("akshare_enabled", _to_bool),
            "FUNDAMENTAL_CACHE_TTL": ("fundamental_cache_ttl", int),
            "MACRO_CACHE_TTL": ("macro_cache_ttl", int),
            "RESEARCH_CACHE_TTL": ("research_cache_ttl", int),
            # 服务
            "HOST": ("host", str),
            "PORT": ("port", int),
            "SHELL_TIMEOUT": ("shell_timeout", int),
            "KROKI_URL": ("kroki_url", str),
        }

        # 多模型配置：只写 env 不更新 dataclass 属性
        _PASSTHROUGH: set[str] = set()

        # API key 单独处理：跳过掩码值（包含 •）和空值，仅在有真实新值时更新
        _API_KEYS = {
            "LLM_API_KEY",
        }

        for env_key, raw_val in changes.items():
            # API key 特殊处理
            if env_key in _API_KEYS:
                val_str = str(raw_val) if raw_val else ""
                if not val_str or "•" in val_str:
                    continue  # 跳过空值和掩码值
                _set(env_key, val_str)
                updated.append(env_key)
                continue

            # 多模型配置：直接写 env
            if env_key in _PASSTHROUGH:
                val_str = str(raw_val) if raw_val is not None else ""
                _set(env_key, val_str)
                updated.append(env_key)
                continue

            if env_key not in _MAP:
                continue
            attr, converter = _MAP[env_key]
            try:
                new_val = converter(raw_val)  # type: ignore[operator]
            except (ValueError, TypeError):
                continue
            setattr(self, attr, new_val)
            _set(env_key, str(raw_val) if raw_val is not None else "")
            updated.append(env_key)

        # Bug-28: 检查是否需要重连
        if any(key in self._RECONNECT_KEYS for key in updated):
            self.needs_reconnect = True

        return updated