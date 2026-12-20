# SPDX-License-Identifier: Apache-2.0
"""Comprehensive unit and lifecycle tests for ``tokenpak.companion.gemini``."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenpak._python_spawn import python_module_command
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.gemini import (
    clients,
    doctor,
    gemini_md,
    hook_runner,
    hooks,
    launcher,
    mcp_config,
    skills,
    uninstall,
)
from tokenpak.status.binding import ENV as SESSION_DIR_ENV


def _make_fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _isolated_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": str(tmp_path / "empty-bin"),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "journal"),
    }
    env.update(extra)
    return env


# ── Client discovery and resolution ──────────────────────────────────────────


class TestClientResolution:
    @pytest.mark.parametrize(
        ("raw", "allow_all", "expected"),
        [
            (None, False, "auto"),
            ("", False, "auto"),
            ("  ", False, "auto"),
            ("auto", False, "auto"),
            ("antigravity", False, "antigravity"),
            ("AGY", False, "antigravity"),
            ("gemini", False, "gemini"),
            ("gemini-cli", False, "gemini"),
            ("all", True, "all"),
            ("both", True, "all"),
        ],
    )
    def test_normalize_valid_choices(self, raw, allow_all, expected):
        assert clients.normalize_client_choice(raw, allow_all=allow_all) == expected

    @pytest.mark.parametrize("raw", ["all", "both", "unknown", "claude", "codex"])
    def test_normalize_rejects_invalid_for_launch(self, raw):
        with pytest.raises(ValueError, match="unknown Gemini client"):
            clients.normalize_client_choice(raw, allow_all=False)

    def test_auto_prefers_antigravity_over_gemini_when_both_installed(self, tmp_path):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            TOKENPAK_GEMINI_BINARY=str(gem),
        )
        client, binary = clients.resolve_launch_client("auto", env)
        assert client == clients.CLIENT_ANTIGRAVITY
        assert binary == str(agy)

    def test_auto_falls_back_to_gemini_when_only_gemini_installed(self, tmp_path):
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        client, binary = clients.resolve_launch_client("auto", env)
        assert client == clients.CLIENT_GEMINI
        assert binary == str(gem)

    def test_explicit_client_overrides_auto_and_env(self, tmp_path):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            TOKENPAK_GEMINI_BINARY=str(gem),
            TOKENPAK_GEMINI_CLIENT="antigravity",
        )
        client, binary = clients.resolve_launch_client("gemini-cli", env)
        assert client == clients.CLIENT_GEMINI
        assert binary == str(gem)

    def test_env_var_selects_client_when_flag_omitted(self, tmp_path):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            TOKENPAK_GEMINI_BINARY=str(gem),
            TOKENPAK_GEMINI_CLIENT="gemini",
        )
        client, binary = clients.resolve_launch_client(None, env)
        assert client == clients.CLIENT_GEMINI
        assert binary == str(gem)

    def test_finds_agy_in_gemini_bin_when_not_on_path(self, tmp_path):
        env = _isolated_env(tmp_path)
        exe_name = "agy.exe" if os.name == "nt" else "agy"
        agy = _make_fake_binary(Path(env["HOME"]) / ".gemini" / "bin" / exe_name)
        assert clients.find_antigravity_binary(env) == str(agy)

    def test_returns_none_when_neither_binary_installed(self, tmp_path):
        env = _isolated_env(tmp_path)
        assert clients.resolve_launch_client("auto", env) == (None, None)

    def test_resolve_paths_honors_gemini_cli_home_and_overrides(self, tmp_path):
        env = _isolated_env(tmp_path, GEMINI_CLI_HOME=str(tmp_path / "custom-home"))
        paths = clients.resolve_paths(env)
        assert paths.gemini_dir == tmp_path / "custom-home" / ".gemini"
        assert paths.gemini_settings == tmp_path / "custom-home" / ".gemini" / "settings.json"
        assert (
            paths.antigravity_mcp_config
            == tmp_path / "custom-home" / ".gemini" / "config" / "mcp_config.json"
        )

        env2 = _isolated_env(
            tmp_path,
            TOKENPAK_GEMINI_CONFIG_DIR=str(tmp_path / "gcfg"),
            TOKENPAK_ANTIGRAVITY_CONFIG_DIR=str(tmp_path / "acfg"),
        )
        paths2 = clients.resolve_paths(env2)
        assert paths2.gemini_dir == tmp_path / "gcfg"
        assert paths2.antigravity_config_dir == tmp_path / "acfg"


# ── MCP registration & preservation ──────────────────────────────────────────


class TestMcpConfig:
    def test_antigravity_handles_empty_file_and_preserves_peers(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.antigravity_mcp_config.parent.mkdir(parents=True, exist_ok=True)
        # Empty file — matches fresh Antigravity installs
        paths.antigravity_mcp_config.write_text("", encoding="utf-8")

        written = mcp_config.register_mcp(
            clients.CLIENT_ANTIGRAVITY,
            env_vars={"TOKENPAK_PROXY_URL": "http://127.0.0.1:8766"},
            environ=env,
        )
        assert written == paths.antigravity_mcp_config
        assert mcp_config.is_mcp_registered(clients.CLIENT_ANTIGRAVITY, environ=env)

        # Add a peer server, re-register, then unregister — peer must survive intact.
        data = json.loads(written.read_text(encoding="utf-8"))
        data["mcpServers"]["user-sqlite"] = {"command": "sqlite-mcp", "args": []}
        written.write_text(json.dumps(data, indent=2), encoding="utf-8")

        mcp_config.register_mcp(
            clients.CLIENT_ANTIGRAVITY,
            env_vars={"TOKENPAK_PROXY_URL": "http://127.0.0.1:8766"},
            environ=env,
        )
        after_re = json.loads(written.read_text(encoding="utf-8"))
        assert "user-sqlite" in after_re["mcpServers"]
        assert mcp_config.SERVER_NAME in after_re["mcpServers"]

        changed, _ = mcp_config.unregister_mcp(clients.CLIENT_ANTIGRAVITY, environ=env)
        assert changed is True
        after_un = json.loads(written.read_text(encoding="utf-8"))
        assert "user-sqlite" in after_un["mcpServers"]
        assert mcp_config.SERVER_NAME not in after_un["mcpServers"]

        # Idempotent second uninstall
        changed2, _ = mcp_config.unregister_mcp(clients.CLIENT_ANTIGRAVITY, environ=env)
        assert changed2 is False

    def test_gemini_settings_explicitly_sets_tokenpak_env_and_preserves_settings(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_text(
            json.dumps(
                {
                    "theme": "Dracula",
                    "selectedAuthType": "gemini-api-key",
                    "mcpServers": {"git": {"command": "uvx", "args": ["mcp-server-git"]}},
                }
            ),
            encoding="utf-8",
        )

        cfg = CompanionConfig(
            journal_dir=tmp_path / "journal",
            budget_daily_usd=7.5,
            profile="lean",
        )
        mcp_env = mcp_config.build_mcp_env(
            cfg,
            session_dir=tmp_path / "run-1",
            proxy_url="http://127.0.0.1:8766",
            environ=env,
        )
        mcp_config.register_mcp(clients.CLIENT_GEMINI, env_vars=mcp_env, environ=env)

        data = json.loads(paths.gemini_settings.read_text(encoding="utf-8"))
        assert data["theme"] == "Dracula"
        assert data["selectedAuthType"] == "gemini-api-key"
        assert "git" in data["mcpServers"]
        entry = data["mcpServers"][mcp_config.SERVER_NAME]
        command = python_module_command(mcp_config.MCP_MODULE)
        assert [entry["command"], *entry["args"]] == command
        assert entry["env"]["TOKENPAK_COMPANION_BUDGET"] == "7.5"
        assert entry["env"]["TOKENPAK_COMPANION_PROFILE"] == "lean"
        assert entry["env"]["TOKENPAK_PROXY_URL"] == "http://127.0.0.1:8766"
        assert SESSION_DIR_ENV in entry["env"]

    def test_corrupt_json_fails_closed_without_clobbering(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_text("{not valid json", encoding="utf-8")

        with pytest.raises(ValueError, match="invalid JSON"):
            mcp_config.register_mcp(clients.CLIENT_GEMINI, environ=env)
        assert paths.gemini_settings.read_text(encoding="utf-8") == "{not valid json"

    def test_non_object_mcp_servers_fails_closed(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.antigravity_mcp_config.parent.mkdir(parents=True, exist_ok=True)
        paths.antigravity_mcp_config.write_text(json.dumps({"mcpServers": []}), encoding="utf-8")

        with pytest.raises(ValueError, match="must be a JSON object"):
            mcp_config.register_mcp(clients.CLIENT_ANTIGRAVITY, environ=env)


# ── Lifecycle hooks installer & cleanup ──────────────────────────────────────


class TestHooksInstaller:
    def test_antigravity_hooks_install_merge_and_clean(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.antigravity_hooks_config.parent.mkdir(parents=True, exist_ok=True)
        paths.antigravity_hooks_config.write_text(
            json.dumps({"user-linter": {"Stop": [{"type": "command", "command": "echo ok"}]}}),
            encoding="utf-8",
        )

        hooks.install_hooks(clients.CLIENT_ANTIGRAVITY, environ=env)
        ok, detail = hooks.check_antigravity_hooks(environ=env)
        assert ok, detail

        data = json.loads(paths.antigravity_hooks_config.read_text(encoding="utf-8"))
        assert "user-linter" in data
        spec = data[hooks.ANTIGRAVITY_HOOK_KEY]
        assert spec["enabled"] is True
        # Flat arrays for SessionStart, PreInvocation, Stop; timeouts in seconds
        for event, timeout_s in hooks.ANTIGRAVITY_EVENTS:
            assert isinstance(spec[event], list)
            assert spec[event][0]["timeout"] == timeout_s
            assert hooks.HOOK_RUNNER_MODULE in spec[event][0]["command"]
        # Must NOT register PreToolUse (never interferes with tool approvals)
        assert "PreToolUse" not in spec

        changed, _ = hooks.clean_hooks(clients.CLIENT_ANTIGRAVITY, environ=env)
        assert changed is True
        after = json.loads(paths.antigravity_hooks_config.read_text(encoding="utf-8"))
        assert "user-linter" in after
        assert hooks.ANTIGRAVITY_HOOK_KEY not in after

    def test_antigravity_hooks_clean_deletes_empty_file(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        hooks.install_hooks(clients.CLIENT_ANTIGRAVITY, environ=env)
        assert paths.antigravity_hooks_config.exists()

        changed, _ = hooks.clean_hooks(clients.CLIENT_ANTIGRAVITY, environ=env)
        assert changed is True
        assert not paths.antigravity_hooks_config.exists()

    def test_gemini_hooks_install_idempotent_preserves_user_hooks_and_cleans(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_text(
            json.dumps(
                {
                    "theme": "Default",
                    "hooks": {
                        "BeforeAgent": [
                            {
                                "matcher": "*",
                                "hooks": [
                                    {
                                        "name": "custom-guard",
                                        "type": "command",
                                        "command": "echo hi",
                                    }
                                ],
                            }
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )

        # Install twice — must remain idempotent without duplicates
        hooks.install_hooks(clients.CLIENT_GEMINI, environ=env)
        hooks.install_hooks(clients.CLIENT_GEMINI, environ=env)
        ok, detail = hooks.check_gemini_hooks(environ=env)
        assert ok, detail

        data = json.loads(paths.gemini_settings.read_text(encoding="utf-8"))
        assert data["theme"] == "Default"
        before_groups = data["hooks"]["BeforeAgent"]
        all_names = [h.get("name") for g in before_groups for h in g.get("hooks", [])]
        assert all_names.count("custom-guard") == 1
        assert all_names.count("tokenpak-companion-before-agent") == 1
        # Gemini CLI hook timeouts are in milliseconds
        our_entry = [
            h
            for g in before_groups
            for h in g.get("hooks", [])
            if h.get("name") == "tokenpak-companion-before-agent"
        ][0]
        assert our_entry["timeout"] == 10000

        changed, _ = hooks.clean_hooks(clients.CLIENT_GEMINI, environ=env)
        assert changed is True
        cleaned = json.loads(paths.gemini_settings.read_text(encoding="utf-8"))
        assert cleaned["theme"] == "Default"
        remaining_names = [
            h.get("name") for g in cleaned["hooks"]["BeforeAgent"] for h in g.get("hooks", [])
        ]
        assert remaining_names == ["custom-guard"]
        assert "AfterAgent" not in cleaned["hooks"]


# ── Native hook runner contract tests ────────────────────────────────────────


class TestHookRunner:
    def test_antigravity_pre_invocation_allows_under_budget(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "10.0")
        monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "1")
        with (
            patch.object(hook_runner.gate, "spent_today", return_value=1.0),
            patch.object(hook_runner, "_queue_event") as mock_queue,
        ):
            out = hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {
                    "conversationId": "conv-1234",
                    "invocationNum": 0,
                    "lastUserInput": "Refactor the cache module",
                    "modelName": "gemini-2.5-pro",
                },
            )
        assert out == {}
        mock_queue.assert_called_once()

    def test_antigravity_pre_invocation_terminates_strict_protojson_over_budget(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5.0")
        with (
            patch.object(hook_runner.gate, "spent_today", return_value=5.25),
            patch.object(hook_runner, "_queue_event") as mock_queue,
        ):
            out = hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {
                    "conversationId": "conv-over",
                    "invocationNum": 0,
                    "lastUserInput": "Run expensive analysis",
                    "modelName": "gemini-2.5-pro",
                },
            )
        assert out["terminationBehavior"] == "terminate"
        assert "budget exceeded" in out["injectSteps"][0]["errorMessage"]["userMessage"]
        # Recorded budget_gate savings
        assert mock_queue.call_args.kwargs["entry_type"] == "companion_savings"

    def test_antigravity_pre_invocation_subsequent_step_skips_duplicate_journal(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        with patch.object(hook_runner, "_queue_event") as mock_queue:
            out = hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {
                    "conversationId": "conv-step2",
                    "invocationNum": 2,
                    "lastUserInput": "hello",
                },
            )
        assert out == {}
        mock_queue.assert_not_called()

    def test_gemini_before_agent_denies_over_budget(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "2.0")
        with (
            patch.object(hook_runner.gate, "spent_today", return_value=2.50),
            patch.object(hook_runner, "_queue_event"),
        ):
            out = hook_runner.dispatch(
                "gemini",
                "BeforeAgent",
                {
                    "session_id": "gem-1",
                    "prompt": "Generate full report",
                    "model": "gemini-2.5-flash",
                },
            )
        assert out["decision"] == "deny"
        assert "budget exceeded" in out["reason"]

    @pytest.mark.parametrize("bad_budget", ["nan", "inf", "-inf", "-5", "abc", ""])
    def test_non_finite_or_negative_budget_never_blocks(self, tmp_path, monkeypatch, bad_budget):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", bad_budget)
        with patch.object(hook_runner, "_queue_event"):
            out = hook_runner.dispatch(
                "gemini",
                "BeforeAgent",
                {"session_id": "gem-ok", "prompt": "hi"},
            )
        warning = (
            f"TOKENPAK_COMPANION_BUDGET is not an amount, so there is no limit: {bad_budget!r}"
        )
        assert out == ({"systemMessage": f"tokenpak: {warning}"} if bad_budget else {})

    def test_lone_surrogates_and_weird_types_never_crash_hook(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        with patch.object(hook_runner, "_queue_event"):
            out = hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {
                    "conversationId": "bad\ud800id",
                    "invocationNum": True,  # bool must not be treated as int 1 or crash
                    "lastUserInput": "text with surrogate \ud800",
                    "modelName": 12345,
                },
            )
        assert out == {}

    def test_disabled_companion_returns_empty(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "0")
        with patch.object(hook_runner, "_queue_event") as mock_queue:
            assert hook_runner.dispatch("antigravity", "SessionStart", {}) == {}
            assert hook_runner.dispatch("gemini", "BeforeAgent", {"prompt": "hi"}) == {}
        mock_queue.assert_not_called()


# ── GEMINI.md merge, cleanup, and symlink preservation ───────────────────────


class TestGeminiMd:
    def test_preserves_existing_rules_and_cleans_cleanly(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        existing = "<!-- CUSTOM:BEGIN -->\n## User rules\nKeep this.\n<!-- CUSTOM:END -->\n"
        md.write_text(existing, encoding="utf-8")

        gemini_md.install_gemini_md(md)
        content = md.read_text(encoding="utf-8")
        assert "Keep this." in content
        assert gemini_md.SECTION_MARKER in content

        # Re-install with lean style — updates in place without duplicating
        gemini_md.install_gemini_md(md, style="lean")
        content2 = md.read_text(encoding="utf-8")
        assert content2.count(gemini_md.SECTION_MARKER) == 1
        assert "Keep this." in content2

        changed, _ = gemini_md.clean_gemini_md(md)
        assert changed is True
        assert md.read_text(encoding="utf-8").strip() == existing.strip()

    def test_symlink_preserved_on_write_and_clean(self, tmp_path):
        real_file = tmp_path / "dotfiles" / "GEMINI.md"
        real_file.parent.mkdir(parents=True)
        real_file.write_text("", encoding="utf-8")
        link = tmp_path / "home" / ".gemini" / "GEMINI.md"
        link.parent.mkdir(parents=True)
        try:
            link.symlink_to(real_file)
        except OSError:
            pytest.skip("symlinks unavailable in this environment")

        gemini_md.install_gemini_md(link)
        assert link.is_symlink()
        assert gemini_md.SECTION_MARKER in real_file.read_text(encoding="utf-8")

        changed, _ = gemini_md.clean_gemini_md(link)
        assert changed is True
        assert link.is_symlink()
        assert real_file.read_text(encoding="utf-8") == ""


# ── Launcher, Doctor, and Uninstall end-to-end lifecycle ─────────────────────


class TestLauncherDoctorUninstall:
    def test_missing_binaries_exits_4_without_creating_files(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("TOKENPAK_ANTIGRAVITY_BINARY", raising=False)
        monkeypatch.delenv("TOKENPAK_GEMINI_BINARY", raising=False)
        monkeypatch.delenv("TOKENPAK_GEMINI_CLIENT", raising=False)

        rc = launcher.main([])
        assert rc == 4
        assert list(Path(env["HOME"]).iterdir()) == []

    def test_install_only_doctor_and_partial_uninstall_lifecycle(self, tmp_path, monkeypatch):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
            TOKENPAK_GEMINI_BINARY=str(gem),
        )
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("TOKENPAK_GEMINI_CLIENT", raising=False)

        # Install both clients via --install-only --client all
        rc = launcher.main([], client="all", install_only=True)
        assert rc == 0

        paths = clients.resolve_paths(env)
        assert mcp_config.is_mcp_registered("antigravity", environ=env)
        assert mcp_config.is_mcp_registered("gemini", environ=env)
        assert hooks.check_antigravity_hooks(environ=env)[0] is True
        assert hooks.check_gemini_hooks(environ=env)[0] is True
        assert gemini_md.SECTION_MARKER in paths.gemini_md.read_text(encoding="utf-8")
        assert len(skills.list_client_skills("antigravity", environ=env)) == len(
            skills.bundled_skill_names()
        )
        assert len(skills.list_client_skills("gemini", environ=env)) == len(
            skills.bundled_skill_names()
        )

        # Doctor passes even when proxy is offline (proxy offline is WARN, not FAIL)
        with (
            patch.object(doctor, "_local_proxy_is_healthy", return_value=False),
            patch.object(doctor, "check_mcp_ping", return_value=(True, "MCP initialize OK")),
        ):
            doc_rc = doctor.run(client="all", environ=env)
        assert doc_rc == 0

        # Uninstall only Gemini CLI — shared GEMINI.md must stay for Antigravity!
        un_gem = uninstall.run(client="gemini", environ=env)
        assert un_gem == 0
        assert not mcp_config.is_mcp_registered("gemini", environ=env)
        assert mcp_config.is_mcp_registered("antigravity", environ=env)
        assert paths.gemini_md.exists()
        assert gemini_md.SECTION_MARKER in paths.gemini_md.read_text(encoding="utf-8")

        # Now uninstall Antigravity — shared GEMINI.md is finally removed!
        un_agy = uninstall.run(client="antigravity", environ=env)
        assert un_agy == 0
        assert not mcp_config.is_mcp_registered("antigravity", environ=env)
        assert not paths.gemini_md.exists()

    def test_launch_gemini_routes_google_base_url_when_proxy_healthy(self, tmp_path, monkeypatch):
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_GEMINI_BINARY=str(gem),
            TOKENPAK_PROXY_URL="http://127.0.0.1:8766",
        )
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)
        monkeypatch.delenv("TOKENPAK_ANTIGRAVITY_BINARY", raising=False)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["cmd"] = cmd
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            rc = launcher.main(["-p", "hello world"], client="gemini")

        assert rc == 0
        assert captured["cmd"] == [str(gem), "-p", "hello world"]
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        assert child_env["GOOGLE_GEMINI_BASE_URL"] == "http://127.0.0.1:8766"
        assert SESSION_DIR_ENV in child_env

    def test_launch_gemini_preserves_inherited_google_base_url(self, tmp_path, monkeypatch):
        gem = _make_fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(
            tmp_path,
            TOKENPAK_GEMINI_BINARY=str(gem),
            GOOGLE_GEMINI_BASE_URL="https://custom.gateway.example",
        )
        for k, v in env.items():
            monkeypatch.setenv(k, v)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            rc = launcher.main([], client="gemini")

        assert rc == 0
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        assert child_env["GOOGLE_GEMINI_BASE_URL"] == "https://custom.gateway.example"

    def test_launch_antigravity_forwards_args_and_propagates_exit_code(self, tmp_path, monkeypatch):
        agy = _make_fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GOOGLE_GEMINI_BASE_URL", raising=False)

        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["cmd"] = cmd
            captured["env"] = child_env
            return 42

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            rc = launcher.main(["--mode", "auto", "-p", "check tests"])

        assert rc == 42
        assert captured["cmd"] == [str(agy), "--mode", "auto", "-p", "check tests"]
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        # Antigravity must NOT receive GOOGLE_GEMINI_BASE_URL override
        assert "GOOGLE_GEMINI_BASE_URL" not in child_env
        assert child_env["TOKENPAK_COMPANION_PYTHON"] == sys.executable
