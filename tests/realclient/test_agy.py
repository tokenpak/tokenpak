# SPDX-License-Identifier: Apache-2.0
"""P0 Step 6: Antigravity ``agy`` CLI per-launch --settings and --no-server isolation."""

from __future__ import annotations

import json
import subprocess

import pytest

from tests.realclient.conftest import DisposableHomes, find_binary
from tests.realclient.write_watch import diff_snapshots, real_home_dir


def _agy_bin() -> str:
    home = real_home_dir()
    binary = find_binary(
        "agy",
        (home / ".gemini" / "bin" / "agy.exe", home / ".gemini" / "bin" / "agy"),
    )
    if not binary:
        pytest.skip("NOT TESTABLE: agy binary unavailable on this host")
    return binary


def test_agy_help_exposes_settings_and_no_server_flags_with_zero_writes(
    disposable_homes: DisposableHomes,
) -> None:
    """Verify ``agy --no-server --settings <file> --help`` exposes both flags and writes nothing outside TOKENPAK_HOME.

    Note: exercises CLI flag support and write isolation via ``--help`` only;
    offline custom base-URL routing for ``agy`` is a disclosed P0 gap (6b).
    """
    binary = _agy_bin()
    settings_path = disposable_homes.tokenpak_home / "agy-p0-settings.json"
    settings_path.write_text(
        json.dumps({"statusLine": {"command": "echo P0"}, "terminalTitle": "TokenPak P0"}) + "\n",
        encoding="utf-8",
    )

    before = disposable_homes.snapshot_outside_tokenpak()
    proc = subprocess.run(
        [binary, "--no-server", "--settings", str(settings_path), "--help"],
        cwd=str(disposable_homes.workspace),
        env=disposable_homes.env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    after = disposable_homes.snapshot_outside_tokenpak()
    diff = diff_snapshots(before, after)
    assert proc.returncode == 0, f"agy --help failed: {proc.stderr[:300]}"
    help_text = proc.stdout + proc.stderr
    assert "--settings" in help_text
    assert "--no-server" in help_text
    assert diff.is_clean, f"agy wrote outside TOKENPAK_HOME: {diff.format_summary()}"
