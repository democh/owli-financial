"""config 单元测试：环境变量加载、前缀模型配置、运行时更新。

隔离策略：mock load_dotenv（from_env 会读取项目真实 .env），
并清空所有相关环境变量，保证测试与本地配置无关。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import owli_financial_server.config.config as config_mod  # noqa: E402
from owli_financial_server.config.config import (  # noqa: E402
    Config,
    ModelConfig,
    get_model_config,
)

# 所有 from_env/update 可能读取的环境变量
_ENV_KEYS = [
    "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "MAX_TOKENS", "TEMPERATURE",
    "MAX_ITERATIONS", "TOP_P", "STREAM", "ENABLE_THINKING",
    "CONTEXT_TOKEN_THRESHOLD", "KEEP_RECENT", "LOOP_WINDOW", "GUARDRAILS_INTERVAL",
    "TOOL_RESULT_MAX_CHARS", "TOOL_FOLD_WINDOW", "ALLOW_SHELL", "SHELL_BLACKLIST",
    "HITL_MODE", "HITL_TOOLS", "ENABLE_EVOLUTION", "EVOLUTION_REFLECT_MIN_TOOLS",
    "EVOLUTION_ANALYSIS_INTERVAL", "LLM_TIMEOUT",
    "INTENT_LLM_ENABLED", "INTENT_LLM_TIMEOUT", "INTENT_HIGH_CONF_THRESHOLD",
    "SCHEMA_PRUNING_ENABLED", "SCHEMA_PRUNING_AFTER_ITERATION", "SPECULATIVE_ENABLED",
    "MAX_CRITICAL_MESSAGES", "SQLITE_DB_DIR", "DB_ALLOW_WRITES",
    "AKSHARE_ENABLED", "FUNDAMENTAL_CACHE_TTL", "MACRO_CACHE_TTL", "RESEARCH_CACHE_TTL",
    "HOST", "PORT", "SHELL_TIMEOUT", "KROKI_URL",
    "ROUTER_LLM_API_KEY", "ROUTER_LLM_BASE_URL", "ROUTER_LLM_MODEL",
    "PLANNING_LLM_API_KEY", "PLANNING_LLM_BASE_URL", "PLANNING_LLM_MODEL",
]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """隔离真实 .env 与外部环境变量。"""
    monkeypatch.setattr(config_mod, "load_dotenv", lambda *a, **k: None)
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


# ── ModelConfig.from_env ──────────────────────────────────────

class TestModelConfigFromEnv:
    def test_defaults(self):
        cfg = ModelConfig.from_env()
        assert cfg.api_key == ""
        assert cfg.base_url == "https://api.deepseek.com/v1"
        assert cfg.model == "deepseek-v4-flash"
        assert cfg.max_tokens is None
        assert cfg.temperature == 0.2

    def test_prefix_takes_priority(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "base-model")
        monkeypatch.setenv("ROUTER_LLM_MODEL", "router-model")
        cfg = ModelConfig.from_env("ROUTER_")
        assert cfg.model == "router-model"

    def test_prefix_falls_back_to_unprefixed(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "base-model")
        cfg = ModelConfig.from_env("ROUTER_")
        assert cfg.model == "base-model"

    def test_max_tokens_optional_int(self, monkeypatch):
        assert ModelConfig.from_env().max_tokens is None
        monkeypatch.setenv("MAX_TOKENS", "4096")
        assert ModelConfig.from_env().max_tokens == 4096


# ── get_model_config ──────────────────────────────────────────

class TestGetModelConfig:
    def test_default_purpose_uses_unprefixed(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "main-model")
        assert get_model_config("default").model == "main-model"

    def test_router_purpose(self, monkeypatch):
        monkeypatch.setenv("ROUTER_LLM_MODEL", "fast-model")
        monkeypatch.setenv("LLM_MODEL", "main-model")
        assert get_model_config("router").model == "fast-model"

    def test_unknown_purpose_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("LLM_MODEL", "main-model")
        assert get_model_config("whatever").model == "main-model"


# ── Config.from_env 默认值（固化 .env.example 一致性）──────────

class TestConfigFromEnvDefaults:
    def test_security_defaults(self):
        cfg = Config.from_env()
        assert cfg.db_allow_writes is False  # 与 .env.example 一致：默认关闭写
        assert cfg.allow_shell is True
        assert cfg.hitl_mode == "risky"
        assert cfg.hitl_tools == ["run_shell", "write_file", "edit_file"]

    def test_market_defaults(self):
        cfg = Config.from_env()
        assert cfg.akshare_enabled is True

    def test_pruning_defaults(self):
        cfg = Config.from_env()
        assert cfg.schema_pruning_enabled is True
        assert cfg.schema_pruning_after_iteration == 2  # 与 .env.example 注释一致

    def test_intent_defaults(self):
        cfg = Config.from_env()
        assert cfg.intent_llm_enabled is True
        assert cfg.intent_llm_timeout == 4.0
        assert cfg.intent_high_conf_threshold == 2

    def test_bool_parsing(self, monkeypatch):
        monkeypatch.setenv("DB_ALLOW_WRITES", "true")
        assert Config.from_env().db_allow_writes is True
        monkeypatch.setenv("DB_ALLOW_WRITES", "0")
        assert Config.from_env().db_allow_writes is False
        monkeypatch.setenv("DB_ALLOW_WRITES", "yes")
        assert Config.from_env().db_allow_writes is True

    def test_list_parsing(self, monkeypatch):
        monkeypatch.setenv("HITL_TOOLS", "run_shell, write_file ,,")
        assert Config.from_env().hitl_tools == ["run_shell", "write_file"]

    def test_int_float_overrides(self, monkeypatch):
        monkeypatch.setenv("MAX_ITERATIONS", "42")
        monkeypatch.setenv("LLM_TIMEOUT", "30.5")
        cfg = Config.from_env()
        assert cfg.max_iterations == 42
        assert cfg.llm_timeout == 30.5


# ── to_settings ───────────────────────────────────────────────

class TestToSettings:
    def test_api_key_masked(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "sk-1234567890abcdef")
        cfg = Config.from_env()
        masked = cfg.to_settings()["llm"]["api_key_masked"]
        assert masked.endswith("cdef")
        assert "sk-123" not in masked
        assert set(masked[:-4]) == {"•"}

    def test_short_api_key_hidden(self, monkeypatch):
        monkeypatch.setenv("LLM_API_KEY", "abcd")
        cfg = Config.from_env()
        assert cfg.to_settings()["llm"]["api_key_masked"] == ""

    def test_groups_present(self):
        cfg = Config.from_env()
        settings = cfg.to_settings()
        for group in ("llm", "agent", "intent", "context", "security",
                      "hitl", "evolution", "database", "market", "service"):
            assert group in settings


# ── update ────────────────────────────────────────────────────

class TestUpdate:
    @pytest.fixture()
    def _env_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("DOTENV_PATH", str(tmp_path / ".env"))

    def test_update_regular_fields(self, _env_file):
        cfg = Config.from_env()
        updated = cfg.update({"MAX_ITERATIONS": "30", "HITL_MODE": "all"})
        assert set(updated) == {"MAX_ITERATIONS", "HITL_MODE"}
        assert cfg.max_iterations == 30
        assert cfg.hitl_mode == "all"

    def test_masked_api_key_skipped(self, _env_file, monkeypatch):
        cfg = Config.from_env()
        masked = "••••••••abcd"
        assert cfg.update({"LLM_API_KEY": masked}) == []
        assert cfg.update({"LLM_API_KEY": ""}) == []

    def test_real_api_key_updates_and_marks_reconnect(self, _env_file):
        cfg = Config.from_env()
        updated = cfg.update({"LLM_API_KEY": "sk-new-real-key"})
        assert updated == ["LLM_API_KEY"]
        assert cfg.needs_reconnect is True

    def test_reconnect_keys(self, _env_file):
        cfg = Config.from_env()
        cfg.update({"LLM_MODEL": "new-model"})
        assert cfg.needs_reconnect is True

        cfg2 = Config.from_env()
        cfg2.update({"KEEP_RECENT": "30"})
        assert cfg2.needs_reconnect is False

    def test_unknown_key_ignored(self, _env_file):
        cfg = Config.from_env()
        assert cfg.update({"NO_SUCH_KEY": "x"}) == []

    def test_invalid_value_skipped(self, _env_file):
        cfg = Config.from_env()
        before = cfg.max_iterations
        assert cfg.update({"MAX_ITERATIONS": "not-a-number"}) == []
        assert cfg.max_iterations == before

    def test_list_and_bool_fields(self, _env_file):
        cfg = Config.from_env()
        cfg.update({"HITL_TOOLS": "run_shell,write_file", "ALLOW_SHELL": False})
        assert cfg.hitl_tools == ["run_shell", "write_file"]
        assert cfg.allow_shell is False

    def test_persisted_to_env_file(self, _env_file, tmp_path, monkeypatch):
        cfg = Config.from_env()
        cfg.update({"HITL_MODE": "none"})
        env_path = Path(tmp_path / ".env")
        assert env_path.exists()
        assert "HITL_MODE" in env_path.read_text()
