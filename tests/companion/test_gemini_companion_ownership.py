# SPDX-License-Identifier: Apache-2.0
"""Ownership, locking, redaction and argument-boundary tests for ``tokenpak gemini``.

Each class covers one review finding of PR 736:

* ``GEMINI.md`` updates and removal touch only a bounded, provably managed block.
* Install and uninstall replace or delete only MCP entries and hooks that TokenPak
  wrote, and never other peer data in the same file.
* Read, merge and write of each config file and ``GEMINI.md`` run under one lock.
* Startup, doctor and integrate output never show credentials from a configured URL.
* Native arguments after ``--`` never reach TokenPak's subcommands or flags.

All tests use temporary homes, explicit config paths and fake client binaries.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from tokenpak._cli_core import _gemini_namespace_from_tail, cmd_gemini
from tokenpak.cli.commands.integrate import run_integrate
from tokenpak.companion.gemini import (
    clients,
    doctor,
    gemini_md,
    hooks,
    launcher,
    mcp_config,
    skills,
    uninstall,
)

SECRET = "redact-me-value"
CREDENTIAL_URL = f"https://tpuser:{SECRET}@gateway.example.test/{SECRET}/v1?key={SECRET}#{SECRET}"


def _isolated_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "PATH": str(tmp_path / "empty-bin"),
        "TOKENPAK_HOME": str(tmp_path / "tokenpak-home"),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "journal"),
    }
    env.update(extra)
    return env


def _apply_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for key in (
        "TOKENPAK_ANTIGRAVITY_BINARY",
        "TOKENPAK_GEMINI_BINARY",
        "TOKENPAK_GEMINI_CLIENT",
        "TOKENPAK_GEMINI_CONFIG_DIR",
        "TOKENPAK_ANTIGRAVITY_CONFIG_DIR",
        "GEMINI_CLI_HOME",
        "GOOGLE_GEMINI_BASE_URL",
        "TOKENPAK_PROXY_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)


def _fake_binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ── Finding 1: GEMINI.md managed block ───────────────────────────────────────

USER_TAIL_CASES = {
    "second-level heading": "## My rules\n\nAlways answer in French.\n",
    "setext heading": "My rules\n========\n\nAlways answer in French.\n",
    "setext second level": "My rules\n--------\n\nAlways answer in French.\n",
    "html comment": "<!-- my-rules -->\nAlways answer in French.\n<!-- /my-rules -->\n",
    "plain paragraph": "Always answer in French.\n",
}


class TestGeminiMdOwnership:
    @pytest.mark.parametrize("case", sorted(USER_TAIL_CASES))
    def test_update_and_removal_keep_user_rules_after_the_block(self, tmp_path, case):
        md = tmp_path / "GEMINI.md"
        head = "# Project rules\n\nUse tabs.\n"
        md.write_text(head, encoding="utf-8")
        gemini_md.install_gemini_md(md)
        # The user appends rules after the TokenPak block.
        tail = USER_TAIL_CASES[case]
        md.write_text(md.read_text(encoding="utf-8") + "\n" + tail, encoding="utf-8")

        gemini_md.install_gemini_md(md, style="lean")
        updated = md.read_text(encoding="utf-8")
        assert updated.startswith(head)
        assert updated.endswith(tail)
        assert updated.count(gemini_md.SECTION_MARKER) == 1

        changed, _ = gemini_md.clean_gemini_md(md)
        assert changed is True
        remaining = md.read_text(encoding="utf-8")
        assert gemini_md.SECTION_MARKER not in remaining
        assert remaining.startswith(head)
        assert remaining.endswith(tail)
        assert "Always answer in French." in remaining

    def test_install_then_uninstall_restores_original_bytes(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        original = "# Rules\n\n## Section\nKeep me.\n\n<!-- note -->\nlast line\n"
        md.write_bytes(original.encode("utf-8"))
        gemini_md.install_gemini_md(md)
        gemini_md.install_gemini_md(md, style="lean")
        gemini_md.clean_gemini_md(md)
        assert md.read_bytes() == original.encode("utf-8")

    def test_crlf_line_endings_are_preserved(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        original = b"# Rules\r\n\r\nUse tabs.\r\n"
        md.write_bytes(original)
        gemini_md.install_gemini_md(md)
        installed = md.read_bytes()
        assert installed.startswith(original)
        assert b"\n" not in installed.replace(b"\r\n", b"")
        gemini_md.clean_gemini_md(md)
        assert md.read_bytes() == original

    def test_fenced_example_with_marker_is_not_owned(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        fenced = (
            "# Notes\n\n"
            "```markdown\n"
            "# TokenPak Companion\n\n"
            "example text the user keeps\n"
            "```\n\n"
            "## After the fence\nUser rule.\n"
        )
        md.write_text(fenced, encoding="utf-8")
        env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}

        ok, detail = doctor.check_gemini_md(path=md, environ=env)
        assert ok is False, detail

        changed, _ = gemini_md.clean_gemini_md(md)
        assert changed is False
        assert md.read_text(encoding="utf-8") == fenced

        gemini_md.install_gemini_md(md)
        installed = md.read_text(encoding="utf-8")
        assert installed.startswith(fenced)
        assert installed.count(gemini_md.SECTION_MARKER) == 2

        gemini_md.clean_gemini_md(md)
        assert md.read_text(encoding="utf-8") == fenced

    def test_user_edited_block_is_kept_by_install_and_uninstall(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("# Rules\n", encoding="utf-8")
        gemini_md.install_gemini_md(md)
        edited = md.read_text(encoding="utf-8").replace(
            "Prefer targeted file reads", "Prefer MY OWN targeted file reads"
        )
        assert "MY OWN" in edited
        md.write_text(edited, encoding="utf-8")

        gemini_md.install_gemini_md(md, style="lean")
        assert md.read_text(encoding="utf-8") == edited

        changed, _ = gemini_md.clean_gemini_md(md)
        assert changed is False
        assert md.read_text(encoding="utf-8") == edited

    def test_unmarked_heading_from_user_is_not_owned(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        user = "# TokenPak Companion\n\nMy own notes about TokenPak.\n\n## More\nkeep\n"
        md.write_text(user, encoding="utf-8")
        changed, _ = gemini_md.clean_gemini_md(md)
        assert changed is False
        assert md.read_text(encoding="utf-8") == user


# ── Finding 2: MCP and hook ownership ────────────────────────────────────────

USER_MCP_ENTRY = {"command": "node", "args": ["user-server.js"], "env": {"MODE": "mine"}}


def _mcp_target(client: str, tmp_path: Path) -> Path:
    name = "mcp_config.json" if client == "antigravity" else "settings.json"
    return tmp_path / client / name


class TestMcpOwnership:
    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    def test_same_name_user_entry_survives_install_and_uninstall(self, tmp_path, client):
        target = _mcp_target(client, tmp_path)
        _write_json(target, {"mcpServers": {mcp_config.SERVER_NAME: USER_MCP_ENTRY}})

        mcp_config.register_mcp(client, env_vars={"K": "v"}, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME] == USER_MCP_ENTRY

        mcp_config.unregister_mcp(client, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME] == USER_MCP_ENTRY

    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    def test_user_edit_after_install_is_kept(self, tmp_path, client):
        target = _mcp_target(client, tmp_path)
        mcp_config.register_mcp(client, env_vars={"K": "v1"}, config_path=target)
        data = _read_json(target)
        data["mcpServers"][mcp_config.SERVER_NAME]["env"]["K"] = "user-choice"
        _write_json(target, data)
        edited = _read_json(target)["mcpServers"][mcp_config.SERVER_NAME]

        mcp_config.register_mcp(client, env_vars={"K": "v2"}, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME] == edited

        mcp_config.unregister_mcp(client, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME] == edited

    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    def test_unchanged_value_from_older_install_is_updated_and_removed(self, tmp_path, client):
        target = _mcp_target(client, tmp_path)
        _write_json(target, {"other": 1, "mcpServers": {"peer": {"command": "peer"}}})
        mcp_config.register_mcp(client, env_vars={"K": "old"}, config_path=target)
        mcp_config.register_mcp(client, env_vars={"K": "new"}, config_path=target)
        entry = _read_json(target)["mcpServers"][mcp_config.SERVER_NAME]
        assert entry["env"] == {"K": "new"}

        changed, _ = mcp_config.unregister_mcp(client, config_path=target)
        assert changed is True
        data = _read_json(target)
        assert mcp_config.SERVER_NAME not in data["mcpServers"]
        assert data["mcpServers"]["peer"] == {"command": "peer"}
        assert data["other"] == 1

    def test_user_empty_mcp_servers_object_is_kept_after_uninstall(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        _write_json(target, {"mcpServers": {}, "theme": "dark"})
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        mcp_config.unregister_mcp("gemini", config_path=target)
        assert _read_json(target) == {"mcpServers": {}, "theme": "dark"}

    def test_tokenpak_like_user_entry_is_not_reported_as_registered(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        user_entry = {
            "command": "python",
            "args": ["-m", mcp_config.MCP_MODULE],
            "env": {"TOKENPAK_PROXY_URL": "http://proxy.example.test"},
        }
        _write_json(paths.gemini_settings, {"mcpServers": {mcp_config.SERVER_NAME: user_entry}})
        assert mcp_config.is_mcp_registered("gemini", environ=env) is False
        status, _detail = doctor.check_client_mcp("gemini", environ=env)
        assert status is not True


USER_AGY_BLOCK = {
    "enabled": True,
    "Stop": [{"type": "command", "command": "my-own-stop.sh", "timeout": 3}],
}


class TestAntigravityHookOwnership:
    def test_same_name_user_block_survives_install_and_uninstall(self, tmp_path):
        target = tmp_path / "hooks.json"
        _write_json(target, {hooks.ANTIGRAVITY_HOOK_KEY: USER_AGY_BLOCK, "peer": {"x": 1}})

        hooks.install_antigravity_hooks(target)
        assert _read_json(target)[hooks.ANTIGRAVITY_HOOK_KEY] == USER_AGY_BLOCK

        hooks.clean_antigravity_hooks(target)
        assert _read_json(target) == {hooks.ANTIGRAVITY_HOOK_KEY: USER_AGY_BLOCK, "peer": {"x": 1}}

    def test_user_disabled_block_is_kept(self, tmp_path):
        target = tmp_path / "hooks.json"
        hooks.install_antigravity_hooks(target)
        data = _read_json(target)
        data[hooks.ANTIGRAVITY_HOOK_KEY]["enabled"] = False
        _write_json(target, data)

        hooks.install_antigravity_hooks(target)
        assert _read_json(target)[hooks.ANTIGRAVITY_HOOK_KEY]["enabled"] is False
        hooks.clean_antigravity_hooks(target)
        assert _read_json(target)[hooks.ANTIGRAVITY_HOOK_KEY]["enabled"] is False

    def test_owned_block_is_removed_and_peers_kept(self, tmp_path):
        target = tmp_path / "hooks.json"
        _write_json(target, {"peer": {"x": 1}})
        hooks.install_antigravity_hooks(target)
        changed, _ = hooks.clean_antigravity_hooks(target)
        assert changed is True
        assert _read_json(target) == {"peer": {"x": 1}}


USER_LOOKALIKE_HOOK = {
    "name": "tokenpak-companion-audit",
    "type": "command",
    "command": "my-audit.sh",
}


def _gemini_settings_with_peer_shapes() -> dict:
    return {
        "theme": "dark",
        "hooks": {
            "BeforeAgent": [{"matcher": "*", "hooks": [dict(USER_LOOKALIKE_HOOK)]}],
            "Notification": [],
            "BeforeTool": [{"matcher": "shell", "hooks": []}, "not-an-object", 3],
            "Custom": {"user": "object"},
            "AfterAgent": [{"matcher": "x"}],
        },
    }


class TestGeminiHookOwnership:
    def test_install_keeps_lookalike_hook_and_untouched_peer_shapes(self, tmp_path):
        target = tmp_path / "settings.json"
        original = _gemini_settings_with_peer_shapes()
        _write_json(target, original)

        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        assert data["theme"] == "dark"
        for event in ("Notification", "BeforeTool", "Custom"):
            assert data["hooks"][event] == original["hooks"][event], event
        assert data["hooks"]["BeforeAgent"][0] == original["hooks"]["BeforeAgent"][0]
        assert data["hooks"]["AfterAgent"][0] == original["hooks"]["AfterAgent"][0]
        ok, detail = hooks.check_gemini_hooks(target)
        assert ok is True, detail

    def test_uninstall_removes_only_owned_hooks_and_keeps_peer_shapes(self, tmp_path):
        target = tmp_path / "settings.json"
        original = _gemini_settings_with_peer_shapes()
        _write_json(target, original)
        hooks.install_gemini_hooks(target)
        changed, _ = hooks.clean_gemini_hooks(target)
        assert changed is True
        assert _read_json(target) == original

    def test_lookalike_name_alone_is_not_removed(self, tmp_path):
        target = tmp_path / "settings.json"
        settings = {"hooks": {"BeforeAgent": [{"matcher": "*", "hooks": [USER_LOOKALIKE_HOOK]}]}}
        _write_json(target, settings)
        changed, _ = hooks.clean_gemini_hooks(target)
        assert changed is False
        assert _read_json(target) == settings
        assert hooks.check_gemini_hooks(target)[0] is False

    def test_user_edit_of_installed_hook_is_kept(self, tmp_path):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        data["hooks"]["AfterAgent"][0]["hooks"][0]["timeout"] = 99999
        _write_json(target, data)
        edited = data["hooks"]["AfterAgent"][0]

        hooks.install_gemini_hooks(target)
        assert edited in _read_json(target)["hooks"]["AfterAgent"]
        hooks.clean_gemini_hooks(target)
        assert _read_json(target)["hooks"]["AfterAgent"] == [edited]

    def test_install_and_uninstall_round_trip_from_empty(self, tmp_path):
        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        hooks.install_gemini_hooks(target)
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        for event, _name, _ms in hooks.GEMINI_EVENTS:
            assert len(data["hooks"][event]) == 1
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == {"theme": "dark"}

    def test_install_collapses_double_entries(self, tmp_path):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        once = _read_json(target)
        twice = copy.deepcopy(once)
        for event, _name, _ms in hooks.GEMINI_EVENTS:
            group = twice["hooks"][event][0]
            group["hooks"] = [*group["hooks"], USER_LOOKALIKE_HOOK, *group["hooks"]]
            twice["hooks"][event] += copy.deepcopy(once["hooks"][event] * 2)
            once["hooks"][event][0]["hooks"].append(USER_LOOKALIKE_HOOK)
        _write_json(target, twice)

        hooks.install_gemini_hooks(target)
        assert _read_json(target) == once
        written = target.read_bytes()
        hooks.install_gemini_hooks(target)
        assert target.read_bytes() == written

    @pytest.mark.parametrize(
        "before, after",
        [
            # One for everything replaces the others, wherever it stands.
            ([("edit", 1), ("*", 1)], [("edit", 0), ("*", 1)]),
            ([("", 1), ("edit", 1), ("*", 1)], [("", 1), ("edit", 0)]),
            ([(None, 1), ("*", 2)], [(None, 1)]),
            # The user put it only to some tools.
            ([("edit", 2), ("read", 1), ("edit", 1)], [("edit", 1), ("read", 1), ("edit", 0)]),
            ([(["edit"], 2), ({"a": 1}, 1)], [(["edit"], 1), ({"a": 1}, 1)]),
        ],
    )
    def test_double_entries_in_groups_of_the_user(self, tmp_path, before, after):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        own = data["hooks"]["BeforeAgent"][0]["hooks"][0]

        def groups(shape):
            return [
                {**({} if matcher is None else {"matcher": matcher}), "hooks": [own] * count}
                for matcher, count in shape
            ]

        data["hooks"]["BeforeAgent"] = groups(before)
        _write_json(target, data)
        hooks.install_gemini_hooks(target)
        assert _read_json(target)["hooks"]["BeforeAgent"] == groups(after)

    def test_odd_groups_stay_when_double_entries_go(self, tmp_path):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        (group,) = data["hooks"]["BeforeAgent"]
        odd = [7, None, {"hooks": "x"}, {"matcher": "*"}, {"matcher": "*", "hooks": []}]
        data["hooks"]["BeforeAgent"] = [*odd, group, group]
        _write_json(target, data)
        hooks.install_gemini_hooks(target)
        assert _read_json(target)["hooks"]["BeforeAgent"] == [*odd, group]


class TestPeerHandlingUsesOwnership:
    def test_user_lookalike_peer_does_not_keep_gemini_md(self, tmp_path, monkeypatch):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        assert launcher.main([], client="gemini", install_only=True) == 0
        paths = clients.resolve_paths(env)
        # A user-written Antigravity block that names the TokenPak runner.
        user_block = {"enabled": True}
        for event, _ in hooks.ANTIGRAVITY_EVENTS:
            user_block[event] = [
                {"type": "command", "command": f"python -m {hooks.HOOK_RUNNER_MODULE} x"}
            ]
        _write_json(paths.antigravity_hooks_config, {hooks.ANTIGRAVITY_HOOK_KEY: user_block})

        assert uninstall.run(client="gemini", environ=env) == 0
        assert not paths.gemini_md.exists() or gemini_md.SECTION_MARKER not in (
            paths.gemini_md.read_text(encoding="utf-8")
        )
        assert _read_json(paths.antigravity_hooks_config)[hooks.ANTIGRAVITY_HOOK_KEY] == user_block


# ── Finding 3: one lock across read, merge and write ─────────────────────────


def _pause_after_read(module, name: str, started: threading.Event, release: threading.Event):
    original = getattr(module, name)
    calls = {"n": 0}

    def wrapper(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            started.set()
            # Give the competing writer a chance to finish while this one holds
            # the data it has already read. With a lock it cannot finish.
            release.wait(timeout=1.5)
        return original(*args, **kwargs)

    return patch.object(module, name, wrapper)


class TestConcurrentUpdates:
    def _run_interleaved(self, first, second, pause_ctx, started, release):
        errors: list[BaseException] = []

        def run(fn):
            try:
                fn()
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)

        with pause_ctx:
            t1 = threading.Thread(target=run, args=(first,))
            t1.start()
            assert started.wait(timeout=10)
            t2 = threading.Thread(target=run, args=(second,))
            t2.start()
            t2.join(timeout=0.5)
            if not t2.is_alive():
                release.set()
            t1.join(timeout=20)
            t2.join(timeout=20)
        assert not t1.is_alive() and not t2.is_alive()
        assert errors == []

    def test_mcp_registration_does_not_roll_back_hook_update(self, tmp_path):
        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        started, release = threading.Event(), threading.Event()
        self._run_interleaved(
            lambda: mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target),
            lambda: hooks.install_gemini_hooks(target),
            _pause_after_read(mcp_config, "build_server_entry", started, release),
            started,
            release,
        )
        assert mcp_config.is_mcp_registered("gemini", config_path=target)
        assert hooks.check_gemini_hooks(target)[0] is True
        assert _read_json(target)["theme"] == "dark"

    def test_hook_update_does_not_roll_back_mcp_registration(self, tmp_path):
        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        started, release = threading.Event(), threading.Event()
        self._run_interleaved(
            lambda: hooks.install_gemini_hooks(target),
            lambda: mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target),
            _pause_after_read(hooks, "generate_gemini_hooks_block", started, release),
            started,
            release,
        )
        assert mcp_config.is_mcp_registered("gemini", config_path=target)
        assert hooks.check_gemini_hooks(target)[0] is True

    def test_gemini_md_install_does_not_roll_back_removal(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("# Rules\n", encoding="utf-8")
        gemini_md.install_gemini_md(md)
        started, release = threading.Event(), threading.Event()
        self._run_interleaved(
            lambda: gemini_md.install_gemini_md(md, style="lean"),
            lambda: gemini_md.clean_gemini_md(md),
            _pause_after_read(gemini_md, "merge_gemini_md", started, release),
            started,
            release,
        )
        assert md.read_text(encoding="utf-8") == "# Rules\n"


# ── Finding 4: redacted URLs in informational output ─────────────────────────


class TestUrlRedaction:
    @pytest.mark.parametrize("inherited", [False, True])
    def test_launch_banner_redacts_and_child_keeps_value(
        self, tmp_path, monkeypatch, capsys, inherited
    ):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        extra = {"TOKENPAK_GEMINI_BINARY": str(gem), "TOKENPAK_PROXY_URL": CREDENTIAL_URL}
        if inherited:
            extra["GOOGLE_GEMINI_BASE_URL"] = CREDENTIAL_URL
        env = _isolated_env(tmp_path, **extra)
        _apply_env(monkeypatch, env)
        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["env"] = child_env
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=True),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main([], client="gemini") == 0
        out = capsys.readouterr()
        assert SECRET not in out.err + out.out
        assert "gateway.example.test" in out.err
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        assert child_env["TOKENPAK_PROXY_URL"] == CREDENTIAL_URL
        assert child_env["GOOGLE_GEMINI_BASE_URL"] == CREDENTIAL_URL

    @pytest.mark.parametrize("healthy", [False, True])
    def test_antigravity_banner_redacts(self, tmp_path, monkeypatch, capsys, healthy):
        agy = _fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(
            tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy), TOKENPAK_PROXY_URL=CREDENTIAL_URL
        )
        _apply_env(monkeypatch, env)
        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=healthy),
            patch.object(launcher, "_run_client_process", return_value=0),
        ):
            assert launcher.main([], client="antigravity") == 0
        out = capsys.readouterr()
        assert SECRET not in out.err + out.out

    @pytest.mark.parametrize("healthy", [False, True])
    def test_doctor_proxy_check_redacts(self, healthy):
        env = {"TOKENPAK_PROXY_URL": CREDENTIAL_URL}
        with patch.object(doctor, "_local_proxy_is_healthy", return_value=healthy):
            _status, detail = doctor.check_proxy_health(environ=env)
        assert SECRET not in detail
        assert "gateway.example.test" in detail

    @pytest.mark.parametrize("key", ["antigravity", "gemini"])
    def test_integrate_instructions_hide_credentials(self, key, capsys):
        args = argparse.Namespace(
            client=key, all=False, proxy_url=CREDENTIAL_URL, apply=False, revert=False
        )
        with patch("tokenpak.cli.commands.integrate._is_interactive", return_value=False):
            assert run_integrate(args) == 0
        out = capsys.readouterr()
        assert SECRET not in out.out + out.err


# ── Finding 5: native arguments after the separator ──────────────────────────


class TestNativeArgumentBoundary:
    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    def test_subcommand_word_after_separator_is_forwarded(self, word):
        ns = _gemini_namespace_from_tail(["--client", "gemini", "--", word, "--client", "x"])
        with (
            patch("tokenpak.companion.gemini.doctor.main", return_value=0) as doc,
            patch("tokenpak.companion.gemini.uninstall.main", return_value=0) as un,
            patch("tokenpak.companion.gemini.launcher.main", return_value=0) as launch,
        ):
            with pytest.raises(SystemExit) as exc:
                cmd_gemini(ns)
        assert exc.value.code == 0
        doc.assert_not_called()
        un.assert_not_called()
        launch.assert_called_once()
        assert launch.call_args.kwargs["args"] == [word, "--client", "x"]
        assert launch.call_args.kwargs["client"] == "gemini"
        assert launch.call_args.kwargs["install_only"] is False

    @pytest.mark.parametrize("word", ["doctor", "uninstall"])
    def test_subcommand_word_before_separator_still_routes(self, word):
        ns = _gemini_namespace_from_tail([word, "--client", "gemini"])
        target = f"tokenpak.companion.gemini.{word}.main"
        with patch(target, return_value=0) as sub:
            with pytest.raises(SystemExit):
                cmd_gemini(ns)
        sub.assert_called_once_with([], client="gemini")

    def test_setup_only_flag_after_separator_reaches_client(self, tmp_path, monkeypatch):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["cmd"] = cmd
            return 0

        ns = _gemini_namespace_from_tail(["--client", "gemini", "--", "--install-only", "-p", "x"])
        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=False),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            with pytest.raises(SystemExit) as exc:
                cmd_gemini(ns)
        assert exc.value.code == 0
        assert captured["cmd"] == [str(gem), "--install-only", "-p", "x"]

    def test_launcher_forwards_setup_only_word_verbatim(self, tmp_path, monkeypatch):
        agy = _fake_binary(tmp_path / "bin" / "agy")
        env = _isolated_env(tmp_path, TOKENPAK_ANTIGRAVITY_BINARY=str(agy))
        _apply_env(monkeypatch, env)
        captured: dict[str, object] = {}

        def fake_run(cmd, child_env):
            captured["cmd"] = cmd
            return 0

        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=False),
            patch.object(launcher, "_run_client_process", side_effect=fake_run),
        ):
            assert launcher.main(["--install-only"], client="antigravity") == 0
        assert captured["cmd"] == [str(agy), "--install-only"]


# ── Inputs: ownership records, config files and GEMINI.md guards ─────────────

DEEP_ARRAY = "[" * 100_000 + "]" * 100_000
DEEP_OBJECT = '{"a":' * 100_000 + "1" + "}" * 100_000
HUGE_INT = "1" * 5000
MALFORMED_DOCUMENTS = {
    "deep array": DEEP_ARRAY.encode(),
    "deep object": DEEP_OBJECT.encode(),
    "huge integer": HUGE_INT.encode(),
    "invalid utf-8": b"\xff\xfe{",
    "list root": b"[]",
    "null root": b"null",
    "string root": b'"x"',
    "number root": b"1.5",
    "bool root": b"true",
    # Not JSON (NaN, Infinity), or a number Python reads as infinite and would
    # write back as ``Infinity``, which the clients' JSON readers refuse.
    "NaN": b'{"x": NaN}',
    "Infinity": b'{"a": {"b": Infinity}}',
    "-Infinity": b'{"x": [-Infinity]}',
    "float too large": b'{"x": 1e400, "y": 1}',
    "negative float too large": b'{"x": [-1e400]}',
}


def _record_file(config: Path) -> Path:
    return config.parent / ".tpk-companion" / f"{config.name}.owned.json"


RECORD_SHAPES = {
    **MALFORMED_DOCUMENTS,
    "empty file": b"",
    "object without version": b'{"owned": {}}',
    "wrong version": b'{"version": 2, "owned": {}}',
    "version as text": b'{"version": "1", "owned": {}}',
    "owned list": b'{"version": 1, "owned": []}',
    "owned null": b'{"version": 1, "owned": null}',
    "owned string": b'{"version": 1, "owned": "x"}',
    "owned number": b'{"version": 1, "owned": 3}',
    "owned bool": b'{"version": 1, "owned": true}',
    "owned empty object": b'{"version": 1, "owned": {}}',
    "digests object": b'{"version": 1, "owned": {"mcpServers/tokenpak-companion": {}}}',
    "digests empty": b'{"version": 1, "owned": {"mcpServers/tokenpak-companion": []}}',
    "digests numbers": b'{"version": 1, "owned": {"mcpServers/tokenpak-companion": [1, null]}}',
    "digest surrogate": b'{"version": 1, "owned": {"mcpServers/tokenpak-companion": ["\\ud800"]}}',
}


class TestOwnershipRecordInputs:
    @pytest.mark.parametrize("shape", sorted(RECORD_SHAPES))
    def test_unreadable_record_proves_nothing(self, tmp_path, shape):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        installed = _read_json(target)
        _record_file(target).write_bytes(RECORD_SHAPES[shape])

        mcp_config.register_mcp("gemini", env_vars={"K": "v2"}, config_path=target)
        assert _read_json(target) == installed
        changed, _ = mcp_config.unregister_mcp("gemini", config_path=target)
        assert changed is False
        assert _read_json(target) == installed
        assert mcp_config.is_mcp_registered("gemini", config_path=target) is False

    @pytest.mark.parametrize(
        "created", ["[1, null]", "null", '"mcpServers"', "{}", "true", "[]"], ids=str
    )
    def test_malformed_created_list_only_keeps_containers(self, tmp_path, created):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        record = json.loads(_record_file(target).read_text(encoding="utf-8"))
        text = json.dumps(record).replace(json.dumps(record["created"]), created)
        _record_file(target).write_text(text, encoding="utf-8")

        changed, _ = mcp_config.unregister_mcp("gemini", config_path=target)
        assert changed is True
        assert _read_json(target) == {"mcpServers": {}}

    def test_record_and_lock_live_beside_the_file(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        state = target.parent / ".tpk-companion"
        assert (state / "settings.json.lock").exists()
        assert _record_file(target).exists()
        mcp_config.unregister_mcp("gemini", config_path=target)
        assert not target.exists()
        assert not _record_file(target).exists()
        assert (state / "settings.json.lock").exists()


class TestConfigFileInputs:
    @pytest.mark.parametrize("shape", sorted(MALFORMED_DOCUMENTS))
    def test_malformed_config_fails_closed_everywhere(self, tmp_path, shape):
        target = tmp_path / "settings.json"
        target.write_bytes(MALFORMED_DOCUMENTS[shape])
        before = target.read_bytes()

        with pytest.raises(ValueError):
            mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        with pytest.raises(ValueError):
            hooks.install_gemini_hooks(target)
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is False
        assert hooks.clean_gemini_hooks(target)[0] is False
        assert mcp_config.mcp_registration_state("gemini", config_path=target)[0] == "invalid"
        assert hooks.gemini_hooks_state(target)[0] == "invalid"
        assert mcp_config.is_mcp_registered("gemini", config_path=target) is False
        assert target.read_bytes() == before

        agy = tmp_path / "hooks.json"
        agy.write_bytes(MALFORMED_DOCUMENTS[shape])
        with pytest.raises(ValueError):
            hooks.install_antigravity_hooks(agy)
        assert hooks.clean_antigravity_hooks(agy)[0] is False
        assert hooks.antigravity_hooks_state(agy)[0] == "invalid"
        assert agy.read_bytes() == MALFORMED_DOCUMENTS[shape]

    @pytest.mark.parametrize("value", ["[]", "null", '"x"', "1", "true"], ids=str)
    def test_non_object_containers_fail_closed(self, tmp_path, value):
        target = tmp_path / "settings.json"
        target.write_text(f'{{"mcpServers": {value}, "hooks": {value}}}', encoding="utf-8")
        before = target.read_bytes()
        with pytest.raises(ValueError, match="mcpServers"):
            mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        with pytest.raises(ValueError, match="hooks"):
            hooks.install_gemini_hooks(target)
        assert target.read_bytes() == before
        assert mcp_config.mcp_registration_state("gemini", config_path=target)[0] == "invalid"

    def test_empty_config_file_is_treated_as_empty_object(self, tmp_path):
        target = tmp_path / "settings.json"
        target.write_bytes(b"")
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        assert mcp_config.is_mcp_registered("gemini", config_path=target)
        assert hooks.check_gemini_hooks(target)[0] is True

    @pytest.mark.parametrize("value", ["null", "{}", '"x"', "3"], ids=str)
    def test_non_list_value_of_tokenpak_event_is_left_alone(self, tmp_path, value):
        target = tmp_path / "settings.json"
        target.write_text(f'{{"hooks": {{"BeforeAgent": {value}}}}}', encoding="utf-8")
        notes = hooks._install_gemini(target)
        assert any("BeforeAgent" in note for note in notes)
        data = _read_json(target)
        assert data["hooks"]["BeforeAgent"] == json.loads(value)
        assert hooks.check_gemini_hooks(target)[0] is False
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == {"hooks": {"BeforeAgent": json.loads(value)}}

    def test_user_empty_event_list_and_group_without_hooks_are_kept(self, tmp_path):
        target = tmp_path / "settings.json"
        original = {
            "hooks": {
                "SessionStart": [],
                "BeforeAgent": [{"matcher": "*"}],
                "AfterAgent": [{"matcher": "*", "hooks": "not-a-list"}],
            }
        }
        _write_json(target, original)
        hooks.install_gemini_hooks(target)
        assert hooks.check_gemini_hooks(target)[0] is True
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == original

    def test_unencodable_env_value_names_the_field(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        _write_json(target, {"theme": "dark"})
        before = target.read_bytes()
        with pytest.raises(ValueError, match=r"MCP env 'TOKENPAK_PROXY_URL' cannot be encoded"):
            mcp_config.register_mcp(
                "gemini",
                env_vars={"TOKENPAK_PROXY_URL": "http://\ud800.example.test"},
                config_path=target,
            )
        assert target.read_bytes() == before


BEGIN_PREFIX = "<!-- tokenpak-companion:begin sha256="
END_MARKER = "<!-- tokenpak-companion:end -->"


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _block(body: str) -> str:
    """The documented managed-block format, built independently of the module."""
    return f"{BEGIN_PREFIX}{_digest(body)} -->\n{body}\n{END_MARKER}\n"


GOOD_BODY = "# TokenPak Companion\n\nbody line"


class TestGeminiMdGuards:
    @pytest.mark.parametrize(
        "text",
        [
            "```\n" + _block(GOOD_BODY) + "```\n",
            "~~~md\n" + _block(GOOD_BODY) + "~~~\n",
            "````\n```\n" + _block(GOOD_BODY) + "````\n",
            "<!--\n" + _block(GOOD_BODY) + "-->\n",
            " " + _block(GOOD_BODY),
            _block(GOOD_BODY).replace(" -->\n", " --> trailing\n", 1),
            _block(GOOD_BODY).replace("sha256=", "SHA256=", 1),
            _block(GOOD_BODY).replace("tokenpak-companion:begin", "tokenpak-companion:Begin", 1),
            _block(GOOD_BODY).replace(END_MARKER, END_MARKER + " "),
        ],
        ids=[
            "backtick fence",
            "tilde fence",
            "long fence not closed by short",
            "html comment",
            "indented begin",
            "text after begin",
            "upper-case prefix",
            "wrong begin word",
            "text after end",
        ],
    )
    def test_marker_lines_that_are_not_exact_are_not_owned(self, tmp_path, text):
        md = tmp_path / "GEMINI.md"
        md.write_bytes(text.encode("utf-8"))
        assert gemini_md.clean_gemini_md(md)[0] is False
        assert md.read_bytes() == text.encode("utf-8")
        ok, _ = doctor.check_gemini_md(path=md, environ={})
        assert ok is not True

    def test_upper_case_digest_is_not_owned(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        block = _block(GOOD_BODY)
        digest = _digest(GOOD_BODY)
        text = block.replace(digest, digest.upper())
        md.write_text(text, encoding="utf-8")
        assert gemini_md.clean_gemini_md(md)[0] is False
        assert md.read_text(encoding="utf-8") == text

    def test_exact_block_is_owned(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("# Mine\n\n" + _block(GOOD_BODY), encoding="utf-8")
        assert doctor.check_gemini_md(path=md, environ={})[0] is True
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_text(encoding="utf-8") == "# Mine\n"

    def test_backtick_info_with_backtick_is_not_a_fence(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("``` a`b\n" + _block(GOOD_BODY), encoding="utf-8")
        assert gemini_md.clean_gemini_md(md)[0] is True

    def test_four_space_indent_is_not_a_fence(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("    ```\n" + _block(GOOD_BODY), encoding="utf-8")
        assert gemini_md.clean_gemini_md(md)[0] is True

    def test_single_line_html_comment_does_not_hide_the_block(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("<!-- note -->\n" + _block(GOOD_BODY), encoding="utf-8")
        assert gemini_md.clean_gemini_md(md)[0] is True

    @pytest.mark.parametrize(
        "text",
        [
            _block(GOOD_BODY).replace(END_MARKER + "\n", ""),
            "intro\n" + END_MARKER + "\n",
            _block(GOOD_BODY).replace(END_MARKER + "\n", "") + _block(GOOD_BODY),
        ],
        ids=["begin without end", "end without begin", "nested begin"],
    )
    def test_unmatched_markers_are_left_alone(self, tmp_path, text):
        md = tmp_path / "GEMINI.md"
        md.write_text(text, encoding="utf-8")
        before = md.read_bytes()
        gemini_md.install_gemini_md(md)
        assert md.read_bytes() == before
        ok, _ = doctor.check_gemini_md(path=md, environ={})
        assert ok is False

    def test_two_owned_blocks_are_both_updated_and_removed(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("a\n\n" + _block(GOOD_BODY) + "b\n\n" + _block(GOOD_BODY), encoding="utf-8")
        gemini_md.install_gemini_md(md, style="lean")
        text = md.read_text(encoding="utf-8")
        assert text.count(END_MARKER) == 2
        assert "body line" not in text
        gemini_md.clean_gemini_md(md)
        assert md.read_text(encoding="utf-8") == "a\n\nb\n"

    def test_edited_and_owned_blocks_together(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        edited = _block(GOOD_BODY).replace("body line", "my line")
        md.write_text(edited + "\n" + _block(GOOD_BODY), encoding="utf-8")
        before = md.read_bytes()
        gemini_md.install_gemini_md(md)
        assert md.read_bytes() == before
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_text(encoding="utf-8") == edited

    @pytest.mark.parametrize(
        "original",
        ["", "\ufeff", "\n\n", "  ", "no newline", "\ufeff# BOM rules\n", "a\r\nb"],
        ids=["empty", "bom only", "blank lines", "spaces", "no final newline", "bom", "crlf"],
    )
    def test_user_file_comes_back_exactly(self, tmp_path, original):
        md = tmp_path / "GEMINI.md"
        md.write_bytes(original.encode("utf-8"))
        gemini_md.install_gemini_md(md)
        gemini_md.install_gemini_md(md, style="lean")
        installed = md.read_bytes().decode("utf-8")
        assert installed.startswith(original)
        assert doctor.check_gemini_md(path=md, environ={})[0] is True
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_bytes() == original.encode("utf-8")

    def test_file_tokenpak_created_is_deleted(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        gemini_md.install_gemini_md(md)
        gemini_md.install_gemini_md(md, style="lean")
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert not md.exists()
        assert not _record_file(md).exists()

    def test_user_file_written_after_tokenpak_deleted_its_own_is_kept(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        gemini_md.install_gemini_md(md)
        md.unlink()  # the user deletes TokenPak's file ...
        md.write_text("", encoding="utf-8")  # ... and starts their own, empty
        gemini_md.install_gemini_md(md)
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_bytes() == b""

    def test_user_edit_elsewhere_keeps_the_added_line_ending(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_bytes(b"no newline")
        gemini_md.install_gemini_md(md)
        md.write_bytes(b"# top\n" + md.read_bytes())
        assert gemini_md.clean_gemini_md(md)[0] is True
        # The file changed after TokenPak wrote it, so TokenPak no longer knows
        # the newline it added is its own and leaves it.
        assert md.read_bytes() == b"# top\nno newline\n"

    def test_block_at_end_without_newline_keeps_that_shape(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("x\n\n" + _block(GOOD_BODY).rstrip("\n"), encoding="utf-8")
        gemini_md.install_gemini_md(md, style="lean")
        text = md.read_text(encoding="utf-8")
        assert text.endswith(END_MARKER)
        assert doctor.check_gemini_md(path=md, environ={})[0] is True

    def test_invalid_utf8_is_never_rewritten(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_bytes(b"# Rules\n\xff\n")
        with pytest.raises(ValueError, match="UTF-8"):
            gemini_md.install_gemini_md(md)
        with pytest.raises(ValueError, match="UTF-8"):
            gemini_md.clean_gemini_md(md)
        assert md.read_bytes() == b"# Rules\n\xff\n"
        assert doctor.check_gemini_md(path=md, environ={})[0] is False


# ── Ownership across install cycles and settings ─────────────────────────────


class TestOwnershipSequences:
    def test_value_equal_to_an_earlier_cycle_after_uninstall_is_the_users(self, tmp_path):
        target = _mcp_target("antigravity", tmp_path)
        mcp_config.register_mcp("antigravity", env_vars={"K": "v"}, config_path=target)
        ours = _read_json(target)["mcpServers"][mcp_config.SERVER_NAME]
        mcp_config.unregister_mcp("antigravity", config_path=target)
        # The user writes back the value from the earlier cycle by hand.
        _write_json(target, {"mcpServers": {mcp_config.SERVER_NAME: ours}})
        mcp_config.register_mcp("antigravity", env_vars={"K": "other"}, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME] == ours
        assert mcp_config.unregister_mcp("antigravity", config_path=target)[0] is False

    def test_backup_copy_from_earlier_cycle_restored_by_user_is_kept(self, tmp_path):
        target = tmp_path / "hooks.json"
        hooks.install_antigravity_hooks(target)
        backup = target.read_bytes()
        hooks.clean_antigravity_hooks(target)
        target.write_bytes(backup)
        hooks.install_antigravity_hooks(target)
        assert target.read_bytes() == backup
        assert hooks.clean_antigravity_hooks(target)[0] is False
        assert target.read_bytes() == backup

    def test_reinstall_after_uninstall_owns_again(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        for _ in range(2):
            mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
            assert mcp_config.is_mcp_registered("gemini", config_path=target)
            assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is True
        assert not target.exists()

    def test_config_dir_setting_selects_the_file_and_its_record(self, tmp_path, monkeypatch):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        first = _isolated_env(
            tmp_path,
            TOKENPAK_GEMINI_BINARY=str(gem),
            TOKENPAK_GEMINI_CONFIG_DIR=str(tmp_path / "one"),
        )
        _apply_env(monkeypatch, first)
        assert launcher.main([], client="gemini", install_only=True) == 0
        settings_one = (tmp_path / "one" / "settings.json").read_bytes()

        second = dict(first, TOKENPAK_GEMINI_CONFIG_DIR=str(tmp_path / "two"))
        assert uninstall.run(client="gemini", environ=second) == 0
        assert (tmp_path / "one" / "settings.json").read_bytes() == settings_one
        assert uninstall.run(client="gemini", environ=first) == 0
        assert not (tmp_path / "one" / "settings.json").exists()


# ── Lock failures ────────────────────────────────────────────────────────────


class TestLockFailures:
    def test_held_lock_times_out_and_leaves_file_unchanged(self, tmp_path, monkeypatch):
        from tokenpak.companion.gemini import _atomic_io

        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        before = target.read_bytes()
        monkeypatch.setattr(_atomic_io, "LOCK_TIMEOUT_SECONDS", 0.2)
        holding, done = threading.Event(), threading.Event()

        def hold():
            with _atomic_io.locked(target):
                holding.set()
                done.wait(timeout=10)

        holder = threading.Thread(target=hold)
        holder.start()
        try:
            assert holding.wait(timeout=10)
            with pytest.raises(_atomic_io.ConfigBusyError):
                mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
            with pytest.raises(OSError):
                hooks.clean_gemini_hooks(target)
        finally:
            done.set()
            holder.join(timeout=10)
        assert not holder.is_alive()
        assert target.read_bytes() == before

    def test_launcher_reports_busy_config(self, tmp_path, monkeypatch, capsys):
        from tokenpak.companion.gemini import _atomic_io

        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)

        def busy(*_a, **_k):
            raise _atomic_io.ConfigBusyError("settings.json is being updated")

        monkeypatch.setattr(_atomic_io, "_acquire", busy)
        assert launcher.main([], client="gemini", install_only=True) == 1
        assert "being updated" in capsys.readouterr().err

    def test_state_folder_blocked_by_a_file(self, tmp_path):
        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        (tmp_path / ".tpk-companion").write_text("not a folder", encoding="utf-8")
        before = target.read_bytes()
        with pytest.raises(OSError):
            mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        with pytest.raises(OSError):
            gemini_md.install_gemini_md(tmp_path / "GEMINI.md")
        assert target.read_bytes() == before
        assert not (tmp_path / "GEMINI.md").exists()

    def test_symlinked_config_is_written_through_and_locked_at_the_real_file(self, tmp_path):
        real = tmp_path / "dotfiles" / "settings.json"
        _write_json(real, {"theme": "dark"})
        link = tmp_path / "home" / "settings.json"
        link.parent.mkdir()
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("symlinks unavailable in this environment")
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=link)
        hooks.install_gemini_hooks(link)
        assert link.is_symlink()
        assert (real.parent / ".tpk-companion" / "settings.json.lock").exists()
        assert mcp_config.is_mcp_registered("gemini", config_path=link)
        mcp_config.unregister_mcp("gemini", config_path=link)
        hooks.clean_gemini_hooks(link)
        assert link.is_symlink()
        assert _read_json(real) == {"theme": "dark"}


# ── URL redaction helper ─────────────────────────────────────────────────────


class TestRedactUrl:
    @pytest.mark.parametrize(
        ("url", "shown"),
        [
            ("http://127.0.0.1:8766", "http://127.0.0.1:8766"),
            ("http://localhost:8766/", "http://localhost:8766/"),
            ("https://u:p@h.example.test", "https://<redacted>@h.example.test"),
            ("https://u@h.example.test", "https://<redacted>@h.example.test"),
            ("https://h.example.test/v1", "https://h.example.test/<redacted>"),
            ("https://h.example.test?key=x", "https://h.example.test?<redacted>"),
            ("https://h.example.test#x", "https://h.example.test#<redacted>"),
            ("http://[::1]:8766", "http://[::1]:8766"),
            ("http://h.example.test:notaport", "<redacted URL>"),
            ("no-scheme-or-host", "<redacted URL>"),
            ("//gateway.example.test/key", "<redacted URL>"),
            ("https:///key-path", "<redacted URL>"),
            ("https://:8766/key", "<redacted URL>"),
            ("", "<redacted URL>"),
            (None, "<redacted URL>"),
            (8766, "<redacted URL>"),
            ("http://\ud800.example.test", "http://\\ud800.example.test"),
        ],
    )
    @pytest.mark.parametrize("where", ["companion", "integrate"])
    def test_redact_url(self, url, shown, where):
        from tokenpak.cli.commands import integrate
        from tokenpak.companion.gemini import _redact

        redact_url = _redact.redact_url if where == "companion" else integrate._redact_url
        assert redact_url(url) == shown
        redact_url(url).encode("ascii")

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("http://127.0.0.1:8766", "http://127.0.0.1:8766"),
            (" http://127.0.0.1:8766 ", "http://127.0.0.1:8766"),
            (CREDENTIAL_URL, "<your TokenPak proxy URL>"),
            ("https://h.example.test/v1", "<your TokenPak proxy URL>"),
            ("HTTP://127.0.0.1:8766", "<your TokenPak proxy URL>"),
            (None, "<your TokenPak proxy URL>"),
        ],
    )
    @pytest.mark.parametrize("where", ["companion", "integrate"])
    def test_url_or_placeholder(self, url, expected, where):
        from tokenpak.cli.commands import integrate
        from tokenpak.companion.gemini import _redact

        helper = (
            _redact.url_or_placeholder if where == "companion" else integrate._url_or_placeholder
        )
        assert helper(url) == expected

    def test_plain_local_url_is_still_printed_in_integrate(self, capsys):
        args = argparse.Namespace(
            client="gemini", all=False, proxy_url="http://127.0.0.1:8766", apply=False, revert=False
        )
        with patch("tokenpak.cli.commands.integrate._is_interactive", return_value=False):
            assert run_integrate(args) == 0
        assert "http://127.0.0.1:8766" in capsys.readouterr().out


# ── Guards that a deliberate break showed no test covered ────────────────────


def _rewrite_record(config: Path, change) -> None:
    record = json.loads(_record_file(config).read_text(encoding="utf-8"))
    change(record)
    _record_file(config).write_text(json.dumps(record), encoding="utf-8")


def _remember(config: Path, key: str, value: object) -> None:
    """Record *value* as written by TokenPak, as an older install would have."""
    from tokenpak.companion.gemini._atomic_io import OwnershipRecord

    record = OwnershipRecord(config)
    record.remember(key, value)
    record.save()


class TestUnsupportedClient:
    @pytest.mark.parametrize("client", ["bogus", "", "all", "GEMINI", None])
    def test_every_client_lookup_refuses_an_unknown_client(self, tmp_path, monkeypatch, client):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
        calls = {
            "find_client_binary": lambda: clients.find_client_binary(client, env),
            "install_hooks": lambda: hooks.install_hooks(client, environ=env),
            "clean_hooks": lambda: hooks.clean_hooks(client, environ=env),
            "register_mcp": lambda: mcp_config.register_mcp(client, environ=env),
            "unregister_mcp": lambda: mcp_config.unregister_mcp(client, environ=env),
            "skills_dir_for_client": lambda: skills.skills_dir_for_client(client, env),
            "provision_client": lambda: launcher.provision_client(
                client, launcher.CompanionConfig.from_env(), environ=env
            ),
        }
        for name, call in calls.items():
            with pytest.raises(ValueError, match="unsupported client"):
                call()
            assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before, name
        assert mcp_config.is_mcp_registered(client, environ=env) is False


class TestMcpPingParsing:
    RESPONSE = b'{"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "tp"}}}\n'

    @pytest.mark.parametrize(
        "prefix",
        [b"", b"\n\n", b"not json\n", b"[1]\n", b"5\n", b"null\n", b'"x"\n', b"[" * 100000 + b"\n"],
        ids=["none", "blank", "text", "list", "number", "null", "string", "deep"],
    )
    def test_response_after_other_lines_is_found(self, prefix):
        done = argparse.Namespace(stdout=prefix + self.RESPONSE, returncode=0)
        with patch.object(doctor.subprocess, "run", return_value=done):
            ok, detail = doctor.check_mcp_ping()
        assert ok is True, detail
        assert "server=tp" in detail

    @pytest.mark.parametrize(
        "stdout",
        [b"", b"[1]\n", b"5\n", b'{"result": [1]}\n', b'{"error": {}}\n', b"\xff\xfe\n"],
        ids=["empty", "list", "number", "result list", "error", "bytes"],
    )
    def test_no_response_is_a_failure_not_a_crash(self, stdout):
        done = argparse.Namespace(stdout=stdout, returncode=0)
        with patch.object(doctor.subprocess, "run", return_value=done):
            ok, _detail = doctor.check_mcp_ping()
        assert ok is False

    @pytest.mark.parametrize("info", ["[]", "null", '"x"', "{}"])
    def test_server_info_of_another_type_is_unnamed(self, info):
        line = '{"result": {"serverInfo": %s}}\n' % info
        done = argparse.Namespace(stdout=line.encode(), returncode=0)
        with patch.object(doctor.subprocess, "run", return_value=done):
            assert doctor.check_mcp_ping() == (True, "MCP initialize OK (server=unnamed)")


class TestGeminiMdScanRules:
    @pytest.mark.parametrize(
        "line",
        [
            "~~strike~~ text",
            "``code`` text",
            "```a``` text",
            "    <!-- indented code, not a comment",
            "    ```",
        ],
        ids=["two tildes", "two backticks", "inline backticks", "indented comment", "indented"],
    )
    def test_line_that_opens_nothing_does_not_hide_the_block(self, tmp_path, line):
        md = tmp_path / "GEMINI.md"
        original = f"# Mine\n\n{line}\n\nmore\n"
        md.write_bytes(original.encode("utf-8"))
        gemini_md.install_gemini_md(md)
        gemini_md.install_gemini_md(md, style="lean")
        text = md.read_text(encoding="utf-8")
        assert text.count(BEGIN_PREFIX) == 1
        assert gemini_md.gemini_md_state(text)[0] == "owned"
        assert doctor.check_gemini_md(path=md, environ={})[0] is True
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_bytes() == original.encode("utf-8")

    @pytest.mark.parametrize(
        "closer",
        ["    ```", "``", "``` js", "~~~"],
        ids=["indented four", "shorter", "info string", "other character"],
    )
    def test_line_that_does_not_close_the_fence_keeps_the_example(self, tmp_path, closer):
        md = tmp_path / "GEMINI.md"
        original = "# Mine\n\n```\n" + closer + "\n" + _block(GOOD_BODY) + "```\n"
        md.write_bytes(original.encode("utf-8"))
        assert gemini_md.clean_gemini_md(md)[0] is False
        assert md.read_bytes() == original.encode("utf-8")
        assert gemini_md.gemini_md_state(original)[0] == "absent"

        gemini_md.install_gemini_md(md)
        text = md.read_text(encoding="utf-8")
        assert text.startswith(original)
        assert text.count(BEGIN_PREFIX) == 2
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_bytes() == original.encode("utf-8")

    def test_comment_that_starts_like_a_begin_marker_is_a_comment(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        original = f"# Mine\n\n{BEGIN_PREFIX}example\nmy notes\n-->\n"
        md.write_bytes(original.encode("utf-8"))
        gemini_md.install_gemini_md(md)
        assert gemini_md.gemini_md_state(md.read_text(encoding="utf-8"))[0] == "owned"
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_bytes() == original.encode("utf-8")


class TestStateOfAnOwnedButIncompleteValue:
    """A value TokenPak wrote but that no longer works (an older install) is not ``owned``."""

    @staticmethod
    def _agy_variants() -> dict[str, object]:
        def spec(change):
            value = copy.deepcopy(hooks.generate_antigravity_hook_spec())
            change(value)
            return value

        return {
            "event missing": spec(lambda v: v.pop("PreInvocation")),
            "event not a list": spec(lambda v: v.__setitem__("PreInvocation", {"x": 1})),
            "handler without runner": spec(
                lambda v: v.__setitem__("PreInvocation", [{"type": "command", "command": "x"}])
            ),
            "handler not an object": spec(lambda v: v.__setitem__("Stop", ["python"])),
            "disabled": spec(lambda v: v.__setitem__("enabled", False)),
            "not an object": [],
        }

    @pytest.mark.parametrize(
        "variant",
        [
            "event missing",
            "event not a list",
            "handler without runner",
            "handler not an object",
            "disabled",
            "not an object",
        ],
    )
    def test_antigravity_block(self, tmp_path, variant):
        target = tmp_path / "hooks.json"
        value = self._agy_variants()[variant]
        _write_json(target, {hooks.ANTIGRAVITY_HOOK_KEY: value})
        _remember(target, f"hooks/{hooks.ANTIGRAVITY_HOOK_KEY}", value)
        state, _ = hooks.antigravity_hooks_state(target)
        assert state == "invalid"
        assert hooks.check_antigravity_hooks(target)[0] is False

    def test_gemini_hook_event_removed_by_the_user(self, tmp_path):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        del data["hooks"]["BeforeAgent"]
        _write_json(target, data)
        state, detail = hooks.gemini_hooks_state(target)
        assert state == "absent"
        assert "BeforeAgent" in detail
        assert hooks.check_gemini_hooks(target)[0] is False

    def test_mcp_entry_that_does_not_start_the_server(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        entry = mcp_config.build_server_entry({"K": "v"})
        entry["args"] = ["-m", "some.other.module"]
        _write_json(target, {"mcpServers": {mcp_config.SERVER_NAME: entry}})
        _remember(target, f"mcpServers/{mcp_config.SERVER_NAME}", entry)
        state, _ = mcp_config.mcp_registration_state("gemini", config_path=target)
        assert state == "invalid"
        assert mcp_config.is_mcp_registered("gemini", config_path=target) is False


class TestRecordFieldShapes:
    @pytest.mark.parametrize("version", [2, 0, "1", True, 1.0, None, [1]], ids=lambda v: repr(v))
    def test_only_version_1_proves_ownership(self, tmp_path, version):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        installed = _read_json(target)
        _rewrite_record(target, lambda r: r.__setitem__("version", version))

        mcp_config.register_mcp("gemini", env_vars={"K": "v2"}, config_path=target)
        assert _read_json(target) == installed
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is False
        assert _read_json(target) == installed

    def test_digests_given_as_an_object_prove_nothing(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        installed = _read_json(target)
        key = f"mcpServers/{mcp_config.SERVER_NAME}"

        def to_object(record):
            record["owned"][key] = {d: 1 for d in record["owned"][key]}

        _rewrite_record(target, to_object)
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is False
        assert _read_json(target) == installed

    def test_non_text_digests_are_dropped_and_text_ones_kept(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        key = f"mcpServers/{mcp_config.SERVER_NAME}"
        _rewrite_record(target, lambda r: r["owned"][key].extend([1, None, [], {}, 2.5, 3, 4, 5]))

        mcp_config.register_mcp("gemini", env_vars={"K": "v2"}, config_path=target)
        assert _read_json(target)["mcpServers"][mcp_config.SERVER_NAME]["env"] == {"K": "v2"}
        saved = json.loads(_record_file(target).read_text(encoding="utf-8"))
        assert all(isinstance(d, str) for d in saved["owned"][key])

    def test_key_with_only_non_text_digests_leaves_no_record_behind(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        _rewrite_record(target, lambda r: r["owned"].__setitem__("other/key", [1, None]))
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is True
        assert not target.exists()
        assert not _record_file(target).exists()

    def test_created_given_as_an_object_proves_nothing(self, tmp_path):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v1"}, config_path=target)
        _rewrite_record(target, lambda r: r.__setitem__("created", {"file": 1, "mcpServers": 1}))
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is True
        assert _read_json(target) == {"mcpServers": {}}


class TestUserFilesAndContainersAreKept:
    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    @pytest.mark.parametrize("content", [b"{}", b"", b"{}\n"], ids=["object", "empty", "newline"])
    def test_user_mcp_file_that_held_nothing_is_kept(self, tmp_path, client, content):
        target = _mcp_target(client, tmp_path)
        target.parent.mkdir(parents=True)
        target.write_bytes(content)
        mcp_config.register_mcp(client, env_vars={"K": "v"}, config_path=target)
        assert mcp_config.unregister_mcp(client, config_path=target)[0] is True
        assert target.exists()
        assert json.loads(target.read_text(encoding="utf-8") or "{}") == {}

    @pytest.mark.parametrize("content", [b"{}", b""], ids=["object", "empty"])
    def test_user_antigravity_hooks_file_that_held_nothing_is_kept(self, tmp_path, content):
        target = tmp_path / "hooks.json"
        target.write_bytes(content)
        hooks.install_antigravity_hooks(target)
        assert hooks.clean_antigravity_hooks(target)[0] is True
        assert target.exists()
        assert json.loads(target.read_text(encoding="utf-8") or "{}") == {}

    @pytest.mark.parametrize(
        "original",
        [{}, {"hooks": {}}, {"hooks": {"BeforeAgent": []}}],
        ids=["file", "hooks", "event"],
    )
    def test_user_gemini_settings_and_containers_are_kept(self, tmp_path, original):
        target = tmp_path / "settings.json"
        _write_json(target, original)
        hooks.install_gemini_hooks(target)
        assert hooks.clean_gemini_hooks(target)[0] is True
        assert target.exists()
        assert _read_json(target) == original

    @pytest.mark.parametrize(
        "change",
        [{"matcher": "write_file"}, {"sequential": True}],
        ids=["matcher edited", "key added"],
    )
    def test_group_the_user_changed_is_kept_without_tokenpak_hooks(self, tmp_path, change):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        data["hooks"]["BeforeAgent"][0].update(change)
        _write_json(target, data)

        assert hooks.clean_gemini_hooks(target)[0] is True
        kept = _read_json(target)["hooks"]["BeforeAgent"]
        assert kept == [{"matcher": "*", "hooks": [], **change}]


class TestDoctorWarnsOnUserValues:
    def test_same_name_user_values_warn(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        _write_json(paths.gemini_settings, {"mcpServers": {mcp_config.SERVER_NAME: USER_MCP_ENTRY}})
        _write_json(paths.antigravity_hooks_config, {hooks.ANTIGRAVITY_HOOK_KEY: USER_AGY_BLOCK})
        assert doctor.check_client_mcp("gemini", environ=env)[0] == "WARN"
        assert doctor.check_client_hooks("antigravity", environ=env)[0] == "WARN"

    def test_user_hooks_named_like_tokenpak_in_every_event_warn(self, tmp_path):
        env = _isolated_env(tmp_path)
        paths = clients.resolve_paths(env)
        settings = {
            "hooks": {
                event: [
                    {"matcher": "*", "hooks": [{"name": name, "type": "command", "command": "x"}]}
                ]
                for event, name, _ms in hooks.GEMINI_EVENTS
            }
        }
        _write_json(paths.gemini_settings, settings)
        assert hooks.gemini_hooks_state(paths.gemini_settings)[0] == "user-owned"
        assert hooks.check_gemini_hooks(paths.gemini_settings)[0] is False
        assert doctor.check_client_hooks("gemini", environ=env)[0] == "WARN"
        assert hooks.clean_gemini_hooks(paths.gemini_settings)[0] is False
        assert _read_json(paths.gemini_settings) == settings

    def test_user_edited_gemini_md_block_warns(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text(_block(GOOD_BODY).replace("body line", "my edit"), encoding="utf-8")
        assert doctor.check_gemini_md(path=md, environ={})[0] == "WARN"


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self, _limit: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        return None


class TestProxyHealthProbe:
    @pytest.mark.parametrize(
        "url",
        ["file:///etc/hosts", "ftp://proxy.example.test", "proxy.example.test:8766", "HTTP://x"],
    )
    def test_url_other_than_http_is_never_opened(self, url):
        opened: list[str] = []

        def fake_urlopen(target, timeout):
            opened.append(target)
            return _Response(200, b'{"status": "ok"}')

        with patch.object(launcher, "urlopen", fake_urlopen):
            healthy = launcher._local_proxy_is_healthy(
                {"TOKENPAK_PROXY_URL": url}, timeout_seconds=5
            )
        assert healthy is False
        assert opened == []

    @pytest.mark.parametrize(
        ("status", "body", "expected"),
        [
            (200, b'{"status": "ok"}', True),
            (200, b'{"status": "degraded"}', True),
            (201, b'{"status": "ok"}', False),
            (204, b'{"status": "ok"}', False),
            (503, b'{"status": "ok"}', False),
            (200, b'{"status": "starting"}', False),
            (200, b'["ok"]', False),
        ],
    )
    def test_only_a_200_with_a_healthy_status_counts(self, status, body, expected):
        with patch.object(launcher, "urlopen", lambda *_a, **_k: _Response(status, body)):
            healthy = launcher._local_proxy_is_healthy(
                {"TOKENPAK_PROXY_URL": "http://127.0.0.1:1"}, timeout_seconds=5
            )
        assert healthy is expected


class TestLaunchAndUninstallErrors:
    def test_client_that_cannot_start_exits_1(self, tmp_path, monkeypatch, capsys):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        with (
            patch.object(launcher, "_local_proxy_is_healthy", return_value=False),
            patch.object(launcher, "_run_client_process", side_effect=OSError("exec format")),
        ):
            assert launcher.main(["-p", "x"], client="gemini") == 1
        assert "failed to launch `gemini`" in capsys.readouterr().err

    def test_corrupt_config_is_reported_and_left_alone(self, tmp_path, monkeypatch, capsys):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_bytes(b"{")
        assert uninstall.run(client="gemini", environ=env) == 0
        assert paths.gemini_settings.read_bytes() == b"{"
        assert "invalid JSON, leaving alone" in capsys.readouterr().out

    @pytest.mark.parametrize("step", ["unregister_mcp", "clean_hooks"])
    def test_busy_config_makes_uninstall_fail(self, tmp_path, monkeypatch, capsys, step):
        from tokenpak.companion.gemini._atomic_io import ConfigBusyError

        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        with patch.object(uninstall, step, side_effect=ConfigBusyError("config busy")):
            assert uninstall.run(client="gemini", environ=env) == 1
        assert "[!!]" in capsys.readouterr().out

    def test_skills_error_makes_uninstall_fail(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        with patch.object(uninstall, "uninstall_client_skills", side_effect=OSError("denied")):
            assert uninstall.run(client="gemini", environ=env) == 1

    def test_unreadable_gemini_md_makes_uninstall_fail_and_keeps_it(self, tmp_path, monkeypatch):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)
        paths.gemini_md.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_md.write_bytes(b"# Mine\n\xff\n")
        assert uninstall.run(client="gemini", environ=env) == 1
        assert paths.gemini_md.read_bytes() == b"# Mine\n\xff\n"


# ── Self-review findings ─────────────────────────────────────────────────────


class TestGeminiMdOpenAtEnd:
    @pytest.mark.parametrize(
        "text",
        [
            "# my rules\n```\ncode\n",
            "# my rules\n~~~~ md\ncode\n",
            "# my rules\n<!-- todo\n",
            "<!--\n",
            "# my rules\n```",
        ],
        ids=["backtick fence", "tilde fence", "comment", "comment only", "fence no newline"],
    )
    def test_text_ending_in_an_open_fence_or_comment_is_left_alone(self, tmp_path, text):
        md = tmp_path / "GEMINI.md"
        md.write_bytes(text.encode("utf-8"))
        for _ in range(3):
            gemini_md.install_gemini_md(md)
        assert md.read_bytes() == text.encode("utf-8")
        state, detail = gemini_md.gemini_md_state(text)
        assert state == "ambiguous"
        assert "unclosed" in detail
        ok, doctor_detail = doctor.check_gemini_md(path=md, environ={})
        assert ok is False
        assert "unclosed" in doctor_detail
        assert gemini_md.clean_gemini_md(md)[0] is False
        assert md.read_bytes() == text.encode("utf-8")

    def test_owned_block_before_an_open_fence_is_still_managed(self, tmp_path):
        md = tmp_path / "GEMINI.md"
        md.write_text("# r\n\n" + _block(GOOD_BODY) + "```\ncode\n", encoding="utf-8")
        gemini_md.install_gemini_md(md, style="lean")
        text = md.read_text(encoding="utf-8")
        assert text.count(BEGIN_PREFIX) == 1
        assert gemini_md.gemini_md_state(text)[0] == "owned"
        assert gemini_md.clean_gemini_md(md)[0] is True
        assert md.read_text(encoding="utf-8") == "# r\n\n```\ncode\n"

    def test_provisioning_notes_the_open_fence(self, tmp_path, monkeypatch):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)
        paths.gemini_md.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_md.write_bytes(b"```\n")
        result = launcher.provision_client(
            "gemini", launcher.CompanionConfig.from_env(), environ=env
        )
        assert any("unclosed" in note for note in result["notes"])
        assert paths.gemini_md.read_bytes() == b"```\n"


class TestCreatedContainersMustBeUnchanged:
    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    def test_user_file_written_after_tokenpak_file_was_deleted(self, tmp_path, client):
        target = _mcp_target(client, tmp_path)
        mcp_config.register_mcp(client, env_vars={"K": "v"}, config_path=target)
        target.unlink()
        _write_json(target, {"mcpServers": {}})
        mcp_config.register_mcp(client, env_vars={"K": "v"}, config_path=target)
        assert mcp_config.unregister_mcp(client, config_path=target)[0] is True
        assert _read_json(target) == {"mcpServers": {}}

    def test_gemini_settings_rewritten_by_the_user_keeps_their_containers(self, tmp_path):
        target = tmp_path / "settings.json"
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        target.unlink()
        users = {"mcpServers": {}, "hooks": {"SessionStart": []}}
        _write_json(target, users)
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        mcp_config.unregister_mcp("gemini", config_path=target)
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == users

    def test_antigravity_hooks_file_rewritten_by_the_user_is_kept(self, tmp_path):
        target = tmp_path / "hooks.json"
        hooks.install_antigravity_hooks(target)
        target.unlink()
        target.write_text("{}", encoding="utf-8")
        hooks.install_antigravity_hooks(target)
        assert hooks.clean_antigravity_hooks(target)[0] is True
        assert _read_json(target) == {}

    @pytest.mark.parametrize("module", ["mcp_config", "hooks"])
    def test_failed_write_does_not_claim_containers(self, tmp_path, module):
        target = tmp_path / "settings.json"
        _write_json(target, {"theme": "dark"})
        mod = mcp_config if module == "mcp_config" else hooks
        with (
            patch.object(mod, "write_json_object", side_effect=PermissionError("read-only")),
            pytest.raises(PermissionError),
        ):
            if module == "mcp_config":
                mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
            else:
                hooks.install_gemini_hooks(target)
        assert _read_json(target) == {"theme": "dark"}

        users = {"theme": "dark", "hooks": {"SessionStart": []}, "mcpServers": {}}
        _write_json(target, users)
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        mcp_config.unregister_mcp("gemini", config_path=target)
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == users

    def test_unrelated_change_by_the_client_still_lets_uninstall_tidy_up(self, tmp_path):
        target = tmp_path / "settings.json"
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        data = _read_json(target)
        data["theme"] = "dark"  # Gemini CLI writes its own settings into the file
        _write_json(target, data)
        mcp_config.unregister_mcp("gemini", config_path=target)
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == {"theme": "dark"}

    @pytest.mark.parametrize(
        "shapes",
        ['"x"', "[]", "null", '{"file": 1}', '{"file": "abc"}', '{"file": "%s"}' % ("A" * 64)],
        ids=["string", "list", "null", "number", "short", "upper-case"],
    )
    def test_malformed_shapes_prove_nothing(self, tmp_path, shapes):
        target = _mcp_target("gemini", tmp_path)
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        record = json.loads(_record_file(target).read_text(encoding="utf-8"))
        record["shapes"] = json.loads(shapes)
        _record_file(target).write_text(json.dumps(record), encoding="utf-8")
        assert mcp_config.unregister_mcp("gemini", config_path=target)[0] is True
        assert _read_json(target) == {"mcpServers": {}}


class TestUnencodableText:
    def test_user_field_that_cannot_be_written_is_named_and_file_kept(self, tmp_path):
        target = tmp_path / "settings.json"
        raw = b'{"theme": "\\ud800"}'
        target.write_bytes(raw)
        for install in (
            lambda: mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target),
            lambda: hooks.install_gemini_hooks(target),
        ):
            with pytest.raises(ValueError, match=r'\$\["theme"\].*left unchanged'):
                install()
            assert target.read_bytes() == raw

        users = {"theme": "dark", "hooks": {}, "mcpServers": {}}
        _write_json(target, users)
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        mcp_config.unregister_mcp("gemini", config_path=target)
        hooks.clean_gemini_hooks(target)
        assert _read_json(target) == users

    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    def test_hook_command_that_cannot_be_written_is_named(self, tmp_path, client):
        target = tmp_path / ("hooks.json" if client == "antigravity" else "settings.json")
        with patch.object(hooks, "python_module_command", return_value=["C:/py\udcff/python"]):
            with pytest.raises(ValueError, match=r"command.*left unchanged"):
                hooks.install_hooks(client, path=target)
        assert not target.exists()

    def test_launcher_reports_the_field_and_exits_8(self, tmp_path, monkeypatch, capsys):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_bytes(b'{"theme": "\\ud800"}')
        assert launcher.main([], client="gemini", install_only=True) == 8
        err = capsys.readouterr().err
        assert '$["theme"]' in err
        err.encode("ascii")


class TestBlankSettingsFile:
    @pytest.mark.parametrize("content", [b"", b"  \n"], ids=["empty", "blank"])
    def test_doctor_and_install_read_a_blank_file_the_same_way(self, tmp_path, content):
        for target, state_of in (
            (tmp_path / "settings.json", hooks.gemini_hooks_state),
            (tmp_path / "hooks.json", hooks.antigravity_hooks_state),
        ):
            target.write_bytes(content)
            assert state_of(target)[0] == "absent"
        target = tmp_path / "settings.json"
        assert mcp_config.mcp_registration_state("gemini", config_path=target)[0] == "absent"
        hooks.install_gemini_hooks(target)
        assert hooks.gemini_hooks_state(target)[0] == "owned"


class TestTranscriptPathShapes:
    @pytest.mark.parametrize("transcript", ["a\x00b", "", "missing-file", 7, None])
    def test_budget_gate_holds_for_any_transcript_path(self, tmp_path, monkeypatch, transcript):
        from tokenpak.companion.gemini import hook_runner

        monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1.0")
        with (
            patch.object(hook_runner.gate, "spent_today", return_value=2.0),
            patch.object(hook_runner, "_queue_event"),
        ):
            gem = hook_runner.dispatch(
                "gemini",
                "BeforeAgent",
                {"session_id": "s", "prompt": "p", "transcript_path": transcript},
            )
            agy = hook_runner.dispatch(
                "antigravity",
                "PreInvocation",
                {"conversationId": "c", "invocationNum": 0, "transcriptPath": transcript},
            )
        assert gem["decision"] == "deny"
        assert agy["terminationBehavior"] == "terminate"


class TestHookRunnerInputGuards:
    def _main(self, monkeypatch, stdin_text: str):
        import io

        from tokenpak.companion.gemini import hook_runner

        monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text))
        with patch.object(hook_runner, "dispatch", return_value={}) as dispatch:
            assert hook_runner.main(["gemini", "BeforeAgent"]) == 0
        return dispatch

    def test_oversized_stdin_is_not_dispatched(self, monkeypatch, capsys):
        from tokenpak.companion.gemini import hook_runner

        dispatch = self._main(monkeypatch, "x" * (hook_runner.MAX_STDIN_BYTES + 1))
        dispatch.assert_not_called()
        assert capsys.readouterr().out.strip() == "{}"

    @pytest.mark.parametrize("payload", ["[1]", "5", '"x"', "null", "true"])
    def test_payload_that_is_not_an_object_is_read_as_empty(self, monkeypatch, payload):
        dispatch = self._main(monkeypatch, payload)
        dispatch.assert_called_once_with("gemini", "BeforeAgent", {})

    @pytest.mark.parametrize(
        ("invocation", "first"),
        [(0, True), (2, False), (False, False), (True, False), (0.0, False), ("0", False)],
        ids=repr,
    )
    def test_only_integer_zero_is_the_first_invocation(self, monkeypatch, invocation, first):
        from tokenpak.companion.gemini import hook_runner

        monkeypatch.delenv("TOKENPAK_COMPANION_BUDGET", raising=False)
        with patch.object(hook_runner, "_check_budget_and_journal", return_value=("", "")) as check:
            hook_runner.dispatch(
                "antigravity", "PreInvocation", {"conversationId": "c", "invocationNum": invocation}
            )
        assert check.call_args.kwargs["record_prompt"] is first


class TestClientLookups:
    @pytest.mark.parametrize("client", ["antigravity", "gemini"])
    @pytest.mark.parametrize("kind", ["directory", "missing"])
    def test_explicit_binary_that_is_not_a_file_is_not_found(self, tmp_path, client, kind):
        explicit = tmp_path / "explicit"
        if kind == "directory":
            explicit.mkdir()
        on_path = _fake_binary(tmp_path / "bin" / ("agy" if client == "antigravity" else "gemini"))
        variable = (
            "TOKENPAK_ANTIGRAVITY_BINARY" if client == "antigravity" else "TOKENPAK_GEMINI_BINARY"
        )
        env = _isolated_env(tmp_path, PATH=str(on_path.parent), **{variable: str(explicit)})
        assert clients.find_client_binary(client, env) is None

    def test_install_only_without_any_client_exits_4_and_writes_nothing(
        self, tmp_path, monkeypatch, capsys
    ):
        env = _isolated_env(tmp_path)
        _apply_env(monkeypatch, env)
        home = Path(env["HOME"])
        assert launcher.main([], client="gemini", install_only=True) == 4
        assert list(home.iterdir()) == []

    def test_home_matches_the_client_and_integrate(self, tmp_path, monkeypatch):
        from tokenpak.cli.commands import integrate

        home_var, other = tmp_path / "from-home", tmp_path / "from-userprofile"
        empty_bin = tmp_path / "empty-bin"
        empty_bin.mkdir()
        monkeypatch.setenv("HOME", str(home_var))
        monkeypatch.setenv("USERPROFILE", str(other))
        monkeypatch.setenv("PATH", str(empty_bin))
        for key in ("GEMINI_CLI_HOME", "TOKENPAK_GEMINI_CONFIG_DIR", "TOKENPAK_GEMINI_BINARY"):
            monkeypatch.delenv(key, raising=False)
        native_home = Path.home()  # what Node's os.homedir() and integrate read
        assert native_home in (home_var, other)
        settings = clients.resolve_paths().gemini_settings
        assert settings == native_home / ".gemini" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text("{}", encoding="utf-8")
        assert integrate._detect_gemini_cli() == str(settings)
        assert "gemini" in clients.detect_available_clients(include_config_only=True)


class TestBatchFileClient:
    BINARY = "C:/tools/npm/gemini.cmd"

    @pytest.mark.parametrize("char", sorted('"%!^&|<>()\r\n\x00'))
    def test_cmd_special_character_is_refused(self, monkeypatch, char):
        monkeypatch.setattr(launcher, "_IS_WINDOWS", True)
        refusal = launcher._cmd_shell_refusal(self.BINARY, ["-p", f"a{char}b"])
        assert refusal is not None
        assert "cmd.exe" in refusal
        refusal.encode("ascii")

    @pytest.mark.parametrize(
        "args",
        [[], ["-p", "hello world"], ["--model", "m", "a\\b", "x=y", "", "it's", "a\tb"]],
        ids=["none", "spaces", "plain"],
    )
    def test_plain_arguments_are_allowed(self, monkeypatch, args):
        monkeypatch.setattr(launcher, "_IS_WINDOWS", True)
        assert launcher._cmd_shell_refusal(self.BINARY, args) is None

    @pytest.mark.parametrize(
        ("windows", "binary", "refused"),
        [
            (True, "C:/x/gemini.CMD", True),
            (True, "C:/x/gemini.bat", True),
            (True, "C:/x/gemini.exe", False),
            (True, "C:/x/gemini", False),
            (False, "/x/gemini.cmd", False),
        ],
    )
    def test_only_batch_files_on_windows(self, monkeypatch, windows, binary, refused):
        monkeypatch.setattr(launcher, "_IS_WINDOWS", windows)
        assert (launcher._cmd_shell_refusal(binary, ["a&b"]) is not None) is refused

    def test_launch_is_refused_before_any_setup(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(launcher, "_IS_WINDOWS", True)
        gem = _fake_binary(tmp_path / "bin" / "gemini.cmd")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        with patch.object(launcher, "_run_client_process") as run:
            assert launcher.main(["-p", "R&echo.x>INJECTED.txt"], client="gemini") == 2
        run.assert_not_called()
        assert list(Path(env["HOME"]).iterdir()) == []
        assert "cmd.exe" in capsys.readouterr().err


class TestRestoredBackups:
    """A file restored from an earlier cycle is not the file TokenPak last wrote."""

    def test_hooks_only_file_rewritten_by_the_user_keeps_their_containers(self, tmp_path):
        target = tmp_path / "settings.json"
        hooks.install_gemini_hooks(target)
        target.unlink()
        users = {"hooks": {"SessionStart": []}}
        _write_json(target, users)
        hooks.install_gemini_hooks(target)
        assert hooks.clean_gemini_hooks(target)[0] is True
        assert _read_json(target) == users

    def test_backup_of_an_older_antigravity_block(self, tmp_path):
        target = tmp_path / "hooks.json"
        older = {**hooks.generate_antigravity_hook_spec(), "x-older": True}
        with patch.object(hooks, "generate_antigravity_hook_spec", return_value=older):
            hooks.install_antigravity_hooks(target)
        backup = target.read_bytes()
        hooks.install_antigravity_hooks(target)
        target.write_bytes(backup)  # the user restores the older file

        assert hooks.clean_antigravity_hooks(target)[0] is True
        assert target.exists()
        assert _read_json(target) == {}

    def test_backup_of_older_gemini_hooks(self, tmp_path):
        target = tmp_path / "settings.json"
        older = hooks.generate_gemini_hooks_block()
        for groups in older.values():
            groups[0]["hooks"][0]["timeout"] = 1234
        with patch.object(hooks, "generate_gemini_hooks_block", return_value=older):
            hooks.install_gemini_hooks(target)
        backup = target.read_bytes()
        hooks.install_gemini_hooks(target)
        target.write_bytes(backup)

        assert hooks.clean_gemini_hooks(target)[0] is True
        events = {event: [] for event, _name, _ms in hooks.GEMINI_EVENTS}
        assert _read_json(target) == {"hooks": events}


class TestAtomicWriteText:
    def test_text_that_cannot_be_encoded_writes_nothing(self, tmp_path):
        from tokenpak.companion.gemini._atomic_io import atomic_write_text

        target = tmp_path / "GEMINI.md"
        with pytest.raises(ValueError, match="cannot be encoded as UTF-8; left unchanged"):
            atomic_write_text(target, "rules \ud800")
        assert list(tmp_path.iterdir()) == []


class TestNumbersAreWrittenBackAsTheClientsReadThem:
    """Every number TokenPak writes back is one a strict JSON reader takes."""

    @staticmethod
    def _strict(raw: str) -> object:
        def refuse(name: str) -> object:
            raise AssertionError(f"{name} written")

        return json.loads(raw, parse_constant=refuse)

    def test_finite_numbers_survive_install_and_uninstall(self, tmp_path):
        target = tmp_path / "settings.json"
        big = 10**400
        original = (
            '{"a": 1.5, "b": -0.0, "c": 1e308, "d": -1e-320, "e": 0, "f": '
            + str(big)
            + ', "g": [2.5e-3]}'
        )
        target.write_text(original, encoding="utf-8")
        mcp_config.register_mcp("gemini", env_vars={"K": "v"}, config_path=target)
        hooks.install_gemini_hooks(target)
        installed = self._strict(target.read_text(encoding="utf-8"))
        assert installed["f"] == big
        assert installed["c"] == 1e308
        mcp_config.unregister_mcp("gemini", config_path=target)
        hooks.clean_gemini_hooks(target)
        assert self._strict(target.read_text(encoding="utf-8")) == json.loads(original)

    @pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")], ids=str)
    def test_writer_refuses_a_number_that_is_not_finite(self, tmp_path, value):
        from tokenpak.companion.gemini import _atomic_io

        target = tmp_path / "settings.json"
        with pytest.raises(ValueError, match="not finite"):
            _atomic_io.write_json_object(target, {"x": [value]})
        assert not target.exists()
        assert list(tmp_path.iterdir()) == []

    @pytest.mark.parametrize("content", [b'{"x": 1e400}', b'{"x": NaN}'], ids=["1e400", "NaN"])
    def test_launcher_and_doctor_refuse_and_keep_the_file(
        self, tmp_path, monkeypatch, capsys, content
    ):
        gem = _fake_binary(tmp_path / "bin" / "gemini")
        env = _isolated_env(tmp_path, TOKENPAK_GEMINI_BINARY=str(gem))
        _apply_env(monkeypatch, env)
        paths = clients.resolve_paths(env)
        paths.gemini_settings.parent.mkdir(parents=True, exist_ok=True)
        paths.gemini_settings.write_bytes(content)
        assert launcher.main([], client="gemini", install_only=True) == 8
        assert paths.gemini_settings.read_bytes() == content
        assert doctor.run(client="gemini") != 0
        assert paths.gemini_settings.read_bytes() == content


def _leave_uninstalled_antigravity(tmp_path, monkeypatch) -> tuple[dict, Path]:
    """Install for Antigravity, uninstall, then remove ``agy``: what a user is left with."""
    agy = _fake_binary(tmp_path / "bin" / ("agy.exe" if os.name == "nt" else "agy"))
    env = _isolated_env(
        tmp_path,
        TOKENPAK_ANTIGRAVITY_BINARY=str(agy),
        # Keep the machine's own installed apps out of the lookup.
        LOCALAPPDATA=str(tmp_path / "localappdata"),
        APPDATA=str(tmp_path / "appdata"),
    )
    _apply_env(monkeypatch, env)
    assert launcher.main([], client="antigravity", install_only=True) == 0
    assert uninstall.main([], client="antigravity") == 0
    agy.unlink()
    return env, clients.resolve_paths(env).antigravity_config_dir


class TestUninstalledClientIsNotFoundAgain:
    def test_leftovers_are_not_an_antigravity_install(self, tmp_path, monkeypatch):
        env, config_dir = _leave_uninstalled_antigravity(tmp_path, monkeypatch)
        assert config_dir.is_dir()  # the lock files stay, by design
        assert clients.find_antigravity_app(env) is None
        assert clients.resolve_target_clients(None, env, include_config_only=True) == []
        before = sorted(str(q) for q in config_dir.rglob("*"))
        assert launcher.main([], client=None, install_only=True) == 4
        assert sorted(str(q) for q in config_dir.rglob("*")) == before
        from tokenpak.cli.commands import integrate

        assert integrate._detect_antigravity_cli() is None

    def test_leftover_names_match_what_tokenpak_writes(self):
        from tokenpak.cli.commands import integrate
        from tokenpak.companion.codex import skills_installer
        from tokenpak.companion.gemini import _atomic_io

        expected = {_atomic_io.STATE_DIR_NAME, ".skills" + skills_installer._LOCK_SUFFIX}
        assert clients._TOKENPAK_LEFTOVERS == expected
        assert integrate._TOKENPAK_LEFTOVERS == expected

    @pytest.mark.parametrize(
        ("layout", "in_use"),
        [
            ([], True),  # a folder TokenPak never touched counts, as before
            (["skills/"], True),
            (["settings.json"], True),
            ([".tpk-companion/", "skills/"], False),
            ([".skills.tokenpak-install.lock"], False),
            ([".tpk-companion/", "mcp_config.json"], True),
            ([".tpk-companion/", "skills/x.md"], True),
            ([".tpk-companion/", "skills"], True),  # a file named skills is not the folder
        ],
        ids=str,
    )
    def test_config_folder_rule(self, tmp_path, monkeypatch, layout, in_use):
        from tokenpak.cli.commands import integrate

        folder = tmp_path / "home" / ".gemini" / "config"
        folder.mkdir(parents=True)
        for name in layout:
            item = folder / name.rstrip("/")
            if name.endswith("/"):
                item.mkdir(parents=True)
            else:
                item.parent.mkdir(parents=True, exist_ok=True)
                item.write_text("x", encoding="utf-8")
        assert clients.config_dir_in_use(folder) is in_use
        assert integrate._config_dir_in_use(folder) is in_use

    def test_a_missing_folder_is_not_in_use(self, tmp_path):
        from tokenpak.cli.commands import integrate

        assert clients.config_dir_in_use(tmp_path / "absent") is False
        assert integrate._config_dir_in_use(tmp_path / "absent") is False


class TestIntegrateFindsWhatTheCompanionFinds:
    """``tokenpak integrate`` and the companion read the same places (one rule, two copies)."""

    EXE = ".exe" if os.name == "nt" else ""

    def _layouts(self, tmp_path):
        home = tmp_path / "home"
        agy, gem = f"agy{self.EXE}", ("gemini.cmd" if os.name == "nt" else "gemini")
        return {
            "nothing": ({}, []),
            "agy on PATH": ({}, [f"path/{agy}"]),
            "agy named by TOKENPAK_ANTIGRAVITY_BINARY": (
                {"TOKENPAK_ANTIGRAVITY_BINARY": str(tmp_path / "tools" / agy)},
                [f"tools/{agy}"],
            ),
            "missing TOKENPAK_ANTIGRAVITY_BINARY": (
                {"TOKENPAK_ANTIGRAVITY_BINARY": str(tmp_path / "tools" / agy)},
                [f"path/{agy}"],
            ),
            "agy in ~/.gemini/bin": ({}, [f"home/.gemini/bin/{agy}"]),
            "agy in ~/.antigravity/bin": ({}, [f"home/.antigravity/bin/{agy}"]),
            "agy in ~/.local/bin": ({}, [f"home/.local/bin/{agy}"]),
            "empty Antigravity config folder": ({}, ["home/.gemini/config/"]),
            "Antigravity config with a file": ({}, ["home/.gemini/config/mcp_config.json"]),
            "only TokenPak leftovers": (
                {},
                ["home/.gemini/config/.tpk-companion/x.lock", "home/.gemini/config/skills/"],
            ),
            "TOKENPAK_ANTIGRAVITY_CONFIG_DIR": (
                {"TOKENPAK_ANTIGRAVITY_CONFIG_DIR": str(tmp_path / "agycfg")},
                ["agycfg/hooks.json"],
            ),
            "gemini on PATH": ({}, [f"path/{gem}"]),
            "gemini named by TOKENPAK_GEMINI_BINARY": (
                {"TOKENPAK_GEMINI_BINARY": str(tmp_path / "tools" / gem)},
                [f"tools/{gem}"],
            ),
            "missing TOKENPAK_GEMINI_BINARY": (
                {"TOKENPAK_GEMINI_BINARY": str(tmp_path / "tools" / gem)},
                [f"path/{gem}"],
            ),
            "~/.gemini/settings.json": ({}, ["home/.gemini/settings.json"]),
            "GEMINI_CLI_HOME": (
                {"GEMINI_CLI_HOME": str(tmp_path / "cli-home")},
                ["cli-home/.gemini/settings.json"],
            ),
            "GEMINI_CLI_HOME ending in .gemini": (
                {"GEMINI_CLI_HOME": str(tmp_path / "cli-home" / ".gemini")},
                ["cli-home/.gemini/settings.json"],
            ),
            "settings outside GEMINI_CLI_HOME": (
                {"GEMINI_CLI_HOME": str(tmp_path / "cli-home")},
                ["home/.gemini/settings.json"],
            ),
            "TOKENPAK_GEMINI_CONFIG_DIR": (
                {"TOKENPAK_GEMINI_CONFIG_DIR": str(tmp_path / "gcfg")},
                ["gcfg/settings.json", "gcfg/config/"],
            ),
            "npm folder in APPDATA": (
                {"APPDATA": str(tmp_path / "appdata")},
                ["appdata/npm/gemini.cmd"],
            ),
            "gemini in ~/.local/bin": ({}, ["home/.local/bin/gemini"]),
            "Antigravity app in LOCALAPPDATA": (
                {"LOCALAPPDATA": str(tmp_path / "local")},
                ["local/Programs/antigravity/Antigravity.exe"],
            ),
            # The first home variable is blank: both read the second one.
            "blank first home variable": (
                {("USERPROFILE" if os.name == "nt" else "HOME"): ""},
                [f"home/.gemini/bin/{agy}", "home/.gemini/settings.json"],
            ),
        }, home

    @pytest.mark.parametrize(
        "case",
        [
            "nothing",
            "agy on PATH",
            "agy named by TOKENPAK_ANTIGRAVITY_BINARY",
            "missing TOKENPAK_ANTIGRAVITY_BINARY",
            "agy in ~/.gemini/bin",
            "agy in ~/.antigravity/bin",
            "agy in ~/.local/bin",
            "empty Antigravity config folder",
            "Antigravity config with a file",
            "only TokenPak leftovers",
            "TOKENPAK_ANTIGRAVITY_CONFIG_DIR",
            "gemini on PATH",
            "gemini named by TOKENPAK_GEMINI_BINARY",
            "missing TOKENPAK_GEMINI_BINARY",
            "~/.gemini/settings.json",
            "GEMINI_CLI_HOME",
            "GEMINI_CLI_HOME ending in .gemini",
            "settings outside GEMINI_CLI_HOME",
            "TOKENPAK_GEMINI_CONFIG_DIR",
            "npm folder in APPDATA",
            "gemini in ~/.local/bin",
            "Antigravity app in LOCALAPPDATA",
            "blank first home variable",
        ],
    )
    def test_same_clients_found(self, tmp_path, monkeypatch, case):
        from tokenpak.cli.commands import integrate

        layouts, home = self._layouts(tmp_path)
        extra, files = layouts[case]
        (tmp_path / "path").mkdir()
        env = _isolated_env(tmp_path, PATH=str(tmp_path / "path"), **extra)
        for key in ("APPDATA", "LOCALAPPDATA"):
            env.setdefault(key, str(tmp_path / f"no-{key.lower()}"))
        _apply_env(monkeypatch, env)
        for name in files:
            item = tmp_path / name.rstrip("/")
            if name.endswith("/"):
                item.mkdir(parents=True, exist_ok=True)
            else:
                _fake_binary(item)
        found = clients.detect_available_clients(include_config_only=True)
        assert (integrate._detect_antigravity_cli() is not None) is ("antigravity" in found)
        assert (integrate._detect_gemini_cli() is not None) is ("gemini" in found)
