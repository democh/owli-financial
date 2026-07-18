"""shell 工具单元测试：安全检测与命令执行。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from owli_financial_server.tool.shell import (  # noqa: E402
    RunShellTool,
    _detect_shell,
    check_shell_safety,
)


# ── check_shell_safety ────────────────────────────────────────

class TestCheckShellSafety:
    def test_safe_command_returns_none(self):
        assert check_shell_safety("ls -la") is None
        assert check_shell_safety("echo hello") is None
        assert check_shell_safety("python script.py") is None

    def test_builtin_danger_patterns(self):
        assert check_shell_safety("rm -rf /tmp/x") is not None
        assert check_shell_safety("dd if=/dev/zero of=/dev/sda") is not None
        assert check_shell_safety("shutdown -h now") is not None
        assert check_shell_safety("reboot") is not None
        # fork bomb
        assert check_shell_safety(":(){ :|:& };:") is not None

    def test_case_insensitive(self):
        assert check_shell_safety("RM -RF /tmp/x") is not None
        assert check_shell_safety("Shutdown") is not None

    def test_custom_blacklist(self):
        err = check_shell_safety("git push --force", blacklist=["git push"])
        assert err is not None
        assert "git push" in err

    def test_custom_blacklist_case_insensitive(self):
        assert check_shell_safety("GIT PUSH origin", blacklist=["git push"]) is not None

    def test_no_match_in_blacklist(self):
        assert check_shell_safety("git status", blacklist=["git push"]) is None

    def test_empty_blacklist_falls_back_to_builtin(self):
        assert check_shell_safety("reboot", blacklist=[]) is not None


# ── _detect_shell ─────────────────────────────────────────────

class TestDetectShell:
    def test_returns_existing_shell(self):
        path, name = _detect_shell()
        assert Path(path).exists() or path == "cmd.exe"
        assert name in {"bash", "sh", "pwsh", "powershell", "cmd"}


# ── RunShellTool.run ──────────────────────────────────────────

class TestRunShellTool:
    def test_simple_command(self):
        tool = RunShellTool()
        out = tool.run("echo hello-owli")
        assert "exit_code=0" in out
        assert "hello-owli" in out

    def test_nonzero_exit_code_returns_error(self):
        tool = RunShellTool()
        out = tool.run("exit 3")
        assert "exit_code" in out or "Error" in out
        assert "3" in out

    def test_dangerous_command_blocked(self):
        tool = RunShellTool()
        out = tool.run("rm -rf /definitely/not/exist")
        assert out.startswith("Error:")
        assert "高危" in out or "拦截" in out

    def test_blacklist_attribute_respected(self):
        tool = RunShellTool()
        tool._blacklist = ["mycmd"]
        out = tool.run("mycmd --run")
        assert out.startswith("Error:")
        assert "黑名单" in out

    def test_output_truncation(self, monkeypatch):
        # 生成超过 8000 字符的输出，验证总输出截断
        tool = RunShellTool()
        out = tool.run("python3 -c \"print('x' * 20000)\"")
        assert len(out) <= 8100
        assert "已截断" in out
