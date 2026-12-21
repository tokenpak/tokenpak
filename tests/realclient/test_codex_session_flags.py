# SPDX-License-Identifier: Apache-2.0
"""P0 Step 2: Real Codex CLI session-flags hook declaration, trust keys, and exec gating."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tests.realclient.conftest import (
    DisposableHomes,
    OfflineProviderServer,
    find_binary,
    reserve_closed_loopback_port,
)


def _codex_bin() -> str:
    binary = find_binary("codex")
    if not binary:
        pytest.skip("NOT TESTABLE: codex binary unavailable on this host")
    return binary


def app_server_rpc(
    binary: str,
    overrides: list[str],
    requests: list[dict],
    env: dict[str, str],
    cwd: Path,
    timeout: float = 25.0,
) -> dict[int, dict]:
    """Run ``codex app-server`` over interactive stdio JSON-RPC with bounded read timeouts.

    Forces an offline loopback ``model_provider`` override so ``app-server``
    never contacts a real upstream endpoint, drains stderr asynchronously, and
    enforces a hard wall-clock deadline on all reads.
    """
    closed_port = reserve_closed_loopback_port()
    offline_provider_overrides = [
        "-c",
        'model_provider="tpk_p0_offline"',
        "-c",
        'model_providers.tpk_p0_offline.name="TokenPak P0 Offline"',
        "-c",
        f'model_providers.tpk_p0_offline.base_url="http://127.0.0.1:{closed_port}/v1"',
        "-c",
        'model_providers.tpk_p0_offline.wire_api="responses"',
    ]
    cmd = [binary, *offline_provider_overrides, *overrides, "app-server"]
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    lines_q: queue.Queue[str | None] = queue.Queue()

    def _stdout_reader() -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                lines_q.put(line)
        except OSError:
            pass
        finally:
            lines_q.put(None)

    def _stderr_drainer() -> None:
        try:
            for _ in proc.stderr:  # type: ignore[union-attr]
                pass
        except OSError:
            pass

    threading.Thread(target=_stdout_reader, daemon=True).start()
    threading.Thread(target=_stderr_drainer, daemon=True).start()

    deadline = time.monotonic() + timeout
    replies: dict[int, dict] = {}
    try:

        def _send(obj: dict) -> None:
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def _recv_id(target_id: int) -> dict | None:
            for _ in range(60):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                try:
                    line = lines_q.get(timeout=remaining)
                except queue.Empty:
                    return None
                if line is None:
                    return None
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("id") == target_id:
                    return obj
            return None

        _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"clientInfo": {"name": "tokenpak-p0", "version": "0.1.0"}},
            }
        )
        init_reply = _recv_id(1)
        if init_reply is not None:
            replies[1] = init_reply
        _send({"jsonrpc": "2.0", "method": "initialized", "params": {}})

        for req in requests:
            req_id = req.get("id")
            _send(req)
            if isinstance(req_id, int):
                reply = _recv_id(req_id)
                if reply is not None:
                    replies[req_id] = reply
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        proc.terminate()
        try:
            proc.wait(timeout=min(5.0, timeout))
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)
    return replies


def _build_five_hook_overrides(command_body: str) -> list[str]:
    hook_events = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")
    overrides = [
        "-c",
        'cli_auth_credentials_store="file"',
        "-c",
        "features.codex_hooks=true",
    ]
    for ev in hook_events:
        overrides.extend(
            [
                "-c",
                f'hooks.{ev}=[{{hooks=[{{type="command",command="{command_body}"}}]}}]',
            ]
        )
    return overrides


def test_codex_session_flag_hooks_list_and_zero_hooks_state_write(
    disposable_homes: DisposableHomes,
) -> None:
    """Pass all 5 hook events via -c overrides; verify deterministic trust keys & hashes without hooks.state."""
    binary = _codex_bin()
    py = sys.executable.replace("\\", "/")
    overrides_v1 = _build_five_hook_overrides(f'{py} -c \\"print(1)\\"')
    overrides_v2 = _build_five_hook_overrides(f'{py} -c \\"print(2)\\"')

    before = disposable_homes.snapshot_outside_tokenpak()
    replies_run1 = app_server_rpc(
        binary,
        overrides_v1,
        [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    replies_run2 = app_server_rpc(
        binary,
        overrides_v1,
        [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    replies_changed = app_server_rpc(
        binary,
        overrides_v2,
        [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    after = disposable_homes.snapshot_outside_tokenpak()

    # TokenPak never writes hooks.state on its own.
    assert not (disposable_homes.codex_home / "hooks.state").exists()
    assert 1 in replies_run1 and 2 in replies_run1, f"Missing RPC replies: {replies_run1}"

    hooks_1 = replies_run1[2]["result"]["data"][0]["hooks"]
    hooks_2 = replies_run2[2]["result"]["data"][0]["hooks"]
    hooks_changed = replies_changed[2]["result"]["data"][0]["hooks"]

    assert len(hooks_1) == 5, f"Expected all 5 hook events, got: {hooks_1}"
    expected_events = {"sessionStart", "userPromptSubmit", "preToolUse", "postToolUse", "stop"}
    assert {h["eventName"] for h in hooks_1} == expected_events

    expected_prefix = (
        "C:\\<session-flags>\\config.toml:" if os.name == "nt" else "/<session-flags>/config.toml:"
    )
    hashes_1 = {}
    for h in hooks_1:
        assert h["key"].startswith(expected_prefix), f"Unexpected key: {h['key']}"
        assert h["source"] == "sessionFlags"
        assert h["trustStatus"] == "untrusted"
        assert str(h.get("currentHash", "")).startswith("sha256:")
        hashes_1[h["key"]] = h["currentHash"]

    # Deterministic across relaunches with unchanged declarations.
    hashes_2 = {h["key"]: h["currentHash"] for h in hooks_2}
    assert hashes_1 == hashes_2

    # Changed command produces different hashes requiring fresh approval.
    hashes_mod = {h["key"]: h["currentHash"] for h in hooks_changed}
    assert set(hashes_mod) == set(hashes_1)
    assert all(hashes_mod[k] != hashes_1[k] for k in hashes_1)

    # Ensure no unrelated client home files outside CODEX_HOME were touched.
    for path in after:
        if path not in before:
            assert str(disposable_homes.codex_home) in path


def test_codex_exec_routes_through_per_launch_provider_override(
    disposable_homes: DisposableHomes,
    offline_provider: OfflineProviderServer,
) -> None:
    """Verify ``codex exec`` with -c model_provider hits only the ephemeral offline fixture."""
    binary = _codex_bin()
    overrides = [
        "-c",
        'cli_auth_credentials_store="file"',
        "-c",
        'model_provider="tpk_p0"',
        "-c",
        'model_providers.tpk_p0.name="TokenPak P0"',
        "-c",
        f'model_providers.tpk_p0.base_url="{offline_provider.base_url}/v1"',
        "-c",
        'model_providers.tpk_p0.wire_api="responses"',
        "-c",
        'model_providers.tpk_p0.env_key="OPENAI_API_KEY"',
    ]
    env = dict(disposable_homes.env)
    env["OPENAI_API_KEY"] = "-".join(("tpk", "p0", "offline", "key"))

    proc = subprocess.run(
        [
            binary,
            *overrides,
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "Reply with P0_OK",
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
        f"Expected at least one offline fixture request; rc={proc.returncode}, "
        f"stderr={proc.stderr[:400]}"
    )
    assert any("/responses" in r.path for r in offline_provider.requests)


def test_codex_profile_app_server_rejected(
    disposable_homes: DisposableHomes,
) -> None:
    """Confirm ``codex -p <profile> app-server`` is rejected by the CLI (documented limitation)."""
    binary = _codex_bin()
    proc = subprocess.run(
        [binary, "-p", "tpk_p0_test", "app-server"],
        cwd=str(disposable_homes.workspace),
        env=disposable_homes.env,
        input="",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    assert proc.returncode != 0
    assert "--profile" in proc.stderr or "profile" in proc.stderr.lower()
