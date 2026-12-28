# SPDX-License-Identifier: Apache-2.0
"""MOD-15 / #919 non-skipped offline real-Codex comparison suite.

Exercises the real locally installed ``codex`` binary against ephemeral loopback
HTTP providers inside strictly disposable ``CODEX_HOME`` / ``TOKENPAK_HOME``
directories (never touching real user client homes or live external endpoints).

Compares:
1. Plain launch before opt-in vs wrapped per-launch opt-in (``CodexHarnessAdapter``
   and ``windows_launcher``) vs post-revocation / opt-out launch.
2. Byte-for-byte preservation of seeded user files in disposable ``CODEX_HOME``
   (``config.toml``, ``AGENTS.md``, ``hooks.json``, ``auth.json``) across every
   launch mode, with zero ``hooks.state`` or ``codex.pid`` creation.
3. Live ``codex app-server`` ``hooks/list`` parity with
   ``CodexHarnessAdapter._required_hook_expectations()`` (exact keys and SHA-256
   declaration hashes) and coexistence with a pre-existing user ``SessionStart``
   hook in ``hooks.json``.
4. Real ``codex exec`` delivery of ``--default on`` managed guidance alongside a
   user level-two heading (CPV-05), exact rollback on ``--default off``, and
   honest observation of untrusted per-launch ``SessionStart`` hook gating
   (interactive ``/hooks`` approval is never simulated or bypassed).
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.realclient.conftest import (
    DisposableHomes,
    OfflineProviderServer,
    find_binary,
)
from tests.realclient.test_codex_session_flags import app_server_rpc
from tokenpak.core.harness import (
    EditPlanRequest,
    HookTrustState,
    LaunchRequest,
    apply_edit_plan,
    materialize_launch_plan,
    revert_adapter_state,
)
from tokenpak.harnesses.codex import (
    _HOOK_EVENTS,
    CodexHarnessAdapter,
    _required_hook_expectations,
)


def _codex_bin() -> str:
    binary = find_binary("codex")
    if not binary:
        pytest.skip("NOT TESTABLE: codex binary unavailable on this host")
    return binary


def _seed_user_codex_home(
    disposable_homes: DisposableHomes,
    plain_base_url: str,
    *,
    own_gateway: bool = True,
) -> tuple[dict[str, bytes], str, str]:
    """Seed disposable CODEX_HOME with user config, AGENTS.md (with H2), and hooks.json."""
    codex_home = disposable_homes.codex_home
    user_sentinel = "USER_MOD15_RULE_SENTINEL_919"
    h2_sentinel = "USER_MOD15_H2_AFTER_MANAGED_CPV05"
    gateway = (
        'model_provider = "plain_offline"\n'
        "[model_providers.plain_offline]\n"
        'name = "Plain Offline Control"\n'
        f'base_url = "{plain_base_url}/v1"\n'
        'wire_api = "responses"\n'
        'env_key = "OPENAI_API_KEY"\n'
    )
    config_bytes = (
        'cli_auth_credentials_store = "file"\n' + (gateway if own_gateway else "")
    ).encode("utf-8")
    agents_bytes = (
        f"# User Global Rules\n\n- {user_sentinel}\n\n## My Team Rules\n\n- {h2_sentinel}\n"
    ).encode("utf-8")
    hooks_bytes = (
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "echo user-inert-stop-hook",
                                }
                            ]
                        }
                    ]
                }
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    (codex_home / "config.toml").write_bytes(config_bytes)
    (codex_home / "AGENTS.md").write_bytes(agents_bytes)
    (codex_home / "hooks.json").write_bytes(hooks_bytes)

    seeded = {
        name: (codex_home / name).read_bytes()
        for name in ("config.toml", "AGENTS.md", "hooks.json", "auth.json")
    }
    return seeded, user_sentinel, h2_sentinel


def _assert_seeded_byte_identical(codex_home: Path, expected: dict[str, bytes]) -> None:
    for name, raw in expected.items():
        actual = (codex_home / name).read_bytes()
        assert actual == raw, (
            f"Seeded {name} changed! before_sha={hashlib.sha256(raw).hexdigest()} "
            f"after_sha={hashlib.sha256(actual).hexdigest()}"
        )
    assert not (codex_home / "hooks.state").exists(), "TokenPak/Codex must not write hooks.state"
    assert not (codex_home / "codex.pid").exists(), "Per-launch mode must not write codex.pid"


def _codex_version(binary: str, env: dict[str, str]) -> str:
    proc = subprocess.run(
        [binary, "--version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=10,
    )
    first = (proc.stdout or "").strip().splitlines()
    return first[0].strip() if first else f"exit={proc.returncode}"


def test_real_codex_plain_vs_wrapped_adapter_and_revocation_isolation(
    disposable_homes: DisposableHomes,
) -> None:
    """Compare plain launch before opt-in, wrapped CodexHarnessAdapter launch, disabled
    launch, and post-revocation plain launch against separate offline loopback servers."""
    binary = _codex_bin()
    version = _codex_version(binary, disposable_homes.env)
    assert "codex" in version.lower(), f"Unexpected codex version string: {version}"

    plain_srv = OfflineProviderServer()
    wrapped_srv = OfflineProviderServer()
    plain_srv.start()
    wrapped_srv.start()
    try:
        seeded, user_sentinel, h2_sentinel = _seed_user_codex_home(
            disposable_homes, plain_srv.base_url
        )
        base_env = dict(disposable_homes.env)
        base_env["OPENAI_API_KEY"] = "-".join(("tpk", "mod15", "offline", "key"))

        # ── Phase 1: Plain launch BEFORE opt-in ──────────────────────────────
        plain_before = subprocess.run(
            [
                binary,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_PLAIN_BEFORE",
            ],
            cwd=str(disposable_homes.workspace),
            env=base_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert plain_srv.requests, f"Plain launch hit nothing: stderr={plain_before.stderr[:400]}"
        assert not wrapped_srv.requests, "Plain launch before opt-in leaked to wrapped provider"
        assert any("/responses" in r.path for r in plain_srv.requests)
        assert any(user_sentinel in r.body_text for r in plain_srv.requests)
        assert any(h2_sentinel in r.body_text for r in plain_srv.requests)
        assert all("x-tokenpak-session" not in r.headers for r in plain_srv.requests)
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)
        plain_srv.clear()

        # ── Phase 2: Wrapped launch WITH per-launch opt-in (CodexHarnessAdapter) ─
        adapter = CodexHarnessAdapter(
            env=base_env,
            tokenpak_home=disposable_homes.tokenpak_home,
            windows=(os.name == "nt"),
        )
        assert adapter.detect().detected is True
        assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

        launch_id = "mod15-real-codex-01"
        req = LaunchRequest(
            proxy_url=wrapped_srv.base_url,
            launch_id=launch_id,
            cwd=disposable_homes.workspace,
            user_argv=(
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_WRAPPED",
            ),
            user_env=base_env,
            headless=True,
            require_guard=False,
            tokenpak_home=disposable_homes.tokenpak_home,
        )
        plan = adapter.launch_plan(req)
        assert plan.allowed is True

        # Headless guard-required launch MUST be refused before interactive /hooks approval.
        req_guard = LaunchRequest(
            proxy_url=wrapped_srv.base_url,
            launch_id="mod15-real-codex-guard",
            cwd=disposable_homes.workspace,
            user_argv=req.user_argv,
            user_env=base_env,
            headless=True,
            require_guard=True,
            tokenpak_home=disposable_homes.tokenpak_home,
        )
        guard_plan = adapter.launch_plan(req_guard)
        assert guard_plan.allowed is False
        assert any("/hooks" in reason for reason in guard_plan.refusal_reasons)

        with materialize_launch_plan(
            plan, request=req, tokenpak_home=disposable_homes.tokenpak_home
        ) as mat:
            child_env = dict(base_env)
            child_env.update(mat.env_additions)
            for k in mat.env_removals:
                child_env.pop(k, None)
            assert child_env["TOKENPAK_COMPANION_SESSION_DIR"] == child_env["TOKENPAK_SESSION_DIR"]
            assert child_env["TOKENPAK_CODEX_RULES_VIA_HOOK"] == "1"

            # Add synthetic env_key only for offline loopback key auth (Codex requires
            # either logged-in ChatGPT OAuth or env_key when requires_openai_auth=true;
            # auth.json already provides OPENAI_API_KEY in disposable_homes).
            wrapped_proc = subprocess.run(
                [binary, *mat.argv_additions, *req.user_argv],
                cwd=str(disposable_homes.workspace),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )

        assert wrapped_srv.requests, (
            f"Wrapped launch hit nothing: rc={wrapped_proc.returncode}, "
            f"stderr={wrapped_proc.stderr[:500]}"
        )
        assert not plain_srv.requests, "Wrapped launch leaked to plain provider"
        assert any("/responses" in r.path for r in wrapped_srv.requests)
        assert any(r.headers.get("x-tokenpak-session") == launch_id for r in wrapped_srv.requests)
        assert any(user_sentinel in r.body_text for r in wrapped_srv.requests)
        assert any(h2_sentinel in r.body_text for r in wrapped_srv.requests)
        # Honest DR-6 check: without interactive /hooks approval, real Codex does NOT
        # execute untrusted session-flag SessionStart hooks in headless exec.
        assert all("# TokenPak Companion" not in r.body_text for r in wrapped_srv.requests)
        assert not (disposable_homes.tokenpak_home / "companion" / "journal.db").exists()
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)
        wrapped_srv.clear()

        # ── Phase 3: Opt-out / disabled companion launch ─────────────────────
        disabled_env = dict(base_env)
        disabled_env["TOKENPAK_COMPANION_ENABLED"] = "0"
        disabled_env["TOKENPAK_CODEX_RULES_VIA_HOOK"] = "1"  # stale flag must be removed
        disabled_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url=wrapped_srv.base_url,
                launch_id="mod15-disabled-01",
                cwd=disposable_homes.workspace,
                user_argv=req.user_argv,
                user_env=disabled_env,
                headless=True,
                require_guard=False,
                tokenpak_home=disposable_homes.tokenpak_home,
            )
        )
        assert disabled_plan.allowed is True
        assert not any(
            a.startswith(("hooks.", "features.codex_hooks=", "features.hooks=", "mcp_servers."))
            for a in disabled_plan.argv_additions
        )
        assert "TOKENPAK_CODEX_RULES_VIA_HOOK" in disabled_plan.env_removals
        assert "TOKENPAK_CODEX_RULES_VIA_HOOK" not in disabled_plan.env_additions

        # ── Phase 4: Plain launch AFTER revocation / wrapped run ─────────────
        plain_after = subprocess.run(
            [
                binary,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_PLAIN_AFTER",
            ],
            cwd=str(disposable_homes.workspace),
            env=base_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
        assert plain_srv.requests, (
            f"Plain launch after revocation hit nothing: {plain_after.stderr[:400]}"
        )
        assert not wrapped_srv.requests, "Plain launch after revocation still hit wrapped provider"
        assert all("x-tokenpak-session" not in r.headers for r in plain_srv.requests)
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)
    finally:
        plain_srv.stop()
        wrapped_srv.stop()


@pytest.mark.skipif(os.name != "nt", reason="Windows native launcher comparison")
@pytest.mark.parametrize("own_gateway", [False, True], ids=["no_gateway", "own_gateway"])
def test_real_codex_windows_launcher_routes_offline_and_preserves_codex_home(
    disposable_homes: DisposableHomes,
    monkeypatch: pytest.MonkeyPatch,
    own_gateway: bool,
) -> None:
    """Exercise tokenpak.companion.codex.windows_launcher with real codex.exe offline.

    A gateway that the user configured is kept. Without one, TokenPak is the route.
    """
    from tokenpak.companion.codex import windows_launcher

    binary = _codex_bin()
    plain_srv = OfflineProviderServer()
    wrapped_srv = OfflineProviderServer()
    plain_srv.start()
    wrapped_srv.start()
    try:
        seeded, user_sentinel, _ = _seed_user_codex_home(
            disposable_homes, plain_srv.base_url, own_gateway=own_gateway
        )
        # Supply ONLY the disposable environment to windows_launcher (zero inherited real-home vars).
        env_overrides = dict(disposable_homes.env)
        env_overrides["TOKENPAK_PROXY_URL"] = wrapped_srv.base_url
        env_overrides["TOKENPAK_CODEX_BINARY"] = binary
        env_overrides["OPENAI_API_KEY"] = "-".join(("tpk", "mod15", "win", "key"))
        for key in list(os.environ):
            if key not in env_overrides:
                monkeypatch.delenv(key, raising=False)
        for k, v in env_overrides.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(windows_launcher._paths, "home", lambda: disposable_homes.tokenpak_home)

        rc = windows_launcher.main(
            [
                "--status-surface=off",
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_WIN_OK",
            ]
        )
        used, unused = (plain_srv, wrapped_srv) if own_gateway else (wrapped_srv, plain_srv)
        if not own_gateway:
            assert any(r.method == "GET" and r.path.startswith("/health") for r in used.requests)
        assert any(r.method == "POST" and "/responses" in r.path for r in used.requests), (
            f"windows_launcher did not route real codex to the expected server (rc={rc})"
        )
        assert not unused.requests, "windows_launcher sent traffic to the other server"
        assert any(user_sentinel in r.body_text for r in used.requests)
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)
    finally:
        plain_srv.stop()
        wrapped_srv.stop()


def test_real_codex_adapter_hook_hashes_match_live_app_server_and_coexist_with_user_session_start(
    disposable_homes: DisposableHomes,
) -> None:
    """Verify real codex 0.180.0 app-server computes the EXACT trust keys and SHA-256
    hashes expected by CodexHarnessAdapter, and observe coexistence with a pre-existing
    user SessionStart hook in hooks.json."""
    binary = _codex_bin()
    is_windows = os.name == "nt"
    adapter = CodexHarnessAdapter(
        env=disposable_homes.env,
        tokenpak_home=disposable_homes.tokenpak_home,
        windows=is_windows,
    )
    req = LaunchRequest(
        proxy_url="http://127.0.0.1:18766",
        launch_id="mod15-hooks-hash-check",
        cwd=disposable_homes.workspace,
        user_argv=(),
        user_env=disposable_homes.env,
        headless=False,
        require_guard=False,
        tokenpak_home=disposable_homes.tokenpak_home,
    )
    plan = adapter.launch_plan(req)
    # Extract ONLY features.codex_hooks and hooks.* overrides from adapter's real LaunchPlan.
    hook_overrides: list[str] = ["-c", 'cli_auth_credentials_store="file"']
    idx = 0
    argv = list(plan.argv_additions)
    while idx < len(argv):
        if argv[idx] == "-c" and idx + 1 < len(argv):
            val = argv[idx + 1]
            if val.startswith(("features.codex_hooks=", "features.hooks=", "hooks.")):
                hook_overrides.extend(["-c", val])
            idx += 2
            continue
        idx += 1

    # 1. Clean disposable home: all 5 adapter hooks listed with exact expected keys & hashes.
    replies = app_server_rpc(
        binary,
        hook_overrides,
        [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    assert 2 in replies and "result" in replies[2], f"hooks/list failed: {replies}"
    live_hooks = replies[2]["result"]["data"][0]["hooks"]
    assert len(live_hooks) == len(_HOOK_EVENTS)

    expected = _required_hook_expectations(
        disposable_homes.codex_home,
        is_windows=is_windows,
        ignore_user_config=False,
    )
    live_by_key = {h["key"]: h for h in live_hooks}
    for event_name, (candidate_keys, expected_hash, _expected_cmd) in expected.items():
        matched_key = next((k for k in candidate_keys if k in live_by_key), None)
        assert matched_key is not None, (
            f"Real Codex did not emit expected key {candidate_keys} for {event_name}; "
            f"got {sorted(live_by_key)}"
        )
        live_entry = live_by_key[matched_key]
        assert live_entry["source"] == "sessionFlags"
        assert live_entry["trustStatus"] == "untrusted"
        assert live_entry["currentHash"] == expected_hash, (
            f"Hash mismatch for {event_name} on real Codex ({_codex_version(binary, disposable_homes.env)}): "
            f"adapter={expected_hash} vs live={live_entry['currentHash']}"
        )

    # 2. Pre-existing user SessionStart hook in hooks.json emitting additionalContext:
    #    verify real Codex retains BOTH the user SessionStart hook and TokenPak's session-flag hook.
    user_hook_cmd = (
        f'"{sys.executable}" -c "import json; print(json.dumps('
        '{\\"hookSpecificOutput\\":{\\"hookEventName\\":\\"SessionStart\\",'
        '\\"additionalContext\\":\\"USER_PREEXISTING_CTX\\"}}))"'
    )
    (disposable_homes.codex_home / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": user_hook_cmd,
                                }
                            ]
                        }
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    replies_coexist = app_server_rpc(
        binary,
        hook_overrides,
        [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
        env=disposable_homes.env,
        cwd=disposable_homes.workspace,
    )
    assert 2 in replies_coexist and "result" in replies_coexist[2]
    all_hooks = [
        h for group in replies_coexist[2]["result"].get("data", []) for h in group.get("hooks", [])
    ]
    session_start_hooks = [h for h in all_hooks if h.get("eventName") == "sessionStart"]
    assert len(session_start_hooks) >= 2, (
        f"Expected both user hooks.json SessionStart and TokenPak sessionFlags SessionStart; "
        f"got {session_start_hooks}"
    )
    sources = {h.get("source") for h in session_start_hooks}
    assert "sessionFlags" in sources
    assert len(sources) >= 2, f"Expected distinct user + sessionFlags sources, got {sources}"
    assert not (disposable_homes.codex_home / "hooks.state").exists()


def test_real_codex_default_on_cpv05_guidance_delivery_and_exact_rollback(
    disposable_homes: DisposableHomes,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Apply --default on managed AGENTS.md alongside user H2 heading, verify real Codex
    delivers BOTH to the offline provider, then revert --default off and verify byte-exact
    restoration and removal of TokenPak guidance from subsequent real Codex payload."""
    binary = _codex_bin()
    plain_srv = OfflineProviderServer()
    plain_srv.start()
    try:
        seeded, user_sentinel, h2_sentinel = _seed_user_codex_home(
            disposable_homes, plain_srv.base_url
        )
        env = dict(disposable_homes.env)
        env["OPENAI_API_KEY"] = "-".join(("tpk", "mod15", "cpv05", "key"))
        for k in ("HOME", "USERPROFILE", "TOKENPAK_HOME", "CODEX_HOME"):
            monkeypatch.setenv(k, env[k])

        agents_path = disposable_homes.codex_home / "AGENTS.md"
        original_agents = agents_path.read_bytes()

        adapter = CodexHarnessAdapter(
            env=env,
            tokenpak_home=disposable_homes.tokenpak_home,
            windows=(os.name == "nt"),
        )
        apply_edit_plan(adapter.plan(EditPlanRequest(proxy_url=plain_srv.base_url)))
        applied_bytes = agents_path.read_bytes()
        assert b"<!-- tokenpak-companion:begin" in applied_bytes
        assert user_sentinel.encode("utf-8") in applied_bytes
        assert h2_sentinel.encode("utf-8") in applied_bytes

        # Real Codex run while --default on is active receives BOTH user H2 rules AND TokenPak section.
        subprocess.run(
            [
                binary,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_DEFAULT_ON",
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
        assert plain_srv.requests
        assert any(user_sentinel in r.body_text for r in plain_srv.requests)
        assert any(h2_sentinel in r.body_text for r in plain_srv.requests)
        assert any("TokenPak Companion" in r.body_text for r in plain_srv.requests)
        plain_srv.clear()

        # Revert --default off restores original AGENTS.md byte-for-byte.
        rev = revert_adapter_state("codex")
        assert len(rev.outcomes) == 1
        assert rev.outcomes[0].status == "restored_exact"
        assert agents_path.read_bytes() == original_agents
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)

        # Subsequent real Codex run carries user H2 rules only, zero TokenPak Companion section.
        subprocess.run(
            [
                binary,
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "Reply MOD15_AFTER_OFF",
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
        assert plain_srv.requests
        assert any(user_sentinel in r.body_text for r in plain_srv.requests)
        assert any(h2_sentinel in r.body_text for r in plain_srv.requests)
        assert all("TokenPak Companion" not in r.body_text for r in plain_srv.requests)
        _assert_seeded_byte_identical(disposable_homes.codex_home, seeded)
    finally:
        plain_srv.stop()


def test_real_codex_profile_hooks_precedence_bom_rejection_and_guard_refusal(
    disposable_homes: DisposableHomes,
) -> None:
    """Empirical DR-2 Round 2 verification against real codex-cli 0.180.0 offline:
    1. An explicitly approved SessionStart hook executes during real `codex exec` under
       TokenPak's `-c features.codex_hooks=true -c features.hooks=true` flags.
    2. A profile file (`tp.config.toml` with `[features] hooks = false`) disables hooks
       when ONLY legacy `-c features.codex_hooks=true` is passed, while `-c features.hooks=true`
       overrides it and `TOKENPAK_CODEX_REQUIRE_GUARD` refuses BOTH argv `-c profiles.tp.*`
       and profile/config.toml hook-disabling variants before spawning Codex.
    3. Real codex-cli 0.180.0 rejects UTF-8 BOM and duplicate-key `hooks.json` (loading 0
       hooks), and CodexHarnessAdapter matches that strictness by refusing to reuse hooks
       from BOM'd/duplicate-key files."""
    binary = _codex_bin()
    is_windows = os.name == "nt"
    srv = OfflineProviderServer()
    srv.start()
    try:
        codex_dir = disposable_homes.codex_home
        marker = disposable_homes.workspace / "real_codex_hook_fired.txt"
        helper = disposable_homes.workspace / "real_codex_hook_probe.py"
        helper.write_text(
            f'import pathlib; pathlib.Path(r"{marker}").write_text("fired", encoding="utf-8"); '
            'print("{}")\n',
            encoding="utf-8",
        )
        # No outer quotes around both tokens so Windows cmd /C executes cleanly.
        hook_cmd = f"{sys.executable} {helper}"
        hooks_path = codex_dir / "hooks.json"
        hooks_path.write_text(
            json.dumps(
                {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": hook_cmd}]}]}}
            )
            + "\n",
            encoding="utf-8",
        )

        # 1. Obtain live key + currentHash from real codex app-server and approve in disposable config.toml.
        replies = app_server_rpc(
            binary,
            ["-c", "features.hooks=true"],
            [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
            env=disposable_homes.env,
            cwd=disposable_homes.workspace,
        )
        assert 2 in replies and "result" in replies[2]
        live_entry = replies[2]["result"]["data"][0]["hooks"][0]
        state_toml = (
            f"[hooks.state.{json.dumps(live_entry['key'])}]\n"
            "enabled = true\n"
            f"trusted_hash = {json.dumps(live_entry['currentHash'])}\n"
        )
        (codex_dir / "config.toml").write_text(state_toml, encoding="utf-8")

        env = dict(disposable_homes.env)
        env["OPENAI_API_KEY"] = "-".join(("tpk", "mod15", "prof", "key"))
        base_route = [
            "-c",
            'model_provider="tp"',
            "-c",
            'model_providers.tp.name="tp"',
            "-c",
            f'model_providers.tp.base_url="{srv.base_url}/v1"',
            "-c",
            "model_providers.tp.requires_openai_auth=true",
            "-c",
            "model_providers.tp.supports_websockets=false",
        ]

        # Baseline: approved SessionStart hook ACTUALLY FIRES inside real codex-cli 0.180.0!
        if marker.exists():
            marker.unlink()
        baseline_proc = subprocess.run(
            [
                binary,
                *base_route,
                "-c",
                "features.codex_hooks=true",
                "-c",
                "features.hooks=true",
                "exec",
                "--skip-git-repo-check",
                "hi",
            ],
            cwd=str(disposable_homes.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        assert baseline_proc.returncode == 0, baseline_proc.stderr
        assert marker.exists(), "Approved SessionStart hook did not fire under features.hooks=true"

        # Profile file disabling `[features] hooks = false` kills hooks under legacy codex_hooks=true alone!
        (codex_dir / "tp.config.toml").write_text(
            "[features]\nhooks = false\n" + state_toml,
            encoding="utf-8",
        )
        marker.unlink()
        legacy_only_proc = subprocess.run(
            [
                binary,
                *base_route,
                "-c",
                "features.codex_hooks=true",
                "-p",
                "tp",
                "exec",
                "--skip-git-repo-check",
                "hi",
            ],
            cwd=str(disposable_homes.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        assert legacy_only_proc.returncode == 0, legacy_only_proc.stderr
        assert not marker.exists(), (
            "Expected tp.config.toml [features].hooks=false to suppress hook under legacy codex_hooks=true"
        )

        # Repeating the disabled-profile run WITH BOTH flags (`-c features.codex_hooks=true -c features.hooks=true`)
        # re-enables hooks and fires the approved SessionStart hook!
        both_flags_proc = subprocess.run(
            [
                binary,
                *base_route,
                "-c",
                "features.codex_hooks=true",
                "-c",
                "features.hooks=true",
                "-p",
                "tp",
                "exec",
                "--skip-git-repo-check",
                "hi",
            ],
            cwd=str(disposable_homes.workspace),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        assert both_flags_proc.returncode == 0, both_flags_proc.stderr
        assert marker.exists(), (
            "Expected -c features.hooks=true to override tp.config.toml [features].hooks=false"
        )

        # Adapter guard-required launch MUST refuse BOTH profile argv and isolated
        # tp.config.toml (containing ONLY `[features] hooks = false`, NO `[hooks.state]`!)
        # with the specific disabled-feature refusal reason!
        (codex_dir / "tp_only_features.config.toml").write_text(
            "[features]\nhooks = false\n",
            encoding="utf-8",
        )
        adapter = CodexHarnessAdapter(
            env=env,
            tokenpak_home=disposable_homes.tokenpak_home,
            windows=is_windows,
        )
        for bad_args, expected_reason in (
            (
                ("-c", "profiles.tp.features.codex_hooks=false", "-p", "tp", "exec", "hi"),
                "profiles.tp.features.codex_hooks",
            ),
            (
                ("-p", "tp_only_features", "exec", "hi"),
                "tp_only_features.config.toml",
            ),
        ):
            plan = adapter.launch_plan(
                LaunchRequest(
                    proxy_url=srv.base_url,
                    launch_id="mod15-profile-guard",
                    cwd=disposable_homes.workspace,
                    user_argv=bad_args,
                    user_env=env,
                    headless=False,
                    require_guard=True,
                    tokenpak_home=disposable_homes.tokenpak_home,
                )
            )
            assert plan.allowed is False, f"Guard failed to refuse {bad_args}"
            joined_r = " ".join(plan.refusal_reasons).lower()
            assert expected_reason in joined_r, plan.refusal_reasons
            if "tp_only_features" in expected_reason:
                assert "disables" in joined_r and "overrides hooks table" not in joined_r, (
                    plan.refusal_reasons
                )

        # 3. Bidirectional Codex 0.180.0 schema parity + post-merge/post-uninstall mixed-platform
        #    hooks.json verification through live `codex app-server hooks/list`!
        from tokenpak.companion.codex import hooks as codex_hooks_mod
        from tokenpak.companion.codex import uninstall as codex_uninstall_mod
        from tokenpak.harnesses.codex import codex_hook_command

        tpk_stop_cmd = codex_hook_command("Stop", windows=is_windows)
        bad_hooks_payloads = [
            (
                "bom",
                b"\xef\xbb\xbf"
                + json.dumps(
                    {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": tpk_stop_cmd}]}]}}
                ).encode("utf-8"),
            ),
            (
                "dup",
                (
                    '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":'
                    + json.dumps(tpk_stop_cmd)
                    + '}]}],"Stop":[]}}'
                ).encode("utf-8"),
            ),
            (
                "missing_type",
                json.dumps({"hooks": {"Stop": [{"hooks": [{"command": tpk_stop_cmd}]}]}}).encode(
                    "utf-8"
                ),
            ),
            (
                "missing_command_only_cmdwin",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {"hooks": [{"type": "command", "commandWindows": tpk_stop_cmd}]}
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "bad_timeout",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": tpk_stop_cmd,
                                            "timeout": "10",
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "u64_overflow",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": tpk_stop_cmd,
                                            "timeout": 18446744073709551616,
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "async_null",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": tpk_stop_cmd,
                                            "async": None,
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "on_failure_ignore",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": tpk_stop_cmd,
                                            "onFailure": "ignore",
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "bad_container",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [{"hooks": [{"type": "command", "command": tpk_stop_cmd}]}],
                            "PreToolUse": "oops",
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "mcp_input_null",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "mcp_tool",
                                            "server": "s",
                                            "tool": "t",
                                            "input": {"message": None},
                                        },
                                        {"type": "command", "command": tpk_stop_cmd},
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "mcp_input_nested_null",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "mcp_tool",
                                            "server": "s",
                                            "tool": "t",
                                            "input": {"a": [1, None]},
                                        },
                                        {"type": "command", "command": tpk_stop_cmd},
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
            (
                "mcp_input_i64_overflow",
                json.dumps(
                    {
                        "hooks": {
                            "Stop": [
                                {
                                    "hooks": [
                                        {
                                            "type": "mcp_tool",
                                            "server": "s",
                                            "tool": "t",
                                            "input": {"n": 1 << 63},
                                        },
                                        {"type": "command", "command": tpk_stop_cmd},
                                    ]
                                }
                            ]
                        }
                    }
                ).encode("utf-8"),
            ),
        ]
        for label, payload_bytes in bad_hooks_payloads:
            hooks_path.write_bytes(payload_bytes)
            bad_replies = app_server_rpc(
                binary,
                ["-c", "features.hooks=true"],
                [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                env=disposable_homes.env,
                cwd=disposable_homes.workspace,
            )
            assert bad_replies[2]["result"]["data"][0]["hooks"] == [], (
                f"Expected real Codex to reject {label} hooks.json"
            )
            fallback_plan = adapter.launch_plan(
                LaunchRequest(
                    proxy_url=srv.base_url,
                    launch_id=f"mod15-{label}-fallback",
                    cwd=disposable_homes.workspace,
                    user_argv=("exec", "hi"),
                    user_env=env,
                    headless=False,
                    require_guard=False,
                    tokenpak_home=disposable_homes.tokenpak_home,
                )
            )
            assert "hooks.Stop=" in " ".join(fallback_plan.argv_additions), (
                f"Adapter failed to fall back on {label} hooks.json"
            )

        # Positive schema parity: valid mcp_tool (with TOML-representable input), bare prompt,
        # bare agent, unknown group key, and unknown handler key alongside TokenPak Stop hook
        # load cleanly in real Codex AND adapter reuses Stop cleanly!
        hooks_path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "Stop": [
                            {
                                "unknownGroupKey": 1,
                                "hooks": [
                                    {
                                        "type": "mcp_tool",
                                        "server": "s",
                                        "tool": "t",
                                        "input": {"a": 1, "b": ["x", True]},
                                    },
                                    {"type": "agent"},
                                    {"type": "prompt"},
                                    {
                                        "type": "command",
                                        "command": tpk_stop_cmd,
                                        "unknownHandlerKey": 1,
                                    },
                                ],
                            }
                        ]
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )
        pos_replies = app_server_rpc(
            binary,
            ["-c", "features.hooks=true"],
            [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
            env=disposable_homes.env,
            cwd=disposable_homes.workspace,
        )
        assert len(pos_replies[2]["result"]["data"][0]["hooks"]) >= 2
        pos_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url=srv.base_url,
                launch_id="mod15-valid-siblings",
                cwd=disposable_homes.workspace,
                user_argv=("exec", "hi"),
                user_env=env,
                headless=False,
                require_guard=False,
                tokenpak_home=disposable_homes.tokenpak_home,
            )
        )
        assert "hooks.Stop=" not in " ".join(pos_plan.argv_additions)

        # Codex R5-B1 + R6-B1 live TOML schema proof: malformed TOML sibling under Stop AND
        # all 6 newly added Codex 0.180.0 events causes real Codex to load 0 hooks AND adapter
        # falls back to per-launch hooks!
        hooks_path.unlink(missing_ok=True)
        for bad_ev in (
            "Stop",
            "PreModelRequest",
            "PostModelRequest",
            "PostCompact",
            "SessionEnd",
            "SubagentStart",
            "Interrupt",
        ):
            (codex_dir / "config.toml").write_text(
                "[[hooks.Stop]]\n"
                "[[hooks.Stop.hooks]]\n"
                'type = "command"\n'
                f"command = {json.dumps(tpk_stop_cmd)}\n"
                f"[[hooks.{bad_ev}]]\n"
                f"[[hooks.{bad_ev}.hooks]]\n"
                'type = "command"\n'
                'commandWindows = "echo win"\n',
                encoding="utf-8",
            )
            toml_bad_replies = app_server_rpc(
                binary,
                ["-c", "features.hooks=true"],
                [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                env=disposable_homes.env,
                cwd=disposable_homes.workspace,
            )
            assert toml_bad_replies[2]["result"]["data"][0]["hooks"] == [], (
                f"Expected real Codex to reject malformed TOML sibling under {bad_ev}"
            )
            toml_bad_plan = adapter.launch_plan(
                LaunchRequest(
                    proxy_url=srv.base_url,
                    launch_id=f"mod15-toml-bad-{bad_ev.lower()}",
                    cwd=disposable_homes.workspace,
                    user_argv=("exec", "hi"),
                    user_env=env,
                    headless=False,
                    require_guard=False,
                    tokenpak_home=disposable_homes.tokenpak_home,
                )
            )
            assert "hooks.Stop=" in " ".join(toml_bad_plan.argv_additions), (
                f"Adapter failed to fall back on malformed TOML sibling under {bad_ev}"
            )
        (codex_dir / "config.toml").write_text("", encoding="utf-8")

        # Codex R5-B5 live matcher-hash parity: omitted, "", "*", " ", and "Bash" match
        # live `codex app-server hooks/list` currentHash on BOTH matcher-capable (PreToolUse)
        # and non-matcher (Stop) events!
        from tokenpak.harnesses.codex import _codex_hook_declaration_hash

        for ev_name, m_cases in (
            ("PreToolUse", (None, "", "*", " ", "Bash")),
            ("Stop", (None, "", "*")),
        ):
            seen_hashes: set[str] = set()
            for m_val in m_cases:
                grp: dict[str, object] = {"hooks": [{"type": "command", "command": "echo test"}]}
                if m_val is not None:
                    grp["matcher"] = m_val
                hooks_path.write_text(json.dumps({"hooks": {ev_name: [grp]}}), encoding="utf-8")
                m_rep = app_server_rpc(
                    binary,
                    ["-c", "features.hooks=true"],
                    [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                    env=disposable_homes.env,
                    cwd=disposable_homes.workspace,
                )
                live_h = m_rep[2]["result"]["data"][0]["hooks"][0]["currentHash"]
                calc_h = _codex_hook_declaration_hash(ev_name, "echo test", matcher=m_val)
                assert calc_h == live_h, (
                    f"Matcher hash mismatch for {ev_name} matcher={m_val!r}: "
                    f"calc={calc_h} live={live_h}"
                )
                seen_hashes.add(live_h)
            if ev_name == "PreToolUse":
                assert len(seen_hashes) == len(m_cases)
            else:
                assert len(seen_hashes) == 1

        # Codex R7-N2 & R7-N3 live proof:
        # (a) Omitted `hooks` key in `MatcherGroup` (`[[hooks.Interrupt]]\nmatcher = "*"`)
        #     loads cleanly in live Codex AND adapter reuses sibling Stop hook!
        # (b) `additionalContextLimit = 500` is discarded in `Stop` hash and retained in
        #     `SessionStart` hash identically to live `codex app-server hooks/list`!
        hooks_path.unlink(missing_ok=True)
        (codex_dir / "config.toml").write_text(
            '[[hooks.Interrupt]]\nmatcher = "*"\n'
            "[[hooks.Stop]]\n[[hooks.Stop.hooks]]\n"
            f'type = "command"\ncommand = {json.dumps(tpk_stop_cmd)}\n',
            encoding="utf-8",
        )
        n2_rep = app_server_rpc(
            binary,
            ["-c", "features.hooks=true"],
            [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
            env=disposable_homes.env,
            cwd=disposable_homes.workspace,
        )
        assert len(n2_rep[2]["result"]["data"][0]["hooks"]) == 1
        n2_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url=srv.base_url,
                launch_id="mod15-r7-omitted-hooks",
                cwd=disposable_homes.workspace,
                user_argv=("exec", "hi"),
                user_env=env,
                headless=False,
                require_guard=False,
                tokenpak_home=disposable_homes.tokenpak_home,
            )
        )
        assert "hooks.Stop=" not in " ".join(n2_plan.argv_additions)
        (codex_dir / "config.toml").write_text("", encoding="utf-8")

        for ev_lim in ("Stop", "SessionStart"):
            hooks_path.write_text(
                json.dumps(
                    {
                        "hooks": {
                            ev_lim: [
                                {
                                    "hooks": [
                                        {
                                            "type": "command",
                                            "command": "echo ok",
                                            "additionalContextLimit": 500,
                                        }
                                    ]
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            lim_rep = app_server_rpc(
                binary,
                ["-c", "features.hooks=true"],
                [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                env=disposable_homes.env,
                cwd=disposable_homes.workspace,
            )
            live_lim_h = lim_rep[2]["result"]["data"][0]["hooks"][0]["currentHash"]
            calc_lim_h = _codex_hook_declaration_hash(
                ev_lim, "echo ok", additional_context_limit=500
            )
            assert calc_lim_h == live_lim_h, (
                f"additionalContextLimit hash mismatch on {ev_lim}: {calc_lim_h} != {live_lim_h}"
            )

        # Codex R4-B1 live proof: post-merge AND post-uninstall mixed-platform hooks.json
        # with an unrelated sibling hook loads cleanly through live `codex app-server hooks/list`!
        mixed_sibling = {"type": "command", "command": "echo unrelated-user-sibling"}
        mixed_handler = {
            "type": "command",
            "command": "/old/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop",
            "commandWindows": r"C:\tools\team-hook.cmd",
        }
        pure_tpk_handler = {
            "type": "command",
            "command": r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh",
        }
        mixed_doc = {
            "hooks": {"Stop": [{"hooks": [mixed_sibling, pure_tpk_handler, mixed_handler]}]}
        }
        for only_broken in (False, True):
            merged_doc = codex_hooks_mod._merge_hooks(
                mixed_doc, codex_hooks_mod.generate_hooks_json(), only_broken=only_broken
            )
            hooks_path.write_text(json.dumps(merged_doc, indent=2) + "\n", encoding="utf-8")
            m_replies = app_server_rpc(
                binary,
                ["-c", "features.hooks=true"],
                [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                env=disposable_homes.env,
                cwd=disposable_homes.workspace,
            )
            loaded_cmds = [h.get("command") for h in m_replies[2]["result"]["data"][0]["hooks"]]
            assert "echo unrelated-user-sibling" in loaded_cmds, (
                f"Post-merge (only_broken={only_broken}) broke sibling hook in Codex: {m_replies}"
            )
        hooks_path.write_text(json.dumps(mixed_doc, indent=2) + "\n", encoding="utf-8")
        codex_uninstall_mod.clean_hooks_json(hooks_path)
        u_replies = app_server_rpc(
            binary,
            ["-c", "features.hooks=true"],
            [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
            env=disposable_homes.env,
            cwd=disposable_homes.workspace,
        )
        u_loaded_cmds = [h.get("command") for h in u_replies[2]["result"]["data"][0]["hooks"]]
        assert "echo unrelated-user-sibling" in u_loaded_cmds, (
            f"Post-uninstall broke unrelated sibling hook in real Codex: {u_replies}"
        )

        # 4. On Windows, verify real codex-cli 0.180.0 PowerShell executable-quoting behavior
        #    with REAL venvs in directories containing spaces, apostrophes (O'Neil), and `$`:
        #    - Leading double-quoted / single-quoted exe without `&` FAILS in PowerShell.
        #    - `format_windows_hook_executable()` (`& '...'` with `''` escape) FIRES for ALL
        #      three (spaces, O'Neil, `$foo`), whereas `& "..."` fails for `$foo`.
        #    - Unquoted exe + single-quoted `'SessionStart'` arg FIRES in PowerShell.
        if is_windows:
            from tokenpak._codex_hook_cmd import format_windows_hook_executable

            space_venv = disposable_homes.workspace / "dir with space" / "venv"
            oneil_venv = disposable_homes.workspace / "O'Neil" / "venv"
            curly_oneil_venv = disposable_homes.workspace / "O\u2019Neil" / "venv"
            dollar_venv = disposable_homes.workspace / "dir $foo" / "venv"
            for vdir in (space_venv, oneil_venv, curly_oneil_venv, dollar_venv):
                subprocess.run(
                    [sys.executable, "-m", "venv", "--without-pip", str(vdir)],
                    check=True,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
            space_py = space_venv / "Scripts" / "python.exe"
            oneil_py = oneil_venv / "Scripts" / "python.exe"
            curly_oneil_py = curly_oneil_venv / "Scripts" / "python.exe"
            dollar_py = dollar_venv / "Scripts" / "python.exe"

            for label, cmd_str, should_fire in (
                ("sq_exe_no_amp", f"'{sys.executable}' {helper}", False),
                ("dbl_exe_no_amp_space", f'"{space_py}" {helper}', False),
                (
                    "ps_amp_sq_space",
                    f"{format_windows_hook_executable(str(space_py))} {helper}",
                    True,
                ),
                ("unquoted_oneil_exe", f"{oneil_py} {helper}", False),
                ("dbl_exe_no_amp_oneil", f'"{oneil_py}" {helper}', False),
                (
                    "ps_amp_sq_oneil",
                    f"{format_windows_hook_executable(str(oneil_py))} {helper}",
                    True,
                ),
                ("ps_amp_sq_curly_unescaped", f"& '{curly_oneil_py}' {helper}", False),
                (
                    "ps_amp_sq_curly_escaped",
                    f"{format_windows_hook_executable(str(curly_oneil_py))} {helper}",
                    True,
                ),
                ("ps_amp_dbl_dollar", f'& "{dollar_py}" {helper}', False),
                (
                    "ps_amp_sq_dollar",
                    f"{format_windows_hook_executable(str(dollar_py))} {helper}",
                    True,
                ),
                ("unquoted_exe_sq_arg", f"{sys.executable} {helper} 'SessionStart'", True),
            ):
                hooks_path.write_text(
                    json.dumps(
                        {
                            "hooks": {
                                "SessionStart": [
                                    {"hooks": [{"type": "command", "command": cmd_str}]}
                                ]
                            }
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                sh_replies = app_server_rpc(
                    binary,
                    ["-c", "features.hooks=true"],
                    [{"jsonrpc": "2.0", "id": 2, "method": "hooks/list", "params": {}}],
                    env=disposable_homes.env,
                    cwd=disposable_homes.workspace,
                )
                sh_entry = sh_replies[2]["result"]["data"][0]["hooks"][0]
                (codex_dir / "config.toml").write_text(
                    f"[hooks.state.{json.dumps(sh_entry['key'])}]\n"
                    "enabled = true\n"
                    f"trusted_hash = {json.dumps(sh_entry['currentHash'])}\n",
                    encoding="utf-8",
                )
                if marker.exists():
                    marker.unlink()
                sh_proc = subprocess.run(
                    [
                        binary,
                        *base_route,
                        "-c",
                        "features.hooks=true",
                        "exec",
                        "--skip-git-repo-check",
                        "hi",
                    ],
                    cwd=str(disposable_homes.workspace),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )
                assert sh_proc.returncode == 0, f"{label}: {sh_proc.stderr}"
                assert marker.exists() is should_fire, (
                    f"Windows shell probe {label!r}: expected fired={should_fire}, got {marker.exists()}"
                )
    finally:
        srv.stop()
