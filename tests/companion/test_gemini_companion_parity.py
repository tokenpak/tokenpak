# SPDX-License-Identifier: Apache-2.0
"""Tests for Antigravity/Gemini companion parity features:

1. Antigravity native statusLine footer & per-session ``--settings`` overlay
2. Deterministic prior-work recall hints (Antigravity ``PreInvocation`` & Gemini ``BeforeAgent``)
3. Antigravity Gemini API key mode (``modelProvider: "gemini"`` + ``GEMINI_API_KEY`` -> proxy)
4. Global ``mcp_config.json`` / ``settings.json`` session-dir hygiene across launches
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenpak.companion.gemini import _statusline, clients, hook_runner, launcher
from tokenpak.status.binding import ENV as SESSION_DIR_ENV


def _isolated_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    gemini_dir = home / ".gemini"
    agy_cfg = gemini_dir / "config"
    journal_dir = tmp_path / "journal"
    tpk_home = tmp_path / "tpk"
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TOKENPAK_HOME": str(tpk_home),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(journal_dir),
        "TOKENPAK_GEMINI_CONFIG_DIR": str(gemini_dir),
        "TOKENPAK_ANTIGRAVITY_CONFIG_DIR": str(agy_cfg),
        "TOKENPAK_PROXY_URL": "http://127.0.0.1:8766",
    }
    env.update(extra)
    return env


def _make_fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\necho 1.6.0\n", encoding="utf-8")
    if os.name != "nt":
        path.chmod(0o755)
    return path


def _apply_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in (
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_API_KEY",
        "TOKENPAK_GEMINI_CLIENT",
        "TOKENPAK_ANTIGRAVITY_BINARY",
        "TOKENPAK_GEMINI_BINARY",
        "TOKENPAK_COMPANION_BUDGET",
        "TOKENPAK_COMPANION_STATUSLINE",
        "TOKENPAK_STATUS_SURFACE",
        "TOKENPAK_COMPANION_ENABLED",
        SESSION_DIR_ENV,
    ):
        monkeypatch.delenv(key, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


class TestAntigravityStatusline:
    def test_format_status_renders_all_host_metrics(self):
        payload = {
            "conversation_id": "12345678-abcd-ef01-2345-6789abcdef01",
            "context_window": {
                "used_percentage": 14.6,
                "current_usage": {
                    "input_tokens": 60000,
                    "cache_read_input_tokens": 20000,
                    "cache_creation_input_tokens": 0,
                },
            },
            "cost": {"total_usd": 0.4213},
        }
        now = 1_797_645_000.0
        line = _statusline.format_status(
            payload,
            environ={"TOKENPAK_COMPANION_BUDGET": "5.0"},
            now_epoch=now,
        )
        assert line.startswith(
            "TokenPak | 12345678 | context 15% | Cache 25.0% | ? | Cache unknown"
        )
        assert " | session $0.4213 | cap $5.00/d" in line

    def test_format_status_ignores_invalid_fields_and_falls_back_cost_key(self):
        payload = {
            "session_id": "../bad/id",
            "context_window": {
                "used_percentage": True,
                "current_usage": {"input_tokens": -1, "cache_read_input_tokens": float("nan")},
            },
            "cost": {"total_cost_usd": 1.25},
        }
        line = _statusline.format_status(payload, environ={"TOKENPAK_COMPANION_BUDGET": "nan"})
        assert line == "TokenPak | ? | session $1.2500"

    def test_statusline_cli_subprocess_valid_and_invalid_inputs(self):
        payload = json.dumps(
            {
                "conversation_id": "abcd1234-0000-0000-0000-000000000000",
                "context_window": {"used_percentage": 42.0},
                "cost": {"total_usd": 0.05},
            }
        )
        ok = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", _statusline.STATUSLINE_MODULE],
            input=payload,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert ok.returncode == 0, ok.stderr
        assert ok.stdout.strip() == "TokenPak | abcd1234 | context 42% | ? | session $0.0500"

        bad = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", _statusline.STATUSLINE_MODULE],
            input="{not-json",
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert bad.returncode == 1
        assert bad.stdout == ""

    def test_should_inject_statusline_respects_tty_flags_and_user_settings(self, tmp_path):
        settings = tmp_path / "settings.json"
        assert _statusline.should_inject_statusline(
            [], settings_path=settings, environ={}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            [], settings_path=settings, environ={}, is_tty=False
        )
        assert not _statusline.should_inject_statusline(
            ["-p", "hi"], settings_path=settings, environ={}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            ["mcp", "list"], settings_path=settings, environ={}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            ["--settings", "{}"], settings_path=settings, environ={}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            ["--settings=./custom.json"], settings_path=settings, environ={}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            [], settings_path=settings, environ={"TOKENPAK_COMPANION_STATUSLINE": "0"}, is_tty=True
        )
        assert not _statusline.should_inject_statusline(
            [], settings_path=settings, environ={"TOKENPAK_STATUS_SURFACE": "off"}, is_tty=True
        )

        # Active user statusLine is respected; disabled user statusLine allows TokenPak's
        settings.write_text(
            json.dumps({"statusLine": {"type": "command", "command": "./mine.sh"}}),
            encoding="utf-8",
        )
        assert not _statusline.should_inject_statusline(
            [], settings_path=settings, environ={}, is_tty=True
        )
        settings.write_text(
            json.dumps(
                {"statusLine": {"type": "command", "command": "./mine.sh", "enabled": False}}
            ),
            encoding="utf-8",
        )
        assert _statusline.should_inject_statusline(
            [], settings_path=settings, environ={}, is_tty=True
        )

    def test_launcher_injects_settings_overlay_on_interactive_agy_launch(
        self, tmp_path, monkeypatch
    ):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["cmd"] = cmd
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
            patch.object(_statusline, "is_interactive_launch", return_value=True),
        ):
            rc = launcher.main(["--mode", "auto"])

        assert rc == 0
        cmd = captured["cmd"]
        assert isinstance(cmd, list)
        assert cmd[0] == str(agy)
        assert cmd[1] == "--settings"
        overlay = Path(cmd[2])
        assert overlay.is_file()
        assert cmd[3:] == ["--mode", "auto"]
        data = json.loads(overlay.read_text(encoding="utf-8"))
        assert data["statusLine"]["type"] == "command"
        assert data["statusLine"]["stack_with_default"] is True
        assert _statusline.STATUSLINE_MODULE in data["statusLine"]["command"]
        assert data["title"]["type"] == "command"
        assert data["title"]["enabled"] is True
        assert "tokenpak.companion.gemini._title" in data["title"]["command"]


class TestPriorWorkRecallHints:
    @pytest.mark.parametrize(
        "prompt",
        [
            "What did we decide in the previous session?",
            "Check our prior work on auth",
            "Remind me what was decided for the proxy",
            "Continue from last session",
            "Look up ADR-14 notes",
        ],
    )
    def test_antigravity_pre_invocation_injects_hint_once_when_store_nonempty(
        self, tmp_path, monkeypatch, prompt
    ):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        jdir = Path(env["TOKENPAK_COMPANION_JOURNAL_DIR"])
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "journal.db.nonempty").write_text("", encoding="utf-8")

        resp = hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-recall-1",
                "invocationNum": 0,
                "lastUserInput": prompt,
                "modelName": "gemini-4-neon-xhigh",
            },
        )
        assert "injectSteps" in resp
        msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "load_pak" in msg and "journal_read" in msg
        assert "terminationBehavior" not in resp

        # Later tool-loop invocations in the same turn must NOT re-inject.
        resp_second = hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-recall-1",
                "invocationNum": 1,
                "lastUserInput": prompt,
                "modelName": "gemini-4-neon-xhigh",
            },
        )
        assert resp_second == {}

    def test_antigravity_no_hint_when_store_empty_or_prompt_unrelated(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        jdir = Path(env["TOKENPAK_COMPANION_JOURNAL_DIR"])
        jdir.mkdir(parents=True, exist_ok=True)

        # Empty store: no hint even with trigger word
        assert (
            hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {"conversationId": "conv-empty", "invocationNum": 0, "lastUserInput": "prior work"},
            )
            == {}
        )

        # Populate capsules/*.md instead of journal.db.nonempty -> unrelated prompt still gets no hint
        (jdir / "capsules").mkdir()
        (jdir / "capsules" / "pak-1.md").write_text("# Pak", encoding="utf-8")
        assert (
            hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {
                    "conversationId": "conv-unrelated",
                    "invocationNum": 0,
                    "lastUserInput": "fix typo",
                },
            )
            == {}
        )
        # Matching prompt with capsules/*.md -> hint fires
        resp = hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-pak",
                "invocationNum": 0,
                "lastUserInput": "from last session",
            },
        )
        assert "injectSteps" in resp

    def test_gemini_cli_before_agent_returns_additional_context_hint(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        jdir = Path(env["TOKENPAK_COMPANION_JOURNAL_DIR"])
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "journal.db.nonempty").write_text("", encoding="utf-8")

        resp = hook_runner.dispatch(
            "gemini",
            "BeforeAgent",
            {
                "session_id": "gem-recall-1",
                "prompt": "Check our previous decision",
                "model": "gemini-2.5-pro",
            },
        )
        assert resp["hookSpecificOutput"]["hookEventName"] == "BeforeAgent"
        assert "load_pak" in resp["hookSpecificOutput"]["additionalContext"]

    def test_budget_block_takes_precedence_over_recall_hint(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path, TOKENPAK_COMPANION_BUDGET="0.00001")
        _apply_env(monkeypatch, env)
        jdir = Path(env["TOKENPAK_COMPANION_JOURNAL_DIR"])
        jdir.mkdir(parents=True, exist_ok=True)
        (jdir / "journal.db.nonempty").write_text("", encoding="utf-8")

        resp_agy = hook_runner.dispatch(
            "antigravity",
            "PreInvocation",
            {
                "conversationId": "conv-over",
                "invocationNum": 0,
                "lastUserInput": "previous " + ("x" * 2000),
                "modelName": "gemini-4-neon-xhigh",
            },
        )
        assert resp_agy.get("terminationBehavior") == "terminate"

        resp_gem = hook_runner.dispatch(
            "gemini",
            "BeforeAgent",
            {
                "session_id": "gem-over",
                "prompt": "previous " + ("x" * 2000),
                "model": "gemini-2.5-pro",
            },
        )
        assert resp_gem.get("decision") == "deny"


class TestAntigravityGeminiApiKeyRouting:
    def test_routes_google_gemini_base_url_when_settings_uses_gemini_provider(
        self, tmp_path, monkeypatch, capsys
    ):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            GEMINI_API_KEY="AIza-test-key",
        )
        _apply_env(monkeypatch, env)
        cli_settings = clients._antigravity_cli_settings_path(env)
        cli_settings.parent.mkdir(parents=True, exist_ok=True)
        cli_settings.write_text(json.dumps({"modelProvider": "gemini"}), encoding="utf-8")

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            rc = launcher.main(["-p", "hi"])

        assert rc == 0
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        assert child_env["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:8766"
        assert "GOOGLE_GEMINI_BASE_URL" in capsys.readouterr().err

    def test_routes_when_inline_settings_flag_enables_gemini_provider(self, tmp_path, monkeypatch):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            GEMINI_API_KEY="AIza-test-key",
        )
        _apply_env(monkeypatch, env)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            rc = launcher.main(["--settings", '{"modelProvider":"gemini"}', "-p", "hi"])

        assert rc == 0
        assert captured["env"]["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:8766"  # type: ignore[index]

    def test_does_not_route_without_api_key_or_when_settings_flag_clears_provider(
        self, tmp_path, monkeypatch
    ):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)
        cli_settings = clients._antigravity_cli_settings_path(env)
        cli_settings.parent.mkdir(parents=True, exist_ok=True)
        cli_settings.write_text(json.dumps({"modelProvider": "gemini"}), encoding="utf-8")

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main(["-p", "hi"]) == 0
        assert "GOOGLE_GEMINI_BASE_URL" not in captured["env"]  # type: ignore[operator]

        monkeypatch.setenv("GEMINI_API_KEY", "AIza-test-key")
        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main(["--settings", '{"modelProvider":""}', "-p", "hi"]) == 0
        assert "GOOGLE_GEMINI_BASE_URL" not in captured["env"]  # type: ignore[operator]


class TestSharedMcpSessionDirHygiene:
    def test_antigravity_launch_does_not_persist_ephemeral_session_dir_in_global_mcp_config(
        self, tmp_path, monkeypatch
    ):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main(["-p", "hello"]) == 0

        mcp_data = json.loads(paths.antigravity_mcp_config.read_text(encoding="utf-8"))
        server_env = mcp_data["mcpServers"]["tokenpak-companion"]["env"]
        assert SESSION_DIR_ENV not in server_env
        assert SESSION_DIR_ENV in captured["env"]  # type: ignore[operator]

    def test_gemini_cli_launch_aligns_session_dir_to_shared_run_dir(self, tmp_path, monkeypatch):
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main(["-p", "hello"], client="gemini") == 0

        settings_data = json.loads(paths.gemini_settings.read_text(encoding="utf-8"))
        server_env = settings_data["mcpServers"]["tokenpak-companion"]["env"]
        assert SESSION_DIR_ENV not in server_env
        expected_run_dir = str(Path(env["TOKENPAK_COMPANION_JOURNAL_DIR"]) / "run")
        assert captured["env"][SESSION_DIR_ENV] == expected_run_dir  # type: ignore[index]
