# SPDX-License-Identifier: Apache-2.0
"""P0 Step 3: Codex daemon isolation and parallel wrapped vs plain session separation."""

from __future__ import annotations

import concurrent.futures
import subprocess

import pytest

from tests.realclient.conftest import DisposableHomes, OfflineProviderServer, find_binary


def _codex_bin() -> str:
    binary = find_binary("codex")
    if not binary:
        pytest.skip("NOT TESTABLE: codex binary unavailable on this host")
    return binary


def _run_codex_exec(
    binary: str,
    disposable_homes: DisposableHomes,
    base_url: str,
    marker: str,
    *,
    no_daemon: bool = True,
    extra_overrides: list[str] | None = None,
) -> tuple[int, str, str]:
    env = dict(disposable_homes.env)
    env["OPENAI_API_KEY"] = "-".join(("tpk", "p0", marker))
    cmd = [binary]
    if no_daemon:
        cmd.append("--no-daemon")
    cmd.extend(
        [
            "-c",
            'cli_auth_credentials_store="file"',
            "-c",
            f'model_provider="tpk_{marker}"',
            "-c",
            f'model_providers.tpk_{marker}.name="P0 {marker}"',
            "-c",
            f'model_providers.tpk_{marker}.base_url="{base_url}/v1"',
            "-c",
            f'model_providers.tpk_{marker}.wire_api="responses"',
            "-c",
            f'model_providers.tpk_{marker}.env_key="OPENAI_API_KEY"',
            "-c",
            f'model_providers.tpk_{marker}.http_headers={{"X-P0-Session"="{marker}"}}',
        ]
    )
    if extra_overrides:
        cmd.extend(extra_overrides)
    cmd.extend(
        [
            "exec",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            f"Say {marker}",
        ]
    )
    proc = subprocess.run(
        cmd,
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
    return proc.returncode, proc.stdout, proc.stderr


def test_codex_two_wrapped_and_one_plain_session_isolated(
    disposable_homes: DisposableHomes,
) -> None:
    """Two parallel wrapped sessions and one plain session keep distinct routes with zero cross-bleed."""
    binary = _codex_bin()
    srv_a = OfflineProviderServer()
    srv_b = OfflineProviderServer()
    srv_plain = OfflineProviderServer()
    srv_a.start()
    srv_b.start()
    srv_plain.start()
    try:
        # Configure plain default provider in disposable CODEX_HOME pointing to srv_plain
        # so the plain launch never touches external network.
        (disposable_homes.codex_home / "config.toml").write_text(
            'cli_auth_credentials_store = "file"\n'
            'model_provider = "plain_offline"\n'
            "[model_providers.plain_offline]\n"
            'name = "Plain Offline"\n'
            f'base_url = "{srv_plain.base_url}/v1"\n'
            'wire_api = "responses"\n'
            'env_key = "OPENAI_API_KEY"\n',
            encoding="utf-8",
        )

        def _run_plain() -> tuple[int, str, str]:
            env = dict(disposable_homes.env)
            env["OPENAI_API_KEY"] = "-".join(("tpk", "p0", "plain"))
            proc = subprocess.run(
                [binary, "exec", "--skip-git-repo-check", "--sandbox", "read-only", "Say plain"],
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
            return proc.returncode, proc.stdout, proc.stderr

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            fut_a = pool.submit(_run_codex_exec, binary, disposable_homes, srv_a.base_url, "sess_a")
            fut_b = pool.submit(_run_codex_exec, binary, disposable_homes, srv_b.base_url, "sess_b")
            fut_p = pool.submit(_run_plain)
            res_a = fut_a.result()
            res_b = fut_b.result()
            res_p = fut_p.result()

        assert srv_a.requests, f"sess_a hit nothing: {res_a[2][:300]}"
        assert srv_b.requests, f"sess_b hit nothing: {res_b[2][:300]}"
        assert srv_plain.requests, f"plain hit nothing: {res_p[2][:300]}"
        for req in srv_a.requests:
            assert req.headers.get("x-p0-session") == "sess_a"
        for req in srv_b.requests:
            assert req.headers.get("x-p0-session") == "sess_b"
        for req in srv_plain.requests:
            assert "x-p0-session" not in req.headers
    finally:
        srv_a.stop()
        srv_b.stop()
        srv_plain.stop()
