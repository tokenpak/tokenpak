# SPDX-License-Identifier: Apache-2.0
"""P0 Step 7: Claude Code print-mode flags, malformed settings, and write-watch around CLI commands."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.realclient.conftest import DisposableHomes, OfflineProviderServer, find_binary
from tests.realclient.write_watch import diff_snapshots, real_home_dir


def _claude_bin() -> str:
    home = real_home_dir()
    binary = find_binary(
        "claude",
        (home / ".local" / "bin" / "claude.exe", home / ".local" / "bin" / "claude"),
    )
    if not binary:
        pytest.skip("NOT TESTABLE: claude binary unavailable on this host")
    return binary


def test_claude_print_mode_per_launch_settings_mcp_and_routing(
    disposable_homes: DisposableHomes,
    offline_provider: OfflineProviderServer,
) -> None:
    """Claude Code print mode routes via ANTHROPIC_BASE_URL with per-launch --settings/--mcp-config/--append-system-prompt-file."""
    binary = _claude_bin()
    settings_file = disposable_homes.tokenpak_home / "claude-p0-settings.json"
    settings_file.write_text(json.dumps({"hooks": {}}) + "\n", encoding="utf-8")
    mcp_file = disposable_homes.tokenpak_home / "claude-p0-mcp.json"
    mcp_file.write_text(json.dumps({"mcpServers": {}}) + "\n", encoding="utf-8")
    prompt_file = disposable_homes.tokenpak_home / "claude-p0-system.txt"
    prompt_file.write_text("TOKENPAK_P0_SYSTEM_MARKER", encoding="utf-8")

    env = dict(disposable_homes.env)
    env["ANTHROPIC_BASE_URL"] = offline_provider.base_url
    env["ANTHROPIC_API_KEY"] = "-".join(("tpk", "p0", "anthropic", "offline", "key"))

    proc = subprocess.run(
        [
            binary,
            "-p",
            "Reply P0_OK",
            "--no-session-persistence",
            "--settings",
            str(settings_file),
            "--mcp-config",
            str(mcp_file),
            "--append-system-prompt-file",
            str(prompt_file),
            "--tools",
            "",
        ],
        cwd=str(disposable_homes.workspace),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert offline_provider.requests, (
        f"Expected Claude print-mode request to offline fixture; rc={proc.returncode}, "
        f"stderr={proc.stderr[:400]}"
    )
    assert any("/v1/messages" in r.path for r in offline_provider.requests)
    assert any("TOKENPAK_P0_SYSTEM_MARKER" in r.body_text for r in offline_provider.requests)


def test_claude_print_mode_tolerates_malformed_user_settings(
    disposable_homes: DisposableHomes,
    offline_provider: OfflineProviderServer,
) -> None:
    """Malformed user settings.json in disposable CLAUDE_CONFIG_DIR is neither overwritten nor fatal to routing."""
    binary = _claude_bin()
    bad_settings = disposable_homes.claude_dir / "settings.json"
    bad_content = "{ malformed json !!!\n"
    bad_settings.write_text(bad_content, encoding="utf-8")

    env = dict(disposable_homes.env)
    env["ANTHROPIC_BASE_URL"] = offline_provider.base_url
    env["ANTHROPIC_API_KEY"] = "-".join(("tpk", "p0", "malformed", "key"))

    proc = subprocess.run(
        [binary, "-p", "Reply P0_OK", "--no-session-persistence", "--tools", ""],
        cwd=str(disposable_homes.workspace),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert bad_settings.read_text(encoding="utf-8") == bad_content
    assert offline_provider.requests, (
        f"Expected Claude print-mode request despite malformed settings; rc={proc.returncode}, "
        f"stderr={proc.stderr[:400]}"
    )


def test_tokenpak_doctor_and_uninstall_dry_run_write_zero_client_home_files(
    disposable_homes: DisposableHomes,
) -> None:
    """Running ``tokenpak doctor`` and ``tokenpak uninstall --dry-run`` writes zero files outside TOKENPAK_HOME."""
    before = disposable_homes.snapshot_outside_tokenpak()
    for args in (["doctor"], ["uninstall", "--dry-run"]):
        proc = subprocess.run(
            [sys.executable, "-m", "tokenpak", *args],
            cwd=str(disposable_homes.workspace),
            env=disposable_homes.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert isinstance(proc.returncode, int)
    after = disposable_homes.snapshot_outside_tokenpak()
    diff = diff_snapshots(before, after)
    assert diff.is_clean, f"CLI modified client homes: {diff.format_summary()}"
