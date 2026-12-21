# SPDX-License-Identifier: Apache-2.0
"""P0 Step 5: Gemini CLI system-settings overlay check, routing, and parallel session isolation."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess

import pytest

from tests.realclient.conftest import DisposableHomes, OfflineProviderServer, find_binary


def _gemini_bin() -> str:
    binary = find_binary("gemini")
    if not binary:
        pytest.skip("NOT TESTABLE: gemini binary unavailable on this host")
    return binary


def test_gemini_version_with_user_owned_system_settings_env_zero_client_writes(
    disposable_homes: DisposableHomes,
) -> None:
    """Smoke-check ``gemini --version`` with user-owned GEMINI_CLI_SYSTEM_SETTINGS_PATH writes no settings.json.

    Note: ``--version`` verifies CLI startup safety only; Gemini CLI v0.74.0+
    runtime rejection of user-owned system settings is documented as a P0 gap
    where only older Gemini CLI releases (e.g. 0.49.0) are installed.
    """
    binary = _gemini_bin()
    overlay = disposable_homes.tokenpak_home / "fake-system-settings.json"
    overlay.write_text(json.dumps({"theme": "Default"}) + "\n", encoding="utf-8")

    env = dict(disposable_homes.env)
    env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = str(overlay)
    before = disposable_homes.snapshot_outside_tokenpak()
    proc = subprocess.run(
        [binary, "--version"],
        cwd=str(disposable_homes.workspace),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    after = disposable_homes.snapshot_outside_tokenpak()
    assert proc.returncode == 0
    # Gemini CLI may initialize native metadata inside its own disposable .gemini/
    # (e.g. projects.json), but must not write settings.json or any file outside .gemini/.
    assert not (disposable_homes.gemini_dir / "settings.json").exists()
    for path in after:
        if path not in before:
            assert str(disposable_homes.gemini_dir) in path


def test_gemini_api_key_routes_through_google_gemini_base_url_and_isolates_parallel_launches(
    disposable_homes: DisposableHomes,
) -> None:
    """Two parallel Gemini CLI API-key runs route strictly to their own GOOGLE_GEMINI_BASE_URL."""
    binary = _gemini_bin()
    (disposable_homes.gemini_dir / "settings.json").write_text(
        json.dumps({"security": {"auth": {"selectedType": "gemini-api-key"}}}) + "\n",
        encoding="utf-8",
    )

    srv_a = OfflineProviderServer()
    srv_b = OfflineProviderServer()
    srv_a.start()
    srv_b.start()
    try:

        def _run(base_url: str, marker: str) -> tuple[int, str, str]:
            env = dict(disposable_homes.env)
            env["GEMINI_API_KEY"] = "-".join(("tpk", "p0", "gemini", marker))
            env["GOOGLE_GEMINI_BASE_URL"] = base_url
            proc = subprocess.run(
                [binary, "--skip-trust", "-m", "gemini-2.5-flash", "-p", f"Say {marker}"],
                cwd=str(disposable_homes.workspace),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=35,
            )
            return proc.returncode, proc.stdout, proc.stderr

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            fa = pool.submit(_run, srv_a.base_url, "gem_a")
            fb = pool.submit(_run, srv_b.base_url, "gem_b")
            ra = fa.result()
            rb = fb.result()

        assert srv_a.requests, f"gem_a hit nothing: rc={ra[0]} err={ra[2][:300]}"
        assert srv_b.requests, f"gem_b hit nothing: rc={rb[0]} err={rb[2][:300]}"
        assert any("/v1beta/" in r.path for r in srv_a.requests)
        assert any("/v1beta/" in r.path for r in srv_b.requests)
        assert any("gem_a" in r.body_text for r in srv_a.requests)
        assert any("gem_b" in r.body_text for r in srv_b.requests)
        assert not any("gem_b" in r.body_text for r in srv_a.requests)
        assert not any("gem_a" in r.body_text for r in srv_b.requests)
    finally:
        srv_a.stop()
        srv_b.stop()
