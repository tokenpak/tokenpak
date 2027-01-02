# SPDX-License-Identifier: Apache-2.0
"""Conformance and A1-A7 tests for the Codex CLI HarnessAdapter (PR-2.3a / D7 first slice)."""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tokenpak._cli_core import build_parser
from tokenpak.cli.commands import doctor as doctor_cmd
from tokenpak.cli.commands import integrate as integrate_cmd
from tokenpak.cli.commands import uninstall as uninstall_cmd
from tokenpak.companion.codex import hook_runner
from tokenpak.core.harness import (
    HARNESS_API_VERSION,
    EditPlanRequest,
    HarnessAdapter,
    HarnessRegistry,
    HookTrustState,
    IntegrationMode,
    LaunchPlanRefusedError,
    LaunchRequest,
    apply_edit_plan,
    materialize_launch_plan,
    revert_adapter_state,
    validate_launch_plan,
)
from tokenpak.harnesses import get_default_registry
from tokenpak.harnesses.builtins import build_builtin_adapters, register_builtin_harnesses
from tokenpak.harnesses.codex import (
    _HOOK_SPECS,
    CodexHarnessAdapter,
    _codex_hook_declaration_hash,
    build_repaired_hooks_json,
    codex_hook_command,
    find_stale_windows_bash_hooks,
    repair_stale_windows_hooks,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


def _use_windows_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Make ``sys.executable`` an interpreter path as Windows has it, and return the path.

    A Windows command with the interpreter of a Linux or macOS computer (``/home/...``) is no
    command that Windows can start, and the product says so. Such a computer gets a file with
    the name ``C:\\...\\python.exe`` in a new current folder, so that the path also exists.
    Read the real ``sys.executable`` for the POSIX commands before this call.
    """
    if os.name == "nt":
        return sys.executable
    executable = r"C:\Python\Scripts\python.exe"
    folder = tmp_path / "windows_python"
    folder.mkdir()
    (folder / executable).write_text("stub", encoding="utf-8")
    monkeypatch.chdir(folder)
    monkeypatch.setattr(sys, "executable", executable)
    return executable


def _snapshot(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def _isolated_env(tmp_path: Path) -> tuple[dict[str, str], Path, Path]:
    client_home = tmp_path / "client_home"
    tpk_home = tmp_path / "tpk_home"
    client_home.mkdir(parents=True, exist_ok=True)
    tpk_home.mkdir(parents=True, exist_ok=True)
    env = {
        "HOME": str(client_home),
        "USERPROFILE": str(client_home),
        "CODEX_HOME": str(client_home / ".codex"),
        "TOKENPAK_HOME": str(tpk_home),
        "PATH": "",
    }
    return env, client_home, tpk_home


def _apply_env(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for var in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_PORT",
        "OPENAI_BASE_URL",
        "TOKENPAK_CODEX_BINARY",
    ):
        monkeypatch.delenv(var, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def _write_codex_approved_config_toml(
    codex_dir: Path,
    *,
    windows: bool | None = None,
    events: tuple[str, ...] = (
        "SessionStart",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
    ),
    enabled: bool | None = None,
    hash_override: str | None = None,
) -> Path:
    """Write Codex 0.179.0's native ``[hooks.state]`` table into ``CODEX_HOME/config.toml``."""
    is_windows = (os.name == "nt") if windows is None else windows
    src = r"C:\<session-flags>\config.toml" if is_windows else "/<session-flags>/config.toml"
    lines: list[str] = []
    for ev in events:
        event_snake, timeout_sec, status_msg = _HOOK_SPECS[ev]
        cmd = codex_hook_command(ev, windows=is_windows)
        decl_hash = hash_override or _codex_hook_declaration_hash(
            ev,
            cmd,
            timeout_sec=timeout_sec,
            status_message=status_msg,
        )
        key = f"{src}:{event_snake}:0:0"
        lines.append(f"[hooks.state.{json.dumps(key)}]")
        lines.append(f"trusted_hash = {json.dumps(decl_hash)}")
        if enabled is not None:
            lines.append(f"enabled = {'true' if enabled else 'false'}")
        lines.append("")
    config_path = codex_dir / "config.toml"
    config_path.write_text("\n".join(lines), encoding="utf-8")
    return config_path


def _extract_c_overrides(argv: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    idx = 0
    while idx < len(argv):
        if argv[idx] == "-c" and idx + 1 < len(argv):
            out.append(argv[idx + 1])
            idx += 2
        else:
            idx += 1
    return out


# ---------------------------------------------------------------------------
# D7 Registration & Protocol Conformance
# ---------------------------------------------------------------------------


def test_default_registry_registers_only_codex_in_pr23a_first_slice() -> None:
    adapters = build_builtin_adapters()
    assert [a.name for a in adapters] == ["codex"]
    codex = adapters[0]
    assert isinstance(codex, HarnessAdapter)
    assert codex.api_version == HARNESS_API_VERSION
    assert codex.profile.client_name == "codex"
    assert codex.profile.supports_per_launch is True
    assert codex.profile.supports_default_on is True
    assert codex.profile.proxy_required_for_inspect is False

    reg = get_default_registry()
    builtin_names = [e.name for e in reg.list_entries(discover=False)]
    assert builtin_names == ["codex"]


# ---------------------------------------------------------------------------
# A1: Zero Client-Home Writes on Detect / Inspect / Launch / Doctor / Uninstall Dry-Run
# ---------------------------------------------------------------------------


def test_a1_zero_client_home_writes_across_read_and_launch_flows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")
    (codex_dir / "AGENTS.md").write_text("# User Codex Rules\n", encoding="utf-8")

    before = _snapshot(client_home)
    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    adapter = reg.load("codex")

    det = adapter.detect()
    assert det.detected is True
    report = adapter.inspect()
    assert report.proxy_required is False
    assert report.requested_mode == IntegrationMode.PER_LAUNCH
    adapter.verify()
    adapter.doctor()

    req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-a1-01",
        cwd=tmp_path,
        user_argv=(),
        user_env=env,
        headless=False,
        require_guard=False,
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(req)
    validate_launch_plan(plan, request=req, tokenpak_home=tpk_home)
    with materialize_launch_plan(plan, request=req, tokenpak_home=tpk_home) as mat:
        assert mat.written_paths == ()

    # Offline CLI doctor and integrate --default status + uninstall --soft --dry-run
    parser = build_parser()
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=reg),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
    ):
        doctor_cmd.run_doctor(output_json=True)
        rc_status = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "codex", "--default", "status", "--json"])
        )
        assert rc_status == 0
        rc_uninst = uninstall_cmd.run_uninstall(soft=True, dry_run=True, output_json=True)
        assert rc_uninst == 0

    assert _snapshot(client_home) == before
    assert not (codex_dir / "hooks.state").exists()
    assert not (codex_dir / "codex.pid").exists()
    assert not (client_home / ".agents").exists()


# ---------------------------------------------------------------------------
# D2b Per-Launch Contract & OAuth-Safe Model Provider Flags
# ---------------------------------------------------------------------------


def test_codex_launch_plan_uses_oauth_safe_provider_flags_and_valid_toml(tmp_path: Path) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)
    req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-oauth-1",
        user_env=env,
        headless=False,
        require_guard=False,
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(req)
    assert plan.allowed
    assert "--no-daemon" in plan.argv_additions

    overrides = _extract_c_overrides(plan.argv_additions)
    # Every -c assignment must parse cleanly as TOML.
    parsed: dict[str, object] = {}
    for assignment in overrides:
        doc = tomllib.loads(assignment)
        parsed.update(doc)

    joined = "\n".join(overrides)
    assert 'model_provider="tokenpak"' in joined
    assert 'model_providers.tokenpak.base_url="http://127.0.0.1:8766/v1"' in joined
    assert 'model_providers.tokenpak.wire_api="responses"' in joined
    # CRITICAL: must preserve ChatGPT OAuth subscriptions (never force env_key="OPENAI_API_KEY").
    assert "model_providers.tokenpak.requires_openai_auth=true" in joined
    assert "model_providers.tokenpak.supports_websockets=false" in joined
    assert 'env_key="OPENAI_API_KEY"' not in joined
    assert "env_key" not in joined

    # All 5 lifecycle hooks declared via -c with canonical positional <Event> syntax & timeouts.
    assert "features.codex_hooks=true" in joined
    for ev, (_, timeout_sec, _status_msg) in _HOOK_SPECS.items():
        assert f"hooks.{ev}=" in joined
        assert f"timeout={timeout_sec}" in joined
        assert f"hook_runner {ev}" in joined or "hook_runner import main" in joined
        assert "--event" not in joined

    # Per-launch MCP server bound to TokenPak-home session dir.
    assert "mcp_servers.tokenpak-companion.command=" in joined
    assert "mcp_servers.tokenpak-companion.args=" in joined
    assert "mcp_servers.tokenpak-companion.env.TOKENPAK_COMPANION_SESSION_DIR=" in joined

    # Rules via SessionStart hook additionalContext; never developer_instructions or bypass flags.
    assert "developer_instructions" not in joined
    assert "--dangerously-" not in joined
    assert "--yolo" not in joined
    assert plan.env_additions["TOKENPAK_CODEX_RULES_VIA_HOOK"] == "1"
    assert plan.env_additions["TOKENPAK_CODEX_LAUNCH_MODE"] == "per_launch"
    assert plan.ephemeral_files == ()
    assert plan.missing_companion_parts == ("skills_cli_per_launch",)


def test_codex_launch_plan_respects_user_route_override_and_redacts_secret_proxy_url(
    tmp_path: Path,
) -> None:
    env, _, tpk_home = _isolated_env(tmp_path)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)

    # Explicit user model_provider override is preserved without conflicting injection.
    custom_req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-override-1",
        user_argv=("-c", 'model_provider="corp"', "exec", "hi"),
        user_env=env,
        headless=True,
        require_guard=False,
        tokenpak_home=tpk_home,
    )
    custom_plan = adapter.launch_plan(custom_req)
    assert custom_plan.allowed
    assert "--no-daemon" not in custom_plan.argv_additions
    joined_custom = " ".join(custom_plan.argv_additions)
    assert 'model_provider="tokenpak"' not in joined_custom

    # Secret-bearing proxy URL is refused and never leaks into argv or env_additions.
    for bad_url in (
        "http://user:secret-pass@127.0.0.1:8766",
        "http://127.0.0.1:8766?api_key=secret-query",
        "http://127.0.0.1:8766#secret-frag",
    ):
        for extra_argv in ((), ("-c", 'model_provider="corp"')):
            secret_req = LaunchRequest(
                proxy_url=bad_url,
                launch_id="codex-url-guard-1",
                user_argv=extra_argv,
                user_env=env,
                headless=False,
                require_guard=False,
                tokenpak_home=tpk_home,
            )
            secret_plan = adapter.launch_plan(secret_req)
            assert not secret_plan.allowed
            assert any("Proxy URL" in r for r in secret_plan.refusal_reasons)
            assert "secret-" not in " ".join(secret_plan.argv_additions)
            assert "TOKENPAK_PROXY_URL" not in secret_plan.env_additions
            assert all("secret-" not in v for v in secret_plan.env_additions.values())


def test_codex_launch_plan_refuses_remote_attachment_and_untrusted_headless_guard(
    tmp_path: Path,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)

    for bad_argv in (
        ("--remote", "wss://example.invalid/?token=CANARY"),
        ("--remote=wss://example.invalid/?token=CANARY",),
        ("--remote-agent",),
        ("--remote-control=1",),
        ("remote-control",),
    ):
        req = LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="codex-remote-1",
            user_argv=bad_argv,
            user_env=env,
            tokenpak_home=tpk_home,
        )
        plan = adapter.launch_plan(req)
        assert not plan.allowed
        assert "CANARY" not in " ".join(plan.refusal_reasons)
        with pytest.raises(LaunchPlanRefusedError, match="remote attachment"):
            materialize_launch_plan(plan, request=req, tokenpak_home=tpk_home)

    # Headless + require_guard refuses before request 1 when config.toml [hooks.state] is missing.
    hl_req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-hl-1",
        user_argv=("exec", "hello"),
        user_env=env,
        headless=True,
        require_guard=True,
        tokenpak_home=tpk_home,
    )
    hl_plan = adapter.launch_plan(hl_req)
    assert not hl_plan.allowed
    with pytest.raises(LaunchPlanRefusedError, match="/hooks"):
        materialize_launch_plan(hl_plan, request=hl_req, tokenpak_home=tpk_home)

    # Stale trusted_hash in Codex 0.179.0 config.toml [hooks.state] MUST STILL refuse.
    _write_codex_approved_config_toml(codex_dir, hash_override="sha256:STALE")
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    assert not adapter.launch_plan(hl_req).allowed

    # Once Codex 0.179.0 records exact trusted_hash for all 5 hooks in config.toml [hooks.state], allow.
    _write_codex_approved_config_toml(codex_dir)
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    assert adapter.launch_plan(hl_req).allowed

    # If any hook is disabled (enabled = false) in [hooks.state], refuse even with matching hash.
    _write_codex_approved_config_toml(codex_dir, enabled=False)
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    assert not adapter.launch_plan(hl_req).allowed


def test_codex_hook_commands_are_deterministic_and_session_start_emits_rules_via_additional_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cmd1 = codex_hook_command("SessionStart", windows=True)
    cmd2 = codex_hook_command("SessionStart", windows=True)
    assert cmd1 == cmd2
    assert cmd1.endswith(" SessionStart")

    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_COMPANION_SHOW_BANNER", "0")

    # Without TOKENPAK_CODEX_RULES_VIA_HOOK, SessionStart does not emit rules.
    monkeypatch.delenv("TOKENPAK_CODEX_RULES_VIA_HOOK", raising=False)
    rc_off = hook_runner.handle(
        "SessionStart",
        {"session_id": "sess-rules-off", "source": "startup", "cwd": str(tmp_path)},
    )
    assert rc_off == 0
    assert capsys.readouterr().out.strip() == ""

    # With TOKENPAK_CODEX_RULES_VIA_HOOK=1, SessionStart emits rules via additionalContext.
    monkeypatch.setenv("TOKENPAK_CODEX_RULES_VIA_HOOK", "1")
    rc_on = hook_runner.handle(
        "SessionStart",
        {"session_id": "sess-rules-on", "source": "startup", "cwd": str(tmp_path)},
    )
    assert rc_on == 0
    out_doc = json.loads(capsys.readouterr().out)
    assert out_doc["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "# TokenPak Companion" in out_doc["hookSpecificOutput"]["additionalContext"]

    # /clear remains quiet even with TOKENPAK_CODEX_RULES_VIA_HOOK=1.
    rc_clear = hook_runner.handle(
        "SessionStart",
        {"session_id": "sess-rules-clear", "source": "clear", "cwd": str(tmp_path)},
    )
    assert rc_clear == 0
    assert capsys.readouterr().out.strip() == ""


def test_a2_parallel_codex_launches_have_isolated_sessions_and_zero_client_writes(
    tmp_path: Path,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    before = _snapshot(client_home)

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)
    req_a = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-par-a",
        user_env=env,
        tokenpak_home=tpk_home,
    )
    req_b = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="codex-par-b",
        user_env=env,
        tokenpak_home=tpk_home,
    )
    plan_a = adapter.launch_plan(req_a)
    plan_b = adapter.launch_plan(req_b)

    assert (
        plan_a.env_additions["TOKENPAK_COMPANION_SESSION_DIR"]
        != (plan_b.env_additions["TOKENPAK_COMPANION_SESSION_DIR"])
    )
    assert any("codex-par-a" in a for a in plan_a.argv_additions)
    assert not any("codex-par-b" in a for a in plan_a.argv_additions)
    assert any("codex-par-b" in a for a in plan_b.argv_additions)
    assert not any("codex-par-a" in a for a in plan_b.argv_additions)
    assert _snapshot(client_home) == before


# ---------------------------------------------------------------------------
# A4 / #859: Stale Windows Bash Hook Detection & Explicit Repair (doctor --fix)
# ---------------------------------------------------------------------------


def test_a4_stale_windows_bash_hooks_repaired_by_doctor_fix_while_preserving_external_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    external_hook = {"type": "command", "command": r"C:\tools\codex-hook.cmd"}
    stale_stop = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
        "timeout": 15,
    }
    stale_start = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_session_start.sh",
        "timeout": 5,
    }
    original_doc = {
        "description": "User Codex hooks",
        "hooks": {
            "SessionStart": [{"hooks": [stale_start]}],
            "Stop": [{"hooks": [external_hook, stale_stop]}],
        },
    }
    hooks_path.write_text(json.dumps(original_doc, indent=2) + "\n", encoding="utf-8")
    original_bytes = hooks_path.read_bytes()

    # Read-only detection finds both stale Windows bash hooks and leaves file untouched.
    stale = find_stale_windows_bash_hooks(hooks_path, windows=True)
    assert len(stale) == 2
    assert hooks_path.read_bytes() == original_bytes

    # Pure builder keeps external codex-hook.cmd at exact index 0 and replaces only stale bash hooks.
    repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=True)
    assert err is None
    assert count == 2
    assert repaired_text is not None
    repaired_doc = json.loads(repaired_text)
    assert repaired_doc["description"] == "User Codex hooks"
    assert repaired_doc["hooks"]["Stop"][0]["hooks"][0] == external_hook
    assert repaired_doc["hooks"]["Stop"][0]["hooks"][1]["timeout"] == 15
    assert (
        "tokenpak.companion.codex.hook_runner"
        in repaired_doc["hooks"]["Stop"][0]["hooks"][1]["command"]
    )
    assert not repaired_doc["hooks"]["Stop"][0]["hooks"][1]["command"].lower().startswith("bash")
    assert hooks_path.read_bytes() == original_bytes

    # `tokenpak doctor` (without --fix) makes ZERO writes.
    reg = register_builtin_harnesses(
        HarnessRegistry(),
        env=env,
        tokenpak_home=tpk_home,
    )
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=reg),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
    ):
        doctor_cmd.run_doctor(fix=False, output_json=True)
    capsys.readouterr()
    assert hooks_path.read_bytes() == original_bytes

    # Explicit `repair_stale_windows_hooks` (wired into `tokenpak doctor --fix`) heals in place
    # and creates an exclusive timestamped backup containing the exact original bytes.
    repaired_n, target, repair_err = repair_stale_windows_hooks(codex_dir, windows=True)
    assert repair_err is None
    assert repaired_n == 2
    assert target == hooks_path
    backups = sorted(codex_dir.glob("hooks.json.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original_bytes
    after_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert after_doc["hooks"]["Stop"][0]["hooks"][0] == external_hook
    assert (
        "tokenpak.companion.codex.hook_runner"
        in after_doc["hooks"]["Stop"][0]["hooks"][1]["command"]
    )
    assert not (codex_dir / "hooks.state").exists()

    # Running doctor --fix on Windows directly invokes repair_stale_windows_hooks end-to-end.
    hooks_path.write_bytes(original_bytes)
    if os.name == "nt":
        with (
            patch("tokenpak.harnesses.get_default_registry", return_value=reg),
            patch.object(doctor_cmd, "_proxy_get", return_value=None),
        ):
            doctor_cmd.run_doctor(fix=True, output_json=True)
        payload = json.loads(capsys.readouterr().out)
        repair_checks = [c for c in payload["checks"] if c["check"] == "codex_hooks_repair"]
        assert len(repair_checks) == 1
        assert repair_checks[0]["status"] == "pass"
        healed = json.loads(hooks_path.read_text(encoding="utf-8"))
        assert healed["hooks"]["Stop"][0]["hooks"][0] == external_hook
        assert not healed["hooks"]["Stop"][0]["hooks"][1]["command"].lower().startswith("bash")


# ---------------------------------------------------------------------------
# A5 / A6 / A7: --default on -> --default off Exact-Byte Revert & P0 2d/4b Disclosure
# ---------------------------------------------------------------------------


def test_a5_a7_default_on_then_off_restores_exact_bytes_and_preserves_user_hooks_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    agents_path = codex_dir / "AGENTS.md"
    hooks_path = codex_dir / "hooks.json"

    orig_agents = b"# My Codex Rules\r\nKeep verbatim.\r\n"
    external_hook = {"type": "command", "command": r"C:\tools\codex-hook.cmd"}
    stale_hook = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    orig_hooks = (
        json.dumps({"hooks": {"Stop": [{"hooks": [external_hook, stale_hook]}]}}, indent=2) + "\n"
    ).encode("utf-8")
    agents_path.write_bytes(orig_agents)
    hooks_path.write_bytes(orig_hooks)

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    edit_plan = adapter.plan(EditPlanRequest(proxy_url="http://127.0.0.1:8766"))
    assert not edit_plan.touches_permission_tier
    assert len(edit_plan.operations) == 1
    assert any("tokenpak doctor --fix" in w for w in edit_plan.warnings)

    own_dir = tpk_home / "own"
    man_dir = tpk_home / "manifests"
    apply_res = apply_edit_plan(
        edit_plan,
        ownership_state_dir=own_dir,
        manifest_dir=man_dir,
    )
    assert [o.status for o in apply_res.outcomes] == ["applied"]
    assert agents_path.read_bytes() != orig_agents
    # Existing user-owned hooks.json is preserved untouched by --default on.
    assert hooks_path.read_bytes() == orig_hooks

    # Exact-byte revert on --default off.
    rev_res = revert_adapter_state(
        "codex",
        ownership_state_dir=own_dir,
        manifest_dir=man_dir,
    )
    assert [o.status for o in rev_res.outcomes] == ["restored_exact"]
    assert agents_path.read_bytes() == orig_agents
    assert hooks_path.read_bytes() == orig_hooks

    # End-to-end CLI roundtrip: `tokenpak integrate codex --default on` -> `--default off`.
    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    parser = build_parser()
    with patch("tokenpak.harnesses.get_default_registry", return_value=reg):
        rc_on = integrate_cmd.run_integrate(
            parser.parse_args(
                [
                    "integrate",
                    "codex",
                    "--default",
                    "on",
                    "--proxy-url",
                    "http://127.0.0.1:8766",
                    "--json",
                ]
            )
        )
        assert rc_on == 0
        on_doc = json.loads(capsys.readouterr().out)
        assert on_doc["ok"] is True
        assert agents_path.read_bytes() != orig_agents

        rc_off = integrate_cmd.run_integrate(
            parser.parse_args(["integrate", "codex", "--default", "off", "--json"])
        )
        assert rc_off == 0
        off_doc = json.loads(capsys.readouterr().out)
        assert off_doc["ok"] is True
        assert off_doc["outcomes"][0]["status"] == "restored_exact"
        assert agents_path.read_bytes() == orig_agents
        assert hooks_path.read_bytes() == orig_hooks


def test_default_off_reports_retained_codex_guidance_across_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex = client_home / ".codex"
    codex.mkdir(parents=True, exist_ok=True)
    agents = codex / "AGENTS.md"
    agents.write_bytes(b"# My rules\r\n")
    hooks = codex / "hooks.json"
    hooks.write_bytes(b'{"hooks":{"Stop":[]}}\r\n')
    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    parser = build_parser()

    def run(mode):
        args = parser.parse_args(["integrate", "codex", "--default", mode, "--json"])
        rc = integrate_cmd.run_integrate(args)
        return rc, json.loads(capsys.readouterr().out)

    with patch("tokenpak.harnesses.get_default_registry", return_value=reg):
        assert run("on")[0] == 0
        edited = agents.read_bytes().replace(b"when durable", b"never when durable")
        edited += b"\r\n## My addition\r\nKeep this.\r\n"
        assert b"<!-- tokenpak-companion:begin" in edited
        agents.write_bytes(edited)
        assert run("on")[0] == 0
        for _ in range(2):
            rc, payload = run("off")
            assert rc == 1 and payload["ok"] is False
            [item] = payload["outcomes"]
            assert item["status"] == "preserved" and Path(item["target"]) == agents
            assert "guidance may still be active" in item["detail"]
            assert agents.read_bytes() == edited
            assert hooks.read_bytes() == b'{"hooks":{"Stop":[]}}\r\n'


def test_a6_inspect_and_doctor_disclose_capabilities_cleanly_without_unconditional_warnings(
    tmp_path: Path,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text('approval_policy = "on-request"\n', encoding="utf-8")

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)
    report = adapter.inspect()
    assert report.proxy_required is False
    assert report.requested_mode == IntegrationMode.PER_LAUNCH
    assert report.permission_changes == ("approval_policy=on-request",)
    # Healthy per-launch install emits ZERO warnings and zero internal test labels.
    assert report.warnings == ()
    assert report.companion_parts_missing == ("skills_cli_per_launch",)

    verify = adapter.verify()
    assert verify.ok is True
    assert all(c.status != "warn" for c in verify.checks)
    cap_checks = [c for c in verify.checks if c.name == "codex-capabilities"]
    assert len(cap_checks) == 1
    assert cap_checks[0].status == "ok"
    assert "/hooks" in cap_checks[0].detail
    assert "skills/extraRoots/set" in cap_checks[0].detail
    # Strip internal test labels such as "P0 2d/4b" from user-facing output.
    for c in verify.checks:
        assert "P0 2d" not in c.detail and "P0 4b" not in c.detail

    # When Codex is absent completely, inspect() has zero warnings and doctor checks are skip.
    absent_env, _, absent_tpk = _isolated_env(tmp_path / "absent")
    absent_adapter = CodexHarnessAdapter(env=absent_env, tokenpak_home=absent_tpk)
    absent_report = absent_adapter.inspect()
    assert absent_report.detected is False
    assert absent_report.warnings == ()
    assert all(c.status == "skip" for c in absent_adapter.doctor())

    # End-to-end general `tokenpak doctor --json` records zero codex harness warnings (Codex P2-04).
    for test_env, test_tpk in ((env, tpk_home), (absent_env, absent_tpk)):
        reg = register_builtin_harnesses(HarnessRegistry(), env=test_env, tokenpak_home=test_tpk)
        with (
            patch("tokenpak.harnesses.get_default_registry", return_value=reg),
            patch.object(doctor_cmd, "_proxy_get", return_value=None),
        ):
            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            with redirect_stdout(buf):
                doctor_cmd.run_doctor(output_json=True)
            doc = json.loads(buf.getvalue())
            codex_checks = [
                c
                for c in doc["checks"]
                if c["check"] == "harness_codex" or c["check"].startswith("harness_codex_")
            ]
            assert codex_checks
            assert all(c["status"] == "pass" for c in codex_checks), codex_checks


def test_windows_launcher_per_launch_hooks_zero_writes_and_refusals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: False)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: calls.append((list(argv), dict(env or {}))) or 0,
    )

    before = _snapshot(client_home)

    # Normal launch emits OAuth-safe provider flags + 5 per-launch hooks + rules-via-hook, zero client writes.
    assert windows_launcher.main(["exec", "hello"]) == 0
    assert len(calls) == 1
    argv, child_env = calls[0]
    joined = " ".join(argv)
    assert "requires_openai_auth=true" in joined
    assert "supports_websockets=false" in joined
    assert 'env_key="OPENAI_API_KEY"' not in joined
    assert "features.codex_hooks=true" in joined
    for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        assert f"hooks.{ev}=" in joined
    assert child_env["TOKENPAK_CODEX_RULES_VIA_HOOK"] == "1"
    assert child_env["TOKENPAK_CODEX_LAUNCH_MODE"] == "per_launch"
    assert _snapshot(client_home) == before

    # Remote attachment flag is refused before spawning Codex.
    calls.clear()
    for remote in ("--remote-agent", "--remote=wss://example.invalid/?token=CANARY"):
        assert windows_launcher.main([remote]) == 1
        assert calls == []
        printed = capsys.readouterr().err
        assert "remote attachment" in printed.lower() and "CANARY" not in printed

    # Headless guard-required launch refuses when hooks.state is missing.
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    assert windows_launcher.main(["exec", "hello"]) == 1
    assert calls == []
    assert "/hooks" in capsys.readouterr().err
    assert _snapshot(client_home) == before


def test_preaudit_fix1_session_hook_trust_binds_per_entry_and_fails_closed(
    tmp_path: Path,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_state = codex_dir / "hooks.state"
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)

    events = (
        ("session_start", "SessionStart"),
        ("user_prompt_submit", "UserPromptSubmit"),
        ("pre_tool_use", "PreToolUse"),
        ("post_tool_use", "PostToolUse"),
        ("stop", "Stop"),
    )

    def _entry(ev_snake: str, ev_pascal: str, status: str = "trusted", cmd: str | None = None):
        return {
            "key": f"/<session-flags>/config.toml:{ev_snake}:0:0",
            "eventName": ev_pascal,
            "source": "sessionFlags",
            "trustStatus": status,
            "command": cmd if cmd is not None else codex_hook_command(ev_pascal, windows=False),
        }

    # 1. Arbitrary trusted <session-flags> entry + hook_runner string elsewhere -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [_entry(s, p, status="trusted", cmd="echo other-hook") for s, p in events],
                "unrelated_note": "tokenpak.companion.codex.hook_runner",
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 2. Fake program merely mentioning hook_runner module name -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [
                    _entry(s, p, cmd=f"echo not-tokenpak tokenpak.companion.codex.hook_runner {p}")
                    for s, p in events
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 3. Stale interpreter command (different venv/python version) -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [
                    _entry(
                        s,
                        p,
                        cmd=f"/old/venv/bin/python3.9 -m tokenpak.companion.codex.hook_runner {p}",
                    )
                    for s, p in events
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 4. Conflicting {"trusted": true, "status": "modified"} -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [
                    {
                        "key": f"/<session-flags>/config.toml:{s}:0:0",
                        "source": "sessionFlags",
                        "trusted": True,
                        "status": "modified",
                        "command": codex_hook_command(p, windows=False),
                    }
                    for s, p in events
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 5. Command-less entry with unverifiable / stale hash "sha256:STALE" -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "entries": {
                    f"/<session-flags>/config.toml:{s}:0:0": {
                        "trustStatus": "trusted",
                        "approvedHash": "sha256:STALE",
                    }
                    for s, _ in events
                }
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 6. Only 4 of 5 exact TokenPak events trusted -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps({"hooks": [_entry(s, p) for s, p in events[:4]]}),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 7. Exact command match for all 5 events -> APPROVED.
    hooks_state.write_text(
        json.dumps({"hooks": [_entry(s, p) for s, p in events]}),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # 8. Exact verified declaration hash map for all 5 events -> APPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "entries": {
                    f"/<session-flags>/config.toml:{s}:0:0": {
                        "trustStatus": "trusted",
                        "trusted_hash": _codex_hook_declaration_hash(
                            p,
                            codex_hook_command(p, windows=False),
                            timeout_sec=_HOOK_SPECS[p][1],
                            status_message=_HOOK_SPECS[p][2],
                        ),
                    }
                    for s, p in events
                }
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # 9. Malformed / deeply nested JSON (RecursionError) -> UNAPPROVED (never crashes).
    hooks_state.write_text("[" * 20000 + "]" * 20000, encoding="utf-8")
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    hooks_state.unlink()

    # 10. Real Codex 0.179.0 TOML [hooks.state] in config.toml with exact hashes -> APPROVED.
    _write_codex_approved_config_toml(codex_dir, windows=False)
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    # Missing 1 of 5 events in config.toml -> UNAPPROVED.
    _write_codex_approved_config_toml(
        codex_dir,
        windows=False,
        events=("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"),
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED


def test_preaudit_fix2_argv_parsing_respects_separator_and_option_values(tmp_path: Path) -> None:
    env, _, tpk_home = _isolated_env(tmp_path)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)

    def _plan(user_argv: tuple[str, ...]):
        return adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="codex-argv-1",
                user_argv=user_argv,
                user_env=env,
                headless=False,
                require_guard=False,
                tokenpak_home=tpk_home,
            )
        )

    # Option value matching a subcommand name (profile "exec") stays interactive -> --no-daemon emitted.
    assert "--no-daemon" in _plan(("-p", "exec")).argv_additions
    # Second positional matching a subcommand name ("resume review") stays interactive.
    assert "--no-daemon" in _plan(("resume", "review")).argv_additions
    # Subcommand or --no-daemon appearing AFTER "--" is prompt text, not CLI flags.
    assert "--no-daemon" in _plan(("--", "exec", "hello")).argv_additions
    assert "--no-daemon" in _plan(("--", "--no-daemon")).argv_additions
    # Real non-interactive subcommand after value-taking options omits --no-daemon.
    assert "--no-daemon" not in _plan(("-m", "gpt-5", "exec", "hello")).argv_additions
    # Existing --no-daemon before "--" is not duplicated.
    assert "--no-daemon" not in _plan(("--no-daemon", "hello")).argv_additions


def test_preaudit_fix3_fix4_stale_hook_matcher_precision_and_event_validation(
    tmp_path: Path,
) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    # P0-1 / P1-02: EVERY user-owned script (even mentioning tokenpak/hooks) MUST be preserved!
    user_owned_hooks = [
        {"type": "command", "command": r"bash C:\projects\tokenpak\my-custom-hook.sh"},
        {"type": "command", "command": r"bash C:\tools\tokenpak_hooks\audit.sh"},
        {"type": "command", "command": r"bash C:\Users\me\bin\tokenpak-hook-notify.sh"},
        {"type": "command", "command": r'bash "C:\My Scripts\tokenpak hook.sh"'},
        {"type": "command", "command": r"bash C:\scripts\my_tokenpak_codex_hook.sh"},
        {"type": "command", "command": r"bash C:\Users\me\.tokenpak\hooks\mine.sh"},
    ]
    genuine_stale_hook = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    malicious_event_hook = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    hooks_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [{"hooks": user_owned_hooks[1:]}],
                    "stop": [{"hooks": [user_owned_hooks[0], genuine_stale_hook]}],
                    "Stop & calc.exe": [{"hooks": [malicious_event_hook]}],
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Direct codex_hook_command rejects unknown / shell-metacharacter event names and canonicalizes valid ones.
    with pytest.raises(ValueError, match="Unknown Codex hook event"):
        codex_hook_command("Stop & calc.exe", windows=True)
    assert codex_hook_command("stop", windows=True).endswith(" Stop")

    # Detection finds ONLY the 1 genuine stale TokenPak hook under a valid event (NEVER user hooks!).
    stale = find_stale_windows_bash_hooks(hooks_path, windows=True)
    assert len(stale) == 1
    assert stale[0][1] == genuine_stale_hook["command"]

    repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=True)
    assert err is None
    assert count == 1
    assert repaired_text is not None
    repaired_doc = json.loads(repaired_text)
    # Every single user-owned hook is preserved verbatim!
    assert repaired_doc["hooks"]["SessionStart"][0]["hooks"] == user_owned_hooks[1:]
    assert repaired_doc["hooks"]["stop"][0]["hooks"][0] == user_owned_hooks[0]
    # Genuine stale hook under lowercase "stop" is repaired with canonical "Stop" argument.
    assert repaired_doc["hooks"]["stop"][0]["hooks"][1]["command"].endswith(" Stop")
    # Malicious event key is left untouched — never interpolated into a generated Python command.
    assert repaired_doc["hooks"]["Stop & calc.exe"][0]["hooks"][0] == malicious_event_hook
    assert "calc.exe" not in repaired_doc["hooks"]["stop"][0]["hooks"][1]["command"]

    # Ambiguous user hooks are reported for manual review in warnings, NEVER as legacy TokenPak hooks.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    report = adapter.inspect()
    stale_leftovers = [entry for entry in report.legacy_leftovers if "stale Windows bash" in entry]
    assert len(stale_leftovers) == 1
    assert "tokenpak doctor --fix" in stale_leftovers[0]
    assert "--default on" not in stale_leftovers[0]
    assert any("manual review" in w for w in report.warnings)

    verify_res = adapter.verify()
    stale_checks = [c for c in verify_res.checks if c.name == "codex-stale-windows-hooks"]
    assert len(stale_checks) == 1
    assert "tokenpak doctor --fix" in stale_checks[0].remediation
    assert "--default on" not in stale_checks[0].remediation


def test_preaudit_fix6_launcher_hooks_disabled_and_windows_ignore_user_config_separator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tokenpak.companion.codex import launcher as codex_launcher
    from tokenpak.companion.codex import rates_snapshot, windows_launcher
    from tokenpak.companion.statusline import launch as display

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text('model = "gpt-5"\n', encoding="utf-8")

    # Part A: launcher.py shared per-launch with hooks_enabled=False removes TOKENPAK_CODEX_RULES_VIA_HOOK.
    class _DisabledHooksCfg:
        def __init__(self, jdir: Path):
            self.journal_dir = jdir
            self.run_dir = jdir / "run"
            self.hooks_enabled = False
            self.enabled = True
            self.profile = "balanced"
            self.budget_daily_usd = 0.0

        def profile_overrides(self):
            return None

    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setenv("TOKENPAK_CODEX_RULES_VIA_HOOK", "1")
    monkeypatch.setattr(
        codex_launcher.CompanionConfig,
        "from_env",
        classmethod(lambda cls: _DisabledHooksCfg(tpk_home / "journal")),
    )
    monkeypatch.setattr(rates_snapshot, "refresh", lambda: tpk_home / "rates.json")
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(codex_launcher, "_launcher_mode_state", lambda: ("inherit", None))
    monkeypatch.setattr(codex_launcher._native_footer, "problem", lambda *a, **kw: "too old")
    monkeypatch.setattr(display, "interactive", lambda *a: False)

    seen_env: dict[str, str] = {}
    seen_argv: list[str] = []

    def _fake_run(argv, child_env, *, on_start=None):
        seen_argv[:] = list(argv)
        seen_env.update(child_env)
        return 0, codex_launcher.empty_usage()

    monkeypatch.setattr(codex_launcher, "_run_codex_process", _fake_run)
    with patch(
        "tokenpak.harnesses.codex.find_stale_windows_bash_hooks",
        return_value=[("Stop", r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh")],
    ):
        assert codex_launcher.main(["--status-surface=off", "exec", "hi"]) == 0
    launcher_err = capsys.readouterr().err
    assert "tokenpak doctor --fix" in launcher_err
    assert "--default on" not in launcher_err
    assert "TOKENPAK_CODEX_RULES_VIA_HOOK" not in seen_env
    assert not any("features.codex_hooks=" in a or a.startswith("hooks.") for a in seen_argv)

    # Part B: windows_launcher.py checks --ignore-user-config only before "--".
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    win_calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: False)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: win_calls.append((list(argv), dict(env or {}))) or 0,
    )

    # "--ignore-user-config" AFTER "--" is prompt text -> hooks remain enabled.
    assert windows_launcher.main(["exec", "--", "--ignore-user-config"]) == 0
    argv_after, env_after = win_calls[-1]
    assert "features.codex_hooks=true" in " ".join(argv_after)
    assert env_after.get("TOKENPAK_CODEX_RULES_VIA_HOOK") == "1"

    # "--ignore-user-config" BEFORE "--" disables hooks and drops TOKENPAK_CODEX_RULES_VIA_HOOK.
    assert windows_launcher.main(["exec", "--ignore-user-config", "hello"]) == 0
    argv_before, env_before = win_calls[-1]
    assert "features.codex_hooks=true" not in " ".join(argv_before)
    assert "TOKENPAK_CODEX_RULES_VIA_HOOK" not in env_before


_HARNESS_FOLDER = Path(__file__).resolve().parents[2] / "tokenpak" / "harnesses"
_HARNESS_FILES = [
    _HARNESS_FOLDER / name for name in ("__init__.py", "_common.py", "builtins.py", "codex.py")
]


def _scan_harness_files(**private: str) -> subprocess.CompletedProcess[str]:
    """Search the harness files in a separate process.

    So pytest does not load the real private list. The output has only places and kinds.
    """
    scanner = Path(__file__).resolve().parents[2] / "scripts" / "release_gate" / "private_terms.py"
    env = {k: v for k, v in os.environ.items() if not k.startswith("PRIVATE_TERMS")}
    if real := os.environ.get("PRIVATE_TERMS_SCANNER_FILE"):
        env["PRIVATE_TERMS_FILE"] = real
    return subprocess.run(
        [sys.executable, str(scanner), *map(str, _HARNESS_FILES)],
        env={**env, **private},
        capture_output=True,
        encoding="utf-8",
    )


def test_public_text_hygiene_codex_harness_files_contain_no_private_names() -> None:
    for path in _HARNESS_FILES:
        assert "v2." + "0.0" not in path.read_text(encoding="utf-8").lower(), path.name
    found = _scan_harness_files()
    assert found.returncode == 0, found.stdout + found.stderr
    if "NOT COMPLETE" in found.stdout:
        note = "NOT COMPLETE: the private term list is not available"
        warnings.warn(note, stacklevel=1)
        pytest.skip(note)


def test_public_text_hygiene_check_reads_the_list_file_of_the_caller(tmp_path, monkeypatch) -> None:
    """The test session hides this file from pytest, but the scanner still reads it."""
    terms = tmp_path / "terms"
    terms.write_text("host: CODEX\n", encoding="utf-8")
    monkeypatch.setenv("PRIVATE_TERMS_SCANNER_FILE", str(terms))
    found = _scan_harness_files()
    assert found.returncode == 1, found.stdout + found.stderr
    assert re.search(r"builtins\.py:[0-9]+: private host", found.stdout)


def test_public_text_hygiene_check_uses_the_private_list() -> None:
    # The files have the word "codex", so it stands in for a private name here.
    found = _scan_harness_files(PRIVATE_TERMS="host: CODEX")
    assert found.returncode == 1, found.stdout + found.stderr
    assert re.search(r"builtins\.py:[0-9]+: private host", found.stdout)
    assert re.search(r"\*{5}\.py:[0-9]+: private host", found.stdout)
    assert "codex" not in found.stdout.lower()


# ---------------------------------------------------------------------------
# R2 Regression Tests (Codex R1 & Claude R1 P0/P1/P2/P3)
# ---------------------------------------------------------------------------


def test_r2_require_guard_refuses_disabled_hooks_and_missing_proxy_route(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude P1-2: require_guard=True refuses when hooks are disabled or proxy route is absent."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    _write_codex_approved_config_toml(codex_dir, windows=False)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)

    # Baseline: approved + healthy proxy + hooks enabled -> allowed.
    ok_req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="guard-ok",
        user_argv=("exec", "hi"),
        user_env=env,
        headless=True,
        require_guard=True,
        tokenpak_home=tpk_home,
    )
    assert adapter.launch_plan(ok_req).allowed

    # 1. TOKENPAK_COMPANION_HOOKS=0 -> REFUSED.
    hooks_off = {**env, "TOKENPAK_COMPANION_HOOKS": "0"}
    assert not adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-hooks-off",
            user_argv=("exec", "hi"),
            user_env=hooks_off,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    ).allowed

    # 2. TOKENPAK_COMPANION_ENABLED=0 -> REFUSED.
    comp_off = {**env, "TOKENPAK_COMPANION_ENABLED": "0"}
    assert not adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-comp-off",
            user_argv=("exec", "hi"),
            user_env=comp_off,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    ).allowed

    # 3. --ignore-user-config -> REFUSED.
    assert not adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-ignore-cfg",
            user_argv=("exec", "--ignore-user-config", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    ).allowed

    # 4. Missing/unhealthy proxy (proxy_url="") -> REFUSED.
    assert not adapter.launch_plan(
        LaunchRequest(
            proxy_url="",
            launch_id="guard-no-proxy",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    ).allowed

    # 5. User custom model_provider -> REFUSED under require_guard.
    assert not adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-custom-route",
            user_argv=("-cmodel_provider=openai", "exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    ).allowed

    # Windows launcher parity: TOKENPAK_COMPANION_HOOKS=0 & require_guard=1 refused.
    _apply_env(monkeypatch, env)
    _write_codex_approved_config_toml(codex_dir, windows=True)
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: False)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: calls.append((list(argv), dict(env or {}))) or 0,
    )

    # Codex P2-01 / Claude P1-3: TOKENPAK_COMPANION_HOOKS=0 disables hooks on Windows!
    monkeypatch.setenv("TOKENPAK_COMPANION_HOOKS", "0")
    assert windows_launcher.main(["exec", "hello"]) == 0
    assert "features.codex_hooks=true" not in " ".join(calls[-1][0])
    assert "TOKENPAK_CODEX_RULES_VIA_HOOK" not in calls[-1][1]

    # With TOKENPAK_CODEX_REQUIRE_GUARD=1 + TOKENPAK_COMPANION_HOOKS=0 -> refused!
    calls.clear()
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    assert windows_launcher.main(["exec", "hello"]) == 1
    assert calls == []


@pytest.mark.parametrize(
    "published",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(os.name == "nt", reason="Linux and macOS got bash hooks"),
        ),
    ],
)
def test_r2_reconciles_existing_global_tokenpak_hooks_without_duplicate_execution(
    tmp_path: Path, published: bool
) -> None:
    """Codex P1-03 & Claude P2-3: upgrade from valid global hooks.json avoids duplicate hooks & rules."""
    from tokenpak._codex_hook_cmd import assess_hook_startability
    from tokenpak.companion.codex import hooks as codex_hooks

    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"

    # Existing valid global TokenPak hooks for all 5 events + legacy AGENTS.md section.
    global_hooks_doc = {"hooks": {}}
    toml_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=False)
        if published:  # what the versions up to 1.38 wrote
            cmd = str(codex_hooks._TOKENPAK_HOOK_EVENTS[ev]["hooks"][0]["command"])
            assert cmd.startswith("bash ")
        entry: dict[str, object] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        global_hooks_doc["hooks"][ev] = [{"hooks": [entry]}]
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        toml_lines.append(f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(h)}\n")
    hooks_json.write_text(json.dumps(global_hooks_doc, indent=2) + "\n", encoding="utf-8")
    (codex_dir / "config.toml").write_text("\n".join(toml_lines), encoding="utf-8")
    (codex_dir / "AGENTS.md").write_text(
        "# TokenPak Companion\nExisting rules.\n", encoding="utf-8"
    )

    if published:
        env["PATH"] = os.environ["PATH"]  # for bash
    env["TOKENPAK_COMPANION_PYTHON"] = sys.executable  # as each launcher sets it
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    assert "POSIX bash" not in " ".join(adapter.inspect().warnings)

    req = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="upgrade-reconcile",
        user_argv=("exec", "hi"),
        user_env=env,
        headless=True,
        require_guard=True,
        tokenpak_home=tpk_home,
    )
    plan = adapter.launch_plan(req)
    assert plan.allowed
    joined = " ".join(plan.argv_additions)
    # Zero duplicate -c hooks.<Event> overrides emitted when valid global hooks already cover them!
    for ev in _HOOK_SPECS:
        assert f"hooks.{ev}=" not in joined
    # Rules not duplicated via SessionStart hook when AGENTS.md already has TokenPak rules.
    assert "TOKENPAK_CODEX_RULES_VIA_HOOK" not in plan.env_additions
    assert "TOKENPAK_CODEX_RULES_VIA_HOOK" in plan.env_removals
    # A hook with its own variables, such as another budget, does not replace the launch's hook.
    for ev in _HOOK_SPECS:
        cmd = global_hooks_doc["hooks"][ev][0]["hooks"][0]["command"]
        for prefix, expected in (
            ("", "verified"),
            ("TOKENPAK_COMPANION_BUDGET=10 ", "indeterminate"),
        ):
            state = assess_hook_startability(
                prefix + cmd,
                windows=False,
                env=env,
                require_current_python=True,
                expected_event=ev,
            )
            assert state[0] == expected
    if published:  # The same hooks with the Python of another installation prove nothing.
        other = {**env, "TOKENPAK_COMPANION_PYTHON": "/opt/other/bin/python3"}
        adapter = CodexHarnessAdapter(env=other, tokenpak_home=tpk_home, windows=False)
        plan = adapter.launch_plan(
            dataclasses.replace(req, user_env=other, headless=False, require_guard=False)
        )
        assert all(f"hooks.{ev}=" in " ".join(plan.argv_additions) for ev in _HOOK_SPECS)
        # Nor does a hook that names its own Python, which can be gone.
        for prefix in ("TOKENPAK_COMPANION_PYTHON=/opt/gone/bin/python3 ", "HOME=/tmp "):
            state = assess_hook_startability(
                prefix + cmd,
                windows=False,
                env=env,
                require_current_python=True,
                expected_event=ev,
            )
            assert state[0] == "indeterminate"
        assert (
            assess_hook_startability(
                cmd, windows=False, env=env, require_current_python=True, expected_event=ev
            )[0]
            == "verified"
        )


def test_r2_default_on_accurate_routing_and_no_false_legacy_agents_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P2-03 & Claude P2-5/P2-6: --default on wording is accurate and ## heading is not legacy."""
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    edit_plan = adapter.plan(EditPlanRequest(proxy_url="http://127.0.0.1:8766"))
    apply_edit_plan(edit_plan)

    report = adapter.inspect()
    assert report.requested_mode == IntegrationMode.DEFAULT_ON
    assert "AGENTS.md" in report.actual_routing
    assert "per launch" in report.actual_routing
    assert report.legacy_leftovers == ()
    assert report.warnings == ()


def test_r2_unicode_run_id_and_single_route_parser_and_windows_url_secret_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex P2-06, Accounting, Claude P2-1/P2-4/P2-7/P3 regressions."""
    from tokenpak.companion.codex import launcher as codex_launcher
    from tokenpak.companion.codex import rates_snapshot, windows_launcher
    from tokenpak.companion.statusline import launch as display

    # 1. Unicode run IDs fold cleanly to ASCII-safe launch IDs without LaunchPlanViolationError.
    assert codex_launcher._safe_launch_id("résumé", "fallback-1") == "resume"
    assert codex_launcher._safe_launch_id("runé", "fallback-1") == "rune"
    assert codex_launcher._safe_launch_id("日本語", "fallback-1") == "fallback-1"

    # 2. Single model-route parser handles compact -cmodel_provider=... and stops at "--".
    assert codex_launcher._has_model_route_override(["-cmodel_provider=openai", "exec", "hi"])
    assert not codex_launcher._has_model_route_override(["exec", "--", "-c", "model_provider=x"])

    # 3. _with_tokenpak_proxy_route refuses secret-bearing proxy URLs.
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://user:secret@127.0.0.1:8766")
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    out_args, routed = codex_launcher._with_tokenpak_proxy_route(["exec", "hi"])
    assert routed is False
    assert "secret" not in " ".join(out_args)

    # 4. Windows launcher: rejects secret-bearing proxy URL, checks --no-daemon before "--",
    #    derives TOKENPAK_FORECAST_ROUTING from effective route, and registers MCP on clean home.
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    win_calls: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: False)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: win_calls.append((list(argv), dict(env or {}))) or 0,
    )

    # Secret URL refused before calling client.
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://user:secret@127.0.0.1:8766")
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert win_calls == []

    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    # Custom compact -cmodel_provider=openai -> TOKENPAK_FORECAST_ROUTING=unknown (not "proxy"!).
    assert windows_launcher.main(["-cmodel_provider=openai", "exec", "--", "--no-daemon"]) == 0
    argv_custom, env_custom = win_calls[-1]
    assert env_custom["TOKENPAK_FORECAST_ROUTING"] == "unknown"
    assert 'model_provider="tokenpak_local"' not in " ".join(argv_custom)
    # "--no-daemon" appeared AFTER "--", so launcher still passes "--no-daemon" before "--".
    sep_idx = argv_custom.index("--")
    assert "--no-daemon" in argv_custom[:sep_idx]
    # Clean home (registered=False) still emits full per-launch MCP command, args, and env!
    joined_custom = " ".join(argv_custom)
    assert "mcp_servers.tokenpak-companion.command=" in joined_custom
    assert "mcp_servers.tokenpak-companion.args=" in joined_custom
    assert "mcp_servers.tokenpak-companion.env.TOKENPAK_COMPANION_SESSION_DIR=" in joined_custom

    # 5. End-to-end launcher.py with Unicode --run-id "résumé" succeeds and writes receipt.
    class _OkCfg:
        def __init__(self, jdir: Path):
            self.journal_dir = jdir
            self.run_dir = jdir / "run"
            self.hooks_enabled = True
            self.enabled = True
            self.profile = "balanced"
            self.budget_daily_usd = 0.0

        def profile_overrides(self):
            return None

    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    receipt_file = tmp_path / "receipt.json"
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(
        codex_launcher.CompanionConfig,
        "from_env",
        classmethod(lambda cls: _OkCfg(tpk_home / "journal")),
    )
    monkeypatch.setattr(rates_snapshot, "refresh", lambda: tpk_home / "rates.json")
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(codex_launcher, "_launcher_mode_state", lambda: ("inherit", None))
    monkeypatch.setattr(codex_launcher._native_footer, "problem", lambda *a, **kw: "too old")
    monkeypatch.setattr(display, "interactive", lambda *a: False)
    monkeypatch.setattr(
        codex_launcher,
        "_run_codex_process",
        lambda argv, child_env, *, on_start=None: (0, codex_launcher.empty_usage()),
    )
    rc = codex_launcher.main(
        ["--status-surface=off", "-cmodel_provider=openai", "exec", "hi"],
        receipt_out=str(receipt_file),
        run_id="résumé",
    )
    assert rc == 0
    receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert receipt["run_id"] == "résumé"
    assert receipt["tokenpak_setup"]["traffic_routing"] == "client_default"


def test_mod15_windows_session_dir_alias_and_packaged_cli_usage_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MOD-15 gaps closed: Windows launcher & MCP env pass TOKENPAK_SESSION_DIR alias,
    and packaged commands.json advertises integrate --default and doctor --fix."""
    from importlib import resources

    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import _iter_config_overrides

    # 1. Packaged commands.json advertises --default on|off|status and doctor --fix.
    raw = json.loads(
        resources.files("tokenpak.core.registry")
        .joinpath("commands.json")
        .read_text(encoding="utf-8")
    )
    by_cmd = {item["command"]: item for item in raw["commands"]}
    assert "--default on|off|status" in by_cmd["integrate"]["usage"]
    assert "--allow-shared-writes" in by_cmd["integrate"]["usage"]
    assert "--fix" in by_cmd["doctor"]["usage"]
    assert "--json" in by_cmd["doctor"]["usage"]

    # 2. Windows launcher child env and MCP -c overrides both include TOKENPAK_SESSION_DIR.
    env, _client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    captured: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: False)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: captured.append((list(argv), dict(env or {}))) or 0,
    )
    assert windows_launcher.main(["exec", "hi"]) == 0
    argv, child_env = captured[-1]
    session_dir = child_env["TOKENPAK_COMPANION_SESSION_DIR"]
    assert session_dir
    assert Path(session_dir).is_dir()
    assert child_env["TOKENPAK_SESSION_DIR"] == session_dir
    overrides = dict(_iter_config_overrides(argv))
    assert (
        json.loads(overrides["mcp_servers.tokenpak-companion.env.TOKENPAK_COMPANION_SESSION_DIR"])
        == session_dir
    )
    assert (
        json.loads(overrides["mcp_servers.tokenpak-companion.env.TOKENPAK_SESSION_DIR"])
        == session_dir
    )


def test_mod15_session_start_additional_context_preservation_revocation_and_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """SessionStart preserves pre-existing additionalContext alongside TokenPak rules,
    omits rules on revocation while preserving context, stays silent when disabled,
    and enforces over-budget denial on UserPromptSubmit and PreToolUse."""
    from tokenpak.companion.budget import gate

    env, _client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    session_dir = tpk_home / "session"
    session_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(session_dir))
    monkeypatch.setenv("TOKENPAK_COMPANION_SHOW_BANNER", "0")

    preexisting = "PREEXISTING_PAK_CONTEXT: pak-alpha | 2 milestones"
    monkeypatch.setattr(
        hook_runner._active_refs,
        "hook_answer",
        lambda payload: {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": preexisting,
            }
        },
    )

    # 1. Opted in: TokenPak rules AND pre-existing additionalContext both preserved.
    monkeypatch.setenv("TOKENPAK_CODEX_RULES_VIA_HOOK", "1")
    rc = hook_runner.handle(
        "SessionStart", {"session_id": "sess-mod15", "cwd": str(tmp_path), "source": "compact"}
    )
    assert rc == 0
    out_on = json.loads(capsys.readouterr().out)
    ctx_on = out_on["hookSpecificOutput"]["additionalContext"]
    assert "# TokenPak Companion" in ctx_on
    assert preexisting in ctx_on

    # 2. Revoked (TOKENPAK_CODEX_RULES_VIA_HOOK unset): rules omitted, pre-existing context preserved.
    monkeypatch.delenv("TOKENPAK_CODEX_RULES_VIA_HOOK", raising=False)
    rc_rev = hook_runner.handle(
        "SessionStart", {"session_id": "sess-mod15", "cwd": str(tmp_path), "source": "compact"}
    )
    assert rc_rev == 0
    out_rev = json.loads(capsys.readouterr().out)
    ctx_rev = out_rev["hookSpecificOutput"]["additionalContext"]
    assert "# TokenPak Companion" not in ctx_rev
    assert ctx_rev == preexisting

    # 3. Disabled (TOKENPAK_COMPANION_ENABLED=0): completely silent.
    monkeypatch.setenv("TOKENPAK_CODEX_RULES_VIA_HOOK", "1")
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "0")
    assert (
        hook_runner.handle(
            "SessionStart", {"session_id": "sess-mod15", "cwd": str(tmp_path), "source": "startup"}
        )
        == 0
    )
    assert capsys.readouterr().out == ""
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "1")

    # 4. Over-budget denial: UserPromptSubmit emits block (exit 2), PreToolUse emits deny (exit 2).
    monkeypatch.setattr(gate, "daily_budget", lambda: (1.0, ""))
    monkeypatch.setattr(gate, "spent_today", lambda: 2.5)

    rc_prompt = hook_runner.handle(
        "UserPromptSubmit",
        {"session_id": "sess-mod15", "cwd": str(tmp_path), "prompt": "hi"},
    )
    assert rc_prompt == 2
    out_prompt = json.loads(capsys.readouterr().out)
    assert out_prompt["hookSpecificOutput"]["decision"] == "block"

    rc_tool = hook_runner.handle(
        "PreToolUse",
        {"session_id": "sess-mod15", "cwd": str(tmp_path), "tool_name": "Read", "tool_input": {}},
    )
    assert rc_tool == 2
    out_tool = json.loads(capsys.readouterr().out)
    assert out_tool["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_cpv05_user_h2_heading_after_managed_block_survives_default_on_refresh_and_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CPV-05: user level-two heading right after managed companion block survives
    --default on, refresh, and --default off byte-for-byte."""
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    agents = codex_dir / "AGENTS.md"

    user_before = "# Project Rules\n\nKeep tests deterministic.\n"
    user_after_h2 = "\n## My Team Rules\n\n- Never skip verification.\n"
    agents.write_bytes(user_before.encode("utf-8"))

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    # 1. Clean --default on -> refresh -> --default off roundtrip preserves user_before byte-for-byte.
    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    after_first = agents.read_bytes()
    assert b"<!-- tokenpak-companion:begin" in after_first
    assert after_first.startswith(user_before.encode("utf-8"))

    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    assert agents.read_bytes() == after_first

    rev_clean = revert_adapter_state("codex")
    assert rev_clean.outcomes[0].status == "restored_exact"
    assert agents.read_bytes() == user_before.encode("utf-8")

    # 2. Pre-existing user ## heading right after managed block (with CRLF and LF) survives
    #    --default on refresh and clean_agents_md / rollback without corrupting user text.
    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    with_h2 = agents.read_bytes() + user_after_h2.encode("utf-8")
    agents.write_bytes(with_h2)
    # Refresh via apply_edit_plan preserves the user's ## heading byte-for-byte.
    apply_edit_plan(adapter.plan(EditPlanRequest("http://127.0.0.1:8766")))
    refreshed = agents.read_bytes()
    assert refreshed.startswith(user_before.encode("utf-8"))
    assert refreshed.endswith(user_after_h2.encode("utf-8"))
    assert refreshed == with_h2

    # Rollback removes only the unchanged section. All lines of the user stay.
    rev_edited = revert_adapter_state("codex")
    assert rev_edited.outcomes[0].status == "section_removed"
    assert agents.read_bytes() == (user_before + "\n" + user_after_h2).encode("utf-8")


# ---------------------------------------------------------------------------
# DR-2 Round 1 Blocker & Hardening Regressions (Claude B1-B2, Codex B1-B4, NB2/8/12/15)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("is_windows", [False, True], ids=["posix", "windows"])
def test_dr2_claude_b1_broken_global_tokenpak_hook_not_reused_and_repaired_by_doctor_fix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_windows: bool,
) -> None:
    """Claude B1: a global TokenPak hook pointing at a missing interpreter / dead venv
    must NEVER suppress per-launch hook declaration or satisfy headless require_guard trust;
    doctor --fix repairs it cleanly on both POSIX and Windows."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"

    dead_py = (
        str(tmp_path / "deleted-venv" / "Scripts" / "python.exe")
        if is_windows
        else "/nonexistent/deleted-venv/bin/python3"
    )
    dead_hooks_doc: dict[str, object] = {"hooks": {}}
    toml_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        dead_cmd = f'"{dead_py}" -X utf8 -P -m tokenpak.companion.codex.hook_runner {ev}'
        entry: dict[str, object] = {"type": "command", "command": dead_cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        dead_hooks_doc["hooks"][ev] = [{"hooks": [entry]}]  # type: ignore[index]
        # Even if the user previously approved the dead global hook hash in config.toml,
        # it CANNOT satisfy headless require_guard!
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        h = _codex_hook_declaration_hash(
            ev, dead_cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        toml_lines.append(f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(h)}\n")
    hooks_json.write_text(json.dumps(dead_hooks_doc, indent=2) + "\n", encoding="utf-8")
    (codex_dir / "config.toml").write_text("\n".join(toml_lines), encoding="utf-8")

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=is_windows)
    # 1. Dead global hook is NOT trusted for headless guard-required launches.
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    req_guard = LaunchRequest(
        proxy_url="http://127.0.0.1:8766",
        launch_id="dead-venv-guard",
        user_argv=("exec", "hi"),
        user_env=env,
        headless=True,
        require_guard=True,
        tokenpak_home=tpk_home,
    )
    plan_guard = adapter.launch_plan(req_guard)
    assert plan_guard.allowed is False
    # 2. All 5 working per-launch hooks MUST be declared instead of reusing dead global hooks.
    joined = " ".join(plan_guard.argv_additions)
    for ev in _HOOK_SPECS:
        assert f"hooks.{ev}=" in joined, f"Expected per-launch fallback for broken global {ev}"

    # 3. On Windows launcher too, broken global hooks must trigger per-launch declaration.
    if is_windows:
        binary = tmp_path / "codex.exe"
        binary.write_text("stub", encoding="utf-8")
        monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
        monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
        monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

        class _Health:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self, *a):
                return json.dumps({"status": "ok", "version": "test"}).encode()

        captured: list[list[str]] = []
        monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
        monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
        monkeypatch.setattr(
            windows_launcher,
            "_run_codex",
            lambda argv, env=None, **kw: captured.append(list(argv)) or 0,
        )
        assert windows_launcher.main(["exec", "hi"]) == 0
        win_joined = " ".join(captured[-1])
        for ev in _HOOK_SPECS:
            assert f"hooks.{ev}=" in win_joined

    # 4. doctor --fix repair helper repairs dead-interpreter hooks on BOTH platforms.
    repaired_n, target, err = repair_stale_windows_hooks(codex_dir, windows=is_windows)
    assert err is None
    assert repaired_n == len(_HOOK_SPECS)
    assert target == hooks_json
    healed_doc = json.loads(hooks_json.read_text(encoding="utf-8"))
    for ev in _HOOK_SPECS:
        assert dead_py not in healed_doc["hooks"][ev][0]["hooks"][0]["command"]
        assert (
            "tokenpak.companion.codex.hook_runner"
            in healed_doc["hooks"][ev][0]["hooks"][0]["command"]
        )


@pytest.mark.parametrize(
    "bypass_argv,expected_hint",
    [
        (["-c", "features.codex_hooks=false", "exec", "hi"], "features.codex_hooks"),
        (["-c", "features.codex_hooks=0", "exec", "hi"], "features.codex_hooks"),
        (["--config=features.codex_hooks=false", "exec", "hi"], "features.codex_hooks"),
        (["-cfeatures.codex_hooks=false", "exec", "hi"], "features.codex_hooks"),
        (["-c=features.codex_hooks=false", "exec", "hi"], "features.codex_hooks"),
        (["-c", " features . codex_hooks = false ", "exec", "hi"], "codex_hooks"),
        (["-c", "features.hooks=false", "exec", "hi"], "features.hooks"),
        (["-c", "features={codex_hooks=false}", "exec", "hi"], "features"),
        (["--disable", "codex_hooks", "exec", "hi"], "disable"),
        (["--disable=codex_hooks", "exec", "hi"], "disable"),
        (["--disable", "hooks", "exec", "hi"], "disable"),
        (["exec", "-c", "features.codex_hooks=false", "hi"], "features.codex_hooks"),
        (["exec", "-c", "features.hooks=false", "hi"], "features.hooks"),
        (["exec", "--disable", "codex_hooks", "hi"], "disable"),
        (["exec", "--disable=hooks", "hi"], "disable"),
        (["-c", "hooks={}", "exec", "hi"], "hooks"),
        (
            ["-c", 'hooks.PreToolUse=[{hooks=[{type="command",command="true"}]}]', "exec", "hi"],
            "hooks",
        ),
        (["-c", "hooks.pre_tool_use=[]", "exec", "hi"], "hooks"),
        (["-c", "hooks.UserPromptSubmit=[]", "exec", "hi"], "hooks"),
        (["-c", "hooks.CustomNonStandardEvent=[]", "exec", "hi"], "hooks"),
        (
            [
                "-c",
                'hooks.state."C:\\<session-flags>\\config.toml:pre_tool_use:0:0".enabled=false',
                "exec",
                "hi",
            ],
            "hooks",
        ),
        (["-c", "hooks.state={}", "exec", "hi"], "hooks"),
    ],
)
def test_dr2_claude_b2_require_guard_refuses_hook_disabling_user_argv_on_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bypass_argv: list[str],
    expected_hint: str,
) -> None:
    """Claude B2 + NB5 + Codex N1: under TOKENPAK_CODEX_REQUIRE_GUARD, user argv that
    disables codex_hooks/hooks or overrides any hooks.* key MUST be refused with an
    explicit guard reason in BOTH shared adapter and Windows launcher, while an identical
    approved baseline without bypass flags succeeds and spawns the child once."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    # Pre-seed APPROVED [hooks.state] for both POSIX and Windows session-flag keys so the ONLY
    # thing blocking the launch is the argv guard check.
    toml_lines: list[str] = []
    for is_win, src in (
        (False, "/<session-flags>/config.toml"),
        (True, r"C:\<session-flags>\config.toml"),
    ):
        for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
            cmd = codex_hook_command(ev, windows=is_win)
            h = _codex_hook_declaration_hash(
                ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
            )
            key = f"{src}:{ev_snake}:0:0"
            toml_lines.append(
                f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(h)}\nenabled = true\n"
            )
    (codex_dir / "config.toml").write_text("\n".join(toml_lines), encoding="utf-8")

    # 1. Shared adapter (used by launcher.py): positive baseline succeeds, bypass refuses.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    baseline_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-argv-baseline",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert baseline_plan.allowed is True

    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-argv-bypass",
            user_argv=tuple(bypass_argv),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert plan.allowed is False, f"Adapter failed to refuse {bypass_argv!r}"
    assert any(expected_hint in r.lower() for r in plan.refusal_reasons), plan.refusal_reasons

    # 2. Windows launcher: positive baseline succeeds (spawns once), bypass refuses with reason.
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: spawned.append(list(argv)) or 0,
    )
    capsys.readouterr()
    assert windows_launcher.main(["exec", "hi"]) == 0
    assert len(spawned) == 1
    spawned.clear()

    capsys.readouterr()
    assert windows_launcher.main(list(bypass_argv)) == 1
    err_out = capsys.readouterr().err.lower()
    assert spawned == [], f"Windows launcher spawned child despite {bypass_argv!r}"
    assert "spend guard is required" in err_out and expected_hint in err_out, err_out

    # 3. Same tokens AFTER `--` (prompt text) must NOT be falsely refused.
    after_sep_tokens = [tok for tok in bypass_argv if tok not in ("exec", "hi")]
    safe_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="guard-argv-after-sep",
            user_argv=("exec", "--", *after_sep_tokens),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert safe_plan.allowed is True


@pytest.mark.parametrize(
    "case_name,env_patch,user_argv",
    [
        ("companion_disabled", {"TOKENPAK_COMPANION_ENABLED": "0"}, ["exec", "hi"]),
        ("mcp_disabled", {"TOKENPAK_COMPANION_MCP": "0"}, ["exec", "hi"]),
        ("ignore_user_config", {}, ["--ignore-user-config", "exec", "hi"]),
    ],
)
def test_dr2_codex_b1_shared_launcher_gates_mcp_options_in_final_argv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case_name: str,
    env_patch: dict[str, str],
    user_argv: list[str],
) -> None:
    """Codex B1 + N2: shared launcher must spawn child exactly once and emit ZERO
    mcp_servers.tokenpak-companion.* overrides in the final child argv when companion is
    disabled, MCP is disabled, or --ignore-user-config."""
    from tokenpak.companion.codex import launcher as codex_launcher
    from tokenpak.companion.codex import rates_snapshot
    from tokenpak.companion.statusline import launch as display

    env, client_home, tpk_home = _isolated_env(tmp_path)
    env.update(env_patch)
    _apply_env(monkeypatch, env)
    (client_home / ".codex").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setattr(rates_snapshot, "refresh", lambda: tpk_home / "rates.json")
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: True)
    monkeypatch.setattr(codex_launcher, "_launcher_mode_state", lambda: ("inherit", None))
    monkeypatch.setattr(codex_launcher._native_footer, "problem", lambda *a, **kw: "too old")
    monkeypatch.setattr(display, "interactive", lambda *a: False)

    calls: list[list[str]] = []
    monkeypatch.setattr(
        codex_launcher,
        "_run_codex_process",
        lambda argv, child_env, *, on_start=None: (
            calls.append(list(argv)) or 0,
            codex_launcher.empty_usage(),
        ),
    )
    assert codex_launcher.main(["--status-surface=off", *user_argv]) == 0
    assert len(calls) == 1, f"{case_name}: expected mocked child launch == 1, got {len(calls)}"
    seen_argv = calls[0]
    assert not any("mcp_servers.tokenpak-companion" in tok for tok in seen_argv), (
        f"{case_name}: unexpected MCP override in final argv: {seen_argv}"
    )


def test_dr2_codex_b2_b3_b4_surgical_byte_preserving_repair_ownership_and_concurrent_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex B2/B3/B4 + Claude NB6:
    - B2: user-owned bash commands referencing tokenpak/companion/codex source dir are NOT
      classified as TokenPak hooks, stay untouched, and are flagged for manual review.
    - B3: repair replaces ONLY exact JSON command-string spans, preserving BOM, CRLF,
      4-space indentation, non-ASCII UTF-8 characters, and untouched user escape sequences,
      while rejecting duplicate JSON keys.
    - B4 + NB6: repair refuses symlinks and aborts cleanly via before_replace snapshot check
      if an external editor saves concurrently."""
    from tokenpak.core import atomic_config_io

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    # B2: user bash commands mentioning tokenpak/companion/codex must NEVER be replaced!
    user_ref_bash_1 = r'bash -c "cat C:/src/tokenpak/companion/codex/hooks.py && echo ok"'
    user_ref_bash_2 = r"bash C:\scripts\audit.sh C:\src\tokenpak\companion\codex"
    user_ref_bash_3 = r"bash C:\src\tokenpak\companion\codex\custom_team_wrapper.sh"
    user_ref_bash_4 = r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh && C:\tools\notify.cmd"
    genuine_stale = r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh"

    # B3: UTF-8 BOM + CRLF + 4-space indent + non-ASCII literal + explicit \u00e9 escape.
    raw_content = (
        "\ufeff{\r\n"
        '    "description": "Team café \\u00e9 🚀",\r\n'
        '    "hooks": {\r\n'
        '        "Stop": [\r\n'
        "            {\r\n"
        '                "hooks": [\r\n'
        f'                    {{"type": "command", "command": {json.dumps(user_ref_bash_1)}}},\r\n'
        f'                    {{"type": "command", "command": {json.dumps(user_ref_bash_2)}}},\r\n'
        f'                    {{"type": "command", "command": {json.dumps(user_ref_bash_3)}}},\r\n'
        f'                    {{"type": "command", "command": {json.dumps(user_ref_bash_4)}}},\r\n'
        f'                    {{"type": "command", "command": {json.dumps(genuine_stale)}, "timeout": 15}}\r\n'
        "                ]\r\n"
        "            }\r\n"
        "        ]\r\n"
        "    }\r\n"
        "}\r\n"
    ).encode("utf-8")
    hooks_path.write_bytes(raw_content)

    # B2: only the 1 exact historical TokenPak bash hook is detected as stale.
    stale = find_stale_windows_bash_hooks(hooks_path, windows=True)
    assert stale == [("Stop", genuine_stale)]

    # Ambiguous user commands referencing tokenpak/companion/codex are reported for manual review.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    report = adapter.inspect()
    assert any("ambiguous" in w.lower() and "4" in w for w in report.warnings)

    # B3: surgical byte-preserving repair keeps BOM, CRLF, 4-space indent, café, \u00e9, 🚀!
    repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=True)
    assert err is None
    assert count == 1
    assert repaired_text is not None
    expected_cmd = json.dumps(codex_hook_command("Stop", windows=True), ensure_ascii=False)
    expected_bytes = raw_content.replace(
        json.dumps(genuine_stale).encode("utf-8"),
        expected_cmd.encode("utf-8"),
    )
    assert repaired_text.encode("utf-8") == expected_bytes
    assert repaired_text.startswith("\ufeff")
    assert "\r\n" in repaired_text
    assert '    "description": "Team café \\u00e9 🚀",\r\n' in repaired_text

    # B3: duplicate keys MUST be rejected fail-closed.
    dup_path = codex_dir / "dup_hooks.json"
    dup_path.write_text(
        '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"bash C:\\\\v\\\\tokenpak\\\\companion\\\\codex\\\\hooks_stop.sh"}]}],"Stop":[]}}',
        encoding="utf-8",
    )
    dup_repaired, dup_count, dup_err = build_repaired_hooks_json(dup_path, windows=True)
    assert dup_repaired is None
    assert dup_count == 0
    assert dup_err is not None and "duplicate" in dup_err.lower()

    # B4: concurrent external save during repair aborts cleanly without overwriting external edit!
    external_edit = raw_content.replace(b"Team caf", b"External Editor caf")
    real_atomic_write_bytes = atomic_config_io.atomic_write_bytes

    def _race_write(target: Path, data: bytes, **kwargs):
        # Simulate external editor saving right before before_replace/os.replace fires.
        target.write_bytes(external_edit)
        return real_atomic_write_bytes(target, data, **kwargs)

    monkeypatch.setattr("tokenpak.harnesses.codex.atomic_write_bytes", _race_write)
    raced_n, _, raced_err = repair_stale_windows_hooks(codex_dir, windows=True)
    assert raced_n == 0
    assert raced_err is not None and "concurrently" in raced_err.lower()
    assert hooks_path.read_bytes() == external_edit

    # B4 + NB6: symlinked hooks.json is refused fail-closed without writing.
    monkeypatch.setattr(
        "tokenpak.harnesses.codex._is_symlink_or_junction",
        lambda p: Path(p) == hooks_path,
    )
    sym_n, _, sym_err = repair_stale_windows_hooks(codex_dir, windows=True)
    assert sym_n == 0
    assert sym_err is not None and "symlink" in sym_err.lower()
    assert "manually" in sym_err.lower()
    assert hooks_path.read_bytes() == external_edit


def test_dr2_hardening_env_on_parity_launch_id_validation_empty_env_and_uninstall_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Claude NB2/NB8/NB9/NB10/NB11/NB15 & Codex N3/N4/N6:
    - NB2/N3: 'on' parsed identically for TOKENPAK_CODEX_REQUIRE_GUARD and
      TOKENPAK_COMPANION_ENABLED (verified with BOTH unapproved refusal AND approved launch!).
    - NB9: unrecognized REQUIRE_GUARD values ('enabled', 'y', '2') fail closed; permission
      bypass env stays strictly on {1, true, yes} (not 'on').
    - NB8/NB10/NB11: adapter rejects invalid launch_id ('../escape', 'CON', 'COM0', 'LPT0',
      'bad.'), LaunchRequest.user_env defaults to None, and explicit user_env={} stays empty.
    - NB15/N4/N6: _print_receipt() rendered output distinguishes guidance from routing."""
    from tokenpak.cli.commands import uninstall as uninstall_cmd
    from tokenpak.companion.codex import launcher as codex_launcher
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.core.harness import LaunchPlanViolationError

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    # NB8/NB11: invalid launch_id rejected directly inside adapter.launch_plan().
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    for bad_id in ("../escape", "CON", "con.txt", "NUL", "COM0", "LPT0", "trailing.", ""):
        with pytest.raises((ValueError, LaunchPlanViolationError)):
            adapter.launch_plan(
                LaunchRequest(
                    proxy_url="http://127.0.0.1:8766",
                    launch_id=bad_id,
                    user_env=env,
                    tokenpak_home=tpk_home,
                )
            )

    # NB10: LaunchRequest.user_env defaults to None so adapter falls back to adapter._env.
    default_req = LaunchRequest(proxy_url="http://127.0.0.1:8766", launch_id="default-env-check")
    assert default_req.user_env is None
    disabled_adapter = CodexHarnessAdapter(
        env={**env, "TOKENPAK_COMPANION_ENABLED": "0"},
        tokenpak_home=tpk_home,
        windows=False,
    )
    plan_from_adapter_env = disabled_adapter.launch_plan(default_req)
    assert "features.codex_hooks=true" not in " ".join(plan_from_adapter_env.argv_additions)

    # NB8: deliberately empty user_env={} does NOT fall back to os.environ.
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "0")
    adapter_no_env = CodexHarnessAdapter(tokenpak_home=tpk_home, windows=False)
    plan_empty = adapter_no_env.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="empty-env-check",
            user_env={},
            tokenpak_home=tpk_home,
        )
    )
    assert "features.codex_hooks=true" in " ".join(plan_empty.argv_additions)

    # NB9: permission-bypass env does NOT accept 'on'.
    assert (
        codex_launcher._bypass_env_enabled({"TOKENPAK_CODEX_BYPASS_APPROVALS_AND_SANDBOX": "on"})
        is False
    )
    assert (
        codex_launcher._bypass_env_enabled({"TOKENPAK_CODEX_BYPASS_APPROVALS_AND_SANDBOX": "1"})
        is True
    )

    # NB9: unrecognized REQUIRE_GUARD values fail closed on both adapter and Windows launcher.
    for typo_val in ("enabled", "y", "2"):
        bad_guard_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="bad-guard-env",
                user_argv=("exec", "hi"),
                user_env={**env, "TOKENPAK_CODEX_REQUIRE_GUARD": typo_val},
                headless=True,
                require_guard=False,
                tokenpak_home=tpk_home,
            )
        )
        assert bad_guard_plan.allowed is False
        assert any("unrecognized" in r.lower() for r in bad_guard_plan.refusal_reasons)

    # NB2 + N3: TOKENPAK_COMPANION_ENABLED=on and TOKENPAK_CODEX_REQUIRE_GUARD=on on Windows:
    # 1) Unapproved headless launch refused; 2) Approved launch succeeds with companion hooks!
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", "on")
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "on")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: spawned.append(list(argv)) or 0,
    )
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []

    # Now approve session hooks in config.toml and verify BOTH "on" flags succeed and emit hooks!
    _write_codex_approved_config_toml(codex_dir, windows=True)
    assert windows_launcher.main(["exec", "hi"]) == 0
    assert len(spawned) == 1
    assert "features.codex_hooks=true" in " ".join(spawned[0])
    assert "features.hooks=true" in " ".join(spawned[0])

    # Unrecognized REQUIRE_GUARD typo on Windows launcher also fails closed!
    spawned.clear()
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "enabled")
    capsys.readouterr()
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []
    assert "unrecognized" in capsys.readouterr().err.lower()

    # NB15 / N4 / N6: capture rendered _print_receipt() stdout instead of searching source text.
    capsys.readouterr()
    receipt = uninstall_cmd.Receipt(
        soft=True,
        hard=False,
        dry_run=False,
        keep_data=True,
        home=str(tpk_home),
        lines=[{"op": "codex", "outcome": uninstall_cmd._OUTCOME_NOOP, "detail": ""}],
        retained=[],
        errors=0,
    )
    uninstall_cmd._print_receipt(receipt)
    rendered = capsys.readouterr().out
    assert "(or: tokenpak integrate codex --default on)" not in rendered
    assert "optional global guidance: tokenpak integrate codex --default on" in rendered.lower()

    # NB12: importing tokenpak.companion.codex.hooks must NOT pull in tokenpak.harnesses.codex.
    import subprocess

    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, tokenpak.companion.codex.hooks; "
            "assert 'tokenpak.harnesses.codex' not in sys.modules, 'heavy harness import leaked'",
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert probe.returncode == 0, probe.stderr


# ---------------------------------------------------------------------------
# DR-2 Round 2 Blockers & Hardening Regression Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "profile_argv,config_files,expected_hint",
    [
        # Pure-argv profile bypasses (older Codex precedence & general key structure)
        (
            ["-c", "profiles.tp.features.codex_hooks=false", "-p", "tp", "exec", "hi"],
            {},
            "profiles.tp.features.codex_hooks",
        ),
        (
            ["-c", "profiles.tp.features.hooks=false", "-p", "tp", "exec", "hi"],
            {},
            "profiles.tp.features.hooks",
        ),
        (
            ["-c", 'profiles.tp.features={model="gpt-5"}', "-p", "tp", "exec", "hi"],
            {},
            "profiles.tp.features",
        ),
        (
            ["-c", "profiles.tp={features={codex_hooks=false}}", "-p", "tp", "exec", "hi"],
            {},
            "profiles.tp",
        ),
        (
            ["-c", "profiles={tp={hooks={}}}", "exec", "hi"],
            {},
            "profiles",
        ),
        # Unverified profile selections (all CLI spellings)
        (["-p", "tp", "exec", "hi"], {}, "profile"),
        (["-ptp", "exec", "hi"], {}, "profile"),
        (["-p=tp", "exec", "hi"], {}, "profile"),
        (["--profile", "tp", "exec", "hi"], {}, "profile"),
        (["--profile=tp", "exec", "hi"], {}, "profile"),
        (["-c", 'profile="tp"', "exec", "hi"], {}, "profile"),
        # Codex 0.180.0+ <profile>.config.toml disabling hooks
        (
            ["-p", "tp", "exec", "hi"],
            {"tp.config.toml": "[features]\nhooks = false\n"},
            "tp.config.toml",
        ),
        (
            ["exec", "-p", "tp", "hi"],
            {"tp.config.toml": "[features]\ncodex_hooks = false\n"},
            "tp.config.toml",
        ),
        # Legacy config.toml default profile with NO argv profile flag at all
        (
            ["exec", "hi"],
            {"__append_config__": '\nprofile = "x"\n[profiles.x.features]\ncodex_hooks = false\n'},
            "profiles.x.features",
        ),
    ],
)
def test_dr2_r2_claude_b1_profile_and_config_guard_refusal_on_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    profile_argv: list[str],
    config_files: dict[str, str],
    expected_hint: str,
) -> None:
    """Claude B-1: profile-scoped features/hooks bypasses (argv profiles.*, -p/-pX/--profile,
    -c profile=, <profile>.config.toml, and config.toml default profile) MUST be refused
    under TOKENPAK_CODEX_REQUIRE_GUARD on BOTH shared adapter and Windows launcher."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)

    toml_lines: list[str] = []
    for is_win, src in (
        (False, "/<session-flags>/config.toml"),
        (True, r"C:\<session-flags>\config.toml"),
    ):
        for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
            cmd = codex_hook_command(ev, windows=is_win)
            h = _codex_hook_declaration_hash(
                ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
            )
            key = f"{src}:{ev_snake}:0:0"
            toml_lines.append(
                f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(h)}\nenabled = true\n"
            )
    root_toml = "\n".join(toml_lines)
    if "__append_config__" in config_files:
        root_toml = config_files["__append_config__"] + "\n" + root_toml
    (codex_dir / "config.toml").write_text(root_toml, encoding="utf-8")
    for fname, body in config_files.items():
        if fname != "__append_config__":
            (codex_dir / fname).write_text(body, encoding="utf-8")

    # 1. Shared adapter MUST refuse with specific hint.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    if "__append_config__" in config_files:
        # inspect() also surfaces default-profile hook disablement as a warning.
        assert any("profiles.x.features" in w for w in adapter.inspect().warnings)
    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="profile-guard-bypass",
            user_argv=tuple(profile_argv),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert plan.allowed is False, f"Adapter allowed profile bypass {profile_argv!r}"
    assert any(expected_hint in r.lower() for r in plan.refusal_reasons), plan.refusal_reasons

    # 2. Windows launcher MUST refuse with specific reason and spawn 0 children.
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: spawned.append(list(argv)) or 0,
    )
    capsys.readouterr()
    assert windows_launcher.main(list(profile_argv)) == 1
    assert spawned == []
    err_out = capsys.readouterr().err.lower()
    assert expected_hint in err_out, err_out

    # 3. Positive control: a profile config that EXPLICITLY enables hooks=true IS allowed.
    if "__append_config__" not in config_files:
        (codex_dir / "safe.config.toml").write_text("[features]\nhooks = true\n", encoding="utf-8")
        safe_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="profile-guard-safe",
                user_argv=("-p", "safe", "exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert safe_plan.allowed is True, safe_plan.refusal_reasons
        assert windows_launcher.main(["-p", "safe", "exec", "hi"]) == 0
        assert len(spawned) == 1


def test_dr2_r2_codex_b1_strict_ownership_enumerated_bash_python_allowlist_and_single_quotes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex B1 + Claude NB4:
    - Arbitrary hooks_<name>.sh (hooks_team_audit.sh) is NOT classified as TokenPak-owned.
    - Non-Python tools referencing hook_runner.py (audit_tool, cat) are NOT owned.
    - Both are preserved untouched by repair AND hooks._merge_hooks(), and flagged for review.
    - Historical single-quoted Windows path with spaces IS recognized as owned and repaired."""
    from tokenpak._codex_hook_cmd import is_tokenpak_hook_command
    from tokenpak.companion.codex import hooks as codex_hooks

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    user_team_audit_win = r"bash C:\venv\tokenpak\companion\codex\hooks_team_audit.sh"
    user_team_audit_posix = "bash /opt/venv/tokenpak/companion/codex/hooks_team_audit.sh"
    user_inspector_win = r"audit_tool C:\venv\tokenpak\companion\codex\hook_runner.py Stop"
    user_inspector_posix = "cat /opt/venv/tokenpak/companion/codex/hook_runner.py"
    legacy_single_quoted_win = "bash 'C:/Users/A B/venv/tokenpak/companion/codex/hooks_stop.sh'"

    assert is_tokenpak_hook_command(user_team_audit_win, windows=True) is False
    assert is_tokenpak_hook_command(user_team_audit_posix, windows=False) is False
    assert is_tokenpak_hook_command(user_inspector_win, windows=True) is False
    assert is_tokenpak_hook_command(user_inspector_posix, windows=False) is False
    assert is_tokenpak_hook_command(legacy_single_quoted_win, windows=True) is True

    doc = {
        "hooks": {
            "Stop": [
                {
                    "hooks": [
                        {"type": "command", "command": user_team_audit_win},
                        {"type": "command", "command": user_inspector_win},
                        {"type": "command", "command": legacy_single_quoted_win, "timeout": 15},
                    ]
                }
            ]
        }
    }
    hooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    # 1. inspect() flags both ambiguous non-owned commands for manual review.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    report = adapter.inspect()
    assert any("ambiguous" in w.lower() and "2" in w for w in report.warnings), report.warnings

    # 2. Surgical repair touches ONLY legacy_single_quoted_win, preserving the 2 user hooks verbatim.
    repaired_text, repaired_count, err = build_repaired_hooks_json(hooks_path, windows=True)
    assert err is None
    assert repaired_count == 1
    assert repaired_text is not None
    repaired_doc = json.loads(repaired_text)
    cmds = [h["command"] for h in repaired_doc["hooks"]["Stop"][0]["hooks"]]
    assert cmds[0] == user_team_audit_win
    assert cmds[1] == user_inspector_win
    assert "tokenpak.companion.codex.hook_runner" in cmds[2]

    # 3. hooks._merge_hooks() ALSO preserves both non-owned commands untouched (only_broken & full).
    new_doc = codex_hooks.generate_hooks_json()
    for only_broken in (True, False):
        merged = codex_hooks._merge_hooks(doc, new_doc, only_broken=only_broken)
        merged_cmds = [h["command"] for g in merged["hooks"]["Stop"] for h in g["hooks"]]
        assert user_team_audit_win in merged_cmds
        assert user_inspector_win in merged_cmds


def test_dr2_r2_codex_b2_verified_startability_path_relative_venv_strict_json_and_py313(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex B2 + Claude NB1/NB2/NB3:
    - Missing PATH-resolved interpreter & deleted relative venv interpreter are NOT reused;
      launch_plan falls back to per-launch declarations and doctor --fix repairs them.
    - Alternate existing Python binary & py -3 launcher are indeterminate: NOT reused
      (falls back safely to per-launch), while doctor --fix does not clobber user py -3.
    - BOM'd and duplicate-key hooks.json are rejected by reuse (matching Codex 0.180.0).
    - _is_complete_path(..., is_windows=True) works on Linux/macOS Python 3.13+."""
    from tokenpak._codex_hook_cmd import _is_complete_path, assess_hook_startability

    # Claude NB1: simulate Linux/macOS Python 3.13+ where ntpath.isabs('/tmp/...') is False.
    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.platform", "linux")
    assert _is_complete_path("/tmp/pytest/venv/python.exe", is_windows=True) is True
    assert _is_complete_path(r"C:\venv\Scripts\python.exe", is_windows=True) is True
    assert _is_complete_path(r".venv\Scripts\python.exe", is_windows=True) is False
    monkeypatch.undo()

    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    work_dir = tmp_path / "workspace"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Missing PATH-resolved interpreter (env has PATH="") -> fault, NOT reused, repaired.
    missing_path_cmd = "python3.99 -m tokenpak.companion.codex.hook_runner UserPromptSubmit"
    assert (
        assess_hook_startability(missing_path_cmd, windows=False, env=env, cwd=work_dir)[0]
        == "fault"
    )

    # 2. Deleted relative virtual-environment interpreter -> fault, NOT reused, repaired.
    rel_venv_posix = "./.venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    rel_venv_win = r".venv\Scripts\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert (
        assess_hook_startability(rel_venv_posix, windows=False, env=env, cwd=work_dir)[0] == "fault"
    )
    assert assess_hook_startability(rel_venv_win, windows=True, env=env, cwd=work_dir)[0] == "fault"

    # 3. Existing DIFFERENT executable (not sys.executable) -> indeterminate for reuse!
    from tokenpak._codex_hook_cmd import format_windows_hook_executable

    other_py = tmp_path / "other_python.exe"
    other_py.write_text("stub", encoding="utf-8")
    other_cmd = f"{format_windows_hook_executable(str(other_py))} -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(
            other_cmd, windows=True, env=env, cwd=work_dir, require_current_python=True
        )[0]
        == "indeterminate"
    )

    hooks_json = codex_dir / "hooks.json"
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "UserPromptSubmit": [
                        {"hooks": [{"type": "command", "command": missing_path_cmd}]}
                    ],
                    "PreToolUse": [{"hooks": [{"type": "command", "command": rel_venv_posix}]}],
                    "Stop": [{"hooks": [{"type": "command", "command": other_cmd}]}],
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="b2-fallback",
            cwd=work_dir,
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=False,
            tokenpak_home=tpk_home,
        )
    )
    joined = " ".join(plan.argv_additions)
    # ALL THREE unverified/faulty global hooks fall back to per-launch declarations!
    assert "hooks.UserPromptSubmit=" in joined
    assert "hooks.PreToolUse=" in joined
    assert "hooks.Stop=" in joined

    # Repair fixes the 2 fault hooks (missing PATH + deleted relative venv) and preserves other_cmd.
    repaired_text, repaired_n, err = build_repaired_hooks_json(
        hooks_json, windows=False, env=env, cwd=work_dir
    )
    assert err is None
    assert repaired_n == 2
    assert repaired_text is not None
    repaired_doc = json.loads(repaired_text)
    assert repaired_doc["hooks"]["Stop"][0]["hooks"][0]["command"] == other_cmd

    # 4. Claude NB3: BOM'd hooks.json and duplicate-key hooks.json MUST NOT suppress per-launch hooks.
    valid_cmd = codex_hook_command("Stop", windows=False)
    bom_bytes = b"\xef\xbb\xbf" + json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": valid_cmd}]}]}}
    ).encode("utf-8")
    hooks_json.write_bytes(bom_bytes)
    bom_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="nb3-bom",
            user_argv=("exec", "hi"),
            user_env=env,
            tokenpak_home=tpk_home,
        )
    )
    assert "hooks.Stop=" in " ".join(bom_plan.argv_additions)
    assert any("bom" in w.lower() for w in adapter.inspect().warnings)

    dup_text = (
        '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":'
        + json.dumps(valid_cmd)
        + '}]}],"Stop":[]}}'
    )
    hooks_json.write_text(dup_text, encoding="utf-8")
    dup_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="nb3-dup",
            user_argv=("exec", "hi"),
            user_env=env,
            tokenpak_home=tpk_home,
        )
    )
    assert "hooks.Stop=" in " ".join(dup_plan.argv_additions)
    assert any("duplicate" in w.lower() for w in adapter.inspect().warnings)


def test_dr2_r2_codex_b3_posix_doctor_fix_real_symlink_or_junction_and_windows_repair_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex B3 + Claude NB6/NB7/NB8:
    - End-to-end POSIX run_doctor(fix=True) repairs a dead venv hook via codex_hooks_repair.
    - Real OS symlink (or Windows directory junction when symlink privilege is absent) is
      refused with manual recovery instructions and zero writes.
    - windows_launcher._repair_hooks() delegates to byte-preserving repair_stale_codex_hooks."""
    import subprocess
    from unittest.mock import patch

    from tokenpak.cli.commands import doctor as doctor_cmd
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.core.harness import HarnessRegistry
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    # 1. End-to-end POSIX doctor --fix with a dead venv interpreter and non-ASCII description!
    dead_posix_cmd = "/opt/deleted-venv/bin/python -m tokenpak.companion.codex.hook_runner Stop"
    raw_posix = (
        "{\n"
        '    "description": "Café hooks",\n'
        '    "hooks": {\n'
        '        "Stop": [\n'
        '            {"hooks": [{"type": "command", "command": '
        + json.dumps(dead_posix_cmd)
        + "}]}\n"
        "        ]\n"
        "    }\n"
        "}\n"
    )
    hooks_path.write_text(raw_posix, encoding="utf-8")

    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    real_repair = repair_stale_codex_hooks

    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=reg),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
        patch(
            "tokenpak.harnesses.codex.repair_stale_codex_hooks",
            side_effect=lambda *a, **kw: real_repair(codex_dir, env=env, windows=False),
        ),
    ):
        doctor_cmd.run_doctor(fix=True, output_json=True)
    payload = json.loads(capsys.readouterr().out)
    repair_checks = [c for c in payload["checks"] if c["check"] == "codex_hooks_repair"]
    assert len(repair_checks) == 1
    assert repair_checks[0]["status"] == "pass"
    repaired_raw = hooks_path.read_text(encoding="utf-8")
    assert '    "description": "Café hooks",\n' in repaired_raw
    assert dead_posix_cmd not in repaired_raw

    # 2. Real filesystem symlink (or Windows directory junction when symlink privilege unavailable).
    real_target_dir = tmp_path / "real_dotfiles_codex"
    real_target_dir.mkdir()
    target_hooks = real_target_dir / "hooks.json"
    stale_win_raw = (
        '{"hooks":{"Stop":[{"hooks":[{"type":"command","command":'
        + json.dumps(r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh")
        + "}]}]}}\n"
    )
    target_hooks.write_text(stale_win_raw, encoding="utf-8")

    link_codex_dir = tmp_path / "linked_codex"
    try:
        os.symlink(real_target_dir, link_codex_dir, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        mk = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_codex_dir), str(real_target_dir)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert mk.returncode == 0, mk.stderr

    try:
        sym_n, _, sym_err = repair_stale_codex_hooks(link_codex_dir, env=env, windows=True)
        assert sym_n == 0
        assert sym_err is not None
        assert "symlink" in sym_err.lower() or "junction" in sym_err.lower()
        assert "manually" in sym_err.lower()
        assert target_hooks.read_text(encoding="utf-8") == stale_win_raw
    finally:
        # Remove only the link/junction, never the target contents.
        if link_codex_dir.exists() or link_codex_dir.is_symlink():
            if os.name == "nt":
                subprocess.run(
                    ["cmd", "/c", "rmdir", str(link_codex_dir)],
                    capture_output=True,
                    timeout=10,
                )
            else:
                link_codex_dir.unlink()

    # 3. Claude NB7: windows_launcher._repair_hooks() preserves unrelated bytes (BOM, CRLF, Café).
    win_raw = (
        "\ufeff{\r\n"
        '    "description": "Team café",\r\n'
        '    "hooks": {\r\n'
        '        "Stop": [{"hooks": [{"type": "command", "command": '
        + json.dumps(r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh")
        + "}]}]\r\n"
        "    }\r\n"
        "}\r\n"
    ).encode("utf-8")
    hooks_path.write_bytes(win_raw)
    windows_launcher._repair_hooks(env)
    after_win_repair = hooks_path.read_bytes()
    assert after_win_repair.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in after_win_repair
    assert '    "description": "Team café",\r\n'.encode("utf-8") in after_win_repair
    assert b"hooks_stop.sh" not in after_win_repair


# ---------------------------------------------------------------------------
# DR-2 Round 3 Blockers & Hardening Regression Tests
# ---------------------------------------------------------------------------


def test_dr2_r3_claude_b1_venv_env_identity_case_insensitive_path_and_freethreaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude R3-B1 + NB5/NB7/NB8:
    - Two venv-style bin dirs linking to the same base interpreter (and the base binary
      itself) MUST return 'indeterminate' under require_current_python=True, NOT 'verified'.
    - Windows PATH lookup works case-insensitively ('Path' key).
    - Free-threaded basenames (python3.13t, python3.14t.exe) and codex_hook_command(ev)
      are recognized as owned for every event.
    - Non-executable POSIX file is NOT verified."""
    from tokenpak._codex_hook_cmd import (
        _same_executable,
        assess_hook_startability,
        is_tokenpak_hook_command,
    )

    # 1. Environment identity: base binary + two separate venv bin dirs pointing to same inode.
    base_dir = tmp_path / "base_bin"
    venv_a_dir = tmp_path / "venv_a" / "bin"
    venv_b_dir = tmp_path / "venv_b" / "bin"
    for d in (base_dir, venv_a_dir, venv_b_dir):
        d.mkdir(parents=True, exist_ok=True)
    base_py = base_dir / "python3.12"
    base_py.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        base_py.chmod(0o755)
    venv_a_py = venv_a_dir / "python"
    venv_b_py = venv_b_dir / "python"
    for link_p in (venv_a_py, venv_b_py):
        try:
            os.symlink(base_py, link_p)
        except OSError:
            # Windows without symlink privilege: hardlink shares the exact same file identity
            # (os.path.samefile == True) across distinct venv directories!
            os.link(base_py, link_p)

    assert os.path.samefile(venv_a_py, venv_b_py)
    assert os.path.samefile(base_py, venv_b_py)
    # Different venv dirs -> NOT the same Python environment!
    assert _same_executable(str(venv_a_py), str(venv_b_py)) is False
    assert _same_executable(str(base_py), str(venv_b_py)) is False
    assert _same_executable(str(venv_b_py), str(venv_b_py)) is True

    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.executable", str(venv_b_py))
    for foreign_py in (venv_a_py, base_py):
        cmd = f'"{foreign_py}" -m tokenpak.companion.codex.hook_runner Stop'
        status, _ = assess_hook_startability(
            cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert status == "indeterminate", f"Foreign env {foreign_py} falsely verified!"

    # Same venv dir -> verified!
    own_cmd = f'"{venv_b_py}" -m tokenpak.companion.codex.hook_runner Stop'
    assert (
        assess_hook_startability(
            own_cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )[0]
        == "verified"
    )
    monkeypatch.undo()

    # 2. Windows case-insensitive 'Path' key resolves interpreter without false fault.
    py_dir = str(Path(sys.executable).parent)
    py_name = Path(sys.executable).name
    win_status, _ = assess_hook_startability(
        f"{py_name} -m tokenpak.companion.codex.hook_runner Stop",
        windows=True,
        env={"Path": py_dir},
        require_current_python=True,
        expected_event="Stop",
    )
    assert win_status == "verified"

    # 3. Free-threaded builds & self-recognition invariant across all events.
    for ft_cmd, is_win in (
        ("python3.13t -m tokenpak.companion.codex.hook_runner Stop", False),
        (r"C:\Python314\python3.14t.exe -m tokenpak.companion.codex.hook_runner Stop", True),
    ):
        assert is_tokenpak_hook_command(ft_cmd, windows=is_win) is True
    for is_win in (False, True):
        for ev in _HOOK_SPECS:
            assert is_tokenpak_hook_command(codex_hook_command(ev, windows=is_win), windows=is_win)

    # 4. Non-executable file on POSIX is not verified.
    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.platform", "linux")
    monkeypatch.setattr("tokenpak._codex_hook_cmd.os.access", lambda p, mode: False)
    non_exec_status, _ = assess_hook_startability(
        f'"{base_py}" -m tokenpak.companion.codex.hook_runner Stop',
        windows=False,
        env={"PATH": ""},
        expected_event="Stop",
    )
    assert non_exec_status == "fault"


def test_dr2_r3_claude_b2_windows_apostrophe_ownership_and_single_quoted_fault(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude R3-B2:
    - Mid-word apostrophe in Windows path (C:\\Users\\O'Neil\\...) remains owned and valid.
    - Single-quoted Windows executable ('C:\\...\\python.exe' ...) is owned AND classified
      as 'fault' (never 'verified'), falls back to per-launch hooks, and is repaired."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        hook_command_fault,
        is_tokenpak_hook_command,
    )
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    _use_windows_python(tmp_path, monkeypatch)
    # (a) Mid-word apostrophe on Windows:
    # - Unquoted `C:\Users\O'Neil\...`: owned (so uninstall/dedupe recognize it), no cmd.exe
    #   fault, and startability is 'indeterminate' (not 'verified' because live Codex 0.180.0
    #   runs hooks via PowerShell, which rejects unquoted `'`).
    # - PowerShell call-operator quoted `& '...'` / `& "..."` (or unquoted exe + double-quoted
    #   `"C:\Users\O'Neil\...\hook_runner.py"`): owned AND 'verified'!
    # - Leading double-quoted executable WITHOUT `&` (`"C:\...\python.exe" ...`): 'fault'
    #   because live Codex 0.180.0 PowerShell rejects bare leading quoted executables!
    oneil_py = tmp_path / "O'Neil" / "venv" / "Scripts" / "python.exe"
    oneil_py.parent.mkdir(parents=True, exist_ok=True)
    oneil_py.write_text("stub", encoding="utf-8")
    oneil_cmd = f"{oneil_py} -m tokenpak.companion.codex.hook_runner Stop"
    assert is_tokenpak_hook_command(oneil_cmd, windows=True) is True
    assert hook_command_fault(oneil_cmd, windows=True) is None
    assert (
        assess_hook_startability(oneil_cmd, windows=True, env={"PATH": ""}, expected_event="Stop")[
            0
        ]
        == "indeterminate"
    )
    oneil_runner = tmp_path / "O'Neil" / "tokenpak" / "companion" / "codex" / "hook_runner.py"
    oneil_runner.parent.mkdir(parents=True, exist_ok=True)
    oneil_runner.write_text("# stub\n", encoding="utf-8")
    for valid_oneil_cmd in (
        f'& "{sys.executable}" "{oneil_runner}" Stop',
        f"& '{sys.executable}' \"{oneil_runner}\" Stop",
        f'{sys.executable} "{oneil_runner}" Stop',
    ):
        assert is_tokenpak_hook_command(valid_oneil_cmd, windows=True) is True
        assert (
            assess_hook_startability(
                valid_oneil_cmd,
                windows=True,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "verified"
        ), f"Expected verified for {valid_oneil_cmd!r}"

    # (b) Leading quoted executable WITHOUT PowerShell's '&' call operator (both single-quoted
    #     AND double-quoted) fails in live Codex 0.180.0 PowerShell -> 'fault' (never 'verified')!
    for bad_exe_cmd in (
        f"'{sys.executable}' -m tokenpak.companion.codex.hook_runner Stop",
        f'"{sys.executable}" -m tokenpak.companion.codex.hook_runner Stop',
        f'"{sys.executable}" "{oneil_runner}" Stop',
    ):
        assert is_tokenpak_hook_command(bad_exe_cmd, windows=True) is True
        st_bad, rsn_bad = assess_hook_startability(
            bad_exe_cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st_bad == "fault", f"Expected fault for bare quoted Windows exe: {bad_exe_cmd!r}"
        assert rsn_bad is not None and "powershell" in rsn_bad.lower() and "&" in rsn_bad

    # (c) Single-quoted ARGUMENTS with an unquoted executable work in PowerShell (fail in cmd.exe):
    #     classified 'indeterminate' (NOT 'fault', so repair does NOT rewrite a working hook,
    #     and NOT 'verified', so global reuse falls back conservatively)!
    plain_runner = tmp_path / "pkg" / "tokenpak" / "companion" / "codex" / "hook_runner.py"
    plain_runner.parent.mkdir(parents=True, exist_ok=True)
    plain_runner.write_text("# stub\n", encoding="utf-8")
    for ev_name, sq_arg_cmd in (
        ("Stop", f"{sys.executable} -m tokenpak.companion.codex.hook_runner 'Stop'"),
        ("PreToolUse", f"{sys.executable} -m tokenpak.companion.codex.hook_runner 'PreToolUse'"),
        ("Stop", f"{sys.executable} -m 'tokenpak.companion.codex.hook_runner' Stop"),
        ("Stop", f"{sys.executable} '{plain_runner}' Stop"),
    ):
        assert is_tokenpak_hook_command(sq_arg_cmd, windows=True) is True
        assert hook_command_fault(sq_arg_cmd, windows=True) is None
        st_arg, _ = assess_hook_startability(
            sq_arg_cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=True,
            expected_event=ev_name,
        )
        assert st_arg == "indeterminate", (
            f"Expected conservative indeterminate for single-quoted arg: {sq_arg_cmd!r}"
        )

    sq_cmd = f"'{sys.executable}' -m tokenpak.companion.codex.hook_runner Stop"

    # Launch falls back to per-launch hooks AND repair_stale_codex_hooks fixes it!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"
    hooks_path.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": sq_cmd}]}]}}),
        encoding="utf-8",
    )
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="sq-fallback",
            user_argv=("exec", "hi"),
            user_env=env,
            tokenpak_home=tpk_home,
        )
    )
    assert "hooks.Stop=" in " ".join(plan.argv_additions)

    repaired_n, _, err = repair_stale_codex_hooks(codex_dir, env=env, windows=True)
    assert err is None
    assert repaired_n == 1
    healed_cmd = json.loads(hooks_path.read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0][
        "command"
    ]
    assert not healed_cmd.startswith("'")


def test_dr2_r3_claude_b3_multi_profile_precedence_quoted_keys_strict_true_and_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Claude R3-B3 + NB1/NB9/NB10:
    - Both '-p disabling -c profile=enabling' AND '-c profile=enabling -p disabling' MUST be
      refused under TOKENPAK_CODEX_REQUIRE_GUARD regardless of argv order.
    - Quoted dotted segments ('features.\"hooks\"=false', 'profiles.p.\"features\"={}') and
      TOML-invalid uppercase 'TRUE' MUST be refused.
    - Invalid profile names ('C:evil', 'p:stream', 'CON') MUST be refused.
    - Default profile refusal names config.toml (not '--profile/-p')."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    _write_codex_approved_config_toml(codex_dir, windows=False)
    # Also seed Windows session-flag approvals into config.toml so Windows launcher only tests guard!
    existing_cfg = (codex_dir / "config.toml").read_text(encoding="utf-8")
    win_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = rf"C:\<session-flags>\config.toml:{ev_snake}:0:0"
        win_lines.append(
            f"[hooks.state.{json.dumps(key)}]\ntrusted_hash = {json.dumps(h)}\nenabled = true\n"
        )
    (codex_dir / "config.toml").write_text(
        existing_cfg + "\n" + "\n".join(win_lines), encoding="utf-8"
    )
    (codex_dir / "enabling.config.toml").write_text("[features]\nhooks = true\n", encoding="utf-8")
    (codex_dir / "disabling.config.toml").write_text(
        "[features]\nhooks = false\n", encoding="utf-8"
    )

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: spawned.append(list(argv)) or 0,
    )

    for bad_argv in (
        ["-p", "disabling", "-c", 'profile="enabling"', "exec", "hi"],
        ["-c", 'profile="enabling"', "-p", "disabling", "exec", "hi"],
        ["-c", 'features."hooks"=false', "exec", "hi"],
        ["-c", 'profiles.p."features"={}', "exec", "hi"],
        ["-c", "features.codex_hooks=TRUE", "exec", "hi"],
        ["-c", "features.hooks=TRUE", "exec", "hi"],
        ["-p", "C:evil", "exec", "hi"],
        ["-p", "p:stream", "exec", "hi"],
        ["-p", "CON", "exec", "hi"],
    ):
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="r3-b3-case",
                user_argv=tuple(bad_argv),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False, f"Adapter failed to refuse {bad_argv!r}"
        capsys.readouterr()
        assert windows_launcher.main(list(bad_argv)) == 1, (
            f"Windows launcher failed on {bad_argv!r}"
        )
        assert spawned == []

    # Default profile in config.toml refusal names config.toml (NOT '--profile/-p').
    (codex_dir / "config.toml").write_text(
        'profile = "unconfigured"\n' + existing_cfg,
        encoding="utf-8",
    )
    default_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r3-b3-default-src",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert default_plan.allowed is False
    joined_reasons = " ".join(default_plan.refusal_reasons)
    assert "config.toml" in joined_reasons
    assert "remove --profile/-p" not in joined_reasons


def test_dr2_r3_codex_b1_mixed_platform_hook_ownership_repair_merge_and_uninstall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3-B1: mixed-platform handlers (user command + TokenPak commandWindows, AND
    TokenPak command + user commandWindows) MUST preserve the user-owned command across
    surgical repair, full merge, broken-only merge, and uninstall on both platforms."""
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import uninstall as codex_uninstall

    user_posix = "my-posix-audit.sh --strict"
    tpk_win_stale = r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh"
    tpk_posix_broken = "/old/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop"
    user_win = r"C:\tools\team-hook.cmd"

    # Direction A: user `command` + TokenPak `commandWindows`
    mixed_a = {"type": "command", "command": user_posix, "commandWindows": tpk_win_stale}
    # Direction B: TokenPak `command` + user `commandWindows`
    mixed_b = {"type": "command", "command": tpk_posix_broken, "commandWindows": user_win}

    doc = {"hooks": {"Stop": [{"hooks": [mixed_a, mixed_b]}]}}
    hooks_path = tmp_path / "hooks.json"
    hooks_path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    # 1. Surgical repair (Windows & POSIX): each repairs ONLY its owned field, keeping user field!
    win_repaired, win_n, win_err = build_repaired_hooks_json(hooks_path, windows=True)
    assert win_err is None and win_n == 1 and win_repaired is not None
    win_handlers = json.loads(win_repaired)["hooks"]["Stop"][0]["hooks"]
    assert win_handlers[0]["command"] == user_posix
    assert "hook_runner" in win_handlers[0]["commandWindows"]
    assert win_handlers[1] == mixed_b  # user commandWindows untouched on Windows!

    posix_repaired, posix_n, posix_err = build_repaired_hooks_json(hooks_path, windows=False)
    assert posix_err is None and posix_n == 1 and posix_repaired is not None
    posix_handlers = json.loads(posix_repaired)["hooks"]["Stop"][0]["hooks"]
    assert posix_handlers[0] == mixed_a  # user command untouched on POSIX!
    assert "hook_runner" in posix_handlers[1]["command"]
    assert posix_handlers[1]["commandWindows"] == user_win

    # 2. Full merge & broken-only merge (simulate both Windows and POSIX os.name):
    #    Codex 0.180.0 REQUIRES `command: String` on every type=='command' handler, so mixed-
    #    ownership handlers stay 100% untouched (never stripping `command` into an invalid schema!).
    new_doc = codex_hooks.generate_hooks_json()
    for sim_os in ("nt", "posix"):

        class _SimOS:
            name = sim_os

            def __getattr__(self, attr):
                return getattr(os, attr)

        monkeypatch.setattr(codex_hooks, "os", _SimOS())
        for only_broken in (False, True):
            merged = codex_hooks._merge_hooks(doc, new_doc, only_broken=only_broken)
            all_handlers = [h for g in merged["hooks"]["Stop"] for h in g["hooks"]]
            assert mixed_a in all_handlers, (
                f"mixed_a altered under os={sim_os} only_broken={only_broken}: {all_handlers}"
            )
            assert mixed_b in all_handlers, (
                f"mixed_b altered under os={sim_os} only_broken={only_broken}: {all_handlers}"
            )
            # Claude R5 Note 5: NEVER append a duplicate pure TokenPak handler when mixed
            # ownership already exists for the same event!
            assert len(all_handlers) == 2, (
                f"Unexpected duplicate handler appended for os={sim_os} only_broken={only_broken}: "
                f"{all_handlers}"
            )
            # Every command handler retains required string `command`!
            for h in all_handlers:
                if h.get("type") == "command":
                    assert isinstance(h.get("command"), str) and h["command"]

        # 3a. Uninstall on ONLY mixed handlers + unrelated sibling: file stays byte-for-byte
        #     untouched and detail surfaces explicit manual-cleanup guidance naming both fields!
        sibling_hook = {"type": "command", "command": "echo unrelated-sibling-hook"}
        u_only_mixed = tmp_path / f"uninstall_only_mixed_{sim_os}.json"
        only_mixed_raw = (
            json.dumps({"hooks": {"Stop": [{"hooks": [sibling_hook, mixed_a, mixed_b]}]}}, indent=2)
            + "\n"
        ).encode("utf-8")
        u_only_mixed.write_bytes(only_mixed_raw)
        changed_m, detail_m = codex_uninstall.clean_hooks_json(u_only_mixed)
        assert changed_m is False
        assert u_only_mixed.read_bytes() == only_mixed_raw
        assert (
            "command" in detail_m and "commandWindows" in detail_m and "manual" in detail_m.lower()
        )

        # 3b. Uninstall on pure TokenPak handler + mixed handlers + unrelated sibling:
        #     strips ONLY the pure TokenPak handler, preserves mixed + sibling valid for Codex!
        pure_tpk = {"type": "command", "command": tpk_win_stale}
        u_with_pure = tmp_path / f"uninstall_with_pure_{sim_os}.json"
        u_with_pure.write_text(
            json.dumps(
                {"hooks": {"Stop": [{"hooks": [sibling_hook, pure_tpk, mixed_a, mixed_b]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        changed_p, detail_p = codex_uninstall.clean_hooks_json(u_with_pure)
        assert changed_p is True
        assert "command" in detail_p and "commandWindows" in detail_p
        cleaned = json.loads(u_with_pure.read_text(encoding="utf-8"))
        u_handlers = [h for g in cleaned["hooks"]["Stop"] for h in g["hooks"]]
        assert u_handlers == [sibling_hook, mixed_a, mixed_b]
        for h in u_handlers:
            assert isinstance(h.get("command"), str) and h["command"]


def test_dr2_r3_codex_b2_event_arg_exact_case_and_matcher_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3-B2: global PreToolUse hooks MUST dispatch exact-case 'PreToolUse' and
    have unconditional matcher coverage; missing event, lowercase 'pre_tool_use', mismatched
    'Stop', and restrictive 'matcher' MUST NOT suppress per-launch PreToolUse."""
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    py = f'"{sys.executable}"'

    # 1. Exact-case PreToolUse with unconditional matcher -> reused (not re-declared)!
    valid_cmd = f"{py} -m tokenpak.companion.codex.hook_runner PreToolUse"
    hooks_path.write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": valid_cmd}]}]}}
        ),
        encoding="utf-8",
    )
    ok_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="b2-valid",
            user_argv=("exec", "hi"),
            user_env=env,
            tokenpak_home=tpk_home,
        )
    )
    assert "hooks.PreToolUse=" not in " ".join(ok_plan.argv_additions)

    # 2. Missing event, lowercase pre_tool_use, mismatched Stop -> NOT reused AND repairable!
    for bad_cmd in (
        f"{py} -m tokenpak.companion.codex.hook_runner",
        f"{py} -m tokenpak.companion.codex.hook_runner pre_tool_use",
        f"{py} -m tokenpak.companion.codex.hook_runner Stop",
    ):
        hooks_path.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": bad_cmd}]}]}}
            ),
            encoding="utf-8",
        )
        fb_plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="b2-bad-ev",
                user_argv=("exec", "hi"),
                user_env=env,
                tokenpak_home=tpk_home,
            )
        )
        assert "hooks.PreToolUse=" in " ".join(fb_plan.argv_additions), (
            f"Bad event command {bad_cmd!r} suppressed per-launch PreToolUse!"
        )
        repaired_text, repaired_n, err = build_repaired_hooks_json(
            hooks_path, windows=False, env=env
        )
        assert err is None and repaired_n == 1 and repaired_text is not None
        assert (
            "PreToolUse"
            in json.loads(repaired_text)["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        )

    # 3. Restrictive matcher ('Bash') -> MUST NOT suppress unconditional per-launch PreToolUse!
    hooks_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [{"type": "command", "command": valid_cmd}]}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    matcher_plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="b2-matcher",
            user_argv=("exec", "hi"),
            user_env=env,
            tokenpak_home=tpk_home,
        )
    )
    assert "hooks.PreToolUse=" in " ".join(matcher_plan.argv_additions)


def test_dr2_r3_codex_b3_inline_path_codex_cd_flags_and_posix_bash_deps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R3-B3:
    - POSIX inline PATH=... overrides are honored (working inline PATH is NOT 'fault').
    - Relative interpreter with unknown cwd=None is 'indeterminate' (never auto-rewritten).
    - Codex -C / --cd working directory is extracted for launch-time assessment.
    - Unsupported CPython flags (-3 on python3, -X bogus_opt) are 'fault' (never 'verified').
    - POSIX bash wrapper requires sibling hooks_run.sh and hook_runner.py to be 'verified'."""
    from tokenpak._codex_hook_cmd import assess_hook_startability, hook_command_fault
    from tokenpak.harnesses.codex import _extract_codex_cwd, repair_stale_codex_hooks

    # 1. POSIX inline PATH=... honored (use POSIX forward slashes + cross-platform stub).
    custom_bin = tmp_path / "custom_bin"
    custom_bin.mkdir()
    for py_stub_name in ("python3", "python3.exe"):
        py3_stub = custom_bin / py_stub_name
        py3_stub.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            py3_stub.chmod(0o755)
    inline_cmd = (
        f"PATH='{custom_bin.as_posix()}' python3 -m tokenpak.companion.codex.hook_runner Stop"
    )
    assert hook_command_fault(inline_cmd, windows=False, env={"PATH": ""}) is None
    inline_status, _ = assess_hook_startability(
        inline_cmd,
        windows=False,
        env={"PATH": ""},
        require_current_python=False,
        expected_event="Stop",
    )
    assert inline_status == "verified"

    # 2. Relative interpreter with unknown cwd=None -> 'indeterminate', NEVER auto-rewritten!
    rel_cmd = "./.venv/bin/python -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(rel_cmd, windows=False, env={"PATH": ""}, cwd=None)[0]
        == "indeterminate"
    )
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"
    original_rel_json = json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": rel_cmd}]}]}}
    )
    hooks_path.write_text(original_rel_json, encoding="utf-8")
    n_rep, _, rep_err = repair_stale_codex_hooks(codex_dir, env=env, cwd=None, windows=False)
    assert n_rep == 0 and rep_err is None
    assert hooks_path.read_text(encoding="utf-8") == original_rel_json

    # 3. Codex -C / --cd resolution.
    proj_dir = tmp_path / "my_proj"
    proj_dir.mkdir()
    assert _extract_codex_cwd(["-C", str(proj_dir), "exec", "hi"], base_cwd=tmp_path) == proj_dir
    assert _extract_codex_cwd(["exec", "--cd=my_proj", "hi"], base_cwd=tmp_path) == proj_dir
    assert _extract_codex_cwd(["exec", "--", "-C", "ignored"], base_cwd=tmp_path) == tmp_path

    # 4. Python interpreter option classification (Codex R4-B6 + Claude NB1/NB2):
    #    - Fatal options (`python3 -3`, `-X int_max_str_digits=1`, `-P` on <3.11) -> 'fault'
    #    - Valid-but-custom/site-hiding options (`-X tracemalloc=5`, `-S`, `-I`, `-s`) ->
    #      'indeterminate' (never 'verified' AND never clobbered by repair!)
    py = f'"{sys.executable}"'
    for fatal_flag_cmd in (
        f"{py} -3 -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -X int_max_str_digits=1 -m tokenpak.companion.codex.hook_runner Stop",
    ):
        st, _ = assess_hook_startability(
            fatal_flag_cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st == "fault", f"Fatal flag command {fatal_flag_cmd!r} was not rejected!"

    for indet_flag_cmd in (
        f"{py} -X tracemalloc=5 -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -X perf -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -S -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -I -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -s -m tokenpak.companion.codex.hook_runner Stop",
    ):
        st_ind, _ = assess_hook_startability(
            indet_flag_cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st_ind == "indeterminate", (
            f"Expected indeterminate for {indet_flag_cmd!r}, got {st_ind}"
        )

    # Verify repair NEVER overwrites a working `-X tracemalloc=5` hook!
    tm_cmd = f"{py} -X tracemalloc=5 -m tokenpak.companion.codex.hook_runner Stop"
    tm_json = json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": tm_cmd}]}]}})
    hooks_path.write_text(tm_json, encoding="utf-8")
    tm_rep_n, _, tm_err = repair_stale_codex_hooks(codex_dir, env=env, cwd=None, windows=False)
    assert tm_rep_n == 0 and tm_err is None
    assert hooks_path.read_text(encoding="utf-8") == tm_json

    # Simulate Python 3.10 with `-P` -> 'fault'!
    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.version_info", (3, 10, 11, "final", 0))
    p310_st, _ = assess_hook_startability(
        f"{py} -P -m tokenpak.companion.codex.hook_runner Stop",
        windows=False,
        env={"PATH": ""},
        expected_event="Stop",
    )
    assert p310_st == "fault"
    monkeypatch.undo()

    # Relative hook_runner.py script with cwd=None -> 'indeterminate' (never 'verified')!
    rel_script_cmd = f"{py} tokenpak/companion/codex/hook_runner.py Stop"
    assert (
        assess_hook_startability(
            rel_script_cmd,
            windows=False,
            env={"PATH": ""},
            cwd=None,
            require_current_python=True,
            expected_event="Stop",
        )[0]
        == "indeterminate"
    )

    # Relative PATH entry: resolved against effective cwd (NOT parent os.getcwd())!
    parent_rel_dir = tmp_path / "parent_wd"
    other_wd = tmp_path / "selected_wd"
    rel_bin = parent_rel_dir / "rel_bin"
    rel_bin.mkdir(parents=True)
    other_wd.mkdir(parents=True)
    for py_stub_name in ("python3", "python3.exe"):
        pstub = rel_bin / py_stub_name
        pstub.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            pstub.chmod(0o755)
    monkeypatch.chdir(parent_rel_dir)
    bare_py_cmd = "python3 -m tokenpak.companion.codex.hook_runner Stop"
    # cwd=None with relative PATH='rel_bin' -> 'indeterminate' (does NOT consult parent os.getcwd()!)
    assert (
        assess_hook_startability(
            bare_py_cmd, windows=False, env={"PATH": "rel_bin"}, cwd=None, expected_event="Stop"
        )[0]
        == "indeterminate"
    )
    # cwd=other_wd (where rel_bin does NOT exist) -> 'fault' (even though parent os.getcwd() has it!)
    assert (
        assess_hook_startability(
            bare_py_cmd, windows=False, env={"PATH": "rel_bin"}, cwd=other_wd, expected_event="Stop"
        )[0]
        == "fault"
    )
    # cwd=parent_rel_dir (where rel_bin DOES exist) -> 'verified' (with require_current_python=False)!
    assert (
        assess_hook_startability(
            bare_py_cmd,
            windows=False,
            env={"PATH": "rel_bin"},
            cwd=parent_rel_dir,
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "verified"
    )

    # 5. POSIX bash wrapper requires sibling hooks_run.sh AND hook_runner.py, AND returns
    #    'indeterminate' under require_current_python=True (Claude B1(c))!
    fake_pkg = tmp_path / "pkg" / "tokenpak" / "companion" / "codex"
    fake_pkg.mkdir(parents=True)
    stop_sh = fake_pkg / "hooks_stop.sh"
    stop_sh.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    bash_bin = tmp_path / "bin_bash"
    bash_bin.mkdir()
    for bash_name in ("bash", "bash.exe"):
        bash_exe = bash_bin / bash_name
        bash_exe.write_text("#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            bash_exe.chmod(0o755)
    bash_cmd = f"bash '{stop_sh.as_posix()}'"
    assert (
        assess_hook_startability(
            bash_cmd, windows=False, env={"PATH": str(bash_bin)}, expected_event="Stop"
        )[0]
        == "fault"
    )
    (fake_pkg / "hooks_run.sh").write_text("# helper\n", encoding="utf-8")
    assert (
        assess_hook_startability(
            bash_cmd, windows=False, env={"PATH": str(bash_bin)}, expected_event="Stop"
        )[0]
        == "fault"
    )
    (fake_pkg / "hook_runner.py").write_text("# runner\n", encoding="utf-8")
    # Healthy for repair/doctor (require_current_python=False), indeterminate for reuse (True)!
    assert (
        assess_hook_startability(
            bash_cmd,
            windows=False,
            env={"PATH": str(bash_bin)},
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "verified"
    )
    assert (
        assess_hook_startability(
            bash_cmd,
            windows=False,
            env={"PATH": str(bash_bin)},
            require_current_python=True,
            expected_event="Stop",
        )[0]
        == "indeterminate"
    )


def test_dr2_r3_codex_b4_strict_hooks_json_schema_and_bom_repair_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R3-B4 + nonblocking BOM warning:
    - Malformed event containers, missing handler 'type', non-string 'matcher', and
      non-u64 'timeout' (string/float/bool/negative) disqualify hooks.json from global reuse.
    - BOM-preserving repair via doctor --fix reports a 'warn' status explaining the residual BOM."""
    from unittest.mock import patch

    from tokenpak.cli.commands import doctor as doctor_cmd
    from tokenpak.core.harness import HarnessRegistry
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    valid_stop = codex_hook_command("Stop", windows=False)

    malformed_docs = [
        {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": valid_stop}]}],
                "PreToolUse": "oops",
            }
        },
        {"hooks": {"Stop": [{"hooks": [{"command": valid_stop}]}]}},
        {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": valid_stop, "timeout": "10"}]}]
            }
        },
        {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": valid_stop, "timeout": 5.5}]}]
            }
        },
        {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": valid_stop, "timeout": True}]}]
            }
        },
        {
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": valid_stop, "timeout": -1}]}]
            }
        },
        {
            "hooks": {
                "Stop": [{"matcher": 123, "hooks": [{"type": "command", "command": valid_stop}]}]
            }
        },
    ]
    for idx, bad_doc in enumerate(malformed_docs):
        hooks_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"b4-schema-{idx}",
                user_argv=("exec", "hi"),
                user_env=env,
                tokenpak_home=tpk_home,
            )
        )
        assert "hooks.Stop=" in " ".join(plan.argv_additions), (
            f"Malformed hooks.json #{idx} falsely suppressed per-launch Stop hook!"
        )
        assert adapter.inspect().warnings, (
            f"Malformed hooks.json #{idx} produced no inspect warning!"
        )

    # BOM-preserving repair surfaces residual UTF-8 BOM warning in doctor --fix.
    bom_stale = (
        "\ufeff"
        + json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
                                }
                            ]
                        }
                    ]
                }
            }
        )
    ).encode("utf-8")
    hooks_path.write_bytes(bom_stale)
    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    real_repair = repair_stale_codex_hooks
    with (
        patch("tokenpak.harnesses.get_default_registry", return_value=reg),
        patch.object(doctor_cmd, "_proxy_get", return_value=None),
        patch(
            "tokenpak.harnesses.codex.repair_stale_codex_hooks",
            side_effect=lambda *a, **kw: real_repair(codex_dir, env=env, windows=True),
        ),
    ):
        doctor_cmd.run_doctor(fix=True, output_json=True)
    payload = json.loads(capsys.readouterr().out)
    repair_checks = [c for c in payload["checks"] if c["check"] == "codex_hooks_repair"]
    assert len(repair_checks) == 1
    assert repair_checks[0]["status"] == "warn"
    assert "bom" in repair_checks[0]["message"].lower()


# ---------------------------------------------------------------------------
# DR-2 Round 4 Blockers & Hardening Regression Tests
# ---------------------------------------------------------------------------


def test_dr2_r4_codex_b2_async_hooks_rejected_from_reuse_and_guard_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R4-B2: asynchronous global TokenPak hooks ('async': true in hooks.json OR
    async = true in config.toml) MUST NEVER qualify for global reuse or guard-required
    trust verification — both CodexHarnessAdapter and windows_launcher MUST refuse
    headless guard launches (even when approved) and fall back to synchronous per-launch hooks."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"

    binary = tmp_path / "codex.exe"
    binary.write_text("stub", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CODEX_BINARY", str(binary))
    monkeypatch.setenv("TOKENPAK_PROXY_URL", "http://127.0.0.1:8766")
    monkeypatch.setenv("TOKENPAK_CODEX_REQUIRE_GUARD", "1")
    monkeypatch.setattr(windows_launcher._paths, "home", lambda: tpk_home)

    class _Health:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, *a):
            return json.dumps({"status": "ok", "version": "test"}).encode()

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "urlopen", lambda url, timeout: _Health())
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *a: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda argv, env=None, **kw: spawned.append(list(argv)) or 0,
    )

    # 1. JSON hooks.json with async: true on PreToolUse + approved async hash in config.toml.
    for is_win in (False, True):
        global_doc: dict[str, Any] = {"hooks": {}}
        toml_lines: list[str] = []
        for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
            cmd = codex_hook_command(ev, windows=is_win)
            is_async = ev == "PreToolUse"
            entry: dict[str, Any] = {
                "type": "command",
                "command": cmd,
                "timeout": timeout_sec,
                "async": is_async,
            }
            if status_msg is not None:
                entry["statusMessage"] = status_msg
            global_doc["hooks"][ev] = [{"hooks": [entry]}]
            decl_hash = _codex_hook_declaration_hash(
                ev, cmd, timeout_sec=timeout_sec, status_message=status_msg, is_async=is_async
            )
            key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
            toml_lines.append(
                f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(decl_hash)}\n"
            )
        hooks_json.write_text(json.dumps(global_doc, indent=2) + "\n", encoding="utf-8")
        (codex_dir / "config.toml").write_text("\n".join(toml_lines), encoding="utf-8")

        adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=is_win)
        assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r4-b2-json-{is_win}",
                user_argv=("exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False
        # Synchronous per-launch PreToolUse fallback IS emitted!
        assert "hooks.PreToolUse=" in " ".join(plan.argv_additions)
        if is_win:
            assert windows_launcher.main(["exec", "hi"]) == 1
            assert spawned == []

    # 2. TOML config.toml inline hooks with async = true on UserPromptSubmit!
    hooks_json.unlink()
    toml_parts: list[str] = []
    config_toml = codex_dir / "config.toml"
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        is_async = ev == "UserPromptSubmit"
        toml_parts.append(f"[[hooks.{ev}]]")
        toml_parts.append(f"[[hooks.{ev}.hooks]]")
        toml_parts.append('type = "command"')
        toml_parts.append(f"command = {json.dumps(cmd)}")
        toml_parts.append(f"timeout = {timeout_sec}")
        if is_async:
            toml_parts.append("async = true")
        if status_msg is not None:
            toml_parts.append(f"statusMessage = {json.dumps(status_msg)}")
        decl_hash = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg, is_async=is_async
        )
        key = f"{config_toml.resolve(strict=False)}:{ev_snake}:0:0"
        toml_parts.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(decl_hash)}\n"
        )
    config_toml.write_text("\n".join(toml_parts) + "\n", encoding="utf-8")

    win_adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert win_adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    toml_plan = win_adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r4-b2-toml",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert toml_plan.allowed is False
    assert "hooks.UserPromptSubmit=" in " ".join(toml_plan.argv_additions)
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []


def test_dr2_r4_codex_b3_b5_schema_parity_strict_reuse_bom_no_repair_and_invariants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R4-B3 + R4-B5 + Claude B3/NB3/NB4/NB5:
    - Bidirectional Codex 0.180.0 schema parity (rejects missing command, duplicate
      commandWindows/command_windows aliases, u64 overflow, async:null, includeWorkspaceRoots:null,
      invalid onFailure:'ignore'; accepts mcp_tool, agent, prompt, onFailure:'continue'/'block').
    - Strict reuse requires exact PascalCase event keys (never pre_tool_use/stop), respects
      Windows empty/whitespace commandWindows non-fallback, and rejects whitespace matcher ' '.
    - doctor emits codex_hooks_bom warning even when _repaired_n == 0 (including fix=False).
    - Pins CANONICAL_HOOK_EVENTS == set(hook_runner._EVENTS) and verified startability of
      codex_hook_command(ev, windows=w) for every event on both platforms."""
    from unittest.mock import patch

    from tokenpak._codex_hook_cmd import CANONICAL_HOOK_EVENTS, assess_hook_startability
    from tokenpak.cli.commands import doctor as doctor_cmd
    from tokenpak.companion.codex import hook_runner
    from tokenpak.core.harness import HarnessRegistry
    from tokenpak.harnesses.codex import _read_hooks_json_strict_for_codex

    # NB5: Pin canonical events == hook_runner._EVENTS and self-verified codex_hook_command!
    assert CANONICAL_HOOK_EVENTS == set(hook_runner._EVENTS.keys())
    for is_win in (False, True):
        for ev in _HOOK_SPECS:
            cmd = codex_hook_command(ev, windows=is_win)
            st, rsn = assess_hook_startability(
                cmd,
                windows=is_win,
                env={"PATH": ""},
                require_current_python=True,
                expected_event=ev,
            )
            assert st == "verified", f"codex_hook_command({ev}, windows={is_win}) -> {st}: {rsn}"

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"
    valid_stop_win = codex_hook_command("Stop", windows=True)
    valid_stop_posix = codex_hook_command("Stop", windows=False)

    # R4-B3: Rejected by Codex 0.180.0 -> MUST be rejected by _read_hooks_json_strict_for_codex!
    rejected_docs = [
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "commandWindows": valid_stop_win}]}]}},
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "commandWindows": valid_stop_win,
                                "command_windows": valid_stop_win,
                            }
                        ]
                    }
                ]
            }
        },
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "timeout": 18446744073709551616,
                            }
                        ]
                    }
                ]
            }
        },
        {
            "hooks": {
                "Stop": [
                    {"hooks": [{"type": "command", "command": valid_stop_posix, "async": None}]}
                ]
            }
        },
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "includeWorkspaceRoots": None,
                            }
                        ]
                    }
                ]
            }
        },
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "onFailure": "ignore",
                            }
                        ]
                    }
                ]
            }
        },
        {"hooks": {"Stop": [{"hooks": [{"type": "mcp_tool", "tool": "only_tool"}]}]}},
    ]
    for idx, bad_doc in enumerate(rejected_docs):
        hooks_path.write_text(json.dumps(bad_doc), encoding="utf-8")
        doc_out, err_out = _read_hooks_json_strict_for_codex(hooks_path)
        assert doc_out is None and err_out is not None, (
            f"Strict validator failed to reject Codex-invalid doc #{idx}: {bad_doc}"
        )

    # R4-B3: Accepted by Codex 0.180.0 -> MUST be accepted so sibling TokenPak hooks still reuse!
    accepted_docs = [
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {"type": "mcp_tool", "server": "s", "tool": "t"},
                            {"type": "agent", "prompt": "check"},
                            {"type": "prompt"},
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "onFailure": "continue",
                                "timeout": 0,
                            },
                        ]
                    }
                ]
            }
        },
        {
            "hooks": {
                "Stop": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": valid_stop_posix,
                                "onFailure": "block",
                            }
                        ]
                    }
                ]
            }
        },
    ]
    for idx, ok_doc in enumerate(accepted_docs):
        hooks_path.write_text(json.dumps(ok_doc), encoding="utf-8")
        doc_out, err_out = _read_hooks_json_strict_for_codex(hooks_path)
        assert doc_out is not None and err_out is None, (
            f"Strict validator falsely rejected Codex-valid doc #{idx}: {err_out}"
        )

    # R4-B5 + NB3: non-PascalCase enclosing event ('pre_tool_use', 'stop'), whitespace-only
    # commandWindows on Windows, and whitespace-only matcher ' ' MUST NOT suppress per-launch hooks!
    adapter_posix = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False)
    adapter_win = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    valid_ptu = codex_hook_command("PreToolUse", windows=False)

    for bad_reuse_doc, adp, expected_ev in (
        (
            {"hooks": {"pre_tool_use": [{"hooks": [{"type": "command", "command": valid_ptu}]}]}},
            adapter_posix,
            "PreToolUse",
        ),
        (
            {"hooks": {"stop": [{"hooks": [{"type": "command", "command": valid_stop_posix}]}]}},
            adapter_posix,
            "Stop",
        ),
        (
            {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": " ", "hooks": [{"type": "command", "command": valid_ptu}]}
                    ]
                }
            },
            adapter_posix,
            "PreToolUse",
        ),
        (
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": valid_stop_win,
                                    "commandWindows": "   ",
                                }
                            ]
                        }
                    ]
                }
            },
            adapter_win,
            "Stop",
        ),
    ):
        hooks_path.write_text(json.dumps(bad_reuse_doc), encoding="utf-8")
        p = adp.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id="r4-b5-reuse",
                user_argv=("exec", "hi"),
                user_env=env,
                tokenpak_home=tpk_home,
            )
        )
        assert f"hooks.{expected_ev}=" in " ".join(p.argv_additions), (
            f"Invalid global reuse suppressed hooks.{expected_ev}: {bad_reuse_doc}"
        )

    # NB4: doctor warns on UTF-8 BOM even when 0 hooks need repair (both fix=False and fix=True)!
    bom_healthy = (
        "\ufeff"
        + json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": valid_stop_win}]}]}}
        )
    ).encode("utf-8")
    hooks_path.write_bytes(bom_healthy)
    reg = register_builtin_harnesses(HarnessRegistry(), env=env, tokenpak_home=tpk_home)
    for fix_flag in (False, True):
        with (
            patch("tokenpak.harnesses.get_default_registry", return_value=reg),
            patch.object(doctor_cmd, "_proxy_get", return_value=None),
        ):
            doctor_cmd.run_doctor(fix=fix_flag, output_json=True)
        payload = json.loads(capsys.readouterr().out)
        bom_checks = [c for c in payload["checks"] if c["check"] == "codex_hooks_bom"]
        assert len(bom_checks) == 1, f"Missing codex_hooks_bom check for fix={fix_flag}"
        assert bom_checks[0]["status"] == "warn"
        assert "bom" in bom_checks[0]["message"].lower()


def test_dr2_r5_b1_complete_json_mcp_input_and_toml_schema_validation_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5-B1 + Claude Note 6:
    - JSON mcp_tool.input must be an object with recursively TOML-representable values
      (rejects null, nested null, non-dict, i64 overflow; accepts valid primitives/arrays/dicts).
    - TOML config.toml global hooks undergo whole-document schema validation (a sibling
      command missing `command` disqualifies reuse and refuses guard-required launch).
    - Verified across BOTH CodexHarnessAdapter and windows_launcher."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"

    def _approved_json_and_toml(extra_handler: dict[str, Any], *, is_win: bool) -> None:
        doc: dict[str, Any] = {"hooks": {}}
        toml_lines: list[str] = []
        for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
            cmd = codex_hook_command(ev, windows=is_win)
            entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
            if status_msg is not None:
                entry["statusMessage"] = status_msg
            handlers = [entry, extra_handler] if ev == "Stop" else [entry]
            doc["hooks"][ev] = [{"hooks": handlers}]
            h = _codex_hook_declaration_hash(
                ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
            )
            key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
            toml_lines.append(
                f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
            )
        hooks_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        config_toml.write_text("\n".join(toml_lines), encoding="utf-8")

    # 1. JSON malformed mcp_tool.input siblings MUST reject reuse & guard approval on BOTH launchers!
    bad_mcp_siblings = [
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"message": None}},
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"nested": [1, None]}},
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": None},
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": "not-an-object"},
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"n": 1 << 63}},
    ]
    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))

    adapter_win = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    for idx, bad_sibling in enumerate(bad_mcp_siblings):
        _approved_json_and_toml(bad_sibling, is_win=True)
        assert adapter_win.inspect().hook_trust_state == HookTrustState.UNAPPROVED, (
            f"Adapter falsely approved bad mcp_tool sibling #{idx}: {bad_sibling}"
        )
        plan = adapter_win.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r5-b1-json-{idx}",
                user_argv=("exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False
        assert "hooks.Stop=" in " ".join(plan.argv_additions)
        spawned.clear()
        assert windows_launcher.main(["exec", "hi"]) == 1
        assert spawned == []

    # Valid TOML-representable mcp_tool.input sibling is accepted on both launchers!
    _approved_json_and_toml(
        {"type": "mcp_tool", "server": "s", "tool": "t", "input": {"a": 1, "b": ["x", True]}},
        is_win=True,
    )
    assert adapter_win.inspect().hook_trust_state == HookTrustState.APPROVED
    ok_plan = adapter_win.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r5-b1-json-ok",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert ok_plan.allowed is True
    assert "hooks.Stop=" not in " ".join(ok_plan.argv_additions)

    # 2. TOML config.toml with 5 approved TokenPak hooks + malformed sibling missing `command`:
    #    MUST reject reuse & guard approval on BOTH launchers!
    hooks_json.unlink()
    toml_parts: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{config_toml.resolve(strict=False)}:{ev_snake}:0:0"
        toml_parts.append(
            f"[[hooks.{ev}]]\n"
            f"[[hooks.{ev}.hooks]]\n"
            'type = "command"\n'
            f"command = {json.dumps(cmd)}\n"
            f"timeout = {timeout_sec}\n"
            + (f"statusMessage = {json.dumps(status_msg)}\n" if status_msg else "")
        )
        if ev == "Stop":
            # Malformed sibling missing required `command` field!
            toml_parts.append(
                '[[hooks.Stop.hooks]]\ntype = "command"\ncommandWindows = "echo win"\n'
            )
        toml_parts.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    config_toml.write_text("\n".join(toml_parts), encoding="utf-8")

    assert adapter_win.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    toml_plan = adapter_win.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r5-b1-toml-bad",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert toml_plan.allowed is False
    assert "hooks.Stop=" in " ".join(toml_plan.argv_additions)
    spawned.clear()
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []


def test_dr2_r5_b2_windows_powershell_quoting_spaces_apostrophes_and_dollars(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5-B2 + Claude R5-B1 + Note 4:
    - codex_hook_command(windows=True) emits `& '...'` (with `''` escaping) for spaces,
      apostrophes (`O'Neil`), `$`, and `&`, and stays unquoted for plain paths.
    - Every generated form self-verifies as 'verified' under require_current_python=True.
    - Leading double-quoted exe without `&` is 'fault' (never 'verified') and repaired to `& '...'`.
    - Single-quoted arguments are 'indeterminate' (NOT 'fault') and left untouched by repair.
    - PowerShell `$` / backtick inside double quotes is 'indeterminate', while literal inside `& '...'`."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        format_windows_hook_executable,
        has_unquoted_shell_operator,
        is_tokenpak_hook_command,
    )
    from tokenpak.harnesses import codex as codex_mod

    _use_windows_python(tmp_path, monkeypatch)
    # Generate version-appropriate flags for the active Python interpreter (so this test
    # passes on BOTH Python 3.10 and Python 3.11+!) AND explicitly test BOTH the Python 3.10
    # inline `-c` form and the Python 3.11+ `-P -m` form across spaces, ASCII/Unicode
    # apostrophes (`O'Neil`, `O’Neil`), `$`, and `&`!
    version_flags = ["-P"] if sys.version_info >= (3, 11) else []
    for dirname in ("dir with space", "O'Neil", "O\u2019Neil", "dir $foo", "a&b"):
        exe = tmp_path / dirname / "Scripts" / "python.exe"
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.write_text("stub", encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod, "python_spawn_prefix", lambda e=str(exe), f=version_flags: [e, *f]
            )
            mp.setattr("tokenpak._codex_hook_cmd.sys.executable", str(exe))
            for ev in _HOOK_SPECS:
                cmd = codex_hook_command(ev, windows=True)
                assert cmd.startswith("& '"), f"Expected PowerShell & '...' for {dirname}: {cmd!r}"
                assert has_unquoted_shell_operator(cmd, windows=True) is False
                assert is_tokenpak_hook_command(cmd, windows=True) is True
                st, rsn = assess_hook_startability(
                    cmd,
                    windows=True,
                    env={"PATH": ""},
                    require_current_python=True,
                    expected_event=ev,
                )
                assert st == "verified", f"Failed self-verify for {dirname} ({ev}): {st} {rsn}"

            # Explicitly verify Python 3.10 inline `-c` form AND Python 3.11+ `-P -m` form!
            mp.setattr(codex_mod, "python_spawn_prefix", lambda e=str(exe): [e])
            mp.setattr("tokenpak._codex_hook_cmd.sys.version_info", (3, 10, 11, "final", 0))
            cmd_310 = codex_hook_command("Stop", windows=True)
            assert "-c " in cmd_310 and "-P" not in cmd_310
            assert (
                assess_hook_startability(
                    cmd_310,
                    windows=True,
                    env={"PATH": ""},
                    require_current_python=True,
                    expected_event="Stop",
                )[0]
                == "verified"
            )
            mp.setattr(codex_mod, "python_spawn_prefix", lambda e=str(exe): [e, "-P"])
            mp.setattr("tokenpak._codex_hook_cmd.sys.version_info", (3, 12, 0, "final", 0))
            cmd_312 = codex_hook_command("Stop", windows=True)
            assert " -P -m " in cmd_312
            assert (
                assess_hook_startability(
                    cmd_312,
                    windows=True,
                    env={"PATH": ""},
                    require_current_python=True,
                    expected_event="Stop",
                )[0]
                == "verified"
            )

    # Double-quoted `$` or backtick on Windows expands in PowerShell -> 'indeterminate',
    # whereas single-quoted `& '...'` keeps them literal -> 'verified'!
    dollar_exe = tmp_path / "dir $foo" / "Scripts" / "python.exe"
    assert format_windows_hook_executable(str(dollar_exe)).startswith("& '")
    dbl_dollar_cmd = f'& "{dollar_exe}" -X utf8 -m tokenpak.companion.codex.hook_runner Stop'
    sq_dollar_cmd = f"& '{dollar_exe}' -X utf8 -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(
            dbl_dollar_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            sq_dollar_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
        )[0]
        == "verified"
    )

    # Repair MUST rewrite broken bare double-quoted exe (`"C:\...\python.exe" ...`),
    # and MUST NOT rewrite working unquoted-exe + single-quoted-arg (`C:\...\python.exe ... 'PreToolUse'`)!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_path = codex_dir / "hooks.json"

    sq_arg_cmd = f"{sys.executable} -m tokenpak.companion.codex.hook_runner 'PreToolUse'"
    sq_arg_raw = json.dumps(
        {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": sq_arg_cmd}]}]}}
    )
    hooks_path.write_text(sq_arg_raw, encoding="utf-8")
    rep_sq, _, err_sq = codex_mod.repair_stale_codex_hooks(codex_dir, env=env, windows=True)
    assert rep_sq == 0 and err_sq is None
    assert hooks_path.read_text(encoding="utf-8") == sq_arg_raw

    bare_dbl_cmd = f'"{sys.executable}" -X utf8 -P -m tokenpak.companion.codex.hook_runner Stop'
    hooks_path.write_text(
        json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": bare_dbl_cmd}]}]}}
        ),
        encoding="utf-8",
    )
    rep_dbl, _, err_dbl = codex_mod.repair_stale_codex_hooks(codex_dir, env=env, windows=True)
    assert rep_dbl == 1 and err_dbl is None
    repaired_cmd = json.loads(hooks_path.read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][
        0
    ]["command"]
    assert not repaired_cmd.startswith('"')


def test_dr2_r5_b3_relative_path_precedence_no_curdir_and_empty_windows_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5-B3 + Claude Notes 1 & 2:
    - Earlier relative PATH entry with cwd=None returns 'indeterminate' even when a later
      entry contains the current interpreter (preserves PATH shadowing precedence).
    - Windows PATH resolution NEVER implicitly searches parent os.curdir.
    - Empty Windows PATH entries (trailing `;` / `;;`) are ignored so missing bare
      interpreters remain 'fault' for doctor --fix (cwd=None), while POSIX empty entries
      keep `.` semantics ('indeterminate' when cwd=None)."""
    from tokenpak._codex_hook_cmd import assess_hook_startability

    py_dir = str(Path(sys.executable).parent)
    py_name = Path(sys.executable).name
    bare_cmd = f"{py_name} -m tokenpak.companion.codex.hook_runner Stop"

    # 1. Earlier relative PATH entry before current interpreter dir with cwd=None -> 'indeterminate'!
    for is_win, sep, rel in ((True, ";", r".venv\Scripts"), (False, ":", ".venv/bin")):
        st, rsn = assess_hook_startability(
            bare_cmd,
            windows=is_win,
            env={"PATH": f"{rel}{sep}{py_dir}"},
            cwd=None,
            require_current_python=True,
            expected_event="Stop",
        )
        assert st == "indeterminate", (
            f"Earlier relative PATH entry shadowed check failed (win={is_win}): {st} {rsn}"
        )

    # 2. Windows NEVER implicitly searches parent os.curdir!
    parent_cwd = tmp_path / "parent_with_py"
    empty_dir = tmp_path / "empty_bin"
    parent_cwd.mkdir()
    empty_dir.mkdir()
    local_py = parent_cwd / "python3.exe"
    local_py.write_text("stub", encoding="utf-8")
    monkeypatch.chdir(parent_cwd)
    assert (
        assess_hook_startability(
            "python3 -m tokenpak.companion.codex.hook_runner Stop",
            windows=True,
            env={"PATH": str(empty_dir), "PATHEXT": ".EXE;.CMD"},
            cwd=None,
            expected_event="Stop",
        )[0]
        == "fault"
    )

    # 3. Trailing `;` / `;;` on Windows PATH is ignored -> missing bare exe stays 'fault'
    #    (while POSIX empty PATH entry `:` means `.` -> 'indeterminate' when cwd=None)!
    assert (
        assess_hook_startability(
            "python3 -m tokenpak.companion.codex.hook_runner Stop",
            windows=True,
            env={"PATH": f"{empty_dir};;", "PATHEXT": ".EXE;.CMD"},
            cwd=None,
            expected_event="Stop",
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            "python3 -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": f"{empty_dir}:"},
            cwd=None,
            expected_event="Stop",
        )[0]
        == "indeterminate"
    )


def test_dr2_r5_b4_exception_safe_x_options_int_max_and_cross_interpreter_conservatism(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5-B4 + Claude Note 3:
    - `-X int_max_str_digits=2147483648` (> INT_MAX) -> 'fault'.
    - `-X int_max_str_digits=+640` -> 'verified'.
    - Non-ASCII digits (`²`) and 4,301-digit strings -> 'fault' without raising ValueError,
      and hooks._install_hooks() never triggers invalid-JSON recovery on them.
    - `-P` (on host Python < 3.11) and `-X gil=0` (on host GIL 3.13+) fault ONLY for the
      current interpreter; for a DIFFERENT interpreter they return 'indeterminate'.
    - `-E` and empty `-X pycache_prefix=` return 'indeterminate' (never 'fault'/'verified')."""
    from tokenpak._codex_hook_cmd import assess_hook_startability, is_tokenpak_hook_command
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    py = f'"{sys.executable}"'
    # 1. Exact int_max_str_digits bounds & exception safety.
    assert (
        assess_hook_startability(
            f"{py} -X int_max_str_digits=2147483648 -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            f"{py} -X int_max_str_digits=+640 -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )[0]
        == "verified"
    )
    for hostile_opt in ("int_max_str_digits=\u00b2", "int_max_str_digits=" + ("9" * 4301)):
        hostile_cmd = f"{py} -X {hostile_opt} -m tokenpak.companion.codex.hook_runner Stop"
        assert is_tokenpak_hook_command(hostile_cmd, windows=False) is True
        assert (
            assess_hook_startability(
                hostile_cmd,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "fault"
        )

    # _install_hooks() MUST NOT treat a file with `int_max_str_digits=²` as invalid JSON!
    codex_dir = tmp_path / "codex_install_safe"
    codex_dir.mkdir()
    user_sibling = {"type": "command", "command": "echo keep-user-hook"}
    hostile_hook = {
        "type": "command",
        "command": f"{py} -X int_max_str_digits=\u00b2 -m tokenpak.companion.codex.hook_runner Stop",
    }
    (codex_dir / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [user_sibling, hostile_hook]}]}}),
        encoding="utf-8",
    )
    codex_hooks._install_hooks(codex_home=codex_dir, only_broken=True)
    assert not (codex_dir / "hooks.json.invalid").exists()
    after_doc = json.loads((codex_dir / "hooks.json").read_text(encoding="utf-8"))
    after_cmds = [h["command"] for g in after_doc["hooks"]["Stop"] for h in g["hooks"]]
    assert "echo keep-user-hook" in after_cmds

    # 2. `-E` and empty `-X pycache_prefix=` -> 'indeterminate' (NOT 'fault', NOT 'verified').
    for indet_cmd in (
        f"{py} -E -m tokenpak.companion.codex.hook_runner Stop",
        f"{py} -X pycache_prefix= -m tokenpak.companion.codex.hook_runner Stop",
    ):
        assert (
            assess_hook_startability(
                indet_cmd,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "indeterminate"
        )

    # 3. Cross-interpreter conservatism: another interpreter with `-P` on host Python 3.10
    #    returns 'indeterminate' (NEVER 'fault', NEVER overwritten by repair!), while SAME
    #    sys.executable returns 'fault'!
    other_py = tmp_path / "other_py312" / "bin" / "python3.12"
    other_py.parent.mkdir(parents=True)
    other_py.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        other_py.chmod(0o755)
    other_p_cmd = f'"{other_py}" -P -m tokenpak.companion.codex.hook_runner Stop'
    same_p_cmd = f"{py} -P -m tokenpak.companion.codex.hook_runner Stop"

    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.version_info", (3, 10, 11, "final", 0))
    assert (
        assess_hook_startability(
            other_p_cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            same_p_cmd,
            windows=False,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "fault"
    )
    # Repair on simulated Python 3.10 leaves the Python 3.12 `-P` hook untouched!
    rep_dir = tmp_path / "rep_p310"
    rep_dir.mkdir()
    raw_other_p = json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": other_p_cmd}]}]}}
    )
    (rep_dir / "hooks.json").write_text(raw_other_p, encoding="utf-8")
    n_rep, _, r_err = repair_stale_codex_hooks(rep_dir, env={"PATH": ""}, windows=False)
    assert n_rep == 0 and r_err is None
    assert (rep_dir / "hooks.json").read_text(encoding="utf-8") == raw_other_p

    # Same conservatism for `-X gil=0` on simulated Python 3.13 GIL build:
    monkeypatch.setattr("tokenpak._codex_hook_cmd.sys.version_info", (3, 13, 0, "final", 0))
    monkeypatch.setattr("tokenpak._codex_hook_cmd.sysconfig.get_config_var", lambda _k: 0)
    assert (
        assess_hook_startability(
            f'"{other_py}" -X gil=0 -m tokenpak.companion.codex.hook_runner Stop',
            windows=False,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            f"{py} -X gil=0 -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "fault"
    )


def test_dr2_r5_b5_exact_matcher_identity_hash_and_doctor_mixed_and_posix_bash_warnings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R5-B5 + Claude Notes 5 & 7:
    - Omitted matcher (`None`), empty `""`, and wildcard `"*"` produce DISTINCT hashes on
      matcher-capable events (`PreToolUse`, `SessionStart`, `PostToolUse`) and identical
      hashes on non-matcher events (`UserPromptSubmit`, `Stop`).
    - Changing an approved `PreToolUse` from omitted matcher to `"*"` invalidates approval
      across BOTH CodexHarnessAdapter and windows_launcher.
    - inspect()/doctor surface warnings for mixed-ownership hooks AND legacy POSIX bash wrappers."""
    from tokenpak.companion.codex import windows_launcher

    cmd_sample = "echo test"
    for ev in ("PreToolUse", "SessionStart", "PostToolUse"):
        h_none = _codex_hook_declaration_hash(ev, cmd_sample, matcher=None)
        h_empty = _codex_hook_declaration_hash(ev, cmd_sample, matcher="")
        h_star = _codex_hook_declaration_hash(ev, cmd_sample, matcher="*")
        h_bash = _codex_hook_declaration_hash(ev, cmd_sample, matcher="Bash")
        assert len({h_none, h_empty, h_star, h_bash}) == 4, (
            f"{ev} matcher hashes collided: {h_none}, {h_empty}, {h_star}, {h_bash}"
        )

    for ev in ("UserPromptSubmit", "Stop"):
        h_none = _codex_hook_declaration_hash(ev, cmd_sample, matcher=None)
        assert _codex_hook_declaration_hash(ev, cmd_sample, matcher="") == h_none
        assert _codex_hook_declaration_hash(ev, cmd_sample, matcher="*") == h_none

    # Changing approved PreToolUse from omitted matcher -> "*" invalidates approval on BOTH launchers!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"

    doc_omitted: dict[str, Any] = {"hooks": {}}
    toml_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        doc_omitted["hooks"][ev] = [{"hooks": [entry]}]
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg, matcher=None
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        toml_lines.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    hooks_json.write_text(json.dumps(doc_omitted, indent=2) + "\n", encoding="utf-8")
    config_toml.write_text("\n".join(toml_lines), encoding="utf-8")

    adapter_win = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adapter_win.inspect().hook_trust_state == HookTrustState.APPROVED

    # Mutate ONLY PreToolUse to add matcher="*" (still unconditional coverage, NEW hash!)
    doc_star = json.loads(json.dumps(doc_omitted))
    doc_star["hooks"]["PreToolUse"][0]["matcher"] = "*"
    hooks_json.write_text(json.dumps(doc_star, indent=2) + "\n", encoding="utf-8")

    assert adapter_win.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    star_plan = adapter_win.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r5-b5-matcher-star",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert star_plan.allowed is False
    # Unconditional coverage still holds, so PreToolUse is NOT duplicated as a per-launch hook,
    # while headless guard-required launch is refused because the new matcher hash is unapproved!
    assert "hooks.PreToolUse=" not in " ".join(star_plan.argv_additions)

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []

    # Claude Notes 5 & 7: inspect() reports mixed-ownership manual cleanup AND POSIX bash warning!
    hooks_json.write_text(
        json.dumps(
            {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "bash /opt/tokenpak/companion/codex/hooks_stop.sh",
                                    "commandWindows": r"C:\tools\team-hook.cmd",
                                }
                            ]
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    rep_mixed = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=False).inspect()
    joined_w = " ".join(rep_mixed.warnings).lower()
    assert "mixed-ownership" in joined_w and "commandwindows" in joined_w
    assert "posix bash" in joined_w


def test_dr2_r6_b1_all_14_codex_0180_toml_events_reject_malformed_siblings_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R6-B1: ALL 14 Codex CLI 0.180.0 hook events in `codex-rs/protocol/src/hooks.rs`
    (including PreModelRequest, PostModelRequest, PostCompact, SessionEnd, SubagentStart,
    Interrupt) reject malformed TOML siblings and refuse headless guard-required launches
    across BOTH CodexHarnessAdapter and windows_launcher."""
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import _KNOWN_CODEX_HOOK_EVENT_KEYS

    expected_14 = {
        "SessionStart",
        "SessionEnd",
        "UserPromptSubmit",
        "PreToolUse",
        "PostToolUse",
        "Stop",
        "SubagentStart",
        "SubagentStop",
        "PermissionRequest",
        "PreCompact",
        "PostCompact",
        "PreModelRequest",
        "PostModelRequest",
        "Interrupt",
    }
    assert _KNOWN_CODEX_HOOK_EVENT_KEYS == expected_14

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    config_toml = codex_dir / "config.toml"

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))

    base_toml_parts: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{config_toml.resolve(strict=False)}:{ev_snake}:0:0"
        base_toml_parts.append(
            f"[[hooks.{ev}]]\n"
            f"[[hooks.{ev}.hooks]]\n"
            'type = "command"\n'
            f"command = {json.dumps(cmd)}\n"
            f"timeout = {timeout_sec}\n"
            + (f"statusMessage = {json.dumps(status_msg)}\n" if status_msg else "")
            + f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    base_toml = "\n".join(base_toml_parts)
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)

    # Positive baseline: all 5 approved TOML hooks load cleanly.
    config_toml.write_text(base_toml, encoding="utf-8")
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # Every single one of the 14 supported Codex 0.180.0 events with a malformed sibling
    # MUST invalidate the TOML hook layer on BOTH CodexHarnessAdapter AND windows_launcher!
    for ev_name in sorted(expected_14):
        bad_sibling = (
            f"\n[[hooks.{ev_name}]]\n"
            f"[[hooks.{ev_name}.hooks]]\n"
            'type = "command"\n'
            'commandWindows = "echo missing_required_command"\n'
        )
        config_toml.write_text(base_toml + bad_sibling, encoding="utf-8")
        assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED, (
            f"Adapter falsely approved malformed TOML sibling under {ev_name}"
        )
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r6-b1-{ev_name.lower()}",
                user_argv=("exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False, f"Guard allowed launch with malformed {ev_name}"
        assert "hooks.Stop=" in " ".join(plan.argv_additions)
        spawned.clear()
        assert windows_launcher.main(["exec", "hi"]) == 1
        assert spawned == []


def test_dr2_r6_b2_malformed_hooks_state_entries_rejected_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R6-B2: Malformed `[hooks.state]` entries (`enabled = "false"`, `enabled = 0`,
    non-string `trusted_hash` / `trusted_content_hash`, non-table state sibling) MUST NOT
    produce APPROVED and MUST refuse headless guard-required launches on BOTH launchers."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"

    doc: dict[str, Any] = {"hooks": {}}
    valid_entries: dict[str, tuple[str, str]] = {}
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        doc["hooks"][ev] = [{"hooks": [entry]}]
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        valid_entries[ev] = (key, h)
    hooks_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    def _render_state(override_stop: str | None = None, extra_line: str = "") -> str:
        lines: list[str] = []
        if extra_line:
            lines.append(f"[hooks.state]\n{extra_line}\n")
        for ev, (key, h) in valid_entries.items():
            if ev == "Stop" and override_stop is not None:
                lines.append(f"[hooks.state.{json.dumps(key)}]\n{override_stop}\n")
            else:
                lines.append(
                    f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
                )
        return "\n".join(lines)

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    stop_hash = json.dumps(valid_entries["Stop"][1])

    # Positive controls: omitted `enabled` (defaults true) and string `trusted_content_hash`.
    for ok_override in (
        f"trusted_hash = {stop_hash}",
        f'enabled = true\ntrusted_hash = {stop_hash}\ntrusted_content_hash = "sha256:abc"',
    ):
        config_toml.write_text(_render_state(override_stop=ok_override), encoding="utf-8")
        assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # Malformed `[hooks.state]` variants MUST reject approval on BOTH launchers!
    malformed_cases = [
        ("enabled_str_false", f'enabled = "false"\ntrusted_hash = {stop_hash}', ""),
        ("enabled_int_0", f"enabled = 0\ntrusted_hash = {stop_hash}", ""),
        ("enabled_int_1", f"enabled = 1\ntrusted_hash = {stop_hash}", ""),
        ("bad_trusted_hash", "enabled = true\ntrusted_hash = 123", ""),
        (
            "bad_trusted_content_hash",
            f"enabled = true\ntrusted_hash = {stop_hash}\ntrusted_content_hash = 123",
            "",
        ),
        ("non_table_sibling", None, 'other_key = "not-a-table"'),
    ]
    for label, stop_ov, extra in malformed_cases:
        config_toml.write_text(
            _render_state(override_stop=stop_ov, extra_line=extra), encoding="utf-8"
        )
        assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED, (
            f"Adapter falsely approved malformed hooks.state ({label})"
        )
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r6-b2-{label}",
                user_argv=("exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False, f"Adapter guard allowed malformed hooks.state ({label})"
        spawned.clear()
        assert windows_launcher.main(["exec", "hi"]) == 1, (
            f"Windows launcher allowed malformed hooks.state ({label})"
        )
        assert spawned == []


def test_dr2_r6_b3_mixed_ownership_merge_preserves_working_pure_siblings_and_indices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R6-B3: When an event contains a mixed-ownership handler alongside an existing
    working pure TokenPak sibling AND an unrelated user handler, `_merge_hooks()` MUST NOT
    drop the working pure TokenPak handler or shift unrelated user handler positions across
    BOTH ownership directions and BOTH OS platforms."""
    from tokenpak.companion.codex import hooks as codex_hooks

    working_win_tpk = {
        "type": "command",
        "command": codex_hook_command("Stop", windows=True),
        "timeout": 15,
    }
    working_posix_tpk = {
        "type": "command",
        "command": codex_hook_command("Stop", windows=False),
        "timeout": 15,
    }
    mixed_dir_a = {
        "type": "command",
        "command": "my-posix-audit.sh --strict",
        "commandWindows": r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    mixed_dir_b = {
        "type": "command",
        "command": "/old/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop",
        "commandWindows": r"C:\tools\team-hook.cmd",
    }
    unrelated_user = {"type": "command", "command": "echo unrelated-user-hook"}
    new_doc = codex_hooks.generate_hooks_json()

    for sim_os, working_pure in (("nt", working_win_tpk), ("posix", working_posix_tpk)):

        class _SimOS:
            name = sim_os

            def __getattr__(self, attr):
                return getattr(os, attr)

        monkeypatch.setattr(codex_hooks, "os", _SimOS())
        for mixed_label, mixed_h in (("dir_a", mixed_dir_a), ("dir_b", mixed_dir_b)):
            doc = {"hooks": {"Stop": [{"hooks": [working_pure, mixed_h, unrelated_user]}]}}
            for only_broken in (False, True):
                merged = codex_hooks._merge_hooks(doc, new_doc, only_broken=only_broken)
                handlers = merged["hooks"]["Stop"][0]["hooks"]
                assert len(handlers) == 3, (
                    f"os={sim_os} {mixed_label} only_broken={only_broken} changed count: {handlers}"
                )
                assert handlers[0] == working_pure, (
                    f"Working pure TokenPak sibling dropped ({sim_os}, {mixed_label}, {only_broken})"
                )
                assert handlers[1] == mixed_h
                assert handlers[2] == unrelated_user, (
                    f"Unrelated user handler shifted index ({sim_os}, {mixed_label}, {only_broken})"
                )


def test_dr2_r6_b5_b6_b7_b8_b9_unicode_quotes_doctor_empty_path_int_max_and_non_matcher_events(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R6-B5..R6-B9:
    - R6-B5: PowerShell Unicode curly single quotes (U+2018..U+201B, e.g. O’Neil) are escaped
      via doubling and self-verified; unescaped U+2019 inside `'...'` is 'fault' (never 'verified').
    - R6-B6: `hook_command_fault()` and companion `doctor.check_hooks_json()` detect bare
      leading double-quoted Windows executables (not reporting '5 hooks wired').
    - R6-B7: Empty POSIX `PATH=""` with `cwd=None` returns 'indeterminate' (not 'fault').
    - R6-B8: `-X int_max_str_digits=0000000000640`, `-0`, `+0`, `-0000` are accepted ('verified');
      `-640`, `-1`, `639`, `2147483648`, 4301 digits, `²` are 'fault' with zero ValueError.
    - R6-B9: Non-matcher events (`Stop`, `UserPromptSubmit`) with a `matcher` field reuse
      unconditionally with no unnecessary fallback or approval refusal."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        format_windows_hook_executable,
        hook_command_fault,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # R6-B5: All 4 PowerShell Unicode curly single quotes & 3 curly double quotes.
    for ch_u in ("\u2018", "\u2019", "\u201a", "\u201b"):
        u_exe = tmp_path / f"O{ch_u}Neil" / "Scripts" / "python.exe"
        u_exe.parent.mkdir(parents=True, exist_ok=True)
        u_exe.write_text("stub", encoding="utf-8")
        formatted = format_windows_hook_executable(str(u_exe))
        assert (ch_u * 2) in formatted, f"Expected doubled {ch_u!r} in {formatted!r}"
        ok_cmd = f"{formatted} -X utf8 -m tokenpak.companion.codex.hook_runner Stop"
        assert (
            assess_hook_startability(ok_cmd, windows=True, env={"PATH": ""}, expected_event="Stop")[
                0
            ]
            == "verified"
        )
        # Unescaped Unicode single quote inside `'...'` MUST NOT verify (must be 'fault')!
        bad_cmd = f"& '{u_exe}' -X utf8 -m tokenpak.companion.codex.hook_runner Stop"
        assert hook_command_fault(bad_cmd, windows=True, env={"PATH": ""}) is not None
        assert (
            assess_hook_startability(
                bad_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
            )[0]
            == "fault"
        )

    for ch_d in ("\u201c", "\u201d", "\u201e"):
        d_exe = tmp_path / f"dir{ch_d}x" / "Scripts" / "python.exe"
        d_exe.parent.mkdir(parents=True, exist_ok=True)
        d_exe.write_text("stub", encoding="utf-8")
        formatted_d = format_windows_hook_executable(str(d_exe))
        assert formatted_d.startswith("& '")
        ok_d_cmd = f"{formatted_d} -X utf8 -m tokenpak.companion.codex.hook_runner Stop"
        assert (
            assess_hook_startability(
                ok_d_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
            )[0]
            == "verified"
        )

    # R6-B6: Companion doctor detects bare leading double-quoted Windows executables!
    doc_home = tmp_path / "r6_b6_codex"
    doc_home.mkdir()
    bare_dbl_hooks = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'"{sys.executable}" -X utf8 -m tokenpak.companion.codex.hook_runner {ev}',
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    (doc_home / "hooks.json").write_text(json.dumps(bare_dbl_hooks), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(doc_home))

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(codex_hooks, "os", _WinOS())
    ok_doc, detail_doc = companion_doctor.check_hooks_json()
    assert ok_doc is False, (
        f"Companion doctor falsely passed bare double-quoted hooks: {detail_doc}"
    )
    assert "cannot start" in detail_doc.lower() and "powershell" in detail_doc.lower()
    monkeypatch.undo()

    # R6-B7: Empty POSIX PATH="" with cwd=None -> 'indeterminate' (NOT 'fault', NOT rewritten)!
    bare_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(
            bare_posix_cmd, windows=False, env={"PATH": ""}, cwd=None, expected_event="Stop"
        )[0]
        == "indeterminate"
    )
    rep_dir = tmp_path / "r6_b7_empty_path"
    rep_dir.mkdir()
    raw_b7 = json.dumps(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": bare_posix_cmd}]}]}}
    )
    (rep_dir / "hooks.json").write_text(raw_b7, encoding="utf-8")
    n_b7, _, err_b7 = repair_stale_codex_hooks(rep_dir, env={"PATH": ""}, cwd=None, windows=False)
    assert n_b7 == 0 and err_b7 is None
    assert (rep_dir / "hooks.json").read_text(encoding="utf-8") == raw_b7

    # With cwd containing python3, POSIX PATH="" resolves from cwd!
    cwd_with_py = tmp_path / "r6_b7_cwd"
    cwd_with_py.mkdir()
    py3_local = cwd_with_py / "python3"
    py3_local.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        py3_local.chmod(0o755)
    assert (
        assess_hook_startability(
            bare_posix_cmd,
            windows=False,
            env={"PATH": ""},
            cwd=cwd_with_py,
            require_current_python=False,
            expected_event="Stop",
        )[0]
        == "verified"
    )

    # R6-B8: CPython int_max_str_digits accepts leading zeros & -0, rejects negative/overflow!
    py_q = f'"{sys.executable}"'
    for ok_opt in (
        "0",
        "+0",
        "-0",
        "-0000",
        "0000000000640",
        "000000000000000000000",
        "+640",
        "2147483647",
        "000002147483647",
    ):
        st_ok, rsn_ok = assess_hook_startability(
            f"{py_q} -X int_max_str_digits={ok_opt} -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st_ok == "verified", f"Valid int_max_str_digits={ok_opt!r} got {st_ok}: {rsn_ok}"

    for bad_opt in (
        "639",
        "-640",
        "-1",
        "2147483648",
        "000002147483648",
        "9" * 4301,
        "\u00b2",
    ):
        st_bad, _ = assess_hook_startability(
            f"{py_q} -X int_max_str_digits={bad_opt} -m tokenpak.companion.codex.hook_runner Stop",
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st_bad == "fault", f"Invalid int_max_str_digits={bad_opt[:20]!r} got {st_bad}"

    # R6-B9: Stop and UserPromptSubmit ignore `matcher` in Codex -> unconditional reuse & APPROVED!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"

    doc_nm: dict[str, Any] = {"hooks": {}}
    toml_nm: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        group_obj: dict[str, Any] = {"hooks": [entry]}
        if ev in ("Stop", "UserPromptSubmit"):
            group_obj["matcher"] = "Bash"  # Ignored by Codex for non-matcher events!
        doc_nm["hooks"][ev] = [group_obj]
        h = _codex_hook_declaration_hash(
            ev,
            cmd,
            timeout_sec=timeout_sec,
            status_message=status_msg,
            matcher=group_obj.get("matcher"),
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        toml_nm.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    hooks_json.write_text(json.dumps(doc_nm, indent=2) + "\n", encoding="utf-8")
    config_toml.write_text("\n".join(toml_nm), encoding="utf-8")

    adapter_nm = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adapter_nm.inspect().hook_trust_state == HookTrustState.APPROVED
    plan_nm = adapter_nm.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r6-b9-non-matcher",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert plan_nm.allowed is True
    joined_nm = " ".join(plan_nm.argv_additions)
    assert "hooks.Stop=" not in joined_nm
    assert "hooks.UserPromptSubmit=" not in joined_nm

    spawned_nm: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned_nm.append(list(cmd)), 0)[1],
    )
    win_env_nm = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env_nm))
    assert windows_launcher.main(["exec", "hi"]) == 0
    assert len(spawned_nm) == 1
    assert "hooks.Stop=" not in " ".join(spawned_nm[0])
    assert "hooks.UserPromptSubmit=" not in " ".join(spawned_nm[0])


def test_dr2_r7_b1_native_hooks_state_authoritative_over_legacy_json_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R7-B1: When native `[hooks.state]` exists in `config.toml` and disables or fails
    validation (`enabled = false`, `"false"`, `0`, or malformed TOML), `_read_session_hook_trust`
    MUST NOT fall through to legacy JSON `hooks.state` across BOTH launchers."""
    from tokenpak.companion.codex import windows_launcher

    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"
    legacy_state = codex_dir / "hooks.state"

    doc: dict[str, Any] = {"hooks": {}}
    valid_entries: dict[str, tuple[str, str, str]] = {}
    legacy_entries: list[dict[str, Any]] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        doc["hooks"][ev] = [{"hooks": [entry]}]
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        valid_entries[ev] = (key, h, cmd)
        legacy_entries.append({"event": ev, "command": cmd, "trusted": True, "enabled": True})
    hooks_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    # Seed valid legacy JSON hooks.state approving ALL 5 hooks!
    legacy_state.write_text(json.dumps({"hooks": legacy_entries}), encoding="utf-8")

    def _write_native(stop_enabled_literal: str) -> None:
        lines: list[str] = []
        for ev, (key, h, _cmd) in valid_entries.items():
            en = stop_enabled_literal if ev == "Stop" else "true"
            lines.append(
                f"[hooks.state.{json.dumps(key)}]\nenabled = {en}\ntrusted_hash = {json.dumps(h)}\n"
            )
        config_toml.write_text("\n".join(lines), encoding="utf-8")

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)

    # Positive baseline: native enabled=true + legacy JSON -> APPROVED on both launchers.
    _write_native("true")
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    spawned.clear()
    assert windows_launcher.main(["exec", "hi"]) == 0
    assert len(spawned) == 1

    # Conflicting native rejections MUST stay UNAPPROVED despite valid legacy JSON hooks.state!
    for label, stop_val in (("false", "false"), ("str_false", '"false"'), ("int_0", "0")):
        _write_native(stop_val)
        assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED, (
            f"Native enabled={stop_val} fell through to legacy JSON hooks.state!"
        )
        plan = adapter.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r7-b1-{label}",
                user_argv=("exec", "hi"),
                user_env=env,
                headless=True,
                require_guard=True,
                tokenpak_home=tpk_home,
            )
        )
        assert plan.allowed is False
        spawned.clear()
        assert windows_launcher.main(["exec", "hi"]) == 1
        assert spawned == []

    # Malformed config.toml also MUST NOT fall through to legacy JSON hooks.state!
    config_toml.write_text("[hooks.state\nbroken = toml\n", encoding="utf-8")
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    spawned.clear()
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []


def test_dr2_r7_b2_b4_powershell_doubled_double_quotes_and_inline_import_sys_required(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R7-B2 & R7-B4:
    - R7-B2: PowerShell doubled double quotes (`""`, `””`, `““`) decode to ONE literal quote
      character (NOT dropped!). `& "...\\Pyth””on310\\python.exe"` resolves to `Pyth”on310`
      (nonexistent -> 'fault' even when `Python310` exists!), while an existing `Pyth”on310`
      path verifies cleanly, unescaped `”` inside `"..."` faults, and backtick escapes stay
      'indeterminate'.
    - R7-B4: Inline Python hooks omitting `import sys` remain TokenPak-owned for repair,
      are classified 'fault' (never 'verified'!) on both Python 3.10 and 3.12, are refused
      by both launchers, and are repaired cleanly."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        hook_command_fault,
        is_tokenpak_hook_command,
    )
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # --- R7-B2: PowerShell doubled double quotes ---
    real_py = tmp_path / "Python310" / "python.exe"
    real_py.parent.mkdir(parents=True)
    real_py.write_text("stub", encoding="utf-8")

    # Nonexistent decoded path `Pyth”on310\python.exe` (only `Python310` exists!) -> 'fault'!
    for q_pair in ('""', "\u201d\u201d", "\u201c\u201c", "\u201e\u201e"):
        fake_path = str(tmp_path / f"Pyth{q_pair}on310" / "python.exe")
        cmd_nonexist = f'& "{fake_path}" -X utf8 -m tokenpak.companion.codex.hook_runner Stop'
        st, _ = assess_hook_startability(
            cmd_nonexist, windows=True, env={"PATH": ""}, expected_event="Stop"
        )
        assert st == "fault", f"Nonexistent decoded path {fake_path!r} returned {st} (not fault)"

    # Unescaped Unicode double quote inside `"..."` closes the quote early and leaves the
    # trailing `"` unbalanced -> 'indeterminate' (NEVER 'verified')!
    unescaped_path = str(tmp_path / "Pyth\u201don310" / "python.exe")
    cmd_unesc = f'& "{unescaped_path}" -X utf8 -m tokenpak.companion.codex.hook_runner Stop'
    assert (
        assess_hook_startability(cmd_unesc, windows=True, env={"PATH": ""}, expected_event="Stop")[
            0
        ]
        == "indeterminate"
    )

    # Backtick escape inside `"..."` -> 'indeterminate'!
    bt_cmd = f'& "{tmp_path}\\Pyth`"on310\\python.exe" -X utf8 -m tokenpak.companion.codex.hook_runner Stop'
    assert (
        assess_hook_startability(bt_cmd, windows=True, env={"PATH": ""}, expected_event="Stop")[0]
        == "indeterminate"
    )

    # Existing decoded path `Pyth”on310\python.exe` invoked via `& "...Pyth””on310..."` -> 'verified'!
    real_curly = tmp_path / "Pyth\u201don310" / "python.exe"
    real_curly.parent.mkdir(parents=True)
    real_curly.write_text("stub", encoding="utf-8")
    escaped_curly = str(real_curly).replace("\u201d", "\u201d\u201d")
    cmd_exist = f'& "{escaped_curly}" -X utf8 -m tokenpak.companion.codex.hook_runner Stop'
    assert (
        assess_hook_startability(cmd_exist, windows=True, env={"PATH": ""}, expected_event="Stop")[
            0
        ]
        == "verified"
    )

    # --- R7-B4: Inline Python hook without `import sys` -> 'fault' (NEVER 'verified') ---
    bad_inline_snippet = (
        '-c "from tokenpak.companion.codex.hook_runner import main; sys.exit(main())"'
    )
    good_inline_snippet = (
        '-c "import sys; sys.path.pop(0); from tokenpak.companion.codex.hook_runner import main; '
        'sys.exit(main())"'
    )
    for py_ver in ((3, 10, 11, "final", 0), (3, 12, 10, "final", 0)):
        with monkeypatch.context() as mp:
            mp.setattr("tokenpak._codex_hook_cmd.sys.version_info", py_ver)
            for is_win in (False, True):
                py_prefix = (
                    f"& '{sys.executable}'"
                    if is_win and " " in sys.executable
                    else (sys.executable if is_win else f'"{sys.executable}"')
                )
                bad_inline_cmd = f"{py_prefix} -X utf8 {bad_inline_snippet} Stop"
                good_inline_cmd = f"{py_prefix} -X utf8 {good_inline_snippet} Stop"

                # Still TokenPak-owned so repair/uninstall recognize it, but 'fault' (not verified)!
                assert is_tokenpak_hook_command(bad_inline_cmd, windows=is_win) is True
                assert hook_command_fault(bad_inline_cmd, windows=is_win, env={"PATH": ""})
                st_b, rsn_b = assess_hook_startability(
                    bad_inline_cmd,
                    windows=is_win,
                    env={"PATH": ""},
                    require_current_python=True,
                    expected_event="Stop",
                )
                assert st_b == "fault", f"Missing import sys got {st_b} on py={py_ver} win={is_win}"
                assert rsn_b and "sys" in rsn_b.lower()

                st_g, rsn_g = assess_hook_startability(
                    good_inline_cmd,
                    windows=is_win,
                    env={"PATH": ""},
                    require_current_python=True,
                    expected_event="Stop",
                )
                assert st_g == "verified", f"Valid inline got {st_g}: {rsn_g}"

    # Verify BOTH launchers refuse an approved bad inline hook AND repair fixes it!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"
    bad_win_inline = f"{sys.executable} -X utf8 {bad_inline_snippet} Stop"
    doc: dict[str, Any] = {"hooks": {}}
    toml_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = bad_win_inline if ev == "Stop" else codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        doc["hooks"][ev] = [{"hooks": [entry]}]
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        toml_lines.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    hooks_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    config_toml.write_text("\n".join(toml_lines), encoding="utf-8")

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r7-b4-inline",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert plan.allowed is False
    assert "hooks.Stop=" in " ".join(plan.argv_additions)

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []

    repaired_n, _, rep_err = repair_stale_codex_hooks(codex_dir, env=env, windows=True)
    assert rep_err is None and repaired_n == 1
    healed = json.loads(hooks_json.read_text(encoding="utf-8"))["hooks"]["Stop"][0]["hooks"][0][
        "command"
    ]
    assert (
        assess_hook_startability(
            healed, windows=True, env=env, require_current_python=True, expected_event="Stop"
        )[0]
        == "verified"
    )


def test_dr2_r7_b3_full_merge_does_not_duplicate_when_mixed_handler_covers_current_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R7-B3: With `[broken_pure_tpk, working_mixed_tpk_on_current_platform, unrelated_user]`,
    BOTH `only_broken=True` and `only_broken=False` MUST keep runnable TokenPak handler count == 1
    and preserve unrelated user handler at index 2 (never activating a duplicate!)."""
    from tokenpak._codex_hook_cmd import hook_command_fault, is_tokenpak_hook_command
    from tokenpak.companion.codex import hooks as codex_hooks

    broken_pure_win = {
        "type": "command",
        "command": r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    working_mixed_win = {
        "type": "command",
        "command": "my-posix-audit.sh --strict",
        "commandWindows": codex_hook_command("Stop", windows=True),
    }
    broken_pure_posix = {
        "type": "command",
        "command": "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop",
    }
    working_mixed_posix = {
        "type": "command",
        "command": codex_hook_command("Stop", windows=False),
        "commandWindows": r"C:\tools\team-hook.cmd",
    }
    unrelated_user = {"type": "command", "command": "echo unrelated-user-hook"}
    new_doc = codex_hooks.generate_hooks_json()

    for sim_os, is_win, broken_pure, working_mixed in (
        ("nt", True, broken_pure_win, working_mixed_win),
        ("posix", False, broken_pure_posix, working_mixed_posix),
    ):

        class _SimOS:
            name = sim_os

            def __getattr__(self, attr):
                return getattr(os, attr)

        monkeypatch.setattr(codex_hooks, "os", _SimOS())
        doc = {"hooks": {"Stop": [{"hooks": [broken_pure, working_mixed, unrelated_user]}]}}
        for only_broken in (True, False):
            merged = codex_hooks._merge_hooks(doc, new_doc, only_broken=only_broken)
            handlers = merged["hooks"]["Stop"][0]["hooks"]
            assert len(handlers) == 3, f"os={sim_os} only_broken={only_broken}: {handlers}"
            assert handlers[1] == working_mixed
            assert handlers[2] == unrelated_user
            runnable_tpk = [
                h
                for h in handlers
                if (cmd := codex_hooks._command(h))
                and is_tokenpak_hook_command(cmd, windows=is_win)
                and hook_command_fault(cmd, windows=is_win) is None
            ]
            assert len(runnable_tpk) == 1, (
                f"Duplicate runnable TokenPak handler created (os={sim_os}, only_broken={only_broken}): "
                f"{runnable_tpk}"
            )


def test_dr2_r7_b5_n1_n2_n3_empty_win_override_int_max_ws_omitted_hooks_and_stop_ctx_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R7-B5 + R7-N1..R7-N3:
    - R7-B5: Empty/whitespace `commandWindows` and `command_windows` on Windows do NOT fall
      back to POSIX `command` in discovery, companion `doctor`, OR surgical repair.
    - R7-N1: Leading whitespace in `-X "int_max_str_digits= 640"` is accepted ('verified'),
      while trailing whitespace `"640 "` is 'fault' (matching CPython 3.10 & 3.12).
    - R7-N2: Omitted `hooks` key in `MatcherGroup` (`[[hooks.Interrupt]]\\nmatcher = "*"`)
      defaults to `[]` and does NOT invalidate sibling reusable hooks.
    - R7-N3: `Stop` declaration hashing discards `additionalContextLimit` while non-Stop
      events retain non-default values."""
    from tokenpak._codex_hook_cmd import assess_hook_startability
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # --- R7-B5: Empty / whitespace Windows override across BOTH aliases ---
    for win_key in ("commandWindows", "command_windows"):
        for empty_val in ("", "   "):
            case_home = tmp_path / f"r7_b5_{win_key}_{len(empty_val)}"
            case_home.mkdir(parents=True, exist_ok=True)
            stale_posix_bash = "bash /old/venv/tokenpak/companion/codex/hooks_stop.sh"
            hooks_doc = {
                "hooks": {
                    ev: [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": stale_posix_bash
                                    if ev == "Stop"
                                    else codex_hook_command(ev, windows=True),
                                    win_key: empty_val,
                                }
                            ]
                        }
                    ]
                    for ev in _HOOK_SPECS
                }
            }
            hooks_path = case_home / "hooks.json"
            raw_before = json.dumps(hooks_doc, indent=2) + "\n"
            hooks_path.write_text(raw_before, encoding="utf-8")

            # 1. Surgical repair MUST NOT rewrite inactive POSIX `command`!
            rep_n, _, rep_err = repair_stale_codex_hooks(case_home, env={"PATH": ""}, windows=True)
            assert rep_n == 0 and rep_err is None, (
                f"Repair rewrote inactive POSIX command for {win_key}={empty_val!r}"
            )
            assert hooks_path.read_text(encoding="utf-8") == raw_before

            # 2. Companion doctor MUST NOT report '5 hooks wired' on Windows!
            with monkeypatch.context() as mp:

                class _WinOS:
                    name = "nt"

                    def __getattr__(self, attr):
                        return getattr(os, attr)

                mp.setenv("CODEX_HOME", str(case_home))
                mp.setattr(codex_hooks, "os", _WinOS())
                ok_d, detail_d = companion_doctor.check_hooks_json()
                assert ok_d is False, (
                    f"Companion doctor falsely passed {win_key}={empty_val!r}: {detail_d}"
                )
                assert "5 hooks wired" not in detail_d

            # 3. Adapter discovery finds 0 eligible globals and emits all per-launch hooks!
            adp_env = {**os.environ, "CODEX_HOME": str(case_home), "TOKENPAK_HOME": str(tmp_path)}
            adp = CodexHarnessAdapter(env=adp_env, tokenpak_home=tmp_path, windows=True)
            p = adp.launch_plan(
                LaunchRequest(
                    proxy_url="http://127.0.0.1:8766",
                    launch_id=f"r7-b5-{win_key}-{len(empty_val)}",
                    user_argv=("exec", "hi"),
                    user_env=adp_env,
                    tokenpak_home=tmp_path,
                )
            )
            assert "hooks.Stop=" in " ".join(p.argv_additions)

    # --- R7-N1: Leading whitespace accepted, trailing whitespace rejected ---
    py_q = f'"{sys.executable}"'
    for ok_ws in (" 640", "\t640", " +640", " -0", " 0000000000640"):
        cmd_ws = (
            f'{py_q} -X "int_max_str_digits={ok_ws}" -m tokenpak.companion.codex.hook_runner Stop'
        )
        st_ws, rsn_ws = assess_hook_startability(
            cmd_ws,
            windows=False,
            env={"PATH": ""},
            require_current_python=True,
            expected_event="Stop",
        )
        assert st_ws == "verified", f"Leading whitespace {ok_ws!r} got {st_ws}: {rsn_ws}"
    for bad_ws in ("640 ", " 640 ", " "):
        cmd_bws = (
            f'{py_q} -X "int_max_str_digits={bad_ws}" -m tokenpak.companion.codex.hook_runner Stop'
        )
        assert (
            assess_hook_startability(
                cmd_bws,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "fault"
        )

    # --- R7-N2: Omitted `hooks` key in MatcherGroup defaults to [] ---
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    config_toml = codex_dir / "config.toml"
    toml_parts = ['[[hooks.Interrupt]]\nmatcher = "*"\n']
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = codex_hook_command(ev, windows=True)
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{config_toml.resolve(strict=False)}:{ev_snake}:0:0"
        toml_parts.append(
            f'[[hooks.{ev}]]\n[[hooks.{ev}.hooks]]\ntype = "command"\n'
            f"command = {json.dumps(cmd)}\ntimeout = {timeout_sec}\n"
            + (f"statusMessage = {json.dumps(status_msg)}\n" if status_msg else "")
            + f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    config_toml.write_text("\n".join(toml_parts), encoding="utf-8")
    adp_n2 = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adp_n2.inspect().hook_trust_state == HookTrustState.APPROVED

    # Explicit non-list `hooks` still rejected!
    (codex_dir / "hooks.json").write_text(
        json.dumps({"hooks": {"Interrupt": [{"matcher": "*", "hooks": "bad"}]}}),
        encoding="utf-8",
    )
    from tokenpak.harnesses.codex import _read_hooks_json_strict_for_codex

    assert _read_hooks_json_strict_for_codex(codex_dir / "hooks.json")[0] is None
    (codex_dir / "hooks.json").unlink()

    # --- R7-N3: Stop discards additionalContextLimit, non-Stop retains non-default ---
    stop_base = _codex_hook_declaration_hash("Stop", "echo ok")
    assert (
        _codex_hook_declaration_hash("Stop", "echo ok", additional_context_limit=500) == stop_base
    )
    assert _codex_hook_declaration_hash("Stop", "echo ok", additional_context_limit=0) == stop_base
    for non_stop_ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse"):
        ns_base = _codex_hook_declaration_hash(non_stop_ev, "echo ok")
        ns_500 = _codex_hook_declaration_hash(non_stop_ev, "echo ok", additional_context_limit=500)
        assert ns_500 != ns_base, (
            f"{non_stop_ev} failed to retain non-default additionalContextLimit"
        )


def test_dr2_r8_b1_inline_python_ast_parse_rejects_indentation_error_both_launchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R8-B1: Inline Python snippets with leading indentation (or any SyntaxError)
    MUST fail `ast.parse()` -> 'fault' (never 'verified'), stay TokenPak-owned for repair,
    and be refused by BOTH guarded launch paths even when approved in `[hooks.state]`."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        hook_command_fault,
        is_tokenpak_hook_command,
    )
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    indented_snippets = [
        '-c " import sys; from tokenpak.companion.codex.hook_runner import main; sys.exit(main())"',
        '-c "\timport sys; sys.path.pop(0); from tokenpak.companion.codex.hook_runner import main; sys.exit(main())"',
    ]
    for is_win in (False, True):
        py_prefix = (
            f"& '{sys.executable}'"
            if is_win and " " in sys.executable
            else (sys.executable if is_win else f'"{sys.executable}"')
        )
        for snip in indented_snippets:
            bad_cmd = f"{py_prefix} -X utf8 {snip} Stop"
            assert is_tokenpak_hook_command(bad_cmd, windows=is_win) is True
            fault = hook_command_fault(bad_cmd, windows=is_win, env={"PATH": ""})
            assert fault is not None and "syntax" in fault.lower()
            st, rsn = assess_hook_startability(
                bad_cmd,
                windows=is_win,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )
            assert st == "fault", f"Indented inline snippet verified ({is_win}): {st} {rsn}"
            assert rsn and "indentationerror" in rsn.lower()

    # Approved indented inline hook is refused by BOTH launchers and fixed by repair!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    hooks_json = codex_dir / "hooks.json"
    config_toml = codex_dir / "config.toml"

    indented_win = f"{sys.executable} -X utf8 {indented_snippets[0]} Stop"
    doc: dict[str, Any] = {"hooks": {}}
    toml_lines: list[str] = []
    for ev, (ev_snake, timeout_sec, status_msg) in _HOOK_SPECS.items():
        cmd = indented_win if ev == "Stop" else codex_hook_command(ev, windows=True)
        entry: dict[str, Any] = {"type": "command", "command": cmd, "timeout": timeout_sec}
        if status_msg is not None:
            entry["statusMessage"] = status_msg
        doc["hooks"][ev] = [{"hooks": [entry]}]
        h = _codex_hook_declaration_hash(
            ev, cmd, timeout_sec=timeout_sec, status_message=status_msg
        )
        key = f"{hooks_json.resolve(strict=False)}:{ev_snake}:0:0"
        toml_lines.append(
            f"[hooks.state.{json.dumps(key)}]\nenabled = true\ntrusted_hash = {json.dumps(h)}\n"
        )
    hooks_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    config_toml.write_text("\n".join(toml_lines), encoding="utf-8")

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    plan = adapter.launch_plan(
        LaunchRequest(
            proxy_url="http://127.0.0.1:8766",
            launch_id="r8-b1-indent",
            user_argv=("exec", "hi"),
            user_env=env,
            headless=True,
            require_guard=True,
            tokenpak_home=tpk_home,
        )
    )
    assert plan.allowed is False
    assert "hooks.Stop=" in " ".join(plan.argv_additions)

    spawned: list[list[str]] = []
    monkeypatch.setattr(windows_launcher, "codex_binary", lambda _env=None: "codex.exe")
    monkeypatch.setattr(windows_launcher, "_has_mcp_server", lambda *_a, **_kw: True)
    monkeypatch.setattr(windows_launcher._endpoint, "bounded_call", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        windows_launcher,
        "_run_codex",
        lambda cmd, **_kw: (spawned.append(list(cmd)), 0)[1],
    )
    win_env = {**env, "TOKENPAK_CODEX_REQUIRE_GUARD": "1"}
    monkeypatch.setattr(windows_launcher, "launch_environment", lambda: dict(win_env))
    assert windows_launcher.main(["exec", "hi"]) == 1
    assert spawned == []

    rep_n, _, rep_err = repair_stale_codex_hooks(codex_dir, env=env, windows=True)
    assert rep_err is None and rep_n == 1


def test_dr2_r8_b2_b3_event_wide_verified_coverage_across_merge_and_surgical_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R8-B2 & R8-B3:
    - R8-B2: Mixed handler with fatal `-X int_max_str_digits=100` is NOT positive verified
      coverage, so full merge replaces a broken pure sibling (leaving 1 verified handler,
      NOT [fault, fault]).
    - R8-B3(a): Full merge of `[broken_pure, working_pure, mixed_user_on_current]` keeps
      verified count == 1 (never activating a second runnable handler!).
    - R8-B3(b): Surgical repair on `[broken_pure, working_mixed_tpk, unrelated_user]` makes
      0 edits (keeps [fault, verified, user] rather than turning into [verified, verified]!)."""
    from tokenpak._codex_hook_cmd import assess_hook_startability, format_windows_hook_executable
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(codex_hooks, "os", _WinOS())
    win_py = format_windows_hook_executable(sys.executable)
    broken_pure = {
        "type": "command",
        "command": r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    working_pure = {
        "type": "command",
        "command": codex_hook_command("Stop", windows=True),
    }
    mixed_fatal_opt = {
        "type": "command",
        "command": "my-posix-audit.sh --strict",
        "commandWindows": f"{win_py} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner Stop",
    }
    mixed_user_win = {
        "type": "command",
        "command": "/old/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop",
        "commandWindows": r"C:\tools\team-hook.cmd",
    }
    working_mixed_win = {
        "type": "command",
        "command": "my-posix-audit.sh --strict",
        "commandWindows": codex_hook_command("Stop", windows=True),
    }
    unrelated_user = {"type": "command", "command": "echo unrelated-user-hook"}
    # R9-B5: Construct explicit Windows replacement entries (do NOT rely on
    # `generate_hooks_json()` which bakes POSIX Bash commands at import time on Linux CI!).
    new_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    # R8-B2 + R9-B1: `[broken_pure, mixed_fatal_opt, unrelated_user]` -> BOTH full merge AND
    # broken-only merge heal `broken_pure` instead of leaving `[fault, fault]`!
    doc_b2 = {"hooks": {"Stop": [{"hooks": [broken_pure, mixed_fatal_opt, unrelated_user]}]}}
    for only_broken in (False, True):
        merged_b2 = codex_hooks._merge_hooks(doc_b2, new_doc, only_broken=only_broken)
        h_b2 = merged_b2["hooks"]["Stop"][0]["hooks"]
        assert len(h_b2) == 3
        assert h_b2[1] == mixed_fatal_opt and h_b2[2] == unrelated_user
        assert (
            assess_hook_startability(
                codex_hooks._command(h_b2[0]),
                windows=True,
                require_current_python=False,
                expected_event="Stop",
            )[0]
            == "verified"
        ), f"Merge (only_broken={only_broken}) failed to heal broken_pure alongside fatal mixed"

    # R8-B3(a): `[broken_pure, working_pure, mixed_user_win]` -> full merge keeps 1 verified!
    doc_b3a = {"hooks": {"Stop": [{"hooks": [broken_pure, working_pure, mixed_user_win]}]}}
    for only_broken in (False, True):
        merged_b3a = codex_hooks._merge_hooks(doc_b3a, new_doc, only_broken=only_broken)
        h_b3a = merged_b3a["hooks"]["Stop"][0]["hooks"]
        assert len(h_b3a) == 3
        assert h_b3a[1] == working_pure and h_b3a[2] == mixed_user_win
        verified_b3a = [
            h
            for h in h_b3a
            if assess_hook_startability(
                codex_hooks._command(h),
                windows=True,
                require_current_python=False,
                expected_event="Stop",
            )[0]
            == "verified"
        ]
        assert len(verified_b3a) == 1, (
            f"Duplicate verified handlers after merge (only_broken={only_broken}): {h_b3a}"
        )

    # R8-B3(b): Surgical repair on `[broken_pure, working_mixed_win, unrelated_user]` makes 0 edits!
    rep_dir = tmp_path / "r8_b3_surgical"
    rep_dir.mkdir()
    doc_b3b = {"hooks": {"Stop": [{"hooks": [broken_pure, working_mixed_win, unrelated_user]}]}}
    raw_b3b = json.dumps(doc_b3b, indent=2) + "\n"
    (rep_dir / "hooks.json").write_text(raw_b3b, encoding="utf-8")
    n_rep, _, err_rep = repair_stale_codex_hooks(rep_dir, env={"PATH": ""}, windows=True)
    assert err_rep is None and n_rep == 0, f"Surgical repair duplicated verified handler: n={n_rep}"
    assert (rep_dir / "hooks.json").read_text(encoding="utf-8") == raw_b3b


def test_dr2_r8_b4_b5_n1_n2_partial_ps_quotes_c_isspace_invalid_utf8_and_null_dup_alias(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R8-B4, R8-B5, R8-N1, R8-N2:
    - R8-B4: Valid partially-quoted PowerShell path `C:\\...\\Programs\\"Python"\\Python310\\python.exe`
      is NOT 'fault' (classified 'indeterminate'; surgical repair makes 0 edits).
    - R8-B5: `-X int_max_str_digits=` honors C ASCII `isspace` (`" \\t\\n\\r\\v\\f"` -> 'verified'),
      rejects ASCII control separators (`\\x1c`, `\\x1d`, `\\x1e`, `\\x1f` -> 'fault'), and
      treats locale-dependent non-ASCII Unicode whitespace (`\\xa0`, `\\u2000`) as 'indeterminate'.
    - R8-N1: Invalid UTF-8 (`b"\\xff\\xfe"`) in `config.toml` or `hooks.state` fails closed to
      `UNAPPROVED` without uncaught `UnicodeDecodeError` (and invalid `config.toml` does NOT
      fall through to legacy `hooks.state`).
    - R8-N2: Duplicate Windows aliases with `null` (`{"commandWindows": None, "command_windows": ...}`)
      are rejected consistently across discovery, companion doctor, and surgical repair."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        hook_command_fault,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        _read_hooks_json_strict_for_codex,
        repair_stale_codex_hooks,
    )

    # --- R8-B4 + R9-B3 + R9-B5: Partially-quoted PowerShell paths (embedded double, ASCII
    #     single, AND Unicode single quotes) are NOT 'fault' and NOT rewritten by repair —
    #     constructed platform-independently so the test works identically on Linux & Windows CI! ---
    py_exe = tmp_path / "Programs" / "Python" / "Python310" / "python.exe"
    py_exe.parent.mkdir(parents=True)
    py_exe.write_text("stub", encoding="utf-8")
    sep = os.sep
    partial_variants = [
        ("emb_dbl", str(py_exe).replace(f"{sep}Python{sep}", f'{sep}"Python"{sep}')),
        ("emb_sq", str(py_exe).replace(f"{sep}Python{sep}", f"{sep}'Python'{sep}")),
        ("emb_usq", str(py_exe).replace(f"{sep}Python{sep}", f"{sep}\u2018Python\u2019{sep}")),
    ]
    for p_label, p_path in partial_variants:
        assert p_path != str(py_exe), f"Platform-independent substitution was a no-op for {p_label}"
        partial_cmd = f"{p_path} -X utf8 -m tokenpak.companion.codex.hook_runner Stop"
        assert hook_command_fault(partial_cmd, windows=True, env={"PATH": ""}) is None, p_label
        st_part, _ = assess_hook_startability(
            partial_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
        )
        assert st_part == "indeterminate", f"Partially-quoted {p_label} path got {st_part}"

        part_dir = tmp_path / f"r8_b4_repair_{p_label}"
        part_dir.mkdir()
        raw_part = json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": partial_cmd}]}]}}
        )
        (part_dir / "hooks.json").write_text(raw_part, encoding="utf-8")
        n_part, _, err_part = repair_stale_codex_hooks(part_dir, env={"PATH": ""}, windows=True)
        assert n_part == 0 and err_part is None, f"Repair modified valid {p_label} path"
        assert (part_dir / "hooks.json").read_text(encoding="utf-8") == raw_part

    # Also verify POSIX-style path formatting under simulated Linux platform (R9-B5).
    with monkeypatch.context() as mp:
        mp.setattr("tokenpak._codex_hook_cmd.sys.platform", "linux")
        posix_emb_dbl = py_exe.as_posix().replace("/Python/", '/"Python"/')
        posix_emb_sq = py_exe.as_posix().replace("/Python/", "/'Python'/")
        for p_cmd in (
            f"{posix_emb_dbl} -X utf8 -m tokenpak.companion.codex.hook_runner Stop",
            f"{posix_emb_sq} -X utf8 -m tokenpak.companion.codex.hook_runner Stop",
        ):
            assert hook_command_fault(p_cmd, windows=True, env={"PATH": ""}) is None
            assert (
                assess_hook_startability(
                    p_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
                )[0]
                == "indeterminate"
            )

    # --- R8-B5: Exact C ASCII isspace vs control separators vs non-ASCII Unicode whitespace ---
    from tokenpak._codex_hook_cmd import _classify_python_x_opt

    py_q = f'"{sys.executable}"'
    for ascii_ws in (" ", "\t", "\v", "\f"):
        ok_cmd = f'{py_q} -X "int_max_str_digits={ascii_ws}640" -m tokenpak.companion.codex.hook_runner Stop'
        assert (
            assess_hook_startability(
                ok_cmd,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "verified"
        ), f"ASCII C isspace {ascii_ws!r} failed"
    # `\n` and `\r` are accepted by _classify_python_x_opt (C isspace), while full shell commands
    # containing newlines stay safely 'indeterminate' under has_unquoted_shell_operator.
    for nl_ws in ("\n", "\r"):
        assert _classify_python_x_opt(f"int_max_str_digits={nl_ws}640")[0] == "ok"

    for ctrl_sep in ("\x1c", "\x1d", "\x1e", "\x1f", "\u00a0\x1c", "\x1c\u00a0", " \x1c"):
        bad_cmd = f'{py_q} -X "int_max_str_digits={ctrl_sep}640" -m tokenpak.companion.codex.hook_runner Stop'
        assert (
            assess_hook_startability(
                bad_cmd,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "fault"
        ), f"ASCII control separator {ctrl_sep!r} was not fault"

    for non_ascii_ws in ("\u00a0", "\u2000"):
        uni_cmd = (
            f'{py_q} -X "int_max_str_digits={non_ascii_ws}640" '
            "-m tokenpak.companion.codex.hook_runner Stop"
        )
        assert (
            assess_hook_startability(
                uni_cmd,
                windows=False,
                env={"PATH": ""},
                require_current_python=True,
                expected_event="Stop",
            )[0]
            == "indeterminate"
        ), f"Non-ASCII whitespace {non_ascii_ws!r} was not indeterminate"

    # --- R8-N1 + R9-N2: Invalid UTF-8 in config.toml and hooks.state fails closed cleanly ---
    # Establish a positive APPROVED baseline with properly bound legacy `source="sessionFlags"`
    # entries BEFORE injecting invalid UTF-8 bytes!
    env, client_home, tpk_home = _isolated_env(tmp_path)
    _apply_env(monkeypatch, env)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    legacy_entries = [
        {
            "event": ev,
            "source": "sessionFlags",
            "command": codex_hook_command(ev, windows=True),
            "trusted": True,
            "enabled": True,
        }
        for ev in _HOOK_SPECS
    ]
    (codex_dir / "hooks.state").write_text(json.dumps({"hooks": legacy_entries}), encoding="utf-8")
    adp = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    assert adp.inspect().hook_trust_state == HookTrustState.APPROVED, (
        "Legacy hooks.state positive control did not evaluate APPROVED before corruption"
    )

    # Corrupt config.toml with invalid UTF-8 -> authoritative UNAPPROVED (does NOT fall through)!
    (codex_dir / "config.toml").write_bytes(b"\xff\xfe")
    assert adp.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # Remove config.toml and corrupt hooks.state with invalid UTF-8 -> UNAPPROVED!
    (codex_dir / "config.toml").unlink()
    (codex_dir / "hooks.state").write_bytes(b"\xff\xfe")
    assert adp.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # --- R8-N2 + R9-N3: Duplicate Windows aliases with `null` rejected on BOTH Windows & POSIX ---
    dup_handler = {
        "type": "command",
        "command": "bash /old/venv/tokenpak/companion/codex/hooks_stop.sh",
        "commandWindows": None,
        "command_windows": codex_hook_command("Stop", windows=True),
    }
    assert select_codex_effective_command(dup_handler, is_windows=True) == (None, "")
    dup_dir = tmp_path / "r8_n2_dup_null"
    dup_dir.mkdir()
    dup_doc = {"hooks": {ev: [{"hooks": [dup_handler]}] for ev in _HOOK_SPECS}}
    raw_dup = json.dumps(dup_doc, indent=2) + "\n"
    (dup_dir / "hooks.json").write_text(raw_dup, encoding="utf-8")
    assert _read_hooks_json_strict_for_codex(dup_dir / "hooks.json")[0] is None
    for sim_win in (True, False):
        rep_dup, _, err_dup = repair_stale_codex_hooks(dup_dir, env={"PATH": ""}, windows=sim_win)
        assert rep_dup == 0 and err_dup is None, (
            f"Duplicate alias with null was repaired on windows={sim_win}"
        )
        assert (dup_dir / "hooks.json").read_text(encoding="utf-8") == raw_dup
    with monkeypatch.context() as mp:

        class _WinOS2:
            name = "nt"

            def __getattr__(self, attr):
                return getattr(os, attr)

        mp.setenv("CODEX_HOME", str(dup_dir))
        mp.setattr(codex_hooks, "os", _WinOS2())
        ok_dup, detail_dup = companion_doctor.check_hooks_json()
        assert ok_dup is False and "5 hooks wired" not in detail_dup


def test_dr2_r9_b2_b4_disabled_win_merge_prioritized_repair_and_non_command_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R9-B2 & R9-B4:
    - R9-B2: Explicitly disabled Windows handlers (`commandWindows: " "` / `command_windows: ""`)
      are preserved untouched by `_merge_hooks()` across BOTH merge modes (`only_broken=True`
      and `only_broken=False`) and BOTH Windows aliases (never reactivated!).
    - R9-B4: Surgical repair prioritizes synchronous + unconditional candidates ahead of
      restricted-matcher (`matcher="Bash"`) and `async: true` handlers regardless of group
      ordering, and does NOT treat restricted/async handlers as satisfying unconditional coverage.
    - Companion `_event_has_verified_current_platform_coverage()` excludes non-command,
      `async: true`, and restricted-matcher handlers."""
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(codex_hooks, "os", _WinOS())
    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    # --- R9-B2: Explicitly disabled Windows handlers stay untouched across both aliases & modes ---
    mixed_user_win = {
        "type": "command",
        "command": "/old/venv/bin/python -m tokenpak.companion.codex.hook_runner Stop",
        "commandWindows": r"C:\tools\team-hook.cmd",
    }
    for win_alias, empty_val in (("commandWindows", " "), ("command_windows", "")):
        disabled_pure = {
            "type": "command",
            "command": codex_hook_command("Stop", windows=False),
            win_alias: empty_val,
        }
        doc_dis = {"hooks": {"Stop": [{"hooks": [disabled_pure, mixed_user_win]}]}}
        for only_broken in (True, False):
            merged_dis = codex_hooks._merge_hooks(doc_dis, new_win_doc, only_broken=only_broken)
            out_h = merged_dis["hooks"]["Stop"][0]["hooks"]
            assert out_h == [disabled_pure, mixed_user_win], (
                f"Disabled {win_alias}={empty_val!r} reactivated under only_broken={only_broken}: {out_h}"
            )

    # --- R9-B4(a): Surgical repair prioritizes unconditional group over Bash-matcher group ---
    broken_ptu = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    valid_ptu = codex_hook_command("PreToolUse", windows=True)
    for label, groups_list, expected_uncond_idx in (
        (
            "bash_first_uncond_second",
            [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": broken_ptu}]},
                {"hooks": [{"type": "command", "command": broken_ptu}]},
            ],
            1,
        ),
        (
            "uncond_first_bash_second",
            [
                {"hooks": [{"type": "command", "command": broken_ptu}]},
                {"matcher": "Bash", "hooks": [{"type": "command", "command": broken_ptu}]},
            ],
            0,
        ),
        (
            "verified_bash_first_broken_uncond_second",
            [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": valid_ptu}]},
                {"hooks": [{"type": "command", "command": broken_ptu}]},
            ],
            1,
        ),
    ):
        rdir = tmp_path / f"r9_b4_{label}"
        rdir.mkdir()
        (rdir / "hooks.json").write_text(
            json.dumps({"hooks": {"PreToolUse": groups_list}}, indent=2) + "\n",
            encoding="utf-8",
        )
        n_rep, _, err_rep = repair_stale_codex_hooks(rdir, env={"PATH": ""}, windows=True)
        assert err_rep is None and n_rep == 1, (
            f"{label}: expected 1 repair, got {n_rep} ({err_rep})"
        )
        after = json.loads((rdir / "hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
        assert after[expected_uncond_idx]["hooks"][0]["command"] == valid_ptu, (
            f"{label}: unconditional group was NOT repaired! {after}"
        )
        # Strict global discovery now accepts PreToolUse (zero per-launch fallback)!
        adp_env = {**os.environ, "CODEX_HOME": str(rdir), "TOKENPAK_HOME": str(tmp_path)}
        adp = CodexHarnessAdapter(env=adp_env, tokenpak_home=tmp_path, windows=True)
        p = adp.launch_plan(
            LaunchRequest(
                proxy_url="http://127.0.0.1:8766",
                launch_id=f"r9-b4-{label}",
                user_argv=("exec", "hi"),
                user_env=adp_env,
                tokenpak_home=tmp_path,
            )
        )
        assert "hooks.PreToolUse=" not in " ".join(p.argv_additions), (
            f"{label}: global discovery still rejected PreToolUse after repair!"
        )

    # --- R9-B4(b): Surgical repair prioritizes sync unconditional over async handlers ---
    for async_label, async_cmd in (("broken_async", broken_ptu), ("verified_async", valid_ptu)):
        adir = tmp_path / f"r9_b4_{async_label}"
        adir.mkdir()
        (adir / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": async_cmd, "async": True},
                                    {"type": "command", "command": broken_ptu},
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
        n_a, _, err_a = repair_stale_codex_hooks(adir, env={"PATH": ""}, windows=True)
        assert err_a is None and n_a == 1
        after_a = json.loads((adir / "hooks.json").read_text(encoding="utf-8"))["hooks"][
            "PreToolUse"
        ][0]["hooks"]
        assert after_a[0]["command"] == async_cmd  # async handler untouched
        assert after_a[1]["command"] == valid_ptu  # sync unconditional handler repaired!

    # --- R9-B4(c): Companion coverage scan excludes non-command, async, and restricted handlers ---
    for non_covering_groups in (
        [{"hooks": [{"type": "prompt", "command": valid_ptu}]}],
        [{"hooks": [{"type": "mcp_tool", "server": "s", "tool": "t", "command": valid_ptu}]}],
        [{"hooks": [{"type": "command", "command": valid_ptu, "async": True}]}],
        [{"matcher": "Bash", "hooks": [{"type": "command", "command": valid_ptu}]}],
    ):
        assert (
            codex_hooks._event_has_verified_current_platform_coverage(
                "PreToolUse", non_covering_groups, is_windows=True
            )
            is False
        ), f"Falsely counted non-covering handler as verified: {non_covering_groups}"


def test_dr2_r10_b1_b2_b3_b4_n1_companion_merge_uninstall_and_doctor_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R10-B1, R10-B2, R10-B3, R10-B4, and R10-N1:
    - R10-B1: Standalone Windows opt-out (`commandWindows: " "` / `command_windows: ""`
      WITHOUT a mixed sibling) is respected across BOTH `only_broken=True` and
      `only_broken=False` (final append pass skips disabled events, strict discovery stays absent).
    - R10-B2: Restricted `matcher="Bash"` group containing `[verified_mixed, broken_pure]`
      keeps runnable TokenPak handler count at 1 across BOTH `only_broken=True` and
      `only_broken=False` (no duplicate handler regression).
    - R10-B3: Companion merge applies the exact same candidate-priority policy as surgical
      repair across BOTH `[matcher="Bash" broken, unconditional verified]` and
      `[matcher="Bash" broken, unconditional broken]` (plus `[async verified, sync broken]`)
      under BOTH `only_broken=True` and `only_broken=False`.
    - R10-B4: Non-command handlers (`prompt`, `mcp_tool`, `agent`, `type: null`) carrying
      incidental TokenPak `command` strings are excluded from ownership, full/broken-only
      merge, uninstall, companion doctor, and legacy leftover detection.
    - R10-N1: Broken-only merge (`only_broken=True`) uses event-specific positive startability
      everywhere: replaces lone `-X int_max_str_digits=100` handlers AND replaces wrong-event
      (`Stop` under `PreToolUse`) + stale sibling handlers."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import uninstall as codex_uninstall
    from tokenpak.harnesses.codex import (
        _detect_legacy_leftovers,
        _existing_valid_global_tokenpak_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(codex_hooks, "os", _WinOS())

    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    def _runnable_verified_count(groups: list[dict[str, Any]], event: str) -> int:
        count = 0
        for g in groups:
            for h in g.get("hooks", []):
                if not isinstance(h, dict) or h.get("type") not in (None, "command"):
                    continue
                _, cmd = select_codex_effective_command(h, is_windows=True)
                if not cmd:
                    continue
                st, _ = assess_hook_startability(
                    cmd,
                    windows=True,
                    require_current_python=False,
                    expected_event=event,
                )
                if st == "verified":
                    count += 1
        return count

    # --- R10-B1: Standalone Windows opt-out (NO mixed sibling!) across both aliases & modes ---
    for win_alias, empty_val in (("commandWindows", " "), ("command_windows", "")):
        disabled_only = {
            "type": "command",
            "command": codex_hook_command("Stop", windows=False),
            win_alias: empty_val,
        }
        doc_standalone = {"hooks": {"Stop": [{"hooks": [disabled_only]}]}}
        for only_broken in (True, False):
            merged_sa = codex_hooks._merge_hooks(
                doc_standalone, new_win_doc, only_broken=only_broken
            )
            stop_groups = merged_sa["hooks"]["Stop"]
            assert stop_groups == [{"hooks": [disabled_only]}], (
                f"R10-B1: standalone {win_alias}={empty_val!r} bypassed under "
                f"only_broken={only_broken}: {stop_groups}"
            )
            # Strict global discovery MUST remain absent for Stop!
            sa_dir = tmp_path / f"r10_b1_{win_alias}_{only_broken}"
            sa_dir.mkdir()
            (sa_dir / "hooks.json").write_text(json.dumps(merged_sa, indent=2), encoding="utf-8")
            found_sa = _existing_valid_global_tokenpak_hooks(sa_dir, is_windows=True)
            assert "Stop" not in found_sa, (
                f"R10-B1: strict global discovery unexpectedly found Stop after {only_broken=}"
            )

    # --- R10-B2: Restricted matcher="Bash" with [verified_mixed, broken_pure] -> count == 1 ---
    valid_ptu = codex_hook_command("PreToolUse", windows=True)
    broken_ptu = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    verified_mixed_ptu = {
        "type": "command",
        "command": "/usr/local/bin/my-team-hook.sh",
        "commandWindows": valid_ptu,
    }
    broken_pure_ptu = {"type": "command", "command": broken_ptu}
    doc_r10_b2 = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [verified_mixed_ptu, broken_pure_ptu],
                }
            ]
        }
    }
    for only_broken in (True, False):
        merged_b2 = codex_hooks._merge_hooks(doc_r10_b2, new_win_doc, only_broken=only_broken)
        ptu_groups = merged_b2["hooks"]["PreToolUse"]
        assert _runnable_verified_count(ptu_groups, "PreToolUse") == 1, (
            f"R10-B2: duplicate verified handler created under only_broken={only_broken}: "
            f"{ptu_groups}"
        )
        assert ptu_groups[0]["hooks"] == [verified_mixed_ptu, broken_pure_ptu]

    # --- R10-B3: Companion merge preserves/selects unconditional group over restricted/async ---
    doc_bash_broken_uncond_verified = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": broken_ptu}]},
                {"hooks": [{"type": "command", "command": valid_ptu}]},
            ]
        }
    }
    for only_broken in (True, False):
        merged_b3a = codex_hooks._merge_hooks(
            doc_bash_broken_uncond_verified, new_win_doc, only_broken=only_broken
        )
        b3a_groups = merged_b3a["hooks"]["PreToolUse"]
        assert len(b3a_groups) == 2 and b3a_groups[0]["hooks"] == []
        assert b3a_groups[1]["hooks"][0]["command"] == valid_ptu
        b3a_dir = tmp_path / f"r10_b3a_{only_broken}"
        b3a_dir.mkdir()
        (b3a_dir / "hooks.json").write_text(json.dumps(merged_b3a, indent=2), encoding="utf-8")
        found_b3a = _existing_valid_global_tokenpak_hooks(b3a_dir, is_windows=True)
        assert "PreToolUse" in found_b3a, (
            f"R10-B3: unconditional PreToolUse lost under only_broken={only_broken}: {b3a_groups}"
        )

    doc_bash_broken_uncond_broken = {
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": broken_ptu}]},
                {"hooks": [{"type": "command", "command": broken_ptu}]},
            ]
        }
    }
    for only_broken in (True, False):
        merged_b3b = codex_hooks._merge_hooks(
            doc_bash_broken_uncond_broken, new_win_doc, only_broken=only_broken
        )
        b3b_groups = merged_b3b["hooks"]["PreToolUse"]
        assert len(b3b_groups) == 2 and b3b_groups[0]["hooks"] == []
        assert b3b_groups[1]["hooks"][0]["command"] == valid_ptu
        b3b_dir = tmp_path / f"r10_b3b_{only_broken}"
        b3b_dir.mkdir()
        (b3b_dir / "hooks.json").write_text(json.dumps(merged_b3b, indent=2), encoding="utf-8")
        found_b3b = _existing_valid_global_tokenpak_hooks(b3b_dir, is_windows=True)
        assert "PreToolUse" in found_b3b, (
            f"R10-B3: restricted group picked over unconditional under only_broken={only_broken}"
        )

    # Same-group [verified async, broken sync] still repairs the broken sync handler!
    doc_async_and_broken_sync = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": valid_ptu, "async": True},
                        {"type": "command", "command": broken_ptu},
                    ]
                }
            ]
        }
    }
    for only_broken in (True, False):
        merged_async = codex_hooks._merge_hooks(
            doc_async_and_broken_sync, new_win_doc, only_broken=only_broken
        )
        as_dir = tmp_path / f"r10_b3_async_{only_broken}"
        as_dir.mkdir()
        (as_dir / "hooks.json").write_text(json.dumps(merged_async, indent=2), encoding="utf-8")
        assert "PreToolUse" in _existing_valid_global_tokenpak_hooks(as_dir, is_windows=True)

    # --- R10-B4: Non-command handlers with incidental TokenPak `command` strings stay untouched ---
    valid_stop = codex_hook_command("Stop", windows=True)
    stale_stop = r"bash C:\old\venv\tokenpak\companion\codex\hooks_stop.sh"
    non_cmd_handlers = [
        {"type": "prompt", "prompt": "check summary", "command": stale_stop},
        {"type": "mcp_tool", "server": "audit", "tool": "check", "command": valid_stop},
        {
            "type": "agent",
            "prompt": "review",
            "command": stale_stop,
            "commandWindows": r"C:\tools\user.cmd",
        },
        {"type": None, "command": stale_stop},
    ]
    for idx, nc_handler in enumerate(non_cmd_handlers):
        assert codex_hooks._handler_field_ownership(nc_handler) == (False, False, [], [])
        doc_nc = {"hooks": {"Stop": [{"hooks": [nc_handler]}]}}
        assert codex_hooks._mixed_ownership_handlers(doc_nc) == []
        assert codex_hooks._has_pure_tokenpak_hook(doc_nc) is False
        assert list(codex_hooks._own_commands(doc_nc)) == []

        # Broken-only merge: untouched!
        merged_nc_ob = codex_hooks._merge_hooks(doc_nc, new_win_doc, only_broken=True)
        assert merged_nc_ob["hooks"]["Stop"] == [{"hooks": [nc_handler]}]

        # Full merge: non-command handler preserved at index 0, TokenPak command appended after!
        merged_nc_full = codex_hooks._merge_hooks(doc_nc, new_win_doc, only_broken=False)
        assert merged_nc_full["hooks"]["Stop"][0] == {"hooks": [nc_handler]}
        assert merged_nc_full["hooks"]["Stop"][1]["hooks"][0]["command"] == valid_stop

        # Uninstall on file containing ONLY non-command handler: untouched & returns False!
        nc_dir = tmp_path / f"r10_b4_nc_{idx}"
        nc_dir.mkdir()
        nc_path = nc_dir / "hooks.json"
        raw_nc = json.dumps(doc_nc, indent=2) + "\n"
        nc_path.write_text(raw_nc, encoding="utf-8")
        changed_nc, detail_nc = codex_uninstall.clean_hooks_json(nc_path)
        assert changed_nc is False and "no tokenpak entries" in detail_nc
        assert nc_path.read_text(encoding="utf-8") == raw_nc

        # Uninstall on file with non-command handler + real pure TokenPak handler:
        # strips ONLY the pure command handler and preserves the non-command handler!
        doc_nc_plus_tpk = {
            "hooks": {
                "Stop": [
                    {"hooks": [nc_handler]},
                    {"hooks": [{"type": "command", "command": valid_stop}]},
                ]
            }
        }
        nc_path.write_text(json.dumps(doc_nc_plus_tpk, indent=2) + "\n", encoding="utf-8")
        changed_nc2, _ = codex_uninstall.clean_hooks_json(nc_path)
        assert changed_nc2 is True
        after_uninst = json.loads(nc_path.read_text(encoding="utf-8"))
        assert after_uninst["hooks"]["Stop"] == [{"hooks": [nc_handler]}]

        # Legacy leftover detection skips non-command handlers too!
        nc_path.write_text(raw_nc, encoding="utf-8")
        leftovers_nc, warnings_nc, stale_nc = _detect_legacy_leftovers(
            nc_dir, windows=True, env={"PATH": ""}
        )
        assert leftovers_nc == [] and stale_nc == []
        assert not any("mixed" in w.lower() for w in warnings_nc)

    # --- R10-N1: Broken-only merge replaces fatal `-X int_max_str_digits=100` & wrong-event ---
    py_fmt = format_windows_hook_executable(sys.executable)
    fatal_opt_stop = (
        f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner Stop"
    )
    doc_fatal_lone = {
        "hooks": {"Stop": [{"hooks": [{"type": "command", "command": fatal_opt_stop}]}]}
    }
    merged_fatal = codex_hooks._merge_hooks(doc_fatal_lone, new_win_doc, only_broken=True)
    assert merged_fatal["hooks"]["Stop"][0]["hooks"][0]["command"] == valid_stop

    # Companion doctor and `_needs_windows_hook_refresh` also flag `-X int_max_str_digits=100`!
    fatal_dir = tmp_path / "r10_n1_fatal_doctor"
    fatal_dir.mkdir()
    fatal_doc_all = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": fatal_opt_stop
                            if ev == "Stop"
                            else codex_hook_command(ev, windows=True),
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    fatal_hooks_path = fatal_dir / "hooks.json"
    fatal_hooks_path.write_text(json.dumps(fatal_doc_all, indent=2), encoding="utf-8")
    assert codex_hooks._needs_windows_hook_refresh(fatal_hooks_path) is True
    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(fatal_dir))
        ok_f, msg_f = companion_doctor.check_hooks_json()
        assert ok_f is False and "Stop" in msg_f

    # Wrong-event command (`Stop` under `PreToolUse`) alongside stale sibling under only_broken=True
    wrong_event_ptu = f"{py_fmt} -u -m tokenpak.companion.codex.hook_runner Stop"
    doc_wrong_event = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": broken_ptu},
                        {"type": "command", "command": wrong_event_ptu},
                    ]
                }
            ]
        }
    }
    assert codex_hooks._works("PreToolUse", doc_wrong_event["hooks"]["PreToolUse"]) is False
    merged_we = codex_hooks._merge_hooks(doc_wrong_event, new_win_doc, only_broken=True)
    assert merged_we["hooks"]["PreToolUse"] == new_win_doc["hooks"]["PreToolUse"]


def test_dr2_r10_n2_empty_embedded_powershell_quotes_preserved(tmp_path: Path) -> None:
    """Codex R10-N2: Empty embedded PowerShell quote pairs (``Pyth''on310``, ``Pyth\"\"on310``,
    ``Pyth‘’on310``, ``Pyth’’on310``, ``Pyth“”on310``, ``Py''th''on310``) execute cleanly on
    PowerShell 7.6 and MUST NOT be classified as ``fault`` or rewritten by surgical repair."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        hook_command_fault,
        is_tokenpak_hook_command,
    )
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # Construct a real executable file under `<tmp>/Python310/python.exe` using os.sep so
    # this test exercises real path resolution on both Windows and Linux CI!
    py_dir = tmp_path / "Python310"
    py_dir.mkdir(parents=True, exist_ok=True)
    py_exe = py_dir / "python.exe"
    py_exe.write_text("", encoding="utf-8")
    if os.name != "nt":
        py_exe.chmod(0o755)

    sep = os.sep
    base_str = str(py_exe)
    assert f"{sep}Python310{sep}" in base_str

    variants = (
        ("empty_sq", base_str.replace(f"{sep}Python310{sep}", f"{sep}Pyth''on310{sep}")),
        ("empty_dq", base_str.replace(f"{sep}Python310{sep}", f'{sep}Pyth""on310{sep}')),
        (
            "empty_usq_lr",
            base_str.replace(f"{sep}Python310{sep}", f"{sep}Pyth\u2018\u2019on310{sep}"),
        ),
        (
            "empty_usq_rr",
            base_str.replace(f"{sep}Python310{sep}", f"{sep}Pyth\u2019\u2019on310{sep}"),
        ),
        ("empty_udq", base_str.replace(f"{sep}Python310{sep}", f"{sep}Pyth\u201c\u201don310{sep}")),
        ("empty_sq_twice", base_str.replace(f"{sep}Python310{sep}", f"{sep}Py''th''on310{sep}")),
        ("empty_sq_start", base_str.replace(f"{sep}Python310{sep}", f"{sep}''Python310{sep}")),
        ("empty_sq_end", base_str.replace(f"{sep}Python310{sep}", f"{sep}Python310''{sep}")),
    )

    for label, quoted_exe in variants:
        assert quoted_exe != base_str
        cmd = f"{quoted_exe} -m tokenpak.companion.codex.hook_runner Stop"
        assert is_tokenpak_hook_command(cmd, windows=True) is True, label
        assert hook_command_fault(cmd, windows=True, env={"PATH": ""}) is None, (
            f"{label}: hook_command_fault falsely flagged valid empty embedded quotes"
        )
        st, _ = assess_hook_startability(
            cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="Stop",
        )
        assert st == "indeterminate", f"{label}: expected indeterminate, got {st}"

        # Surgical repair makes 0 edits (never destructively rewrites working command)!
        rdir = tmp_path / f"r10_n2_{label}"
        rdir.mkdir()
        raw = (
            json.dumps(
                {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}, indent=2
            )
            + "\n"
        )
        (rdir / "hooks.json").write_text(raw, encoding="utf-8")
        n_rep, _, err_rep = repair_stale_codex_hooks(rdir, env={"PATH": ""}, windows=True)
        assert n_rep == 0 and err_rep is None, f"{label}: surgical repair rewrote working hook!"
        assert (rdir / "hooks.json").read_text(encoding="utf-8") == raw

    # Negative control 1: Leading empty quotes WITHOUT `&` (`''C:\...\python.exe`) fails PowerShell
    # with ParserError -> MUST be classified `fault`!
    lead_empty_cmd = f"''{base_str} -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(
            lead_empty_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
        )[0]
        == "fault"
    )

    # Negative control 2: Empty embedded quotes pointing to a MISSING path MUST still be `fault`!
    missing_exe = str(tmp_path / "NoSuchDir" / "python.exe").replace(
        f"{sep}NoSuchDir{sep}", f"{sep}No''SuchDir{sep}"
    )
    missing_cmd = f"{missing_exe} -m tokenpak.companion.codex.hook_runner Stop"
    assert (
        assess_hook_startability(
            missing_cmd, windows=True, env={"PATH": ""}, expected_event="Stop"
        )[0]
        == "fault"
    )


def test_dr2_r11_b1_b3_n1_companion_merge_index_posix_optout_and_distinct_matchers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R11-B1, R11-B3, and R11-N1:
    - R11-B1: Unrelated user hook array indices are preserved inside a group when a later
      higher-priority candidate is selected (e.g. `[broken_async, user_hook, broken_sync]`
      keeps `user_hook` at index 1 across BOTH `only_broken=True` and `only_broken=False`).
    - R11-B3: POSIX merge preserves explicit Windows disablement (`commandWindows: " "` and
      `command_windows: ""`) when replacing/repairing the POSIX `command` across BOTH
      `only_broken=True` and `only_broken=False`.
    - R11-N1: Distinct restricted matchers (`^shell_command$` verified + `^apply_patch$`
      broken) never suppress or drop each other across `only_broken=True`, `only_broken=False`,
      and surgical repair."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        _existing_valid_global_tokenpak_hooks,
        repair_stale_codex_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    posix_cmds = {ev: codex_hook_command(ev, windows=False) for ev in _HOOK_SPECS}
    posix_ptu_cmd = posix_cmds["PreToolUse"]
    _use_windows_python(tmp_path, monkeypatch)
    valid_ptu_win = codex_hook_command("PreToolUse", windows=True)
    broken_ptu_win = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    # --- R11-B1: `[broken_async, user_hook, broken_sync]` keeps `user_hook` at index 1 ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        broken_async = {"type": "command", "command": broken_ptu_win, "async": True}
        user_hook = {"type": "command", "command": r"C:\tools\team-guard.cmd"}
        broken_sync = {"type": "command", "command": broken_ptu_win}
        doc_b1 = {"hooks": {"PreToolUse": [{"hooks": [broken_async, user_hook, broken_sync]}]}}
        for only_broken in (True, False):
            merged_b1 = codex_hooks._merge_hooks(doc_b1, new_win_doc, only_broken=only_broken)
            out_hooks = merged_b1["hooks"]["PreToolUse"][0]["hooks"]
            assert len(out_hooks) == 3, (
                f"R11-B1: shifted handler list under only_broken={only_broken}: {out_hooks}"
            )
            assert (
                out_hooks[0]["command"] == ""
                and out_hooks[0]["commandWindows"] == " "
                and out_hooks[0].get("async") is True
            )
            assert out_hooks[1] == user_hook, (
                f"R11-B1: user_hook moved from index 1 under only_broken={only_broken}: {out_hooks}"
            )
            assert out_hooks[2]["command"] == valid_ptu_win
            assert out_hooks[2].get("async") is not True
            b1_dir = tmp_path / f"r11_b1_{only_broken}"
            b1_dir.mkdir()
            (b1_dir / "hooks.json").write_text(json.dumps(merged_b1, indent=2), encoding="utf-8")
            assert "PreToolUse" in _existing_valid_global_tokenpak_hooks(b1_dir, is_windows=True)

        # --- R11-N1: Distinct restricted matchers (`^shell_command$` vs `^apply_patch$`) ---
        doc_n1 = {
            "hooks": {
                "PreToolUse": [
                    {
                        "matcher": "^shell_command$",
                        "hooks": [{"type": "command", "command": valid_ptu_win}],
                    },
                    {
                        "matcher": "^apply_patch$",
                        "hooks": [{"type": "command", "command": broken_ptu_win}],
                    },
                ]
            }
        }
        for only_broken in (True, False):
            merged_n1 = codex_hooks._merge_hooks(doc_n1, new_win_doc, only_broken=only_broken)
            groups_n1 = merged_n1["hooks"]["PreToolUse"]
            assert len(groups_n1) == 2, (
                f"R11-N1: distinct matcher dropped under only_broken={only_broken}: {groups_n1}"
            )
            assert groups_n1[0]["matcher"] == "^shell_command$"
            assert groups_n1[0]["hooks"][0]["command"] == valid_ptu_win
            assert groups_n1[1]["matcher"] == "^apply_patch$"
            assert groups_n1[1]["hooks"][0]["command"] == valid_ptu_win

        # Surgical repair also repairs `^apply_patch$` without touching `^shell_command$`!
        n1_dir = tmp_path / "r11_n1_surgical"
        n1_dir.mkdir()
        (n1_dir / "hooks.json").write_text(json.dumps(doc_n1, indent=2) + "\n", encoding="utf-8")
        n_rep_n1, _, err_n1 = repair_stale_codex_hooks(n1_dir, env={"PATH": ""}, windows=True)
        assert err_n1 is None and n_rep_n1 == 1
        after_n1 = json.loads((n1_dir / "hooks.json").read_text(encoding="utf-8"))["hooks"][
            "PreToolUse"
        ]
        assert after_n1[0]["matcher"] == "^shell_command$"
        assert after_n1[0]["hooks"][0]["command"] == valid_ptu_win
        assert after_n1[1]["matcher"] == "^apply_patch$"
        assert after_n1[1]["hooks"][0]["command"] == valid_ptu_win

    # --- R11-B3: POSIX merge preserves explicit Windows disablement (`commandWindows` / `command_windows`) ---
    new_posix_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_cmds[ev],
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for win_alias, empty_val in (("commandWindows", " "), ("command_windows", "")):
            posix_wrong_ev = {
                "type": "command",
                "command": "/usr/bin/python3 -m tokenpak.companion.codex.hook_runner Stop",
                win_alias: empty_val,
            }
            doc_b3 = {"hooks": {"PreToolUse": [{"hooks": [posix_wrong_ev]}]}}
            for only_broken in (True, False):
                merged_b3 = codex_hooks._merge_hooks(doc_b3, new_posix_doc, only_broken=only_broken)
                out_h = merged_b3["hooks"]["PreToolUse"][0]["hooks"][0]
                assert out_h["command"] == posix_ptu_cmd
                assert out_h.get(win_alias) == empty_val, (
                    f"R11-B3: POSIX merge erased {win_alias}={empty_val!r} under "
                    f"only_broken={only_broken}: {out_h}"
                )
                # Windows MUST still treat this handler as explicitly disabled (no fallback)!
                assert select_codex_effective_command(out_h, is_windows=True) == (win_alias, "")
                # And the repaired POSIX command passes startability on POSIX (when script exists).
                if Path(posix_ptu_cmd.split()[-1].strip("'")).is_file():
                    st_p, _ = assess_hook_startability(
                        out_h["command"],
                        windows=False,
                        env={"PATH": os.environ.get("PATH", "")},
                        expected_event="PreToolUse",
                    )
                    assert st_p in ("verified", "indeterminate")


def test_dr2_r11_b2_n2_ps_segment_expansion_and_fatal_opt_with_quoted_event(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R11-B2 and R11-N2:
    - R11-B2: Unquoted PowerShell `$env:...` expansion combined with an embedded empty
      single-quote segment (`& C:\\Users\\$env:USERNAME\\...\\Pyth''on310\\python.exe`)
      tracks expansion per segment -> `hook_command_fault() == None`,
      `assess_hook_startability() == 'indeterminate'`, and surgical repair makes 0 edits.
    - R11-N2: Fatal Python startup options (`-X int_max_str_digits=100`) return `'fault'`
      even when trailing arguments are single-quoted (`'PreToolUse'`), so companion doctor,
      `_needs_windows_hook_refresh()`, `_merge_hooks(only_broken=True)`, and surgical repair
      all detect and fix it — while valid options + `'PreToolUse'` and `-X` with `$env:`
      expansion stay `'indeterminate'`."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        format_windows_hook_executable,
        hook_command_fault,
        is_tokenpak_hook_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # --- R11-B2: PowerShell `$env:USERNAME` + embedded `''` MUST be `indeterminate` (0 edits) ---
    ps_env_empty_sq_cmd = (
        r"& C:\Users\$env:USERNAME\AppData\Local\Programs\Python\Pyth''on310\python.exe "
        "-m tokenpak.companion.codex.hook_runner Stop"
    )
    assert is_tokenpak_hook_command(ps_env_empty_sq_cmd, windows=True) is True
    assert hook_command_fault(ps_env_empty_sq_cmd, windows=True, env={"PATH": ""}) is None
    st_b2, _ = assess_hook_startability(
        ps_env_empty_sq_cmd,
        windows=True,
        env={"PATH": ""},
        require_current_python=False,
        expected_event="Stop",
    )
    assert st_b2 == "indeterminate", f"R11-B2: expected indeterminate, got {st_b2}"

    b2_dir = tmp_path / "r11_b2_ps_env_sq"
    b2_dir.mkdir()
    raw_b2 = (
        json.dumps(
            {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": ps_env_empty_sq_cmd}]}]}},
            indent=2,
        )
        + "\n"
    )
    (b2_dir / "hooks.json").write_text(raw_b2, encoding="utf-8")
    n_b2, _, err_b2 = repair_stale_codex_hooks(b2_dir, env={"PATH": ""}, windows=True)
    assert n_b2 == 0 and err_b2 is None, "R11-B2: surgical repair overwrote working PowerShell hook"
    assert (b2_dir / "hooks.json").read_text(encoding="utf-8") == raw_b2

    # --- R11-N2: Fatal `-X int_max_str_digits=100` + single-quoted `'PreToolUse'` MUST fault ---
    py_fmt = format_windows_hook_executable(sys.executable)
    fatal_quoted_cmd = (
        f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner 'PreToolUse'"
    )
    st_n2, reason_n2 = assess_hook_startability(
        fatal_quoted_cmd,
        windows=True,
        env={"PATH": ""},
        require_current_python=False,
        expected_event="PreToolUse",
    )
    assert st_n2 == "fault", f"R11-N2: expected fault, got {st_n2} ({reason_n2})"

    # Companion doctor, _needs_windows_hook_refresh, and surgical repair ALL flag/fix it!
    n2_dir = tmp_path / "r11_n2_fatal_quoted"
    n2_dir.mkdir()
    n2_doc = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                fatal_quoted_cmd
                                if ev == "PreToolUse"
                                else codex_hook_command(ev, windows=True)
                            ),
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    n2_hooks_path = n2_dir / "hooks.json"
    n2_hooks_path.write_text(json.dumps(n2_doc, indent=2) + "\n", encoding="utf-8")

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(n2_dir))
        mp.setattr(codex_hooks, "os", _WinOS())
        assert codex_hooks._needs_windows_hook_refresh(n2_hooks_path) is True
        ok_n2, msg_n2 = companion_doctor.check_hooks_json()
        assert ok_n2 is False and "PreToolUse" in msg_n2, f"R11-N2: doctor missed fault: {msg_n2}"

    n_rep_n2, _, err_n2 = repair_stale_codex_hooks(n2_dir, env={"PATH": ""}, windows=True)
    assert err_n2 is None and n_rep_n2 == 1, f"R11-N2: repair made {n_rep_n2} edits ({err_n2})"
    repaired_ptu = json.loads(n2_hooks_path.read_text(encoding="utf-8"))["hooks"]["PreToolUse"][0][
        "hooks"
    ][0]["command"]
    assert repaired_ptu == codex_hook_command("PreToolUse", windows=True)

    # Controls: valid `-X utf8` + `'PreToolUse'` and `-X int_max_str_digits=$env:LIMIT` stay `indeterminate`!
    valid_quoted_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner 'PreToolUse'"
    assert (
        assess_hook_startability(
            valid_quoted_cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )
    dynamic_opt_cmd = (
        f"{py_fmt} -X int_max_str_digits=$env:TP_LIMIT "
        "-m tokenpak.companion.codex.hook_runner 'PreToolUse'"
    )
    assert (
        assess_hook_startability(
            dynamic_opt_cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )


def test_dr2_r12_b1_b3_literal_quoted_dollar_and_cpython_int_max_semantics(
    tmp_path: Path,
) -> None:
    """Codex R12-B1 and R12-B3:
    - R12-B1: Literal `$` inside an embedded single-quoted segment (BOTH relative
      `.\\'literal$'\\..\\Python310\\python.exe` and absolute
      `<tmp>\\'literal$'\\..\\Python310\\python.exe`) carries authoritative
      `has_expansion=False` through path classification instead of falling through to
      empty-PATH lookup -> `indeterminate` and 0 surgical repair edits.
    - R12-B3: Match exact CPython 3.10 & 3.12 `-X int_max_str_digits` semantics:
      `-X int_max_str_digits=` (empty = 0) and `-X int_max_str_digits=640 -X int_max_str_digits=100`
      (first option wins) produce 0 surgical edits with `'PreToolUse'`, while lone
      `-X int_max_str_digits=100` and `-X int_max_str_digits=100 -X int_max_str_digits=640`
      fault and produce 1 surgical edit."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        format_windows_hook_executable,
        hook_command_fault,
    )
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    # --- R12-B1: Literal `$` inside embedded single-quoted segment (relative & absolute) ---
    lit_dir = tmp_path / "literal$"
    lit_dir.mkdir(parents=True, exist_ok=True)
    py_dir = tmp_path / "Python310"
    py_dir.mkdir(parents=True, exist_ok=True)
    py_exe = py_dir / "python.exe"
    py_exe.write_text("", encoding="utf-8")
    if os.name != "nt":
        py_exe.chmod(0o755)

    sep = os.sep
    rel_lit_cmd = (
        f".{sep}'literal$'{sep}..{sep}Python310{sep}python.exe "
        "-m tokenpak.companion.codex.hook_runner Stop"
    )
    abs_lit_cmd = (
        f"{tmp_path}{sep}'literal$'{sep}..{sep}Python310{sep}python.exe "
        "-m tokenpak.companion.codex.hook_runner Stop"
    )
    for label, cmd in (
        ("relative_literal_dollar", rel_lit_cmd),
        ("abs_literal_dollar", abs_lit_cmd),
    ):
        assert hook_command_fault(cmd, windows=True, env={"PATH": ""}, cwd=None) is None, label
        st, _ = assess_hook_startability(
            cmd,
            windows=True,
            env={"PATH": ""},
            cwd=None,
            require_current_python=False,
            expected_event="Stop",
        )
        assert st == "indeterminate", f"R12-B1 ({label}): expected indeterminate, got {st}"
        rdir = tmp_path / f"r12_b1_{label}"
        rdir.mkdir()
        raw = (
            json.dumps(
                {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": cmd}]}]}}, indent=2
            )
            + "\n"
        )
        (rdir / "hooks.json").write_text(raw, encoding="utf-8")
        n_rep, _, err_rep = repair_stale_codex_hooks(rdir, env={"PATH": ""}, windows=True)
        assert n_rep == 0 and err_rep is None, f"R12-B1 ({label}): rewrote working hook!"
        assert (rdir / "hooks.json").read_text(encoding="utf-8") == raw

    # --- R12-B3: CPython `-X int_max_str_digits=` & repeated-option first-wins semantics ---
    py_fmt = format_windows_hook_executable(sys.executable)
    cases = (
        ("empty_eq", "-X int_max_str_digits=", "indeterminate", 0),
        (
            "valid_then_invalid",
            "-X int_max_str_digits=640 -X int_max_str_digits=100",
            "indeterminate",
            0,
        ),
        (
            "empty_then_invalid",
            "-X int_max_str_digits= -X int_max_str_digits=100",
            "indeterminate",
            0,
        ),
        ("lone_invalid", "-X int_max_str_digits=100", "fault", 1),
        ("invalid_then_valid", "-X int_max_str_digits=100 -X int_max_str_digits=640", "fault", 1),
        ("spaces_eq", '-X "int_max_str_digits=   "', "fault", 1),
        ("bare_no_eq", "-X int_max_str_digits", "fault", 1),
    )
    for label, opts, expected_status, expected_edits in cases:
        cmd = f"{py_fmt} {opts} -m tokenpak.companion.codex.hook_runner 'PreToolUse'"
        st, _ = assess_hook_startability(
            cmd,
            windows=True,
            env={"PATH": ""},
            require_current_python=False,
            expected_event="PreToolUse",
        )
        assert st == expected_status, f"R12-B3 ({label}): expected {expected_status}, got {st}"
        cdir = tmp_path / f"r12_b3_{label}"
        cdir.mkdir()
        raw = (
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]}},
                indent=2,
            )
            + "\n"
        )
        (cdir / "hooks.json").write_text(raw, encoding="utf-8")
        n_rep, _, err_rep = repair_stale_codex_hooks(cdir, env={"PATH": ""}, windows=True)
        assert err_rep is None and n_rep == expected_edits, (
            f"R12-B3 ({label}): expected {expected_edits} edits, got {n_rep} ({err_rep})"
        )


def test_dr2_r12_b2_n1_n2_other_platform_preservation_async_restricted_and_doctor_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R12-B2, R12-N1, and R12-N2:
    - R12-B2: Non-selected handlers providing independent other-platform coverage (e.g.
      `[valid POSIX + commandWindows: ' ', empty command + valid Windows]` under POSIX merge,
      both Windows aliases, AND the inverse under Windows merge) are preserved intact!
    - R12-N1: `async: true` verified handlers in a restricted matcher group do NOT suppress
      repairing a broken synchronous handler in that same group across `only_broken=True`
      and mixed-ownership full merge.
    - R12-N2: After full merge on `[broken_async, user_hook, broken_sync]` (where
      `broken_async` is intentionally preserved to protect `user_hook`'s approval index),
      `_needs_windows_hook_refresh()` is `False`, `companion.codex.doctor.check_hooks_json()`
      passes, and surgical repair produces 0 edits."""
    from tokenpak._codex_hook_cmd import select_codex_effective_command
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import repair_stale_codex_hooks

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    posix_cmds = {ev: codex_hook_command(ev, windows=False) for ev in _HOOK_SPECS}
    valid_ptu_posix = posix_cmds["PreToolUse"]
    _use_windows_python(tmp_path, monkeypatch)
    valid_ptu_win = codex_hook_command("PreToolUse", windows=True)
    broken_ptu_win = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    new_posix_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_cmds[ev],
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    # --- R12-B2(a): POSIX merge preserves Windows-only handler (both aliases & modes) ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for win_alias in ("commandWindows", "command_windows"):
            h_posix = {
                "type": "command",
                "command": valid_ptu_posix,
                win_alias: " ",
            }
            h_win_only = {
                "type": "command",
                "command": "",
                win_alias: valid_ptu_win,
            }
            doc_pos = {"hooks": {"PreToolUse": [{"hooks": [h_posix, h_win_only]}]}}
            for only_broken in (True, False):
                merged = codex_hooks._merge_hooks(doc_pos, new_posix_doc, only_broken=only_broken)
                out_h = merged["hooks"]["PreToolUse"][0]["hooks"]
                assert len(out_h) == 2, (
                    f"R12-B2 POSIX ({win_alias}, only_broken={only_broken}) dropped Windows handler: {out_h}"
                )
                assert out_h[1] == h_win_only
                assert select_codex_effective_command(out_h[1], is_windows=True) == (
                    win_alias,
                    valid_ptu_win,
                )

    # --- R12-B2(b): Inverse Windows merge preserves POSIX-only handler ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for win_alias in ("commandWindows", "command_windows"):
            h_win_primary = {
                "type": "command",
                "command": "",
                win_alias: valid_ptu_win,
            }
            h_posix_backup = {
                "type": "command",
                "command": valid_ptu_posix,
                win_alias: broken_ptu_win,
            }
            doc_inv = {"hooks": {"PreToolUse": [{"hooks": [h_win_primary, h_posix_backup]}]}}
            for only_broken in (True, False):
                merged_inv = codex_hooks._merge_hooks(doc_inv, new_win_doc, only_broken=only_broken)
                out_inv = merged_inv["hooks"]["PreToolUse"][0]["hooks"]
                assert len(out_inv) == 2, (
                    f"R12-B2 Win ({win_alias}, only_broken={only_broken}) dropped POSIX handler: {out_inv}"
                )
                assert out_inv[1]["command"] == valid_ptu_posix
                # R14-B2: redundant Windows fallback is disabled on the opposite-platform-retained slot!
                assert select_codex_effective_command(out_inv[1], is_windows=True)[1] == ""

    # --- R12-N1: Restricted group [verified_async, broken_sync] repairs broken_sync ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        verified_async = {"type": "command", "command": valid_ptu_win, "async": True}
        broken_sync = {"type": "command", "command": broken_ptu_win}

        # Case 1: Pure restricted group under only_broken=True
        doc_n1_pure = {
            "hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [verified_async, broken_sync]}]}
        }
        merged_n1_pure = codex_hooks._merge_hooks(doc_n1_pure, new_win_doc, only_broken=True)
        out_n1_pure = merged_n1_pure["hooks"]["PreToolUse"][0]["hooks"]
        assert out_n1_pure[0] == verified_async
        assert (
            out_n1_pure[1]["command"] == valid_ptu_win and out_n1_pure[1].get("async") is not True
        )

        # Case 2: Mixed-ownership event under full merge (only_broken=False) & only_broken=True.
        # A mixed handler that starts TokenPak on POSIX already covers POSIX, so the repaired
        # handler is for Windows only. One whose `command` has a `C:\\` path covers nothing there.
        for mixed_command, repaired_fields in (
            (codex_hook_command("PreToolUse", windows=False), {"command": valid_ptu_win}),
            (
                "/opt/venv/bin/python -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse",
                {"command": "", "commandWindows": valid_ptu_win},
            ),
        ):
            mixed_user_win = {
                "type": "command",
                "command": mixed_command,
                "commandWindows": r"C:\tools\team.cmd",
            }
            doc_n1_mixed = {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "Bash", "hooks": [verified_async, broken_sync, mixed_user_win]}
                    ]
                }
            }
            for only_broken in (True, False):
                merged_n1_m = codex_hooks._merge_hooks(
                    doc_n1_mixed, new_win_doc, only_broken=only_broken
                )
                out_m = merged_n1_m["hooks"]["PreToolUse"][0]["hooks"]
                assert out_m[0] == verified_async
                assert {
                    k: v for k, v in out_m[1].items() if k.startswith("command")
                } == repaired_fields
                assert out_m[1].get("async") is not True
                assert out_m[2] == mixed_user_win

        # --- R12-N2: Post-merge R11-B1 fixture has NO refresh loop or doctor failure ---
        broken_async = {"type": "command", "command": broken_ptu_win, "async": True}
        user_hook = {"type": "command", "command": r"C:\tools\team-guard.cmd"}
        all_events_doc = {
            "hooks": {
                ev: (
                    [{"hooks": [broken_async, user_hook, broken_sync]}]
                    if ev == "PreToolUse"
                    else [
                        {
                            "hooks": [
                                {"type": "command", "command": codex_hook_command(ev, windows=True)}
                            ]
                        }
                    ]
                )
                for ev in _HOOK_SPECS
            }
        }
        merged_n2 = codex_hooks._merge_hooks(all_events_doc, new_win_doc, only_broken=False)
        # Repeating full merge is an exact no-op!
        assert codex_hooks._merge_hooks(merged_n2, new_win_doc, only_broken=False) == merged_n2
        n2_dir = tmp_path / "r12_n2_doctor"
        n2_dir.mkdir()
        n2_hooks_path = n2_dir / "hooks.json"
        n2_hooks_path.write_text(json.dumps(merged_n2, indent=2) + "\n", encoding="utf-8")
        assert codex_hooks._needs_windows_hook_refresh(n2_hooks_path) is False
        n_rep_n2, _, err_n2 = repair_stale_codex_hooks(n2_dir, env={"PATH": ""}, windows=True)
        assert n_rep_n2 == 0 and err_n2 is None
        mp.setenv("CODEX_HOME", str(n2_dir))
        ok_doc, msg_doc = companion_doctor.check_hooks_json()
        assert ok_doc is True, (
            f"R12-N2: companion doctor falsely failed after full merge: {msg_doc}"
        )


def test_dr2_r13_b1_n1_conservative_cross_platform_preservation_and_win_optout_on_posix_append(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R13-B1 and R13-N1:
    - R13-B1(a): With Handler A (`command`: wrong-event Stop, `commandWindows`: verified)
      and Handler B (`command`: verified POSIX, `commandWindows`: stale Windows bash),
      Windows merge preserves B (working POSIX) AND POSIX merge preserves A (working Windows)
      across BOTH Windows override aliases and BOTH merge modes (`only_broken=True`/`False`).
    - R13-B1(b): Two distinct working POSIX restricted matchers (`^shell_command$`,
      `^apply_patch$`) do NOT collapse or disappear during Windows merge.
    - R13-N1: Full POSIX merge on an event with a dedicated Windows-only handler sets
      `commandWindows: " "` on the newly appended POSIX handler so Windows still sees
      exactly 1 effective handler (and repeated Windows/POSIX merges converge idempotently)."""
    from tokenpak._codex_hook_cmd import select_codex_effective_command
    from tokenpak.companion.codex import hooks as codex_hooks

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    valid_ptu_win = codex_hook_command("PreToolUse", windows=True)
    stale_win = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    valid_ptu_posix = codex_hook_command("PreToolUse", windows=False)
    wrong_ev_posix = "/usr/bin/python3 -m tokenpak.companion.codex.hook_runner Stop"

    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    new_posix_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=False),
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    # --- R13-B1(a): Handler A + Handler B across Windows merge & POSIX merge, both aliases & modes ---
    for win_alias in ("commandWindows", "command_windows"):
        handler_a = {"type": "command", "command": wrong_ev_posix, win_alias: valid_ptu_win}
        handler_b = {"type": "command", "command": valid_ptu_posix, win_alias: stale_win}
        doc_ab = {"hooks": {"PreToolUse": [{"hooks": [handler_a, handler_b]}]}}

        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _WinOS())
            for only_broken in (True, False):
                merged_w = codex_hooks._merge_hooks(doc_ab, new_win_doc, only_broken=only_broken)
                out_w = merged_w["hooks"]["PreToolUse"][0]["hooks"]
                assert len(out_w) == 2, (
                    f"R13-B1 Win ({win_alias}, only_broken={only_broken}) dropped working POSIX handler B: {out_w}"
                )
                assert any(h.get("command") == valid_ptu_posix for h in out_w)
                assert any(
                    select_codex_effective_command(h, is_windows=True)[1] == valid_ptu_win
                    for h in out_w
                )

        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                merged_p = codex_hooks._merge_hooks(doc_ab, new_posix_doc, only_broken=only_broken)
                out_p = merged_p["hooks"]["PreToolUse"][0]["hooks"]
                assert len(out_p) == 2, (
                    f"R13-B1 POSIX ({win_alias}, only_broken={only_broken}) dropped working Win handler A: {out_p}"
                )
                assert any(
                    select_codex_effective_command(h, is_windows=True)[1] == valid_ptu_win
                    for h in out_p
                )
                assert any(h.get("command") == valid_ptu_posix for h in out_p)

    # --- R13-B1(b): Two distinct working POSIX restricted matchers survive Windows merge ---
    doc_two_matchers = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": valid_ptu_posix,
                            "commandWindows": stale_win,
                        }
                    ],
                },
                {
                    "matcher": "^apply_patch$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": valid_ptu_posix,
                            "commandWindows": stale_win,
                        }
                    ],
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_ptu_win,
                        }
                    ]
                },
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            merged_2m = codex_hooks._merge_hooks(
                doc_two_matchers, new_win_doc, only_broken=only_broken
            )
            groups_2m = merged_2m["hooks"]["PreToolUse"]
            matchers_kept = [
                g.get("matcher")
                for g in groups_2m
                if any(h.get("command") == valid_ptu_posix for h in g.get("hooks", []))
            ]
            assert "^shell_command$" in matchers_kept and "^apply_patch$" in matchers_kept, (
                f"R13-B1 distinct POSIX matchers collapsed under Windows only_broken={only_broken}: {groups_2m}"
            )

    # --- R13-N1: POSIX full merge appends POSIX handler WITH commandWindows=" " ---
    doc_win_only = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_ptu_win,
                        }
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        merged_n1 = codex_hooks._merge_hooks(doc_win_only, new_posix_doc, only_broken=False)
    ptu_n1 = merged_n1["hooks"]["PreToolUse"]
    assert len(ptu_n1) == 2
    appended_posix = ptu_n1[1]["hooks"][0]
    assert appended_posix["command"] == valid_ptu_posix
    assert appended_posix.get("commandWindows") == " "
    # Windows sees EXACTLY ONE effective handler (no stale bash fallback exposed on Windows)!
    win_effective = [
        select_codex_effective_command(h, is_windows=True)[1]
        for g in ptu_n1
        for h in g.get("hooks", [])
        if select_codex_effective_command(h, is_windows=True)[1]
    ]
    assert win_effective == [valid_ptu_win], (
        f"R13-N1: Windows exposed extra effective handler after POSIX full merge: {win_effective}"
    )
    # Repeated Windows merge converges cleanly with 1 effective Windows handler!
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        merged_n1_win = codex_hooks._merge_hooks(merged_n1, new_win_doc, only_broken=False)
    win_effective_after = [
        select_codex_effective_command(h, is_windows=True)[1]
        for g in merged_n1_win["hooks"]["PreToolUse"]
        for h in g.get("hooks", [])
        if select_codex_effective_command(h, is_windows=True)[1]
    ]
    assert win_effective_after == [valid_ptu_win]


def test_dr2_r13_b2_n2_blocking_sync_faults_and_five_consumer_diagnostic_reconciliation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R13-B2 and R13-N2 across ALL 5 diagnostic consumers
    (`_needs_windows_hook_refresh`, companion `doctor`, surgical repair,
    `windows_launcher._warn_stale_hooks`, and harness `CodexHarnessAdapter.verify()`):
    - Fixture A (`[broken_async, user_hook, verified_sync]`): ALL 5 consumers are clean
      (no refresh loop, no `doctor --fix` recommendation, no `codex-stale-windows-hooks`).
    - Fixture B (`[broken_sync (-X int_max_str_digits=100, onFailure: "block"), user_hook,
      verified_sync]` and `on_failure: "block"`): companion `doctor` FAILS with manual
      remediation, `windows_launcher` warns with manual remediation (NOT `doctor --fix`),
      harness `verify()` emits `codex-blocking-global-hooks` with manual remediation (and
      NO `codex-stale-windows-hooks`/`codex-broken-global-hooks`), while surgical repair
      makes 0 edits and `_needs_windows_hook_refresh()` stays `False`."""
    from tokenpak._codex_hook_cmd import format_windows_hook_executable
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import (
        find_blocking_manual_global_tokenpak_hooks,
        find_broken_global_tokenpak_hooks,
        find_stale_windows_bash_hooks,
        repair_stale_codex_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    monkeypatch.setattr(codex_hooks, "os", _WinOS())
    valid_ptu = codex_hook_command("PreToolUse", windows=True)
    stale_ptu = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    py_fmt = format_windows_hook_executable(sys.executable)
    fatal_sync_ptu = (
        f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_hook = {"type": "command", "command": r"C:\tools\team-guard.cmd"}

    def _build_all_events(ptu_hooks: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "hooks": {
                ev: (
                    [{"hooks": ptu_hooks}]
                    if ev == "PreToolUse"
                    else [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": codex_hook_command(ev, windows=True),
                                }
                            ]
                        }
                    ]
                )
                for ev in _HOOK_SPECS
            }
        }

    # --- Fixture A (R13-N2): Intentionally retained non-blocking async slot -> ALL 5 clean ---
    dir_a = tmp_path / "r13_n2_nonblocking"
    dir_a.mkdir()
    hooks_a = dir_a / "hooks.json"
    hooks_a.write_text(
        json.dumps(
            _build_all_events(
                [
                    {"type": "command", "command": stale_ptu, "async": True},
                    user_hook,
                    {"type": "command", "command": valid_ptu},
                ]
            ),
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env_a = {**os.environ, "CODEX_HOME": str(dir_a), "TOKENPAK_HOME": str(tmp_path)}
    assert codex_hooks._needs_windows_hook_refresh(hooks_a) is False
    assert find_broken_global_tokenpak_hooks(hooks_a, windows=True, env=env_a) == []
    assert find_stale_windows_bash_hooks(hooks_a, windows=True) == []
    assert find_blocking_manual_global_tokenpak_hooks(hooks_a, windows=True, env=env_a) == []
    assert repair_stale_codex_hooks(dir_a, env=env_a, windows=True)[0] == 0
    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(dir_a))
        ok_a, msg_a = companion_doctor.check_hooks_json()
        assert ok_a is True, (
            f"R13-N2: companion doctor failed on non-blocking retained slot: {msg_a}"
        )
    capsys.readouterr()
    windows_launcher._warn_stale_hooks(env_a)
    assert capsys.readouterr().err == "", "R13-N2: windows_launcher emitted stale repair warning!"
    adp_a = CodexHarnessAdapter(env=env_a, tokenpak_home=tmp_path, windows=True)
    checks_a = {c.name: c for c in adp_a.verify().checks}
    assert "codex-stale-windows-hooks" not in checks_a
    assert "codex-broken-global-hooks" not in checks_a
    assert "codex-blocking-global-hooks" not in checks_a
    assert not any("doctor --fix" in lf for lf in adp_a.inspect().legacy_leftovers)
    # R14-N4: `doctor --fix` MUST be absent from ALL verify() check fields (detail + remediation)!
    for chk in checks_a.values():
        assert "doctor --fix" not in chk.detail and "doctor --fix" not in chk.remediation, (
            f"R14-N4: non-blocking retained slot emitted doctor --fix in {chk}"
        )

    # --- Fixture B (R13-B2 + R14-N1): Retained blocking sync fault (`onFailure: "block"` ONLY) ---
    dir_b = tmp_path / "r13_b2_blocking_onFailure"
    dir_b.mkdir()
    hooks_b = dir_b / "hooks.json"
    hooks_b.write_text(
        json.dumps(
            _build_all_events(
                [
                    {"type": "command", "command": fatal_sync_ptu, "onFailure": "block"},
                    user_hook,
                    {"type": "command", "command": valid_ptu},
                ]
            ),
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env_b = {**os.environ, "CODEX_HOME": str(dir_b), "TOKENPAK_HOME": str(tmp_path)}
    assert codex_hooks._needs_windows_hook_refresh(hooks_b) is False
    assert repair_stale_codex_hooks(dir_b, env=env_b, windows=True)[0] == 0
    assert find_broken_global_tokenpak_hooks(hooks_b, windows=True, env=env_b) == []
    blk_b = find_blocking_manual_global_tokenpak_hooks(hooks_b, windows=True, env=env_b)
    assert len(blk_b) == 1 and blk_b[0][0] == "PreToolUse"

    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(dir_b))
        ok_b, msg_b = companion_doctor.check_hooks_json()
        assert ok_b is False, "R13-B2: companion doctor suppressed onFailure='block' fault!"
        assert "onFailure='block'" in msg_b and "manually" in msg_b

    capsys.readouterr()
    windows_launcher._warn_stale_hooks(env_b)
    err_b = capsys.readouterr().err
    assert "blocking synchronous" in err_b and "manually" in err_b
    assert "doctor --fix" not in err_b

    adp_b = CodexHarnessAdapter(env=env_b, tokenpak_home=tmp_path, windows=True)
    checks_b = {c.name: c for c in adp_b.verify().checks}
    assert "codex-blocking-global-hooks" in checks_b
    assert "manually" in checks_b["codex-blocking-global-hooks"].remediation
    assert "codex-stale-windows-hooks" not in checks_b
    assert "codex-broken-global-hooks" not in checks_b
    # R14-N4: `doctor --fix` MUST be absent from ALL verify() check fields (including legacy-leftovers)!
    for chk in checks_b.values():
        assert "doctor --fix" not in chk.detail and "doctor --fix" not in chk.remediation, (
            f"R14-N4: blocking-manual retained slot emitted doctor --fix in {chk}"
        )

    # --- R14-N1: Ignored snake_case `on_failure: "block"` MUST NOT trigger blocking warnings ---
    dir_ign = tmp_path / "r14_n1_ignored_on_failure"
    dir_ign.mkdir()
    hooks_ign = dir_ign / "hooks.json"
    hooks_ign.write_text(
        json.dumps(
            _build_all_events(
                [
                    {"type": "command", "command": fatal_sync_ptu, "on_failure": "block"},
                    user_hook,
                    {"type": "command", "command": valid_ptu},
                ]
            ),
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    env_ign = {**os.environ, "CODEX_HOME": str(dir_ign), "TOKENPAK_HOME": str(tmp_path)}
    assert find_blocking_manual_global_tokenpak_hooks(hooks_ign, windows=True, env=env_ign) == []
    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(dir_ign))
        ok_ign, _ = companion_doctor.check_hooks_json()
        assert ok_ign is True, "R14-N1: ignored on_failure='block' falsely failed companion doctor!"
    adp_ign = CodexHarnessAdapter(env=env_ign, tokenpak_home=tmp_path, windows=True)
    checks_ign = {c.name: c for c in adp_ign.verify().checks}
    assert "codex-blocking-global-hooks" not in checks_ign


def test_dr2_r14_b1_b2_n2_n3_implicit_win_fallback_no_dup_exec_adapter_env_and_snake_case(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R14-B1, R14-B2, R14-N2, and R14-N3:
    - R14-B1: Implicit Windows fallback (`command` with no override) is preserved during
      POSIX merge alongside Handler A (`command`: verified POSIX, `commandWindows`: ' ')
      across BOTH override aliases and BOTH merge modes (`only_broken=True`/`False`),
      with effective Windows handler count == 1 and effective POSIX handler count == 1.
    - R14-B2: Retaining a non-selected handler solely for opposite-platform coverage
      explicitly disables redundant current-platform execution across:
      (a) two sync handlers with distinct POSIX commands and identical verified Windows
          overrides (full Windows merge -> 1 effective Windows handler, 2 POSIX handlers);
      (b) verified Windows runner + POSIX Bash wrapper (both Windows merge modes -> 1
          effective Windows handler, 0 stale Bash fallback, POSIX Bash preserved).
    - R14-N2: `find_stale_windows_bash_hooks()` and `verify()` thread the adapter's
      effective `env` (`PATH`) so process PATH vs adapter PATH never disagree with surgical repair.
    - R14-N3: Snake-case event keys (`pre_tool_use`, `stop`, etc.) are mapped canonically in
      `classify_event_tokenpak_faults()` so diagnostics match surgical repair (1 diagnostic + 1 repair)."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        find_broken_global_tokenpak_hooks,
        find_stale_windows_bash_hooks,
        repair_stale_codex_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    valid_ptu_win = codex_hook_command("PreToolUse", windows=True)
    valid_ptu_posix = codex_hook_command("PreToolUse", windows=False)
    posix_bash_a = "bash /opt/venv-a/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    posix_bash_b = "bash /opt/venv-b/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    new_posix_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=False),
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }

    def _effective_cmds(groups: list[dict[str, Any]], *, is_windows: bool) -> list[str]:
        out: list[str] = []
        for g in groups:
            for h in g.get("hooks", []):
                if not isinstance(h, dict):
                    continue
                _, cmd = select_codex_effective_command(h, is_windows=is_windows)
                if cmd:
                    out.append(cmd)
        return out

    # --- R14-B1 + R14-B2 + R15-B3: Independently modeled Windows vs POSIX commands ---
    # Model the Windows-native command explicitly (never derived from POSIX sys.executable,
    # so Ubuntu CI and Windows execute the exact same cross-platform contract!).
    win_native_ptu = (
        r"C:\Python312\python.exe -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for win_alias in ("commandWindows", "command_windows"):
            h_a = {"type": "command", "command": valid_ptu_posix, win_alias: " "}
            h_b_implicit_win = {"type": "command", "command": win_native_ptu}
            doc_ab = {"hooks": {"PreToolUse": [{"hooks": [h_a, h_b_implicit_win]}]}}
            for only_broken in (True, False):
                merged = codex_hooks._merge_hooks(doc_ab, new_posix_doc, only_broken=only_broken)
                ptu = merged["hooks"]["PreToolUse"]
                win_eff = _effective_cmds(ptu, is_windows=True)
                posix_eff = _effective_cmds(ptu, is_windows=False)
                assert win_eff == [win_native_ptu], (
                    f"R14-B1 ({win_alias}, only_broken={only_broken}): expected 1 effective "
                    f"Windows handler, got {win_eff} (groups={ptu})"
                )
                assert posix_eff == [valid_ptu_posix], (
                    f"R14-B1/B2 ({win_alias}, only_broken={only_broken}): expected 1 effective "
                    f"POSIX handler, got {posix_eff} (groups={ptu})"
                )

        # R15-B3 / R20-B3: Verify a genuinely cross-platform portable identical-command case
        # (unquoted PATH-resolved executable with valid PowerShell + POSIX syntax, unlike a
        # single-quoted `'C:\...'` without `&` or Unix FHS `/usr/...`). Under full merge
        # (`only_broken=False`) Handler B's POSIX execution is disabled while Windows keeps
        # its command; under `only_broken=True` both working POSIX handlers are left intact.
        portable_ptu = f"{Path(sys.executable).name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
        mp.setenv("PATH", str(Path(sys.executable).parent))
        assert (
            assess_hook_startability(
                portable_ptu,
                windows=False,
                require_current_python=False,
                expected_event="PreToolUse",
            )[0]
            == "verified"
        )
        doc_portable = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": portable_ptu, "commandWindows": " "},
                            {"type": "command", "command": portable_ptu},
                        ]
                    }
                ]
            }
        }
        merged_port_full = codex_hooks._merge_hooks(
            doc_portable,
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": portable_ptu}]}]}},
            only_broken=False,
        )
        assert _effective_cmds(merged_port_full["hooks"]["PreToolUse"], is_windows=False) == [
            portable_ptu
        ]
        assert _effective_cmds(merged_port_full["hooks"]["PreToolUse"], is_windows=True) == [
            portable_ptu
        ]
        merged_port_ob = codex_hooks._merge_hooks(
            doc_portable,
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": portable_ptu}]}]}},
            only_broken=True,
        )
        assert _effective_cmds(merged_port_ob["hooks"]["PreToolUse"], is_windows=True) == [
            portable_ptu
        ]

    # --- R14-B2(a): Two sync handlers with distinct POSIX commands & identical verified Windows ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        doc_dup_win = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {
                                "type": "command",
                                "command": posix_bash_a,
                                "commandWindows": valid_ptu_win,
                            },
                            {
                                "type": "command",
                                "command": posix_bash_b,
                                "commandWindows": valid_ptu_win,
                            },
                        ]
                    }
                ]
            }
        }
        merged_dw = codex_hooks._merge_hooks(doc_dup_win, new_win_doc, only_broken=False)
        ptu_dw = merged_dw["hooks"]["PreToolUse"]
        win_eff_dw = _effective_cmds(ptu_dw, is_windows=True)
        posix_eff_dw = _effective_cmds(ptu_dw, is_windows=False)
        assert win_eff_dw == [valid_ptu_win], (
            f"R14-B2(a): full Windows merge duplicated Windows execution: {win_eff_dw}"
        )
        assert set(posix_eff_dw) == {posix_bash_a, posix_bash_b}, (
            f"R14-B2(a): distinct POSIX commands lost: {posix_eff_dw}"
        )

        # --- R14-B2(b): Verified Windows runner + POSIX Bash wrapper -> 1 Windows, 0 stale Bash ---
        doc_win_plus_bash = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": valid_ptu_win},
                            {"type": "command", "command": posix_bash_a},
                        ]
                    }
                ]
            }
        }
        for only_broken in (True, False):
            merged_wb = codex_hooks._merge_hooks(
                doc_win_plus_bash, new_win_doc, only_broken=only_broken
            )
            ptu_wb = merged_wb["hooks"]["PreToolUse"]
            win_eff_wb = _effective_cmds(ptu_wb, is_windows=True)
            posix_eff_wb = _effective_cmds(ptu_wb, is_windows=False)
            assert win_eff_wb == [valid_ptu_win], (
                f"R14-B2(b) (only_broken={only_broken}): stale Bash fallback exposed on Windows: "
                f"{win_eff_wb}"
            )
            assert posix_bash_a in posix_eff_wb
            # Diagnostics confirm 0 faults on Windows!
            rep_wb, blk_wb = classify_event_tokenpak_faults(
                "PreToolUse", ptu_wb, is_windows=True, require_canonical_event=True
            )
            assert rep_wb == [] and blk_wb == []

    # --- R14-N2: Adapter effective `env` (PATH) threaded into stale/broken/verify scans ---
    # Place `python` on adapter PATH (sys.executable's dir) while clearing process PATH!
    # Hook 0 is a stale Windows bash hook (with onFailure="block") AND Hook 1 is a bare
    # `python -m ... PreToolUse` command that verifies ONLY under adapter PATH (not empty process PATH).
    n2_dir = tmp_path / "r14_n2_env_path"
    n2_dir.mkdir()
    bare_py_cmd = (
        f"{Path(sys.executable).name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    stale_win_cmd = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    (n2_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": stale_win_cmd},
                                {"type": "command", "command": bare_py_cmd},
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
    py_dir_str = str(Path(sys.executable).parent)
    adapter_env = {
        **os.environ,
        "CODEX_HOME": str(n2_dir),
        "TOKENPAK_HOME": str(tmp_path),
        "PATH": py_dir_str,
    }
    # Confirm bare_py_cmd verifies under adapter_env PATH!
    assert (
        assess_hook_startability(
            bare_py_cmd,
            windows=True,
            env=adapter_env,
            require_current_python=False,
            expected_event="PreToolUse",
        )[0]
        == "verified"
    )
    with monkeypatch.context() as mp:
        # Process PATH is empty (cannot find bare `python.exe`), while adapter_env PATH HAS it!
        mp.setenv("PATH", "")
        assert (
            find_stale_windows_bash_hooks(n2_dir / "hooks.json", windows=True, env=adapter_env)
            == []
        )
        assert (
            find_broken_global_tokenpak_hooks(n2_dir / "hooks.json", windows=True, env=adapter_env)
            == []
        )
        assert repair_stale_codex_hooks(n2_dir, env=adapter_env, windows=True)[0] == 0
        adp_n2 = CodexHarnessAdapter(env=adapter_env, tokenpak_home=tmp_path, windows=True)
        checks_n2 = {c.name: c for c in adp_n2.verify().checks}
        assert "codex-stale-windows-hooks" not in checks_n2
        assert "codex-broken-global-hooks" not in checks_n2

    # --- R14-N3: Snake-case event key (`pre_tool_use`) produces 1 diagnostic AND 1 repair ---
    n3_dir = tmp_path / "r14_n3_snake_case"
    n3_dir.mkdir()
    hooks_n3 = n3_dir / "hooks.json"
    hooks_n3.write_text(
        json.dumps(
            {
                "hooks": {
                    "pre_tool_use": [{"hooks": [{"type": "command", "command": stale_win_cmd}]}]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    broken_n3 = find_broken_global_tokenpak_hooks(hooks_n3, windows=True, env={"PATH": ""})
    stale_n3 = find_stale_windows_bash_hooks(hooks_n3, windows=True, env={"PATH": ""})
    assert len(broken_n3) == 1 and broken_n3[0][0] == "pre_tool_use"
    assert len(stale_n3) == 1 and stale_n3[0][0] == "pre_tool_use"
    n_rep_n3, _, err_n3 = repair_stale_codex_hooks(n3_dir, env={"PATH": ""}, windows=True)
    assert err_n3 is None and n_rep_n3 == 1


def test_dr2_r15_b1_b2_n1_n2_selected_implicit_win_user_index_dedupe_launcher_env_and_snake_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R15-B1, R15-B2, R15-N1, and R15-N2:
    - R15-B1: Replacing standalone Windows-generated handlers (5 events with implicit Windows
      Python commands in `command`, NO `commandWindows` key) during POSIX full merge AND
      broken-only merge preserves all 5 verified Windows commands in `commandWindows` while
      wiring all 5 POSIX Bash commands in `command` (zero stale Bash exposed on Windows).
    - R15-B2: With `[POSIX A + Win W, POSIX B + Win W, User U]` in one group, full Windows
      merge preserves User U at index 2 and BOTH POSIX commands while disabling redundant
      Windows execution in place (`effective Windows count == 1`), across BOTH `commandWindows`
      and `command_windows` aliases.
    - R15-N1: `windows_launcher._warn_stale_hooks(env)` threads `env` through
      `_needs_windows_hook_refresh(path, env=env)` so empty process PATH + populated adapter
      `env["PATH"]` emits zero `doctor --fix` warnings.
    - R15-N2: Ignored snake-case event keys (`pre_tool_use`) with a broken synchronous
      `onFailure: "block"` handler + verified sibling produce `blocking_manual == []` and
      NO `codex-blocking-global-hooks` warning."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import (
        find_blocking_manual_global_tokenpak_hooks,
        repair_stale_codex_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    # --- R15-B1: Standalone Windows-generated 5-event hooks -> POSIX merge preserves all 5 ---
    win_generated_doc: dict[str, Any] = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    posix_bash_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"bash /opt/venv/tokenpak/companion/codex/hooks_{_HOOK_SPECS[ev][0]}.sh",
                            "timeout": 5,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    # Force explicit Windows-style executable when running on Linux CI so POSIX sees `fault`.
    win_explicit_doc: dict[str, Any] = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": (
                                rf"C:\Python312\python.exe -X utf8 -P "
                                rf"-m tokenpak.companion.codex.hook_runner {ev}"
                            ),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    from tokenpak._codex_hook_cmd import looks_posix_only_command

    r15_b1_cases: list[tuple[str, dict[str, Any]]] = [("explicit_win", win_explicit_doc)]
    if not looks_posix_only_command(win_generated_doc["hooks"]["Stop"][0]["hooks"][0]["command"]):
        r15_b1_cases.insert(0, ("host_win_gen", win_generated_doc))
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for label, src_doc in r15_b1_cases:
            for only_broken in (True, False):
                # On Linux CI, host_win_gen has POSIX sys.executable which is already verified on POSIX
                # so only_broken=True intentionally leaves it unchanged (still 5 valid Windows hooks).
                merged_p = codex_hooks._merge_hooks(
                    src_doc, posix_bash_doc, only_broken=only_broken
                )
                for ev in _HOOK_SPECS:
                    h = merged_p["hooks"][ev][0]["hooks"][0]
                    orig_win_cmd = src_doc["hooks"][ev][0]["hooks"][0]["command"]
                    _, eff_win = select_codex_effective_command(h, is_windows=True)
                    assert eff_win == orig_win_cmd, (
                        f"R15-B1 ({label}, only_broken={only_broken}, {ev}): lost Windows cmd! "
                        f"got eff_win={eff_win!r}, handler={h}"
                    )
                    if not only_broken or label == "explicit_win":
                        assert h["command"] == posix_bash_doc["hooks"][ev][0]["hooks"][0]["command"]
                        assert h.get("commandWindows") == orig_win_cmd
                    if label == "host_win_gen":
                        assert (
                            assess_hook_startability(
                                eff_win,
                                windows=True,
                                require_current_python=False,
                                expected_event=ev,
                            )[0]
                            == "verified"
                        )

    # --- R15-B2: `[POSIX A + Win W, POSIX B + Win W, User U]` keeps U@2, 2 POSIX, 1 Windows ---
    valid_ptu_win = codex_hook_command("PreToolUse", windows=True)
    posix_bash_a = "bash /opt/venv-a/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    posix_bash_b = "bash /opt/venv-b/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    user_u = {"type": "command", "command": r"C:\tools\user-guard.cmd"}
    new_win_doc: Any = {
        "hooks": {
            ev: [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": codex_hook_command(ev, windows=True),
                            "timeout": 15,
                        }
                    ]
                }
            ]
            for ev in _HOOK_SPECS
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for win_alias in ("commandWindows", "command_windows"):
            doc_b2 = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": posix_bash_a,
                                    win_alias: valid_ptu_win,
                                },
                                {
                                    "type": "command",
                                    "command": posix_bash_b,
                                    win_alias: valid_ptu_win,
                                },
                                user_u,
                            ]
                        }
                    ]
                }
            }
            merged_b2 = codex_hooks._merge_hooks(doc_b2, new_win_doc, only_broken=False)
            out_b2 = merged_b2["hooks"]["PreToolUse"][0]["hooks"]
            assert len(out_b2) == 3 and out_b2[2] == user_u, (
                f"R15-B2 ({win_alias}): User U shifted from index 2: {out_b2}"
            )
            win_eff_tpk = [
                select_codex_effective_command(h, is_windows=True)[1]
                for h in out_b2[:2]
                if select_codex_effective_command(h, is_windows=True)[1]
            ]
            assert win_eff_tpk == [valid_ptu_win], (
                f"R15-B2 ({win_alias}): duplicate Windows execution retained before User U: "
                f"{win_eff_tpk} (hooks={out_b2})"
            )
            posix_eff_tpk = [h.get("command") for h in out_b2[:2]]
            assert set(posix_eff_tpk) == {posix_bash_a, posix_bash_b}
            # Repeating full merge is idempotent!
            assert codex_hooks._merge_hooks(merged_b2, new_win_doc, only_broken=False) == merged_b2

    # --- R15-N1: `_warn_stale_hooks(env)` threads `env` into `_needs_windows_hook_refresh()` ---
    n1_dir = tmp_path / "r15_n1_launcher_env"
    n1_dir.mkdir()
    bare_py_cmd = (
        f"{Path(sys.executable).name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    stale_win_cmd = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    (n1_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": stale_win_cmd},
                                {"type": "command", "command": bare_py_cmd},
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
    adapter_env = {
        **os.environ,
        "CODEX_HOME": str(n1_dir),
        "TOKENPAK_HOME": str(tmp_path),
        "PATH": str(Path(sys.executable).parent),
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        mp.setenv("PATH", "")
        assert (
            codex_hooks._needs_windows_hook_refresh(n1_dir / "hooks.json", env=adapter_env) is False
        )
        assert repair_stale_codex_hooks(n1_dir, env=adapter_env, windows=True)[0] == 0
        capsys.readouterr()
        windows_launcher._warn_stale_hooks(adapter_env)
        assert capsys.readouterr().err == "", (
            "R15-N1: _warn_stale_hooks(env) emitted doctor --fix despite valid adapter env PATH!"
        )

    # --- R15-N2: Ignored snake-case `pre_tool_use` NEVER emits `blocking_manual` ---
    py_fmt = format_windows_hook_executable(sys.executable)
    fatal_ptu = (
        f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    n2_dir = tmp_path / "r15_n2_snake_blocking"
    n2_dir.mkdir()
    hooks_n2 = n2_dir / "hooks.json"
    snake_groups = [
        {
            "hooks": [
                {"type": "command", "command": fatal_ptu, "onFailure": "block"},
                {"type": "command", "command": valid_ptu_win},
            ]
        }
    ]
    hooks_n2.write_text(
        json.dumps({"hooks": {"pre_tool_use": snake_groups}}, indent=2) + "\n", encoding="utf-8"
    )
    rep_sn, blk_sn = classify_event_tokenpak_faults(
        "pre_tool_use", snake_groups, is_windows=True, require_canonical_event=True
    )
    assert rep_sn == [] and blk_sn == [], (
        f"R15-N2: ignored snake-case pre_tool_use emitted blocking_manual={blk_sn}"
    )
    assert (
        find_blocking_manual_global_tokenpak_hooks(hooks_n2, windows=True, env={"PATH": ""}) == []
    )
    env_n2 = {**os.environ, "CODEX_HOME": str(n2_dir), "TOKENPAK_HOME": str(tmp_path)}
    adp_n2 = CodexHarnessAdapter(env=env_n2, tokenpak_home=tmp_path, windows=True)
    checks_n2 = {c.name: c for c in adp_n2.verify().checks}
    assert "codex-blocking-global-hooks" not in checks_n2


def test_dr2_r16_b1_b2_n1_n2_n3_cross_platform_placeholders_symmetry_events_ps_posix_and_optout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R16-B1, R16-B2, R16-N1, R16-N2, and R16-N3:
    - R16-B1: Given `[W, W, User]` (both plain Windows path and PowerShell `& '...'` forms),
      POSIX merge (`only_broken=True` and `only_broken=False`) and repeated POSIX/Windows
      merges disable slot 1 on BOTH platforms in place (`command == ""`, `commandWindows == " "`)
      so User stays at index 2, effective Windows count == 1, effective POSIX count == 1, and
      repeated merges are idempotent (plus symmetric `[Bash, Bash, User]` on Windows and
      fixed-sibling `[WinOnly, W]` / `[PosixOnly, Bash]` deduplication).
    - R16-B2: Windows merge (`only_broken=True` and `only_broken=False`) replacing standalone
      POSIX Bash hooks (or standalone POSIX Python hooks) without a `commandWindows` override
      preserves the POSIX command in `command` and writes the Windows replacement into
      `commandWindows`.
    - R16-N1: `CODEX_RUNTIME_HOOK_EVENTS` covers all 14 Codex 0.180.0 runtime events so
      broken synchronous `onFailure: "block"` handlers alongside a verified sibling under
      `PermissionRequest` and `PreCompact` surface in `classify_event_tokenpak_faults()`,
      `companion.codex.doctor.check_hooks_json()`, `find_blocking_manual_global_tokenpak_hooks()`,
      and `CodexHarnessAdapter.verify()`, while ignored `pre_tool_use` stays suppressed.
    - R16-N2: PowerShell-prefixed `& '...'` / `& "..."` Windows commands are classified as
      `"fault"` on POSIX (never `"indeterminate"`), repaired by BOTH broken-only and full
      POSIX merge while preserving the PowerShell command in `commandWindows`, and flagged by
      POSIX companion `doctor`.
    - R16-N3: Existing verified POSIX Bash handler alongside an independent Windows handler
      (same group, separate groups, implicit Windows `command`, reversed order, `command_windows`)
      gets `"commandWindows": " "` during POSIX full merge so Windows sees strictly 1 effective
      handler (zero stale Bash exposed on Windows)."""
    from tokenpak._codex_hook_cmd import (
        CODEX_RUNTIME_HOOK_EVENTS,
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        hook_command_fault,
        is_tokenpak_hook_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import find_blocking_manual_global_tokenpak_hooks

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    def _effective_cmds(groups: list[dict[str, Any]], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                _, cmd = select_codex_effective_command(h, is_windows=is_win)
                if cmd:
                    out.append(cmd)
        return out

    # Real POSIX-style bash wrapper commands (starting with `/`, never a Windows drive letter)
    # using the exact shipped TokenPak bash script names so Windows<->POSIX tests behave
    # identically on Windows and Linux CI!
    posix_bash_cmds: dict[str, str] = {
        ev: f"bash /opt/venv/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }

    posix_bash_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": posix_bash_cmds[ev], "timeout": 5}]}]
            for ev in _HOOK_SPECS
        }
    }
    win_py_cmds: dict[str, str] = {
        ev: rf"C:\Python312\python.exe -X utf8 -P -m tokenpak.companion.codex.hook_runner {ev}"
        for ev in _HOOK_SPECS
    }
    win_py_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": win_py_cmds[ev], "timeout": 15}]}]
            for ev in _HOOK_SPECS
        }
    }
    ps_win_ptu = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_win_dq_ptu = (
        r'& "C:\Program Files\Python312\python.exe" -X utf8 -P '
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_hook = {"type": "command", "command": "echo user-team-hook"}

    # --- R16-B1: `[W, W, User]` on POSIX + symmetric `[Bash, Bash, User]` on Windows ---
    for win_cmd in (win_py_cmds["PreToolUse"], ps_win_ptu):
        doc_wwu = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": win_cmd},
                            {"type": "command", "command": win_cmd},
                            user_hook,
                        ]
                    }
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                m1 = codex_hooks._merge_hooks(doc_wwu, posix_bash_doc, only_broken=only_broken)
                hooks_1 = m1["hooks"]["PreToolUse"][0]["hooks"]
                assert len(hooks_1) == 3 and hooks_1[2] == user_hook
                assert hooks_1[1]["command"] == "" and hooks_1[1]["commandWindows"] == " "
                eff_posix = _effective_cmds(m1["hooks"]["PreToolUse"], is_win=False)
                eff_win = _effective_cmds(m1["hooks"]["PreToolUse"], is_win=True)
                assert eff_posix == [posix_bash_cmds["PreToolUse"], user_hook["command"]]
                assert eff_win == [win_cmd, user_hook["command"]]
                # Repeated POSIX merge in BOTH modes must be 100% idempotent!
                m2 = codex_hooks._merge_hooks(m1, posix_bash_doc, only_broken=only_broken)
                assert m2["hooks"]["PreToolUse"] == m1["hooks"]["PreToolUse"]
                m3 = codex_hooks._merge_hooks(m1, posix_bash_doc, only_broken=not only_broken)
                assert m3["hooks"]["PreToolUse"] == m1["hooks"]["PreToolUse"]
            # Also verify repeated Windows merge keeps User at index 2 and 1 effective per OS!
            mp.setattr(codex_hooks, "os", _WinOS())
            m_win = codex_hooks._merge_hooks(m1, win_py_doc, only_broken=False)
            assert m_win["hooks"]["PreToolUse"][0]["hooks"][2] == user_hook
            assert _effective_cmds(m_win["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"],
                user_hook["command"],
            ]
            assert _effective_cmds(m_win["hooks"]["PreToolUse"], is_win=True) == [
                win_py_cmds["PreToolUse"],
                user_hook["command"],
            ]

    # Symmetric `[Bash, Bash, User]` on Windows merge (R16-B1 + R16-B2):
    doc_bbu = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                        user_hook,
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            mb1 = codex_hooks._merge_hooks(doc_bbu, win_py_doc, only_broken=only_broken)
            hooks_b = mb1["hooks"]["PreToolUse"][0]["hooks"]
            assert len(hooks_b) == 3 and hooks_b[2] == user_hook
            assert hooks_b[1]["command"] == "" and hooks_b[1]["commandWindows"] == " "
            assert _effective_cmds(mb1["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"],
                user_hook["command"],
            ]
            assert _effective_cmds(mb1["hooks"]["PreToolUse"], is_win=True) == [
                win_py_cmds["PreToolUse"],
                user_hook["command"],
            ]
            mb2 = codex_hooks._merge_hooks(mb1, win_py_doc, only_broken=only_broken)
            assert mb2["hooks"]["PreToolUse"] == mb1["hooks"]["PreToolUse"]

    # Fixed dedicated sibling + duplicate implicit handler: no duplicate opposite-platform copy!
    doc_win_fixed_dup = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": win_py_cmds["PreToolUse"],
                        },
                        {"type": "command", "command": win_py_cmds["PreToolUse"]},
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for only_broken in (True, False):
            mf = codex_hooks._merge_hooks(
                doc_win_fixed_dup, posix_bash_doc, only_broken=only_broken
            )
            assert _effective_cmds(mf["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"]
            ]
            assert _effective_cmds(mf["hooks"]["PreToolUse"], is_win=True) == [
                win_py_cmds["PreToolUse"]
            ]

    doc_posix_fixed_dup = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "commandWindows": " ",
                        },
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            mpf = codex_hooks._merge_hooks(doc_posix_fixed_dup, win_py_doc, only_broken=only_broken)
            assert _effective_cmds(mpf["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"]
            ]
            assert _effective_cmds(mpf["hooks"]["PreToolUse"], is_win=True) == [
                win_py_cmds["PreToolUse"]
            ]

    # --- R16-B2: Standalone POSIX Bash (all 5 events) & POSIX Python -> Windows merge ---
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            m_b2 = codex_hooks._merge_hooks(posix_bash_doc, win_py_doc, only_broken=only_broken)
            for ev in _HOOK_SPECS:
                h = m_b2["hooks"][ev][0]["hooks"][0]
                assert h["command"] == posix_bash_cmds[ev]
                assert h["commandWindows"] == win_py_cmds[ev]
                assert select_codex_effective_command(h, is_windows=False) == (
                    "command",
                    posix_bash_cmds[ev],
                )
                assert select_codex_effective_command(h, is_windows=True) == (
                    "commandWindows",
                    win_py_cmds[ev],
                )
        # Standalone POSIX Python hook (no commandWindows) preserved in `command` on Windows full merge:
        posix_py_cmd = (
            "/usr/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        doc_posix_py = {
            "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": posix_py_cmd}]}]}
        }
        m_ppy = codex_hooks._merge_hooks(doc_posix_py, win_py_doc, only_broken=False)
        h_ppy = m_ppy["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h_ppy["command"] == posix_py_cmd
        assert h_ppy["commandWindows"] == win_py_cmds["PreToolUse"]

    # --- R16-N1: Full 14-event Codex 0.180.0 runtime set catches PermissionRequest & PreCompact ---
    assert len(CODEX_RUNTIME_HOOK_EVENTS) == 14
    assert {"PermissionRequest", "PreCompact"} <= CODEX_RUNTIME_HOOK_EVENTS
    py_fmt = format_windows_hook_executable(sys.executable)
    valid_host_win = {ev: codex_hook_command(ev, windows=True) for ev in _HOOK_SPECS}
    for non_canon_ev in ("PermissionRequest", "PreCompact"):
        fatal_ev_cmd = (
            f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner Stop"
        )
        ev_groups = [
            {
                "hooks": [
                    {"type": "command", "command": fatal_ev_cmd, "onFailure": "block"},
                    {"type": "command", "command": valid_host_win["Stop"]},
                ]
            }
        ]
        for req_canon in (False, True):
            rep_nc, blk_nc = classify_event_tokenpak_faults(
                non_canon_ev,
                ev_groups,
                is_windows=True,
                require_canonical_event=req_canon,
            )
            assert rep_nc == [], (non_canon_ev, req_canon, rep_nc)
            assert len(blk_nc) == 1 and blk_nc[0][0] == non_canon_ev, (
                non_canon_ev,
                req_canon,
                blk_nc,
            )

        ev_dir = tmp_path / f"r16_n1_{non_canon_ev}"
        ev_dir.mkdir()
        hooks_ev = ev_dir / "hooks.json"
        full_doc_ev = {
            "hooks": {
                **{
                    ev: [{"hooks": [{"type": "command", "command": valid_host_win[ev]}]}]
                    for ev in _HOOK_SPECS
                },
                non_canon_ev: ev_groups,
            }
        }
        hooks_ev.write_text(json.dumps(full_doc_ev, indent=2) + "\n", encoding="utf-8")
        blk_found = find_blocking_manual_global_tokenpak_hooks(hooks_ev, windows=True)
        assert len(blk_found) == 1 and blk_found[0][0] == non_canon_ev
        with monkeypatch.context() as mp:
            mp.setenv("CODEX_HOME", str(ev_dir))
            mp.setattr(codex_hooks, "os", _WinOS())
            ok_doc, msg_doc = companion_doctor.check_hooks_json()
            assert ok_doc is False
            assert non_canon_ev in msg_doc and "onFailure='block'" in msg_doc
        env_ev = {**os.environ, "CODEX_HOME": str(ev_dir), "TOKENPAK_HOME": str(tmp_path)}
        adp_ev = CodexHarnessAdapter(env=env_ev, tokenpak_home=tmp_path, windows=True)
        checks_ev = {c.name: c for c in adp_ev.verify().checks}
        assert "codex-blocking-global-hooks" in checks_ev
        assert checks_ev["codex-blocking-global-hooks"].status == "warn"

    # --- R16-N2: PowerShell `& '...'` / `& "..."` is a POSIX syntax `"fault"` ---
    for ps_cmd in (ps_win_ptu, ps_win_dq_ptu):
        assert is_tokenpak_hook_command(ps_cmd, windows=False) is True
        assert hook_command_fault(ps_cmd, windows=False) is not None
        st_ps, reason_ps = assess_hook_startability(
            ps_cmd, windows=False, expected_event="PreToolUse"
        )
        assert st_ps == "fault" and "POSIX" in (reason_ps or "")
        doc_ps = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": ps_cmd}]}]}}
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                m_ps = codex_hooks._merge_hooks(doc_ps, posix_bash_doc, only_broken=only_broken)
                h_ps = m_ps["hooks"]["PreToolUse"][0]["hooks"][0]
                assert h_ps["command"] == posix_bash_cmds["PreToolUse"]
                assert h_ps["commandWindows"] == ps_cmd
    # Non-TokenPak `& '...'` command is NEVER misclassified as TokenPak-owned!
    assert is_tokenpak_hook_command(r"& 'C:\Tools\cat.exe' hook_runner.py", windows=False) is False

    # POSIX companion doctor fails on standalone PowerShell `& '...'` hooks:
    n2_ps_dir = tmp_path / "r16_n2_posix_doctor"
    n2_ps_dir.mkdir()
    (n2_ps_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    ev: [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        rf"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
                                        rf"-m tokenpak.companion.codex.hook_runner {ev}"
                                    ),
                                }
                            ]
                        }
                    ]
                    for ev in _HOOK_SPECS
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(n2_ps_dir))
        mp.setattr(codex_hooks, "os", _PosixOS())
        ok_ps_doc, msg_ps_doc = companion_doctor.check_hooks_json()
        assert ok_ps_doc is False and "POSIX" in msg_ps_doc

    # --- R16-N3: Existing verified POSIX Bash + independent Windows handler opts out on Windows ---
    r16_n3_layouts: list[tuple[str, list[dict[str, Any]]]] = [
        (
            "same_group_explicit_cmdWin",
            [
                {
                    "hooks": [
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": win_py_cmds["PreToolUse"],
                        },
                    ]
                }
            ],
        ),
        (
            "separate_groups_snake_alias",
            [
                {"hooks": [{"type": "command", "command": posix_bash_cmds["PreToolUse"]}]},
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "command_windows": win_py_cmds["PreToolUse"],
                        }
                    ]
                },
            ],
        ),
        (
            "same_group_implicit_win",
            [
                {
                    "hooks": [
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                        {"type": "command", "command": win_py_cmds["PreToolUse"]},
                    ]
                }
            ],
        ),
        (
            "reversed_win_first_then_bash",
            [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": win_py_cmds["PreToolUse"],
                        },
                        {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                    ]
                }
            ],
        ),
    ]
    with monkeypatch.context() as mp:
        for label, groups_n3 in r16_n3_layouts:
            mp.setattr(codex_hooks, "os", _PosixOS())
            m_n3 = codex_hooks._merge_hooks(
                {"hooks": {"PreToolUse": groups_n3}}, posix_bash_doc, only_broken=False
            )
            eff_p = _effective_cmds(m_n3["hooks"]["PreToolUse"], is_win=False)
            eff_w = _effective_cmds(m_n3["hooks"]["PreToolUse"], is_win=True)
            assert eff_p == [posix_bash_cmds["PreToolUse"]], (label, eff_p)
            assert eff_w == [win_py_cmds["PreToolUse"]], (label, eff_w)
            # Second POSIX full merge is idempotent:
            m_n3_again = codex_hooks._merge_hooks(m_n3, posix_bash_doc, only_broken=False)
            assert m_n3_again["hooks"]["PreToolUse"] == m_n3["hooks"]["PreToolUse"], label
            # Subsequent Windows merge keeps 1 effective POSIX and 1 effective Windows:
            mp.setattr(codex_hooks, "os", _WinOS())
            m_n3_win = codex_hooks._merge_hooks(m_n3, win_py_doc, only_broken=False)
            assert _effective_cmds(m_n3_win["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"]
            ], label
            assert _effective_cmds(m_n3_win["hooks"]["PreToolUse"], is_win=True) == [
                win_py_cmds["PreToolUse"]
            ], label
        # Symmetric Windows full merge on `[POSIX Bash, Windows Python]` isolates BOTH platforms:
        mp.setattr(codex_hooks, "os", _WinOS())
        m_sym_win = codex_hooks._merge_hooks(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
                                {"type": "command", "command": win_py_cmds["PreToolUse"]},
                            ]
                        }
                    ]
                }
            },
            win_py_doc,
            only_broken=False,
        )
        assert _effective_cmds(m_sym_win["hooks"]["PreToolUse"], is_win=False) == [
            posix_bash_cmds["PreToolUse"]
        ]
        assert _effective_cmds(m_sym_win["hooks"]["PreToolUse"], is_win=True) == [
            win_py_cmds["PreToolUse"]
        ]
        assert (
            codex_hooks._merge_hooks(m_sym_win, win_py_doc, only_broken=False)["hooks"][
                "PreToolUse"
            ]
            == m_sym_win["hooks"]["PreToolUse"]
        )


def test_dr2_r17_b1_b2_b3_b4_n1_n2_n3_fatal_placeholders_surgical_async_shell_unmanaged_null_and_compact_ps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Codex R17-B1..B4 and R17-N1..N3:
    - R17-B1: `[verified, fatal (-X int_max_str_digits=100, onFailure:'block'), User]` disables
      the redundant fatal slot in place across BOTH full merge and broken-only merge -> 0 blocking
      faults, User stays at index 2.
    - R17-B2: POSIX surgical repair (`build_repaired_hooks_json` / `repair_stale_codex_hooks`)
      preserves working Windows `& '...python.exe'` / compact `&'...python.exe'` / `C:\\...`
      coverage in `commandWindows` while writing POSIX `command` (and symmetrically Windows
      surgical repair preserves standalone POSIX `bash /opt/...` in `command`).
    - R17-B3: `[async: true Bash, async: true Bash, User]` on Windows merge and symmetric
      `[async: true PowerShell, async: true PowerShell, User]` on POSIX merge preserve original
      opposite-platform `async: true` mode and deduplicate to strictly 1 effective execution on
      both platforms across both merge modes and repeated merges.
    - R17-B4: Shell-dependent options (`-X "int_max_str_digits=$env:TPK_LIMIT"` on PowerShell,
      `-X "int_max_str_digits=$TPK_LIMIT"` on POSIX) are NEVER declared fatal by
      `has_fatal_python_hook_syntax_or_options()` and are preserved across both POSIX merge modes
      and POSIX surgical repair.
    - R17-N1: Lone blocking faults on ALL 9 unmanaged Codex 0.180.0 runtime events emit ONLY
      manual remediation across `classify_event_tokenpak_faults()`, companion `doctor`,
      `_needs_windows_hook_refresh()`, `windows_launcher._warn_stale_hooks()`, and
      `CodexHarnessAdapter.verify()` (ZERO `doctor --fix` / `--install-only` advice).
    - R17-N2: Explicit JSON `null` on `commandWindows` / `command_windows` applies the exact same
      Windows-only and fatal-option exclusions as an absent override during Windows full merge.
    - R17-N3: Compact PowerShell `&'...python.exe'` / `&"...python.exe"` / `&C:\\...python.exe`
      syntax is recognized as TokenPak-owned on both platforms, repaired cleanly on broken-only
      POSIX merge (preserving `commandWindows`), and reported accurately by POSIX companion doctor."""
    from tokenpak._codex_hook_cmd import (
        CANONICAL_HOOK_EVENTS,
        CODEX_RUNTIME_HOOK_EVENTS,
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        has_fatal_python_hook_syntax_or_options,
        is_tokenpak_hook_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        find_blocking_manual_global_tokenpak_hooks,
        find_broken_global_tokenpak_hooks,
        repair_stale_codex_hooks,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    def _effective_cmds(groups: list[dict[str, Any]], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                _, cmd = select_codex_effective_command(h, is_windows=is_win)
                if cmd:
                    out.append(cmd)
        return out

    posix_bash_cmds: dict[str, str] = {
        ev: f"bash /opt/venv/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": posix_bash_cmds[ev], "timeout": 5}]}]
            for ev in _HOOK_SPECS
        }
    }
    win_py_cmds: dict[str, str] = {
        ev: rf"C:\Python312\python.exe -X utf8 -P -m tokenpak.companion.codex.hook_runner {ev}"
        for ev in _HOOK_SPECS
    }
    win_py_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": win_py_cmds[ev], "timeout": 15}]}]
            for ev in _HOOK_SPECS
        }
    }
    host_py = Path(sys.executable)
    host_posix_cmd = codex_hook_command("PreToolUse", windows=False)
    _use_windows_python(tmp_path, monkeypatch)
    host_valid_win: dict[str, str] = {
        ev: codex_hook_command(ev, windows=True) for ev in _HOOK_SPECS
    }
    host_win_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": host_valid_win[ev], "timeout": 15}]}]
            for ev in _HOOK_SPECS
        }
    }
    py_fmt = format_windows_hook_executable(sys.executable)
    user_hook = {"type": "command", "command": "echo user-team-hook"}

    # --- R17-B1: Fatal redundant blocking hook before User disabled in place ---
    for fatal_label, fatal_cmd in (
        (
            "bare_python",
            "python -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "host_python",
            f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        doc_b1 = {
            "hooks": {
                "PreToolUse": [
                    {
                        "hooks": [
                            {"type": "command", "command": host_valid_win["PreToolUse"]},
                            {"type": "command", "command": fatal_cmd, "onFailure": "block"},
                            user_hook,
                        ]
                    }
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _WinOS())
            for only_broken in (True, False):
                m_b1 = codex_hooks._merge_hooks(doc_b1, host_win_doc, only_broken=only_broken)
                out_h = m_b1["hooks"]["PreToolUse"][0]["hooks"]
                assert len(out_h) == 3 and out_h[2] == user_hook, (fatal_label, only_broken, out_h)
                assert out_h[1]["command"] == "" and out_h[1]["commandWindows"] == " ", (
                    fatal_label,
                    only_broken,
                    out_h,
                )
                rep_b1, blk_b1 = classify_event_tokenpak_faults(
                    "PreToolUse", m_b1["hooks"]["PreToolUse"], is_windows=True
                )
                assert rep_b1 == [] and blk_b1 == [], (fatal_label, only_broken, rep_b1, blk_b1)
                assert codex_hooks._merge_hooks(m_b1, host_win_doc, only_broken=only_broken) == m_b1

    # --- R17-B2: POSIX surgical repair preserves Windows coverage (& vice versa on Windows) ---
    ps_spaced = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_compact = (
        r"&'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for b2_label, win_src_cmd, extra_fields in (
        ("ps_spaced", ps_spaced, {}),
        ("ps_compact", ps_compact, {}),
        ("win_drive", win_py_cmds["PreToolUse"], {}),
        ("ps_with_null_win", ps_spaced, {"commandWindows": None}),
    ):
        b2_dir = tmp_path / f"r17_b2_posix_{b2_label}"
        b2_dir.mkdir()
        b2_hooks = b2_dir / "hooks.json"
        b2_hooks.write_text(
            json.dumps(
                {
                    "description": "Preserve café 🚀",
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": win_src_cmd, **extra_fields},
                                    user_hook,
                                ]
                            }
                        ]
                    },
                },
                indent=2,
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as mp:
            mp.setattr(sys, "executable", str(host_py))
            repaired_txt, rep_n, rep_err = build_repaired_hooks_json(b2_hooks, windows=False)
        assert rep_err is None and rep_n == 1 and repaired_txt is not None, (
            b2_label,
            rep_n,
            rep_err,
        )
        parsed_b2 = json.loads(repaired_txt)
        assert parsed_b2["description"] == "Preserve café 🚀"
        h0 = parsed_b2["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0["command"] == host_posix_cmd
        assert h0["commandWindows"] == win_src_cmd, (b2_label, h0)
        assert parsed_b2["hooks"]["PreToolUse"][0]["hooks"][1] == user_hook
        # Apply in place and confirm 2nd run makes 0 edits (idempotent on POSIX when exe exists):
        with monkeypatch.context() as mp:
            mp.setattr(sys, "executable", str(host_py))
            n_wr, _, wr_err = repair_stale_codex_hooks(b2_dir, windows=False)
        assert wr_err is None and n_wr == 1
        after_wr = json.loads(b2_hooks.read_text(encoding="utf-8"))
        assert after_wr["hooks"]["PreToolUse"][0]["hooks"][0]["commandWindows"] == win_src_cmd

    # Symmetric Windows surgical repair on standalone POSIX Bash preserves `command`:
    b2_win_dir = tmp_path / "r17_b2_win_preserves_posix"
    b2_win_dir.mkdir()
    b2_win_hooks = b2_win_dir / "hooks.json"
    b2_win_hooks.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": posix_bash_cmds["PreToolUse"]}]}
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    rep_w_txt, rep_w_n, rep_w_err = build_repaired_hooks_json(b2_win_hooks, windows=True)
    assert rep_w_err is None and rep_w_n == 1 and rep_w_txt is not None
    h_w0 = json.loads(rep_w_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h_w0["command"] == posix_bash_cmds["PreToolUse"]
    assert h_w0["commandWindows"] == host_valid_win["PreToolUse"]
    n_wr_w, _, wr_w_err = repair_stale_codex_hooks(b2_win_dir, windows=True)
    assert wr_w_err is None and n_wr_w == 1
    assert repair_stale_codex_hooks(b2_win_dir, windows=True)[0] == 0

    # --- R17-B3: Async duplicates preserve opposite-platform async mode & deduplicate to 1 ---
    doc_async_bash = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "async": True,
                        },
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "async": True,
                        },
                        user_hook,
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            m_ab = codex_hooks._merge_hooks(doc_async_bash, win_py_doc, only_broken=only_broken)
            out_ab = m_ab["hooks"]["PreToolUse"][0]["hooks"]
            assert len(out_ab) == 4 and out_ab[2] == user_hook
            assert out_ab[0].get("async") is True and out_ab[0]["commandWindows"] == " "
            assert out_ab[1]["command"] == "" and out_ab[1]["commandWindows"] == " "
            assert out_ab[3].get("async") is not True and out_ab[3]["command"] == ""
            assert _effective_cmds(m_ab["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"],
                user_hook["command"],
            ]
            assert _effective_cmds(m_ab["hooks"]["PreToolUse"], is_win=True) == [
                user_hook["command"],
                win_py_cmds["PreToolUse"],
            ]
            assert codex_hooks._merge_hooks(m_ab, win_py_doc, only_broken=only_broken) == m_ab

    doc_async_ps = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": ps_spaced, "async": True},
                        {"type": "command", "command": ps_spaced, "async": True},
                        user_hook,
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for only_broken in (True, False):
            m_ap = codex_hooks._merge_hooks(doc_async_ps, posix_bash_doc, only_broken=only_broken)
            out_ap = m_ap["hooks"]["PreToolUse"][0]["hooks"]
            assert len(out_ap) == 4 and out_ap[2] == user_hook
            assert out_ap[0].get("async") is True and out_ap[0]["command"] == ""
            assert out_ap[1]["command"] == "" and out_ap[1]["commandWindows"] == " "
            assert out_ap[3].get("async") is not True and out_ap[3]["commandWindows"] == " "
            assert _effective_cmds(m_ap["hooks"]["PreToolUse"], is_win=False) == [
                user_hook["command"],
                posix_bash_cmds["PreToolUse"],
            ]
            assert _effective_cmds(m_ap["hooks"]["PreToolUse"], is_win=True) == [
                ps_spaced,
                user_hook["command"],
            ]
            assert codex_hooks._merge_hooks(m_ap, posix_bash_doc, only_broken=only_broken) == m_ap

    # --- R17-B4: Shell-dependent `-X "int_max_str_digits=$env:TPK_LIMIT"` preserved ---
    ps_env_limit = (
        f'{py_fmt} -X "int_max_str_digits=$env:TPK_LIMIT" '
        f"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_env_limit_win_explicit = (
        r'& "C:\Program Files\Python312\python.exe" -X "int_max_str_digits=$env:TPK_LIMIT" '
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_literal_bad = (
        f"{py_fmt} -X 'int_max_str_digits=$env:TPK_LIMIT' "
        f"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    posix_env_limit = (
        f'{host_py.name} -X "int_max_str_digits=$TPK_LIMIT" '
        f"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    posix_env_path = {"PATH": str(host_py.parent)}
    assert has_fatal_python_hook_syntax_or_options(ps_env_limit, windows=True) is False
    assert has_fatal_python_hook_syntax_or_options(ps_env_limit_win_explicit, windows=True) is False
    assert has_fatal_python_hook_syntax_or_options(ps_literal_bad, windows=True) is True
    assert has_fatal_python_hook_syntax_or_options(posix_env_limit, windows=False) is False
    assert (
        assess_hook_startability(ps_env_limit, windows=True, expected_event="PreToolUse")[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            posix_env_limit,
            windows=False,
            env=posix_env_path,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )
    doc_b4 = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": ps_env_limit_win_explicit}]}]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for only_broken in (True, False):
            m_b4 = codex_hooks._merge_hooks(doc_b4, posix_bash_doc, only_broken=only_broken)
            h_b4 = m_b4["hooks"]["PreToolUse"][0]["hooks"][0]
            assert h_b4["command"] == posix_bash_cmds["PreToolUse"]
            assert h_b4["commandWindows"] == ps_env_limit_win_explicit
    # POSIX surgical repair also preserves `-X "int_max_str_digits=$env:TPK_LIMIT"` in commandWindows:
    b4_dir = tmp_path / "r17_b4_surgical"
    b4_dir.mkdir()
    b4_hooks = b4_dir / "hooks.json"
    b4_hooks.write_text(json.dumps(doc_b4, indent=2) + "\n", encoding="utf-8")
    b4_rep, b4_n, b4_err = build_repaired_hooks_json(b4_hooks, windows=False)
    assert b4_err is None and b4_n == 1 and b4_rep is not None
    assert json.loads(b4_rep)["hooks"]["PreToolUse"][0]["hooks"][0]["commandWindows"] == (
        ps_env_limit_win_explicit
    )

    # --- R17-N1: Lone blocking fault across ALL 9 unmanaged Codex runtime events ---
    unmanaged_events = sorted(CODEX_RUNTIME_HOOK_EVENTS - CANONICAL_HOOK_EVENTS)
    assert len(unmanaged_events) == 9
    lone_fatal_cmd = (
        f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner Stop"
    )
    for ev in unmanaged_events:
        ev_groups = [
            {"hooks": [{"type": "command", "command": lone_fatal_cmd, "onFailure": "block"}]}
        ]
        for req_c in (False, True):
            rep_u, blk_u = classify_event_tokenpak_faults(
                ev, ev_groups, is_windows=True, require_canonical_event=req_c
            )
            assert rep_u == [], (ev, req_c, rep_u)
            assert len(blk_u) == 1 and blk_u[0][0] == ev, (ev, req_c, blk_u)

        u_dir = tmp_path / f"r17_n1_{ev}"
        u_dir.mkdir()
        u_hooks = u_dir / "hooks.json"
        u_doc = {
            "hooks": {
                **{
                    c_ev: [{"hooks": [{"type": "command", "command": host_valid_win[c_ev]}]}]
                    for c_ev in _HOOK_SPECS
                },
                ev: ev_groups,
            }
        }
        u_hooks.write_text(json.dumps(u_doc, indent=2) + "\n", encoding="utf-8")
        u_env = {**os.environ, "CODEX_HOME": str(u_dir), "TOKENPAK_HOME": str(tmp_path)}
        assert repair_stale_codex_hooks(u_dir, env=u_env, windows=True)[0] == 0
        assert find_broken_global_tokenpak_hooks(u_hooks, windows=True, env=u_env) == []
        assert (
            len(find_blocking_manual_global_tokenpak_hooks(u_hooks, windows=True, env=u_env)) == 1
        )
        with monkeypatch.context() as mp:
            mp.setenv("CODEX_HOME", str(u_dir))
            mp.setattr(codex_hooks, "os", _WinOS())
            assert codex_hooks._needs_windows_hook_refresh(u_hooks, env=u_env) is False
            ok_u, msg_u = companion_doctor.check_hooks_json()
            assert ok_u is False, (ev, msg_u)
            assert ev in msg_u and "onFailure='block'" in msg_u and "manually" in msg_u
            assert "doctor --fix" not in msg_u and "--install-only" not in msg_u
            capsys.readouterr()
            windows_launcher._warn_stale_hooks(u_env)
            err_u = capsys.readouterr().err
            assert "blocking synchronous" in err_u and "manually" in err_u
            assert "doctor --fix" not in err_u
        adp_u = CodexHarnessAdapter(env=u_env, tokenpak_home=tmp_path, windows=True)
        checks_u = {c.name: c for c in adp_u.verify().checks}
        assert "codex-blocking-global-hooks" in checks_u
        assert "codex-stale-windows-hooks" not in checks_u
        assert "codex-broken-global-hooks" not in checks_u
        for chk in checks_u.values():
            assert "doctor --fix" not in chk.detail and "doctor --fix" not in chk.remediation

    # --- R17-N2: JSON `null` on commandWindows / command_windows respects exclusions ---
    fatal_py_posix_like = (
        "python3 -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for null_alias in ("commandWindows", "command_windows"):
        for bad_cmd in (ps_spaced, fatal_py_posix_like):
            doc_n2 = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": posix_bash_cmds["PreToolUse"],
                                    "commandWindows": " ",
                                },
                                {"type": "command", "command": bad_cmd, null_alias: None},
                                {"type": "command", "command": host_valid_win["PreToolUse"]},
                            ]
                        }
                    ]
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks, "os", _WinOS())
                m_n2 = codex_hooks._merge_hooks(doc_n2, host_win_doc, only_broken=False)
                eff_p_n2 = _effective_cmds(m_n2["hooks"]["PreToolUse"], is_win=False)
                eff_w_n2 = _effective_cmds(m_n2["hooks"]["PreToolUse"], is_win=True)
                assert eff_p_n2 == [posix_bash_cmds["PreToolUse"]], (null_alias, bad_cmd, m_n2)
                assert eff_w_n2 == [host_valid_win["PreToolUse"]], (null_alias, bad_cmd, m_n2)

    # --- R17-N3: Compact PowerShell `&'...'` / `&"..."` / `&C:\...` ownership & POSIX repair ---
    ps_compact_dq = (
        r'&"C:\Program Files\Python312\python.exe" -X utf8 -P '
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_compact_bare = (
        r"&C:\Python312\python.exe -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for compact_cmd in (ps_compact, ps_compact_dq, ps_compact_bare):
        assert is_tokenpak_hook_command(compact_cmd, windows=True) is True
        assert is_tokenpak_hook_command(compact_cmd, windows=False) is True
        st_c, _ = assess_hook_startability(compact_cmd, windows=False, expected_event="PreToolUse")
        assert st_c == "fault"
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                m_c = codex_hooks._merge_hooks(
                    {
                        "hooks": {
                            "PreToolUse": [{"hooks": [{"type": "command", "command": compact_cmd}]}]
                        }
                    },
                    posix_bash_doc,
                    only_broken=only_broken,
                )
                h_c = m_c["hooks"]["PreToolUse"][0]["hooks"][0]
                assert h_c["command"] == posix_bash_cmds["PreToolUse"]
                assert h_c["commandWindows"] == compact_cmd

    # Negative guard: `&&` and non-Python `&'cat.exe'` stay non-TokenPak!
    assert is_tokenpak_hook_command(r"&& echo hi", windows=True) is False
    assert is_tokenpak_hook_command(r"&'C:\Tools\cat.exe' hook_runner.py", windows=True) is False
    assert is_tokenpak_hook_command(r"&'C:\Tools\cat.exe' hook_runner.py", windows=False) is False

    # Companion doctor in per-launch mode on POSIX flags compact PowerShell `&'...'` (NOT external only!):
    n3_dir = tmp_path / "r17_n3_doctor_per_launch"
    n3_dir.mkdir()
    (n3_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": ps_compact}]}]}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setenv("CODEX_HOME", str(n3_dir))
        mp.setattr(codex_hooks, "os", _PosixOS())
        tok_pl = companion_doctor._ACTIVE_PER_LAUNCH_SHARED.set(True)
        try:
            ok_c_doc, msg_c_doc = companion_doctor.check_hooks_json()
        finally:
            companion_doctor._ACTIVE_PER_LAUNCH_SHARED.reset(tok_pl)
        assert ok_c_doc is False and "POSIX" in msg_c_doc and "external hooks only" not in msg_c_doc


def test_dr2_r18_b1_b2_b3_b4_n1_n2_posix_per_opt_surgical_sync_async_unmanaged_explicit_and_mixed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R18-B1..B4 and R18-N1..N2:
    - R18-B1: Quote/escape-aware POSIX tokenization + per-option fault attribution ensure
      BOTH `-X 'int_max_str_digits=$TPK_LIMIT'` (literal single-quoted) AND
      `-X int_max_str_digits=100 -X "pycache_prefix=$HOME/cache"` (fatal constant alongside
      unrelated expanding option) return `fault`, `repairable == 1`, and surgical repair `== 1`,
      while `-X "int_max_str_digits=$TPK_LIMIT"` stays `indeterminate`.
    - R18-B2: Surgical repair shares `handler_other_platform_command()` and preserves ALL THREE:
      `'/opt/Token Pak/venv/bin/python' ...` (Windows repair), standalone `python3` (Windows
      repair), and standalone `py -3` (POSIX repair).
    - R18-B3: Async preservation NEVER degrades the synchronous replacement: `[async Bash,
      async Bash, User]` (Windows merge) and `[async PowerShell, async PowerShell, User]`
      (POSIX merge) keep 1 `async: true` opposite-platform handler AND 1 synchronous current-
      platform handler in separate slots, preserving User index 2, `_works(...) is True`,
      global reuse eligibility, and 0 extra per-launch declarations.
    - R18-B4: All 9 unmanaged runtime events with `[fatal blocking handler, User]` (or lone
      fatal blocking handler) stay untouched across BOTH merge modes, AND `doctor.py` surfaces
      the blocking manual remediation BEFORE `--install-only` even when managed hooks are absent.
    - R18-N1: Explicit overrides apply `covered_other_keys` deduplication symmetrically across
      Windows and POSIX and both merge modes (no duplicate active opposite-platform executions).
    - R18-N2: Mixed ownership in a separate restricted-matcher group does NOT bypass in-place
      disabling of a redundant fatal blocking pure TokenPak slot before a user hook."""
    from tokenpak._codex_hook_cmd import (
        CANONICAL_HOOK_EVENTS,
        CODEX_RUNTIME_HOOK_EVENTS,
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        has_fatal_python_hook_syntax_or_options,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        _existing_valid_global_tokenpak_hooks,
        build_repaired_hooks_json,
    )

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    def _effective_cmds(groups: list[dict[str, Any]], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                _, cmd = select_codex_effective_command(h, is_windows=is_win)
                if cmd:
                    out.append(cmd)
        return out

    posix_bash_cmds: dict[str, str] = {
        ev: f"bash /opt/venv/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    host_py = Path(sys.executable)
    py_name = host_py.name
    py_env = {"PATH": str(host_py.parent)}
    _use_windows_python(tmp_path, monkeypatch)
    host_valid_win: dict[str, str] = {
        ev: codex_hook_command(ev, windows=True) for ev in _HOOK_SPECS
    }
    host_win_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": host_valid_win[ev], "timeout": 15}]}]
            for ev in _HOOK_SPECS
        }
    }
    posix_bash_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": posix_bash_cmds[ev], "timeout": 5}]}]
            for ev in _HOOK_SPECS
        }
    }
    py_fmt = format_windows_hook_executable(sys.executable)
    user_hook = {"type": "command", "command": "echo user-team-hook"}

    # --- R18-B1: POSIX quote/escape awareness + per-option fault attribution ---
    b1_fatal_cases = (
        (
            "single_quoted_literal_dollar",
            f"{py_name} -X 'int_max_str_digits=$TPK_LIMIT' -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "escaped_dollar_in_double_quotes",
            f'{py_name} -X "int_max_str_digits=\\$TPK_LIMIT" -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "escaped_dollar_unquoted",
            f"{py_name} -X int_max_str_digits=\\$TPK_LIMIT -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "fatal_constant_plus_expanding_pycache_prefix",
            f'{py_name} -X int_max_str_digits=100 -X "pycache_prefix=$HOME/cache" '
            f"-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    )
    for label, cmd in b1_fatal_cases:
        assert has_fatal_python_hook_syntax_or_options(cmd, windows=False) is True, label
        st, _ = assess_hook_startability(
            cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st == "fault", (label, st)
        grps = [{"hooks": [{"type": "command", "command": cmd}]}]
        rep, blk = classify_event_tokenpak_faults("PreToolUse", grps, is_windows=False, env=py_env)
        assert len(rep) == 1 and blk == [], (label, rep, blk)
        b1_dir = tmp_path / f"r18_b1_{label}"
        b1_dir.mkdir()
        b1_hooks = b1_dir / "hooks.json"
        b1_hooks.write_text(json.dumps({"hooks": {"PreToolUse": grps}}, indent=2), encoding="utf-8")
        rep_txt, rep_n, rep_err = build_repaired_hooks_json(b1_hooks, windows=False, env=py_env)
        assert rep_err is None and rep_n == 1 and rep_txt is not None, (label, rep_n, rep_err)

    # Same per-option precision on Windows (`-X int_max_str_digits=100` + expanding pycache_prefix):
    win_combo_fatal = (
        f'{py_fmt} -X int_max_str_digits=100 -X "pycache_prefix=$env:TEMP\\cache" '
        f"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert has_fatal_python_hook_syntax_or_options(win_combo_fatal, windows=True) is True
    assert (
        assess_hook_startability(win_combo_fatal, windows=True, expected_event="PreToolUse")[0]
        == "fault"
    )
    # Positive control: expanding option itself stays indeterminate on POSIX (0 repairs):
    posix_expanding = (
        f'{py_name} -X "int_max_str_digits=$TPK_LIMIT" '
        f"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert has_fatal_python_hook_syntax_or_options(posix_expanding, windows=False) is False
    assert (
        assess_hook_startability(
            posix_expanding, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )

    # --- R18-B2: Surgical repair preserves ALL THREE opposite-platform forms ---
    quoted_posix_cmd = (
        "'/opt/Token Pak/venv/bin/python' -X utf8 -P "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    standalone_py3_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    standalone_py_launcher = "py -3 -m tokenpak.companion.codex.hook_runner PreToolUse"

    for b2_label, cmd, rep_win, expect_cmd_field, expect_win_field in (
        (
            "quoted_posix_abs_on_win_repair",
            quoted_posix_cmd,
            True,
            quoted_posix_cmd,
            host_valid_win["PreToolUse"],
        ),
        (
            "standalone_python3_on_win_repair",
            standalone_py3_cmd,
            True,
            standalone_py3_cmd,
            host_valid_win["PreToolUse"],
        ),
        (
            "standalone_py3_launcher_on_posix_repair",
            standalone_py_launcher,
            False,
            codex_hook_command("PreToolUse", windows=False),
            standalone_py_launcher,
        ),
    ):
        b2_dir = tmp_path / f"r18_b2_{b2_label}"
        b2_dir.mkdir()
        b2_hooks = b2_dir / "hooks.json"
        b2_hooks.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        rep_env = {"PATH": ""} if rep_win else {"PATH": "/nonexistent-bin"}
        rep_txt, rep_n, rep_err = build_repaired_hooks_json(b2_hooks, windows=rep_win, env=rep_env)
        assert rep_err is None and rep_n == 1 and rep_txt is not None, (b2_label, rep_n, rep_err)
        h_rep = json.loads(rep_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h_rep["command"] == expect_cmd_field, (b2_label, h_rep)
        assert h_rep["commandWindows"] == expect_win_field, (b2_label, h_rep)

    # --- R18-B3: Async duplicates keep synchronous coverage, `_works() == True`, & global reuse ---
    doc_async_bash = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "async": True,
                        },
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "async": True,
                        },
                        user_hook,
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            m_b3 = codex_hooks._merge_hooks(doc_async_bash, host_win_doc, only_broken=only_broken)
            out_b3 = m_b3["hooks"]["PreToolUse"][0]["hooks"]
            assert out_b3[2] == user_hook
            assert _effective_cmds(m_b3["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"],
                user_hook["command"],
            ]
            assert _effective_cmds(m_b3["hooks"]["PreToolUse"], is_win=True) == [
                user_hook["command"],
                host_valid_win["PreToolUse"],
            ]
            # Opposite-platform handler stays async: true; Windows replacement is synchronous!
            assert out_b3[0].get("async") is True
            assert out_b3[3].get("async") is not True
            assert codex_hooks._works("PreToolUse", m_b3["hooks"]["PreToolUse"]) is True
            # Verify global reuse + 0 extra per-launch declaration!
            b3_dir = tmp_path / f"r18_b3_win_{only_broken}"
            b3_dir.mkdir()
            (b3_dir / "hooks.json").write_text(json.dumps(m_b3, indent=2) + "\n", encoding="utf-8")
            assert "PreToolUse" in _existing_valid_global_tokenpak_hooks(b3_dir, is_windows=True)
            b3_env = {**os.environ, "CODEX_HOME": str(b3_dir), "TOKENPAK_HOME": str(tmp_path)}
            adp_b3 = CodexHarnessAdapter(env=b3_env, tokenpak_home=tmp_path, windows=True)
            plan_b3 = adp_b3.launch_plan(
                LaunchRequest(
                    proxy_url="http://127.0.0.1:8766",
                    launch_id=f"r18-b3-{only_broken}",
                    user_argv=("exec", "hi"),
                    user_env=b3_env,
                    tokenpak_home=tmp_path,
                )
            )
            assert "hooks.PreToolUse=" not in " ".join(plan_b3.argv_additions)
            assert codex_hooks._merge_hooks(m_b3, host_win_doc, only_broken=only_broken) == m_b3

    # Symmetric POSIX merge on `[async PowerShell, async PowerShell, User]`:
    ps_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    doc_async_ps = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": ps_cmd, "async": True},
                        {"type": "command", "command": ps_cmd, "async": True},
                        user_hook,
                    ]
                }
            ]
        }
    }
    host_posix_py = f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    host_posix_doc: Any = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": host_posix_py, "timeout": 5}]}]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        mp.setenv("PATH", py_env["PATH"])
        for only_broken in (True, False):
            m_b3p = codex_hooks._merge_hooks(doc_async_ps, host_posix_doc, only_broken=only_broken)
            out_b3p = m_b3p["hooks"]["PreToolUse"][0]["hooks"]
            assert out_b3p[2] == user_hook
            assert out_b3p[0].get("async") is True
            assert out_b3p[3].get("async") is not True
            assert _effective_cmds(m_b3p["hooks"]["PreToolUse"], is_win=True) == [
                ps_cmd,
                user_hook["command"],
            ]
            assert _effective_cmds(m_b3p["hooks"]["PreToolUse"], is_win=False) == [
                user_hook["command"],
                host_posix_py,
            ]
            assert codex_hooks._works("PreToolUse", m_b3p["hooks"]["PreToolUse"]) is True
            assert codex_hooks._merge_hooks(m_b3p, host_posix_doc, only_broken=only_broken) == m_b3p

    # --- R18-B4: All 9 unmanaged runtime events stay untouched & doctor surfaces blocking FIRST ---
    unmanaged_events = sorted(CODEX_RUNTIME_HOOK_EVENTS - CANONICAL_HOOK_EVENTS)
    assert len(unmanaged_events) == 9
    fatal_blocking_h = {
        "type": "command",
        "command": f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner Stop",
        "onFailure": "block",
    }
    for ev in unmanaged_events:
        for layout_name, grp_hooks in (
            ("before_user", [fatal_blocking_h, user_hook]),
            ("lone", [fatal_blocking_h]),
        ):
            unmanaged_doc = {"hooks": {ev: [{"hooks": grp_hooks}]}}
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks, "os", _WinOS())
                for only_broken in (True, False):
                    m_u = codex_hooks._merge_hooks(
                        unmanaged_doc, host_win_doc, only_broken=only_broken
                    )
                    assert m_u["hooks"][ev] == [{"hooks": grp_hooks}], (
                        f"R18-B4 ({ev}, {layout_name}, only_broken={only_broken}) mutated unmanaged handler: {m_u['hooks'].get(ev)}"
                    )
        # Companion doctor surfaces blocking manual remediation BEFORE `--install-only`
        # even when ALL 5 managed events are absent!
        b4_dir = tmp_path / f"r18_b4_doctor_{ev}"
        b4_dir.mkdir()
        (b4_dir / "hooks.json").write_text(
            json.dumps({"hooks": {ev: [{"hooks": [fatal_blocking_h, user_hook]}]}}, indent=2)
            + "\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as mp:
            mp.setenv("CODEX_HOME", str(b4_dir))
            mp.setattr(codex_hooks, "os", _WinOS())
            for pl_mode in (False, True):
                tok = companion_doctor._ACTIVE_PER_LAUNCH_SHARED.set(pl_mode)
                try:
                    ok_d, msg_d = companion_doctor.check_hooks_json()
                finally:
                    companion_doctor._ACTIVE_PER_LAUNCH_SHARED.reset(tok)
                assert ok_d is False, (ev, pl_mode, msg_d)
                assert ev in msg_d and "onFailure='block'" in msg_d and "manually" in msg_d, (
                    ev,
                    pl_mode,
                    msg_d,
                )
                assert "--install-only" not in msg_d and "doctor --fix" not in msg_d

    # --- R18-N1: Explicit overrides deduplicate against covered_other_keys symmetrically ---
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    doc_n1_win = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "commandWindows": " ",
                            "async": True,
                        },
                        {
                            "type": "command",
                            "command": posix_bash_cmds["PreToolUse"],
                            "commandWindows": stale_win_bash,
                            "async": True,
                        },
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            m_n1w = codex_hooks._merge_hooks(doc_n1_win, host_win_doc, only_broken=only_broken)
            assert _effective_cmds(m_n1w["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"]
            ], (only_broken, m_n1w)
            assert _effective_cmds(m_n1w["hooks"]["PreToolUse"], is_win=True) == [
                host_valid_win["PreToolUse"]
            ], (only_broken, m_n1w)
            assert codex_hooks._works("PreToolUse", m_n1w["hooks"]["PreToolUse"]) is True

    broken_posix_cmd = (
        "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    doc_n1_posix = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": "", "commandWindows": ps_cmd, "async": True},
                        {
                            "type": "command",
                            "command": broken_posix_cmd,
                            "commandWindows": ps_cmd,
                            "async": True,
                        },
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        for only_broken in (True, False):
            m_n1p = codex_hooks._merge_hooks(doc_n1_posix, posix_bash_doc, only_broken=only_broken)
            assert _effective_cmds(m_n1p["hooks"]["PreToolUse"], is_win=True) == [ps_cmd], (
                only_broken,
                m_n1p,
            )
            assert _effective_cmds(m_n1p["hooks"]["PreToolUse"], is_win=False) == [
                posix_bash_cmds["PreToolUse"]
            ], (only_broken, m_n1p)

    # --- R18-N2: Mixed ownership in separate restricted group does NOT block fatal cleanup ---
    mixed_restricted = {
        "type": "command",
        "command": "my-team-audit.sh --strict",
        "commandWindows": stale_win_bash,
    }
    fatal_ptu_blocking = {
        "type": "command",
        "command": f"{py_fmt} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        "onFailure": "block",
    }
    doc_n2_mixed = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": host_valid_win["PreToolUse"]},
                        fatal_ptu_blocking,
                        user_hook,
                    ]
                },
                {"matcher": "Bash", "hooks": [mixed_restricted]},
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        for only_broken in (True, False):
            m_n2m = codex_hooks._merge_hooks(doc_n2_mixed, host_win_doc, only_broken=only_broken)
            g0 = m_n2m["hooks"]["PreToolUse"][0]["hooks"]
            g1 = m_n2m["hooks"]["PreToolUse"][1]["hooks"]
            assert len(g0) == 3 and g0[2] == user_hook
            assert g0[1]["command"] == "" and g0[1]["commandWindows"] == " "
            assert g1 == [mixed_restricted]
            rep_m, blk_m = classify_event_tokenpak_faults(
                "PreToolUse", m_n2m["hooks"]["PreToolUse"], is_windows=True
            )
            assert rep_m == [] and blk_m == [], (only_broken, rep_m, blk_m)


def test_dr2_r19_b1_b2_b3_n1_n2_n3_expanding_x_name_wildcards_relative_win_mixed_retention_unmanaged_and_line_cont(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex R19-B1..B3 and R19-N1..N3:
    - R19-B1: Earlier expanding `-X "$TPK_OPTION"` / `-X "$env:TPK_OPTION"` / `-X "int_max_$V=640"`
      could supply the first `int_max_str_digits` option (CPython first-option-wins), so a
      subsequent `-X int_max_str_digits=100` is `indeterminate` (0 repairs) on BOTH Windows
      and POSIX, while provably unrelated `-X "pycache_prefix=$HOME/cache" -X int_max_str_digits=100`
      and single-quoted `-X '$TPK_OPTION' -X int_max_str_digits=100` remain `fault` (1 repair).
    - R19-B2: Unquoted POSIX wildcards (`/opt/venvs/*/bin/python`, wildcard script paths) are
      classified `indeterminate` with 0 surgical repairs, while quoted/escaped wildcards stay literal.
    - R19-B3: Shared relative paths (`./.venv/Scripts/python -m ...`) are NOT treated as POSIX-only
      and are preserved in `commandWindows` across BOTH POSIX full merge AND POSIX surgical repair.
    - R19-N1: On mixed-ownership events, Phase-1 coverage planning and Pass-2 emission share one
      exact retention predicate so BOTH implicit AND explicit opposite-platform commands yield
      strictly 1 opposite-platform execution across Windows and POSIX and both merge modes.
    - R19-N2: On unmanaged events (`PermissionRequest`) with `[nonblocking faulty pure, User,
      mixed (user-owned on current platform)]`, actual current-platform TokenPak coverage is False
      so slot 0 stays preserved untouched across BOTH Windows and POSIX and both merge modes.
    - R19-N3: POSIX `\\<newline>` (LF and CRLF) line continuations do NOT emit phantom empty tokens
      (preserving ownership detection, `fault`, and blocking fault reporting while keeping genuinely
      quoted `""` / `''` empty arguments intact)."""
    from tokenpak._codex_hook_cmd import (
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        has_fatal_python_hook_syntax_or_options,
        is_tokenpak_hook_command,
        looks_posix_only_command,
        select_codex_effective_command,
        tokenize_hook_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import build_repaired_hooks_json

    class _WinOS:
        name = "nt"

        def __getattr__(self, attr):
            return getattr(os, attr)

    class _PosixOS:
        name = "posix"

        def __getattr__(self, attr):
            return getattr(os, attr)

    def _effective_cmds(groups: list[dict[str, Any]], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                _, cmd = select_codex_effective_command(h, is_windows=is_win)
                if cmd:
                    out.append(cmd)
        return out

    py_fmt = format_windows_hook_executable(sys.executable)
    py_name = Path(sys.executable).name
    py_env = {"PATH": str(Path(sys.executable).parent)}
    posix_bash_cmds: dict[str, str] = {
        ev: f"bash /opt/venv/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": posix_bash_cmds[ev], "timeout": 5}]}]
            for ev in _HOOK_SPECS
        }
    }
    host_valid_win: dict[str, str] = {
        ev: codex_hook_command(ev, windows=True) for ev in _HOOK_SPECS
    }
    host_win_doc: Any = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": host_valid_win[ev], "timeout": 15}]}]
            for ev in _HOOK_SPECS
        }
    }
    user_hook = {"type": "command", "command": "echo user-team-hook"}

    # --- R19-B1: Earlier expanding `-X` whose name could resolve to `int_max_str_digits` ---
    for label, cmd, is_win, expected_status, expected_repairs in (
        (
            "posix_expanding_opt_name",
            f'{py_name} -X "$TPK_OPTION" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
            False,
            "indeterminate",
            0,
        ),
        (
            "posix_expanding_prefix_name",
            f'{py_name} -X "int_max_$SUFFIX=640" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
            False,
            "indeterminate",
            0,
        ),
        (
            "win_expanding_opt_name",
            f'{py_fmt} -X "$env:TPK_OPTION" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
            True,
            "indeterminate",
            0,
        ),
        (
            "posix_unrelated_expanding_before_fatal",
            f'{py_name} -X "pycache_prefix=$HOME/cache" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
            False,
            "fault",
            1,
        ),
        (
            "win_unrelated_expanding_before_fatal",
            f'{py_fmt} -X "pycache_prefix=$env:TEMP\\cache" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
            True,
            "fault",
            1,
        ),
        (
            "posix_single_quoted_opt_name_before_fatal",
            f"{py_name} -X '$TPK_OPTION' -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
            False,
            "fault",
            1,
        ),
    ):
        env_arg = py_env if not is_win else None
        assert has_fatal_python_hook_syntax_or_options(cmd, windows=is_win) is (
            expected_status == "fault"
        ), label
        st, _ = assess_hook_startability(
            cmd, windows=is_win, env=env_arg, expected_event="PreToolUse"
        )
        assert st == expected_status, (label, st)
        b1_dir = tmp_path / f"r19_b1_{label}"
        b1_dir.mkdir()
        b1_hooks = b1_dir / "hooks.json"
        b1_hooks.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]}},
                indent=2,
            ),
            encoding="utf-8",
        )
        _, rep_n, rep_err = build_repaired_hooks_json(b1_hooks, windows=is_win, env=env_arg)
        assert rep_err is None and rep_n == expected_repairs, (label, rep_n, rep_err)

    # --- R19-B2: POSIX unquoted wildcards (`*`, `?`, `[`) vs quoted/escaped literals ---
    bash_stub = tmp_path / "bash"
    bash_stub.write_text("#!/bin/sh\n", encoding="utf-8")
    if os.name != "nt":
        bash_stub.chmod(0o755)
    wildcard_unquoted_exe = (
        "/opt/venvs/*/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    wildcard_unquoted_script = (
        f"{py_name} /opt/venvs/?/tokenpak/companion/codex/hook_runner.py PreToolUse"
    )
    wildcard_unquoted_bash = (
        "./bash /opt/venvs/[a-z]/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    )
    for w_label, w_cmd in (
        ("exe", wildcard_unquoted_exe),
        ("py_script", wildcard_unquoted_script),
        ("bash_script", wildcard_unquoted_bash),
    ):
        st_w, _ = assess_hook_startability(
            w_cmd, windows=False, env=py_env, cwd=tmp_path, expected_event="PreToolUse"
        )
        assert st_w == "indeterminate", (w_label, st_w)
        w_dir = tmp_path / f"r19_b2_{w_label}"
        w_dir.mkdir()
        w_hooks = w_dir / "hooks.json"
        w_hooks.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": w_cmd}]}]}},
                indent=2,
            ),
            encoding="utf-8",
        )
        _, w_rep_n, w_err = build_repaired_hooks_json(
            w_hooks, windows=False, env=py_env, cwd=tmp_path
        )
        assert w_err is None and w_rep_n == 0, (w_label, w_rep_n, w_err)

    # Quoted / escaped wildcards remain literal (missing literal path -> fault):
    for q_cmd in (
        "'/opt/venvs/*/bin/python' -m tokenpak.companion.codex.hook_runner PreToolUse",
        '"/opt/venvs/*/bin/python" -m tokenpak.companion.codex.hook_runner PreToolUse',
        r"/opt/venvs/\*/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse",
    ):
        st_q, _ = assess_hook_startability(
            q_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st_q == "fault", (q_cmd, st_q)

    # --- R19-B3: Relative `./.venv/Scripts/python` preserved on POSIX full merge & repair ---
    rel_win_cmd = "./.venv/Scripts/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert looks_posix_only_command(rel_win_cmd) is False
    assert (
        looks_posix_only_command(
            "../venv/Scripts/python -m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        is False
    )
    assert (
        looks_posix_only_command(
            "/opt/deleted-venv/bin/python -m tokenpak.companion.codex.hook_runner Stop"
        )
        is True
    )
    doc_rel = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": rel_win_cmd}]}]}}
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        m_rel = codex_hooks._merge_hooks(doc_rel, posix_bash_doc, only_broken=False)
        h_rel = m_rel["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h_rel["command"] == posix_bash_cmds["PreToolUse"]
        assert h_rel["commandWindows"] == rel_win_cmd
    # POSIX surgical repair with known cwd where ./.venv/Scripts/python does not exist preserves it in commandWindows:
    b3_dir = tmp_path / "r19_b3_rel_repair"
    b3_dir.mkdir()
    b3_hooks = b3_dir / "hooks.json"
    b3_hooks.write_text(json.dumps(doc_rel, indent=2) + "\n", encoding="utf-8")
    b3_txt, b3_n, b3_err = build_repaired_hooks_json(
        b3_hooks, windows=False, env=py_env, cwd=b3_dir
    )
    assert b3_err is None and b3_n == 1 and b3_txt is not None
    h_b3_rep = json.loads(b3_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h_b3_rep["command"] == codex_hook_command("PreToolUse", windows=False)
    assert h_b3_rep["commandWindows"] == rel_win_cmd

    # --- R19-N1: Mixed-event deduplication uses identical retention predicate across both OSes ---
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    broken_posix_py = (
        "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_win_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    mixed_win_grp = {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": "my-team-audit.sh --strict",
                "commandWindows": stale_win_bash,
            }
        ],
    }
    mixed_posix_grp = {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": broken_posix_py,
                "commandWindows": r"C:\tools\team-hook.cmd",
            }
        ],
    }
    # Windows merge (implicit & explicit POSIX Bash duplicates + mixed group): strictly 1 POSIX exec!
    for win_case, h_dup in (
        ("win_implicit", {"type": "command", "command": posix_bash_cmds["PreToolUse"]}),
        (
            "win_explicit",
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
        ),
    ):
        doc_n1w = {"hooks": {"PreToolUse": [{"hooks": [dict(h_dup), dict(h_dup)]}, mixed_win_grp]}}
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _WinOS())
            for only_broken in (True, False):
                m_w = codex_hooks._merge_hooks(doc_n1w, host_win_doc, only_broken=only_broken)
                eff_posix_g0 = _effective_cmds([m_w["hooks"]["PreToolUse"][0]], is_win=False)
                assert eff_posix_g0 == [posix_bash_cmds["PreToolUse"]], (
                    win_case,
                    only_broken,
                    m_w,
                )

    # POSIX merge (implicit & explicit PowerShell duplicates + mixed group): strictly 1 Windows exec!
    for posix_case, h_dup in (
        ("posix_implicit", {"type": "command", "command": ps_win_cmd}),
        (
            "posix_explicit",
            {"type": "command", "command": broken_posix_py, "commandWindows": ps_win_cmd},
        ),
    ):
        doc_n1p = {
            "hooks": {"PreToolUse": [{"hooks": [dict(h_dup), dict(h_dup)]}, mixed_posix_grp]}
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                m_p = codex_hooks._merge_hooks(doc_n1p, posix_bash_doc, only_broken=only_broken)
                eff_win_g0 = _effective_cmds([m_p["hooks"]["PreToolUse"][0]], is_win=True)
                assert eff_win_g0 == [ps_win_cmd], (posix_case, only_broken, m_p)

    # --- R19-N2: Unmanaged nonredundant slot before User + user-on-current mixed handler ---
    for os_label, sim_os, faulty_pure, mixed_user_curr, new_doc in (
        (
            "win",
            _WinOS(),
            {"type": "command", "command": stale_win_bash},
            {
                "type": "command",
                "command": broken_posix_py,
                "commandWindows": r"C:\tools\team-hook.cmd",
            },
            host_win_doc,
        ),
        (
            "posix",
            _PosixOS(),
            {"type": "command", "command": broken_posix_py},
            {
                "type": "command",
                "command": "my-team-audit.sh --strict",
                "commandWindows": stale_win_bash,
            },
            posix_bash_doc,
        ),
    ):
        doc_n2 = {
            "hooks": {"PermissionRequest": [{"hooks": [faulty_pure, user_hook, mixed_user_curr]}]}
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", sim_os)
            for only_broken in (True, False):
                m_n2 = codex_hooks._merge_hooks(doc_n2, new_doc, only_broken=only_broken)
                assert m_n2["hooks"]["PermissionRequest"][0]["hooks"] == [
                    faulty_pure,
                    user_hook,
                    mixed_user_curr,
                ], (os_label, only_broken, m_n2)

    # --- R19-N3 / R20-B2: POSIX `\<LF>` continuation emits no phantom empty arg ---
    cont_cmd = (
        f"{py_name} \\\n"
        "  -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    toks = tokenize_hook_command(cont_cmd, windows=False)
    assert toks == [
        py_name,
        "-X",
        "int_max_str_digits=100",
        "-m",
        "tokenpak.companion.codex.hook_runner",
        "PreToolUse",
    ], toks
    assert is_tokenpak_hook_command(cont_cmd, windows=False) is True
    st_c, _ = assess_hook_startability(
        cont_cmd, windows=False, env=py_env, expected_event="PreToolUse"
    )
    assert st_c == "fault", st_c
    # Blocking fault reported even with a verified sibling (onFailure='block'):
    valid_posix_sibling = f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    rep_c, blk_c = classify_event_tokenpak_faults(
        "PreToolUse",
        [
            {
                "hooks": [
                    {"type": "command", "command": cont_cmd, "onFailure": "block"},
                    {"type": "command", "command": valid_posix_sibling},
                ]
            }
        ],
        is_windows=False,
        env=py_env,
    )
    assert rep_c == [] and len(blk_c) == 1, (rep_c, blk_c)
    # Genuinely quoted empty args remain preserved!
    assert tokenize_hook_command('python3 -X "" -m mod', windows=False) == [
        "python3",
        "-X",
        "",
        "-m",
        "mod",
    ]
    assert tokenize_hook_command("python3 -X '' -m mod", windows=False) == [
        "python3",
        "-X",
        "",
        "-m",
        "mod",
    ]


def test_dr2_r20_b1_b2_b3_b4_n1_n2_n3_n4_prefix_crlf_ps_syntax_unquoted_split_triple_mixed_unmanaged_and_bracket(
    tmp_path: Path, monkeypatch
):
    """DR-2 Round 20 regression suite:
    - R20-B1: Expanding `-X` option names with a fixed unrelated prefix (e.g.
      `-X "dev$SUFFIX"` / `-X "dev$env:SUFFIX"` / escaped `\\$dev$SUFFIX`) cannot become
      `int_max_str_digits`, so a subsequent `-X int_max_str_digits=100` stays `fault`
      with 1 repair and 1 blocking diagnostic on both platforms.
    - R20-B2: POSIX `\\<CRLF>` is NOT a valid `/bin/sh` (`dash`) continuation and is
      classified conservatively (`indeterminate`, NEVER `verified`, NEVER globally reused),
      while `\\<LF>` continuation remains valid and verifiable.
    - R20-B3: Quoted relative executables without `&` (`'./My Venv/Scripts/python' -m ...`)
      fail PowerShell syntax checks and are NOT preserved into `commandWindows` during POSIX
      merge or POSIX surgical repair (leaving 0 Windows blocking diagnostics alongside a
      valid sibling), while `& './My Venv/Scripts/python' ...` IS preserved.
    - R20-B4: POSIX unquoted `-X pycache_prefix=$CACHE -X int_max_str_digits=100` undergoes
      IFS field splitting (`indeterminate`, 0 repairs), whereas double-quoted
      `-X "pycache_prefix=$HOME/cache" -X int_max_str_digits=100`, fatal-before-unquoted
      `-X int_max_str_digits=100 -X pycache_prefix=$CACHE`, and Windows PowerShell unquoted
      `-X pycache_prefix=$env:CACHE -X int_max_str_digits=100` stay `fault` (1 repair).
    - R20-N1: Three identical trailing candidates on a mixed event leave strictly 1
      opposite-platform execution (and 1 current-platform execution) across implicit and
      explicit overrides, Windows and POSIX, and both merge modes.
    - R20-N2: Unmanaged synchronous slot before User is NOT disabled when the retained
      TokenPak handler is `async: true` or has a disjoint matcher (both platforms, both modes).
    - R20-N3: Unmatched `[` (`-X int_max_str_digits=[`, `[]`, `[!]`, `[^]`) stays literal
      `fault` (1 repair, 1 blocking diagnostic), while matched `[a-z]` / `[0-9]` bracket
      globs stay `indeterminate` (0 repairs).
    - R20-N4: Unquoted `~/AppData/.../python` and `/Users/example/.../python` (valid under
      PowerShell 7.6.11) are preserved into `commandWindows` during POSIX full merge and
      POSIX surgical repair, while Unix FHS paths (`/opt/...`, `/usr/...`) stay excluded.
    """
    from tokenpak._codex_hook_cmd import (
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        handler_other_platform_command,
        has_unquoted_shell_operator,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        _existing_valid_global_tokenpak_hooks,
        build_repaired_hooks_json,
        codex_hook_command,
    )

    class _WinOS:
        name = "nt"

    class _PosixOS:
        name = "posix"

    def _effective_cmds(groups: list[dict], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                if isinstance(h, dict):
                    _, cmd = select_codex_effective_command(h, is_windows=is_win)
                    if cmd:
                        out.append(cmd)
        return out

    # Use current Python executable so `assess_hook_startability` can positively verify
    # valid siblings without depending on host PATH.
    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{cur_py}'"
    posix_cur_py = cur_py.as_posix()

    # --- R20-B1: Expanding unrelated option name prefix stays `fault` on BOTH platforms ---
    b1_fault_cases = (
        (
            "posix",
            False,
            f'{py_name} -X "dev$SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "posix_attached",
            False,
            f'{py_name} -X"dev$SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "posix_escaped_dollar",
            False,
            f'{py_name} -X "\\$dev$SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "win",
            True,
            f'{ps_cur_py} -X "dev$env:SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "win_attached",
            True,
            f'{ps_cur_py} -X"dev$env:SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
    )
    for label, is_win, cmd in b1_fault_cases:
        st, _ = assess_hook_startability(
            cmd, windows=is_win, env=py_env, expected_event="PreToolUse"
        )
        assert st == "fault", (label, st)
        d = tmp_path / f"r20_b1_{label}"
        d.mkdir()
        hp = d / "hooks.json"
        hp.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n_rep, err = build_repaired_hooks_json(hp, windows=is_win, env=py_env)
        assert err is None and n_rep == 1, (label, n_rep, err)
        valid_sib = (
            f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
            if is_win
            else f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        rep_f, blk_f = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": cmd, "onFailure": "block"},
                        {"type": "command", "command": valid_sib},
                    ]
                }
            ],
            is_windows=is_win,
            env=py_env,
        )
        assert rep_f == [] and len(blk_f) == 1, (label, rep_f, blk_f)

    # Matching prefixes (`$TPK_OPTION`, `int_max_$SUFFIX`) stay `indeterminate` (0 repairs):
    for label, is_win, cmd in (
        (
            "posix_full_var",
            False,
            f'{py_name} -X "$TPK_OPTION" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "posix_matching_prefix",
            False,
            f'{py_name} -X "int_max_$SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "win_full_var",
            True,
            f'{ps_cur_py} -X "$env:TPK_OPTION" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "win_matching_prefix",
            True,
            f'{ps_cur_py} -X "int_max_$env:SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
    ):
        st, _ = assess_hook_startability(
            cmd, windows=is_win, env=py_env, expected_event="PreToolUse"
        )
        assert st == "indeterminate", (label, st)

    # --- R20-B2: POSIX `\<CRLF>` is rejected from verification & global reuse; `\<LF>` works ---
    crlf_valid_cmd = (
        f"{posix_cur_py} \\\r\n  -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    lf_valid_cmd = (
        f"{posix_cur_py} \\\n  -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert has_unquoted_shell_operator(crlf_valid_cmd, windows=False) is True
    assert has_unquoted_shell_operator(lf_valid_cmd, windows=False) is False
    st_crlf, _ = assess_hook_startability(
        crlf_valid_cmd,
        windows=False,
        env=py_env,
        require_current_python=True,
        expected_event="PreToolUse",
    )
    assert st_crlf == "indeterminate", st_crlf
    st_lf, _ = assess_hook_startability(
        lf_valid_cmd,
        windows=False,
        env=py_env,
        require_current_python=True,
        expected_event="PreToolUse",
    )
    assert st_lf == "verified", st_lf

    b2_crlf_dir = tmp_path / "r20_b2_crlf"
    b2_crlf_dir.mkdir()
    (b2_crlf_dir / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": crlf_valid_cmd}]}]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    reused_crlf = _existing_valid_global_tokenpak_hooks(b2_crlf_dir, is_windows=False, env=py_env)
    assert "PreToolUse" not in reused_crlf, reused_crlf

    b2_lf_dir = tmp_path / "r20_b2_lf"
    b2_lf_dir.mkdir()
    (b2_lf_dir / "hooks.json").write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": lf_valid_cmd}]}]}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    reused_lf = _existing_valid_global_tokenpak_hooks(b2_lf_dir, is_windows=False, env=py_env)
    assert "PreToolUse" in reused_lf, reused_lf

    # --- R20-B3: Quoted relative executables without `&` are NOT preserved into commandWindows ---
    posix_bash_cmds = {
        ev: f"bash /opt/tokenpak/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": cmd}]}]
            for ev, cmd in posix_bash_cmds.items()
        }
    }
    host_win_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": codex_hook_command(ev, windows=True)}]}]
            for ev in ("PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop")
        }
    }

    quoted_rel_single = (
        "'./My Venv/Scripts/python' -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    quoted_rel_double = (
        '"./My Venv/Scripts/python" -m tokenpak.companion.codex.hook_runner PreToolUse'
    )
    ps_amp_rel = "& './My Venv/Scripts/python' -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert (
        handler_other_platform_command(
            {"type": "command", "command": quoted_rel_single},
            is_windows=False,
            canon_ev="PreToolUse",
        )
        == ""
    )
    assert (
        handler_other_platform_command(
            {"type": "command", "command": quoted_rel_double},
            is_windows=False,
            canon_ev="PreToolUse",
        )
        == ""
    )
    assert (
        handler_other_platform_command(
            {"type": "command", "command": ps_amp_rel},
            is_windows=False,
            canon_ev="PreToolUse",
        )
        == ps_amp_rel
    )
    valid_win_sib = codex_hook_command("PreToolUse", windows=True)
    valid_posix_cur = f"{posix_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    # (a) Standalone quoted relative executable -> POSIX full merge does NOT copy it to commandWindows:
    doc_b3_solo = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": quoted_rel_single,
                            "onFailure": "block",
                        }
                    ]
                }
            ]
        }
    }
    # (b) Blocking quoted relative handler + verified POSIX handler + valid Windows sibling ->
    #     POSIX full merge disables the non-selected slot cleanly (0 Windows blocking diagnostics!):
    doc_b3_sib = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": quoted_rel_single,
                            "onFailure": "block",
                        },
                        {
                            "type": "command",
                            "command": valid_posix_cur,
                            "commandWindows": " ",
                        },
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_sib,
                        },
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        m_b3_solo = codex_hooks._merge_hooks(doc_b3_solo, posix_bash_doc, only_broken=False)
        h0_solo = m_b3_solo["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_solo.get("commandWindows") != quoted_rel_single, m_b3_solo

        m_b3_sib = codex_hooks._merge_hooks(doc_b3_sib, posix_bash_doc, only_broken=False)
        for h_item in m_b3_sib["hooks"]["PreToolUse"][0]["hooks"]:
            assert h_item.get("commandWindows") != quoted_rel_single, m_b3_sib
        rep_win, blk_win = classify_event_tokenpak_faults(
            "PreToolUse",
            m_b3_sib["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
            cwd=tmp_path,
        )
        assert rep_win == [] and blk_win == [], (rep_win, blk_win, m_b3_sib)

    # POSIX surgical repair on quoted relative executable also refuses to preserve it into commandWindows:
    b3_rep_dir = tmp_path / "r20_b3_repair"
    b3_rep_dir.mkdir()
    b3_hp = b3_rep_dir / "hooks.json"
    b3_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": quoted_rel_single}]}]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    b3_txt, b3_n, b3_err = build_repaired_hooks_json(
        b3_hp, windows=False, env=py_env, cwd=b3_rep_dir
    )
    assert b3_err is None and b3_n == 1 and b3_txt is not None
    b3_rep_h = json.loads(b3_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert "commandWindows" not in b3_rep_h, b3_rep_h

    # --- R20-N4: Unquoted ~/AppData/... and /Users/... ARE preserved into commandWindows ---
    tilde_win_cmd = (
        "~/AppData/Local/Programs/Python/Python312/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    users_win_cmd = (
        "/Users/example/AppData/Local/Programs/Python/Python312/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    unix_fhs_cmd = "/opt/deleted-venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert (
        handler_other_platform_command(
            {"type": "command", "command": tilde_win_cmd}, is_windows=False, canon_ev="PreToolUse"
        )
        == tilde_win_cmd
    )
    assert (
        handler_other_platform_command(
            {"type": "command", "command": users_win_cmd}, is_windows=False, canon_ev="PreToolUse"
        )
        == users_win_cmd
    )
    assert (
        handler_other_platform_command(
            {"type": "command", "command": unix_fhs_cmd}, is_windows=False, canon_ev="PreToolUse"
        )
        == ""
    )
    # Windows startability on ~/AppData/... with cwd is `indeterminate` (NOT false `fault`):
    st_tilde_win, _ = assess_hook_startability(
        tilde_win_cmd, windows=True, env=py_env, cwd=tmp_path, expected_event="PreToolUse"
    )
    assert st_tilde_win == "indeterminate", st_tilde_win

    for n4_label, win_cand in (("tilde", tilde_win_cmd), ("users", users_win_cmd)):
        doc_n4 = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": win_cand}]}]}}
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            m_n4 = codex_hooks._merge_hooks(doc_n4, posix_bash_doc, only_broken=False)
            h_n4 = m_n4["hooks"]["PreToolUse"][0]["hooks"][0]
            assert h_n4["command"] == posix_bash_cmds["PreToolUse"], (n4_label, h_n4)
            assert h_n4.get("commandWindows") == win_cand, (n4_label, h_n4)

    # --- R20-B4: POSIX unquoted IFS word splitting vs double-quoted value expansion ---
    unq_split_cmd = (
        f"{py_name} -X pycache_prefix=$CACHE -X int_max_str_digits=100 "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    dq_val_cmd = (
        f'{py_name} -X "pycache_prefix=$HOME/cache" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    fatal_first_cmd = (
        f"{py_name} -X int_max_str_digits=100 -X pycache_prefix=$CACHE "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_unq_cache_cmd = (
        f"{ps_cur_py} -X pycache_prefix=$env:CACHE -X int_max_str_digits=100 "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            unq_split_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            dq_val_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            fatal_first_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            ps_unq_cache_cmd, windows=True, env=py_env, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    b4_dir = tmp_path / "r20_b4_repair"
    b4_dir.mkdir()
    for b4_name, is_win, cmd, exp_rep in (
        ("posix_unq", False, unq_split_cmd, 0),
        ("posix_dq", False, dq_val_cmd, 1),
        ("posix_fatal_first", False, fatal_first_cmd, 1),
        ("ps_unq", True, ps_unq_cache_cmd, 1),
    ):
        hp = b4_dir / f"{b4_name}.json"
        hp.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n_r, err_r = build_repaired_hooks_json(hp, windows=is_win, env=py_env)
        assert err_r is None and n_r == exp_rep, (b4_name, n_r, err_r)

    # --- R20-N1: Three identical trailing candidates on a mixed event -> 1 opposite-platform exec ---
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    broken_posix_py = (
        "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_win_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    mixed_win_grp = {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": "my-team-audit.sh --strict",
                "commandWindows": stale_win_bash,
            }
        ],
    }
    mixed_posix_grp = {
        "matcher": "Bash",
        "hooks": [
            {
                "type": "command",
                "command": broken_posix_py,
                "commandWindows": r"C:\tools\team-hook.cmd",
            }
        ],
    }
    for win_case, h_dup in (
        ("win_implicit", {"type": "command", "command": posix_bash_cmds["PreToolUse"]}),
        (
            "win_explicit",
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
        ),
    ):
        doc_n1w3 = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [dict(h_dup), dict(h_dup), dict(h_dup)]},
                    mixed_win_grp,
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _WinOS())
            for only_broken in (True, False):
                m_w3 = codex_hooks._merge_hooks(doc_n1w3, host_win_doc, only_broken=only_broken)
                eff_posix = _effective_cmds([m_w3["hooks"]["PreToolUse"][0]], is_win=False)
                eff_win = _effective_cmds([m_w3["hooks"]["PreToolUse"][0]], is_win=True)
                assert eff_posix == [posix_bash_cmds["PreToolUse"]], (
                    win_case,
                    only_broken,
                    m_w3,
                )
                assert len(eff_win) == 1, (win_case, only_broken, eff_win, m_w3)

    for posix_case, h_dup in (
        ("posix_implicit", {"type": "command", "command": ps_win_cmd}),
        (
            "posix_explicit",
            {"type": "command", "command": broken_posix_py, "commandWindows": ps_win_cmd},
        ),
    ):
        doc_n1p3 = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [dict(h_dup), dict(h_dup), dict(h_dup)]},
                    mixed_posix_grp,
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", _PosixOS())
            for only_broken in (True, False):
                m_p3 = codex_hooks._merge_hooks(doc_n1p3, posix_bash_doc, only_broken=only_broken)
                eff_win = _effective_cmds([m_p3["hooks"]["PreToolUse"][0]], is_win=True)
                eff_posix = _effective_cmds([m_p3["hooks"]["PreToolUse"][0]], is_win=False)
                assert eff_win == [ps_win_cmd], (posix_case, only_broken, m_p3)
                assert len(eff_posix) == 1, (posix_case, only_broken, eff_posix, m_p3)

    # --- R20-N2: Unmanaged sync slot before User NOT disabled by async or disjoint-matcher sibling ---
    user_hook = {"type": "command", "command": "my-team-hook --strict"}
    valid_win_unm = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_unm = f"{posix_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    for os_label, sim_os, faulty_sync, valid_cmd, new_doc in (
        (
            "win",
            _WinOS(),
            {"type": "command", "command": stale_win_bash},
            valid_win_unm,
            host_win_doc,
        ),
        (
            "posix",
            _PosixOS(),
            {"type": "command", "command": broken_posix_py},
            valid_posix_unm,
            posix_bash_doc,
        ),
    ):
        # (a) Retained async handler in same group
        doc_n2_async = {
            "hooks": {
                "PermissionRequest": [
                    {
                        "hooks": [
                            dict(faulty_sync),
                            dict(user_hook),
                            {"type": "command", "command": valid_cmd, "async": True},
                        ]
                    }
                ]
            }
        }
        # (b) Retained sync handler in a disjoint matcher group
        doc_n2_disjoint = {
            "hooks": {
                "PermissionRequest": [
                    {"matcher": "^apply_patch$", "hooks": [dict(faulty_sync), dict(user_hook)]},
                    {
                        "matcher": "^shell_command$",
                        "hooks": [{"type": "command", "command": valid_cmd}],
                    },
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", sim_os)
            for only_broken in (True, False):
                m_a = codex_hooks._merge_hooks(doc_n2_async, new_doc, only_broken=only_broken)
                assert m_a["hooks"]["PermissionRequest"][0]["hooks"][0] == faulty_sync, (
                    os_label,
                    "async",
                    only_broken,
                    m_a,
                )
                assert m_a["hooks"]["PermissionRequest"][0]["hooks"][1] == user_hook
                m_d = codex_hooks._merge_hooks(doc_n2_disjoint, new_doc, only_broken=only_broken)
                assert m_d["hooks"]["PermissionRequest"][0]["hooks"] == [
                    faulty_sync,
                    user_hook,
                ], (os_label, "disjoint", only_broken, m_d)

    # --- R20-N3: Unmatched `[` stays literal `fault`; matched `[a-z]` stays `indeterminate` ---
    valid_posix_sib = f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    for bad_br in ("[", "[]", "[!]", "[^]"):
        br_cmd = (
            f"{py_name} -X int_max_str_digits={bad_br} "
            "-m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        st_b, _ = assess_hook_startability(
            br_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st_b == "fault", (bad_br, st_b)
        rep_b, blk_b = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": br_cmd, "onFailure": "block"},
                        {"type": "command", "command": valid_posix_sib},
                    ]
                }
            ],
            is_windows=False,
            env=py_env,
        )
        assert rep_b == [] and len(blk_b) == 1, (bad_br, rep_b, blk_b)
    # Surgical repair proposes 1 repair for `-X int_max_str_digits=[`:
    n3_dir = tmp_path / "r20_n3_bracket"
    n3_dir.mkdir()
    n3_hp = n3_dir / "hooks.json"
    n3_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        f"{py_name} -X int_max_str_digits=[ "
                                        "-m tokenpak.companion.codex.hook_runner PreToolUse"
                                    ),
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
    _, n3_n, n3_err = build_repaired_hooks_json(n3_hp, windows=False, env=py_env)
    assert n3_err is None and n3_n == 1, (n3_n, n3_err)

    # Matched bracket expressions stay `indeterminate` (0 repairs):
    for good_br_cmd in (
        "/opt/venvs/[a-z]/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse",
        f"{py_name} -X int_max_str_digits=[0-9] -m tokenpak.companion.codex.hook_runner PreToolUse",
    ):
        st_g, _ = assess_hook_startability(
            good_br_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st_g == "indeterminate", (good_br_cmd, st_g)


def test_dr2_r21_b1_b2_b3_b4_b5_n1_n2_ps_apos_non_split_repeat_backtick_tilde_unmanaged_and_linear_bracket(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 21 regression suite:
    - R21-B1: Unmatched unquoted PowerShell apostrophes (e.g. `/Users/O’Neil/...` and
      `/Users/O'Neil/...`) fail `_has_valid_windows_powershell_syntax()`, are NOT copied into
      `commandWindows` during POSIX full merge or POSIX surgical repair, and leave 0 Windows
      blocking diagnostics alongside a verified Windows sibling.
    - R21-B2: Predictable non-splitting numeric POSIX special parameters (`$$`, `$?`, `$#`,
      `$!` and braced `${$}` etc.) do NOT suppress independently fatal `-X int_max_str_digits=100`
      (`fault`, 1 repair, 1 blocking diagnostic), while arbitrary splitting `$CACHE` stays
      `indeterminate` (0 repairs).
    - R21-B3: Repeated expanding `-X int_max_str_digits` options (both separated
      `-X int_max_str_digits=640 -X int_max_str_digits=$LIMIT` and attached
      `-Xint_max_str_digits=$LIMIT`) return `indeterminate` (NEVER `verified`, NEVER eligible
      for global reuse), while literal repeats (`640` then `100`) still verify cleanly.
    - R21-B4: PowerShell double-quoted backtick escapes (``-X "`$dev$env:SUFFIX"``) decode
      literal `$` without recording `first_expansion_pos` on the escape, so the fixed `"$dev"`
      prefix cannot supply `int_max_str_digits` and a subsequent `-X int_max_str_digits=100`
      stays `fault` (1 repair, 1 blocking diagnostic), while ``-X "`int_max_str_digits=640"``
      and ``-X "`u{69}nt_max_$env:SUFFIX"`` stay `indeterminate`.
    - R21-B5: Quoted PowerShell home-relative executables invoked through `&`
      (`& '~/AppData/...'`, `& "~/AppData/..."`, `& '~\AppData\...'`, `& "~\AppData\..."`)
      classify as `indeterminate` (NOT `fault`, 0 surgical repairs when `cwd` is supplied),
      while bare `'~/AppData/...'` without `&` still faults.
    - R21-N1: Non-redundant unmanaged slots before User (`PermissionRequest` with
      `[faulted_sync, User, identical_faulted_sync, verified_async]`) register their
      opposite-platform coverage in Phase 1 so trailing duplicates deduplicate cleanly
      (strictly 1 opposite-platform execution across both platforms and both merge modes).
    - R21-N2: POSIX bracket glob analysis runs in strictly O(N) linear time: 4,096 unmatched
      `[` characters complete full `assess_hook_startability()` in < 200 ms with `fault`.
    """
    import time

    from tokenpak._codex_hook_cmd import (
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        handler_other_platform_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        _existing_valid_global_tokenpak_hooks,
        build_repaired_hooks_json,
        codex_hook_command,
    )

    class _WinOS:
        name = "nt"

    class _PosixOS:
        name = "posix"

    def _effective_cmds(groups: list[dict], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                if isinstance(h, dict):
                    _, cmd = select_codex_effective_command(h, is_windows=is_win)
                    if cmd:
                        out.append(cmd)
        return out

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{cur_py}'"
    posix_cur_py = cur_py.as_posix()

    posix_bash_cmds = {
        ev: f"bash /opt/tokenpak/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": cmd}]}]
            for ev, cmd in posix_bash_cmds.items()
        }
    }
    host_win_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": codex_hook_command(ev, windows=True)}]}]
            for ev in ("PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop")
        }
    }

    # --- R21-B1: Unmatched unquoted PowerShell apostrophes rejected from commandWindows ---
    apos_curly_cmd = (
        "/Users/O\u2019Neil/AppData/Local/Programs/Python/Python310/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    apos_ascii_cmd = (
        "/Users/O'Neil/AppData/Local/Programs/Python/Python310/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    apos_valid_ps_cmd = (
        "& '/Users/O\u2019\u2019Neil/AppData/Local/Programs/Python/Python310/python' "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for bad_apos in (apos_curly_cmd, apos_ascii_cmd):
        assert (
            handler_other_platform_command(
                {"type": "command", "command": bad_apos},
                is_windows=False,
                canon_ev="PreToolUse",
            )
            == ""
        ), bad_apos
    assert (
        handler_other_platform_command(
            {"type": "command", "command": apos_valid_ps_cmd},
            is_windows=False,
            canon_ev="PreToolUse",
        )
        == apos_valid_ps_cmd
    )

    valid_win_sib = codex_hook_command("PreToolUse", windows=True)
    valid_posix_cur = f"{posix_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    doc_b1 = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": apos_curly_cmd,
                            "onFailure": "block",
                        },
                        {
                            "type": "command",
                            "command": valid_posix_cur,
                            "commandWindows": " ",
                        },
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_sib,
                        },
                    ]
                }
            ]
        }
    }
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _PosixOS())
        m_b1 = codex_hooks._merge_hooks(doc_b1, posix_bash_doc, only_broken=False)
        for h_item in m_b1["hooks"]["PreToolUse"][0]["hooks"]:
            assert h_item.get("commandWindows") != apos_curly_cmd, m_b1
        rep_w1, blk_w1 = classify_event_tokenpak_faults(
            "PreToolUse",
            m_b1["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
            cwd=tmp_path,
        )
        assert rep_w1 == [] and blk_w1 == [], (rep_w1, blk_w1, m_b1)

    b1_rep_dir = tmp_path / "r21_b1_repair"
    b1_rep_dir.mkdir()
    b1_hp = b1_rep_dir / "hooks.json"
    b1_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": apos_curly_cmd}]}]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    b1_txt, b1_n, b1_err = build_repaired_hooks_json(
        b1_hp, windows=False, env=py_env, cwd=b1_rep_dir
    )
    assert b1_err is None and b1_n == 1 and b1_txt is not None
    b1_rep_h = json.loads(b1_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert "commandWindows" not in b1_rep_h, b1_rep_h

    # --- R21-B2: Non-splitting numeric POSIX expansions (`$$`, `$?`, `$#`, `$!`) stay `fault` ---
    valid_posix_sib = f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    for sym_name, sym in (
        ("pid", "$$"),
        ("status", "$?"),
        ("argc", "$#"),
        ("bgpid", "$!"),
        ("braced_pid", "${$}"),
        ("braced_status", "${?}"),
    ):
        cmd_ns = (
            f"{py_name} -X pycache_prefix=/tmp/cache-{sym} -X int_max_str_digits=100 "
            "-m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        st_ns, _ = assess_hook_startability(
            cmd_ns, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st_ns == "fault", (sym_name, st_ns)
        rep_ns, blk_ns = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": cmd_ns, "onFailure": "block"},
                        {"type": "command", "command": valid_posix_sib},
                    ]
                }
            ],
            is_windows=False,
            env=py_env,
        )
        assert rep_ns == [] and len(blk_ns) == 1, (sym_name, rep_ns, blk_ns)
    b2_dir = tmp_path / "r21_b2_pid"
    b2_dir.mkdir()
    b2_hp = b2_dir / "hooks.json"
    b2_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": (
                                        f"{py_name} -X pycache_prefix=/tmp/cache-$$ "
                                        "-X int_max_str_digits=100 "
                                        "-m tokenpak.companion.codex.hook_runner PreToolUse"
                                    ),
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
    _, b2_n, b2_err = build_repaired_hooks_json(b2_hp, windows=False, env=py_env)
    assert b2_err is None and b2_n == 1, (b2_n, b2_err)
    # Arbitrary splitting `$CACHE` (or `$$` concatenated with `$CACHE`) stays `indeterminate`:
    for split_cmd in (
        f"{py_name} -X pycache_prefix=$CACHE -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        f"{py_name} -X pycache_prefix=/tmp/cache-$$-$CACHE -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
    ):
        assert (
            assess_hook_startability(
                split_cmd, windows=False, env=py_env, expected_event="PreToolUse"
            )[0]
            == "indeterminate"
        ), split_cmd

    # --- R21-B3: Repeated expanding `-X int_max_str_digits` NEVER qualifies as `verified` / reuse ---
    for r_label, rep_exp_cmd in (
        (
            "separated",
            f"{posix_cur_py} -X int_max_str_digits=640 -X int_max_str_digits=$LIMIT "
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "attached",
            f"{posix_cur_py} -X int_max_str_digits=640 -Xint_max_str_digits=$LIMIT "
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "double_quoted_repeat",
            f'{posix_cur_py} -X int_max_str_digits=640 -X "int_max_str_digits=$LIMIT" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        st_re, _ = assess_hook_startability(
            rep_exp_cmd,
            windows=False,
            env=py_env,
            require_current_python=True,
            expected_event="PreToolUse",
        )
        assert st_re == "indeterminate", (r_label, st_re)
        r3_dir = tmp_path / f"r21_b3_{r_label}"
        r3_dir.mkdir()
        (r3_dir / "hooks.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [{"hooks": [{"type": "command", "command": rep_exp_cmd}]}]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        reused_r3 = _existing_valid_global_tokenpak_hooks(r3_dir, is_windows=False, env=py_env)
        assert "PreToolUse" not in reused_r3, (r_label, reused_r3)
    # Literal repeat (`640` then `100`, no expansion) still verifies cleanly:
    lit_rep_cmd = (
        f"{posix_cur_py} -X int_max_str_digits=640 -X int_max_str_digits=100 "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            lit_rep_cmd,
            windows=False,
            env=py_env,
            require_current_python=True,
            expected_event="PreToolUse",
        )[0]
        == "verified"
    )
    # Fatal first + expanding repeat stays `fault`:
    fatal_then_exp = (
        f"{posix_cur_py} -X int_max_str_digits=100 -X int_max_str_digits=$LIMIT "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            fatal_then_exp, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "fault"
    )

    # --- R21-B4: PowerShell escaped `` `$ `` is literal `$`, not a variable prefix ---
    ps_bt_dollar_cmd = (
        f'{ps_cur_py} -X "`$dev$env:SUFFIX" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_bt_only_cmd = (
        f'{ps_cur_py} -X "`$dev" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    ps_bt_unicode_dev_cmd = (
        f'{ps_cur_py} -X "dev`u{{69}}" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    valid_ps_sib = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    for bt_lbl, bt_cmd in (
        ("bt_dollar_env", ps_bt_dollar_cmd),
        ("bt_dollar_only", ps_bt_only_cmd),
        ("bt_unicode_after_dev", ps_bt_unicode_dev_cmd),
    ):
        st_bt, _ = assess_hook_startability(
            bt_cmd, windows=True, env=py_env, expected_event="PreToolUse"
        )
        assert st_bt == "fault", (bt_lbl, st_bt)
        rep_bt, blk_bt = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": bt_cmd, "onFailure": "block"},
                        {"type": "command", "command": valid_ps_sib},
                    ]
                }
            ],
            is_windows=True,
            env=py_env,
        )
        assert rep_bt == [] and len(blk_bt) == 1, (bt_lbl, rep_bt, blk_bt)
    b4_dir = tmp_path / "r21_b4_bt"
    b4_dir.mkdir()
    b4_hp = b4_dir / "hooks.json"
    b4_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [{"hooks": [{"type": "command", "command": ps_bt_dollar_cmd}]}]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _, b4_n, b4_err = build_repaired_hooks_json(b4_hp, windows=True, env=py_env)
    assert b4_err is None and b4_n == 1, (b4_n, b4_err)
    # Backtick-escaped `i` (`` `int_max_str_digits=640 ``) & unicode `` `u{69}... `` stay `indeterminate`:
    for bt_ok_cmd in (
        f'{ps_cur_py} -X "`int_max_str_digits=640" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        f'{ps_cur_py} -X "`u{{69}}nt_max_$env:SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
    ):
        assert (
            assess_hook_startability(
                bt_ok_cmd, windows=True, env=py_env, expected_event="PreToolUse"
            )[0]
            == "indeterminate"
        ), bt_ok_cmd

    # --- R21-B5: Quoted PowerShell home-relative executables invoked via `&` stay `indeterminate` ---
    b5_dir = tmp_path / "r21_b5_tilde"
    b5_dir.mkdir()
    for t_lbl, t_cmd in (
        (
            "sq_fwd",
            "& '~/AppData/Local/Programs/Python/Python310/python' "
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "dq_fwd",
            '& "~/AppData/Local/Programs/Python/Python310/python" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "sq_bs",
            r"& '~\AppData\Local\Programs\Python\Python310\python' "
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "dq_bs",
            r'& "~\AppData\Local\Programs\Python\Python310\python" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        st_t, _ = assess_hook_startability(
            t_cmd, windows=True, env=py_env, cwd=b5_dir, expected_event="PreToolUse"
        )
        assert st_t == "indeterminate", (t_lbl, st_t)
        thp = b5_dir / f"{t_lbl}.json"
        thp.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": t_cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, tn, terr = build_repaired_hooks_json(thp, windows=True, env=py_env, cwd=b5_dir)
        assert terr is None and tn == 0, (t_lbl, tn, terr)
    # Bare quoted `'~/...'` WITHOUT `&` still faults in PowerShell:
    bare_quoted_tilde = (
        "'~/AppData/Local/Programs/Python/Python310/python' "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            bare_quoted_tilde, windows=True, env=py_env, cwd=b5_dir, expected_event="PreToolUse"
        )[0]
        == "fault"
    )

    # --- R21-N1: Non-redundant unmanaged slot before User deduplicates trailing copies ---
    user_hook = {"type": "command", "command": "my-team-hook --strict"}
    ps_win_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    broken_posix_py = (
        "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    valid_win_unm = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_unm = f"{posix_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"

    for n1_label, sim_os, other_is_win, expected_other, faulted_h, valid_async_cmd, new_doc in (
        (
            "win_implicit",
            _WinOS(),
            False,
            posix_bash_cmds["PreToolUse"],
            {"type": "command", "command": posix_bash_cmds["PreToolUse"]},
            valid_win_unm,
            host_win_doc,
        ),
        (
            "win_explicit",
            _WinOS(),
            False,
            posix_bash_cmds["PreToolUse"],
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
            valid_win_unm,
            host_win_doc,
        ),
        (
            "posix_implicit",
            _PosixOS(),
            True,
            ps_win_cmd,
            {"type": "command", "command": ps_win_cmd},
            valid_posix_unm,
            posix_bash_doc,
        ),
        (
            "posix_explicit",
            _PosixOS(),
            True,
            ps_win_cmd,
            {"type": "command", "command": broken_posix_py, "commandWindows": ps_win_cmd},
            valid_posix_unm,
            posix_bash_doc,
        ),
    ):
        doc_n1 = {
            "hooks": {
                "PermissionRequest": [
                    {
                        "hooks": [
                            dict(faulted_h),
                            dict(user_hook),
                            dict(faulted_h),
                            {
                                "type": "command",
                                "command": valid_async_cmd,
                                "async": True,
                            },
                        ]
                    }
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", sim_os)
            for only_broken in (True, False):
                m_n1 = codex_hooks._merge_hooks(doc_n1, new_doc, only_broken=only_broken)
                pr_hooks = m_n1["hooks"]["PermissionRequest"][0]["hooks"]
                assert pr_hooks[0] == faulted_h, (n1_label, only_broken, m_n1)
                assert pr_hooks[1] == user_hook, (n1_label, only_broken, m_n1)
                other_cmds = [
                    c
                    for c in _effective_cmds(
                        m_n1["hooks"]["PermissionRequest"], is_win=other_is_win
                    )
                    if c == expected_other
                ]
                assert other_cmds == [expected_other], (n1_label, only_broken, other_cmds, m_n1)

    # --- R21-N2: O(N) linear-time POSIX bracket glob analysis (4,096 unmatched `[`) ---
    many_brackets_cmd = (
        f"{py_name} -X int_max_str_digits={'[' * 4096} "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    t0 = time.perf_counter()
    st_mb, _ = assess_hook_startability(
        many_brackets_cmd, windows=False, env=py_env, expected_event="PreToolUse"
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert st_mb == "fault", st_mb
    assert elapsed_ms < 200.0, f"Quadratic regression: 4096 unmatched '[' took {elapsed_ms:.1f} ms"


def test_dr2_r22_b1_b2_b3_n1_surgical_win_optout_numeric_posix_ps_backtick_and_unmanaged_dedupe(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 22 regression suite:
    - R22-B1: POSIX surgical repair on a blocking `/Users/O’Neil/...` handler alongside a
      verified Windows-only sibling explicitly disables Windows fallback (`"commandWindows": " "`)
      when the generated POSIX replacement (e.g. `'/opt/My Venv/bin/python3' ...`) is
      Windows-incompatible, leaving 0 Windows blocking diagnostics via
      `classify_event_tokenpak_faults(..., is_windows=True)` (and symmetric Windows surgical
      repair alongside a POSIX-only sibling leaves 0 POSIX blocking diagnostics).
    - R22-B2: Always-nonempty numeric POSIX special expansions (`$$`, `$?`, `$#`, `${$}`,
      `${?}`, `${#}`, unquoted and double-quoted) cannot supply `int_max_str_digits`, so
      `-X $$ -X int_max_str_digits=100` and `-X int_max_${#} -X int_max_str_digits=100`
      return `fault` with 1 surgical repair and 1 blocking diagnostic (while `$!` which may
      expand empty stays conservative inside `int_max_$!str_digits=640`).
    - R22-B3: Statically decoded PowerShell double-quoted backtick escapes are NOT runtime
      expansions during option classification: ``"-`X" dev -X int_max_str_digits=100``,
      ``-X "int_max_str_digits=`t100"``, ``-X "`int_max_str_digits=100"``, and
      ``-X "`u{69}nt_max_str_digits=100"`` ALL classify as `fault` with 1 surgical repair,
      1 blocking diagnostic, and are rejected from opposite-platform preservation (while
      R7-B2 backtick path safety remains `indeterminate`).
    - R22-N1: Phase 1c on unmanaged events (`PermissionRequest`) deduplicates ONLY the
      redundant opposite-platform override when slot 0 before User has an uncovered unique
      current-platform command alongside a dedicated opposite-platform or mixed-ownership
      sibling — preserving slot 0's unique current-platform command, User's index 1, and
      strictly 1 opposite-platform execution across both platforms and both merge modes.
    """
    from tokenpak._codex_hook_cmd import (
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        handler_other_platform_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
    )

    class _WinOS:
        name = "nt"

    class _PosixOS:
        name = "posix"

    def _effective_cmds(groups: list[dict], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                if isinstance(h, dict):
                    _, cmd = select_codex_effective_command(h, is_windows=is_win)
                    if cmd:
                        out.append(cmd)
        return out

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{_use_windows_python(tmp_path, monkeypatch)}'"
    posix_cur_py = cur_py.as_posix()

    posix_bash_cmds = {
        ev: f"bash /opt/tokenpak/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": cmd}]}]
            for ev, cmd in posix_bash_cmds.items()
        }
    }
    host_win_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": codex_hook_command(ev, windows=True)}]}]
            for ev in ("PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop")
        }
    }

    # --- R22-B1: POSIX surgical repair disables Windows fallback when Windows sibling exists ---
    apos_curly_cmd = (
        "/Users/O\u2019Neil/AppData/Local/Programs/Python/Python310/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    valid_win_sib = codex_hook_command("PreToolUse", windows=True)
    b1_dir = tmp_path / "r22_b1_posix_repair"
    b1_dir.mkdir()
    b1_hp = b1_dir / "hooks.json"
    b1_doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": apos_curly_cmd,
                            "onFailure": "block",
                        },
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_sib,
                        },
                    ]
                }
            ]
        }
    }
    b1_hp.write_text(json.dumps(b1_doc, indent=2) + "\n", encoding="utf-8")
    fake_posix_space_cmd = (
        "'/opt/My Venv/bin/python3' -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: (
                fake_posix_space_cmd if windows is False else valid_win_sib
            ),
        )
        b1_txt, b1_n, b1_err = build_repaired_hooks_json(
            b1_hp, windows=False, env=py_env, cwd=b1_dir
        )
    assert b1_err is None and b1_n == 1 and b1_txt is not None
    b1_repaired = json.loads(b1_txt)
    h0_b1 = b1_repaired["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b1["command"] == fake_posix_space_cmd
    assert h0_b1.get("commandWindows") == " ", h0_b1
    rep_w, blk_w = classify_event_tokenpak_faults(
        "PreToolUse",
        b1_repaired["hooks"]["PreToolUse"],
        is_windows=True,
        env=py_env,
        cwd=b1_dir,
    )
    assert rep_w == [] and blk_w == [], (rep_w, blk_w, b1_repaired)

    # Symmetric Windows surgical repair with verified POSIX sibling leaves 0 POSIX blocking faults:
    b1_win_dir = tmp_path / "r22_b1_win_repair"
    b1_win_dir.mkdir()
    b1_win_hp = b1_win_dir / "hooks.json"
    b1_posix_bin = b1_win_dir / "posix_bin"
    b1_posix_bin.mkdir()
    (b1_posix_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(b1_posix_bin / "python3", 0o755)
    b1_posix_env = {"PATH": str(b1_posix_bin)}
    valid_posix_sib = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b1_win_doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": r"C:\missing\venv\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                            "onFailure": "block",
                        },
                        {
                            "type": "command",
                            "command": valid_posix_sib,
                            "commandWindows": " ",
                        },
                    ]
                }
            ]
        }
    }
    b1_win_hp.write_text(json.dumps(b1_win_doc, indent=2) + "\n", encoding="utf-8")
    b1w_txt, b1w_n, b1w_err = build_repaired_hooks_json(
        b1_win_hp, windows=True, env=py_env, cwd=b1_win_dir
    )
    assert b1w_err is None and b1w_n == 1 and b1w_txt is not None
    b1w_repaired = json.loads(b1w_txt)
    h0_b1w = b1w_repaired["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b1w["command"] == "" and h0_b1w.get("commandWindows") == valid_win_sib, h0_b1w
    rep_p, blk_p = classify_event_tokenpak_faults(
        "PreToolUse",
        b1w_repaired["hooks"]["PreToolUse"],
        is_windows=False,
        env=b1_posix_env,
        cwd=b1_win_dir,
    )
    assert rep_p == [] and blk_p == [], (rep_p, blk_p, b1w_repaired)

    # --- R22-B2: Always-nonempty numeric POSIX expansions cannot supply `int_max_str_digits` ---
    valid_posix_name_sib = f"{py_name} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b2_dir = tmp_path / "r22_b2_numeric"
    b2_dir.mkdir()
    for b2_lbl, b2_cmd in (
        (
            "pid_only",
            f"{py_name} -X $$ -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "pid_double_quoted",
            f'{py_name} -X "$$" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "prefix_plus_braced_argc",
            f"{py_name} -X int_max_${{#}} -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "prefix_plus_braced_argc_dq",
            f'{py_name} -X "int_max_${{#}}" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
        (
            "prefix_plus_status",
            f"{py_name} -X int_max_$? -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "digit_before_dq_suffix",
            f'{py_name} -X "int_max_${{#}}$SUFFIX" -X int_max_str_digits=100 -m tokenpak.companion.codex.hook_runner PreToolUse',
        ),
    ):
        st2, _ = assess_hook_startability(
            b2_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )
        assert st2 == "fault", (b2_lbl, st2)
        hp2 = b2_dir / f"{b2_lbl}.json"
        hp2.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": b2_cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n2, err2 = build_repaired_hooks_json(hp2, windows=False, env=py_env)
        assert err2 is None and n2 == 1, (b2_lbl, n2, err2)
        rep2, blk2 = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": b2_cmd, "onFailure": "block"},
                        {"type": "command", "command": valid_posix_name_sib},
                    ]
                }
            ],
            is_windows=False,
            env=py_env,
        )
        assert rep2 == [] and len(blk2) == 1, (b2_lbl, rep2, blk2)
    # `$!` CAN expand to empty string when no bg job exists -> conservative `indeterminate`:
    bg_empty_cmd = (
        f'{py_name} -X "int_max_$!str_digits=640" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            bg_empty_cmd, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )

    # --- R22-B3: Statically decoded PowerShell double-quoted backtick escapes stay `fault` ---
    valid_ps_sib = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b3_dir = tmp_path / "r22_b3_ps_bt"
    b3_dir.mkdir()
    for b3_lbl, b3_cmd in (
        (
            "escaped_flag_X",
            f'{ps_cur_py} "-`X" dev -X int_max_str_digits=100 '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "escaped_tab_100",
            f'{ps_cur_py} -X "int_max_str_digits=`t100" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "escaped_leading_i_100",
            f'{ps_cur_py} -X "`int_max_str_digits=100" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "escaped_unicode_i_100",
            f'{ps_cur_py} -X "`u{{69}}nt_max_str_digits=100" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        st3, _ = assess_hook_startability(
            b3_cmd, windows=True, env=py_env, expected_event="PreToolUse"
        )
        assert st3 == "fault", (b3_lbl, st3)
        assert (
            handler_other_platform_command(
                {"type": "command", "command": b3_cmd},
                is_windows=False,
                canon_ev="PreToolUse",
            )
            == ""
        ), b3_lbl
        hp3 = b3_dir / f"{b3_lbl}.json"
        hp3.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": b3_cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n3, err3 = build_repaired_hooks_json(hp3, windows=True, env=py_env)
        assert err3 is None and n3 == 1, (b3_lbl, n3, err3)
        rep3, blk3 = classify_event_tokenpak_faults(
            "PreToolUse",
            [
                {
                    "hooks": [
                        {"type": "command", "command": b3_cmd, "onFailure": "block"},
                        {"type": "command", "command": valid_ps_sib},
                    ]
                }
            ],
            is_windows=True,
            env=py_env,
        )
        assert rep3 == [] and len(blk3) == 1, (b3_lbl, rep3, blk3)
    # Valid backtick-escaped option (`640`) stays `indeterminate` (never `verified`, 0 repairs):
    valid_bt_640 = (
        f'{ps_cur_py} -X "`int_max_str_digits=640" -X int_max_str_digits=100 '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            valid_bt_640, windows=True, env=py_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )

    # --- R22-N1: Phase 1c preserves unique current-platform command while deduping other side ---
    user_hook = {"type": "command", "command": "my-team-hook --strict"}
    ps_win_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    broken_posix_py = (
        "/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    n1_cases = (
        (
            "win_dedicated_other",
            _WinOS(),
            True,
            stale_win_bash,
            posix_bash_cmds["PreToolUse"],
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": " ",
            },
            host_win_doc,
        ),
        (
            "win_mixed_sibling",
            _WinOS(),
            True,
            stale_win_bash,
            posix_bash_cmds["PreToolUse"],
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": r"C:\tools\team-hook.cmd",
            },
            host_win_doc,
        ),
        (
            "posix_dedicated_other",
            _PosixOS(),
            False,
            broken_posix_py,
            ps_win_cmd,
            {
                "type": "command",
                "command": broken_posix_py,
                "commandWindows": ps_win_cmd,
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": ps_win_cmd,
            },
            posix_bash_doc,
        ),
        (
            "posix_mixed_sibling",
            _PosixOS(),
            False,
            broken_posix_py,
            ps_win_cmd,
            {
                "type": "command",
                "command": broken_posix_py,
                "commandWindows": ps_win_cmd,
            },
            {
                "type": "command",
                "command": "my-team-audit.sh --strict",
                "commandWindows": ps_win_cmd,
            },
            posix_bash_doc,
        ),
    )
    for case_lbl, sim_os, sim_is_win, exp_curr, exp_other, slot0, slot2, new_doc in n1_cases:
        doc_n1 = {
            "hooks": {"PermissionRequest": [{"hooks": [dict(slot0), dict(user_hook), dict(slot2)]}]}
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", sim_os)
            for only_broken in (True, False):
                m_n1 = codex_hooks._merge_hooks(doc_n1, new_doc, only_broken=only_broken)
                pr_hooks = m_n1["hooks"]["PermissionRequest"][0]["hooks"]
                assert len(pr_hooks) == 3, (case_lbl, only_broken, m_n1)
                assert pr_hooks[1] == user_hook, (case_lbl, only_broken, m_n1)
                assert pr_hooks[2] == slot2, (case_lbl, only_broken, m_n1)
                # Slot 0 preserves its unique current-platform command and disables opposite side:
                _, s0_curr = select_codex_effective_command(pr_hooks[0], is_windows=sim_is_win)
                _, s0_other = select_codex_effective_command(pr_hooks[0], is_windows=not sim_is_win)
                assert s0_curr == exp_curr, (case_lbl, only_broken, pr_hooks[0])
                assert s0_other == "", (case_lbl, only_broken, pr_hooks[0])
                # Strictly 1 opposite-platform execution across the group:
                eff_other = [
                    c
                    for c in _effective_cmds(
                        m_n1["hooks"]["PermissionRequest"], is_win=not sim_is_win
                    )
                    if c == exp_other
                ]
                assert eff_other == [exp_other], (case_lbl, only_broken, eff_other, m_n1)


def test_dr2_r23_b1_b2_b3_n1_n2_tpk_sibling_ownership_backtick_script_macos_optout_unmanaged_blocking_and_linear_u(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 23 regression suite:
    - R23-B1: Surgical repair's cross-platform sibling opt-out requires positive TokenPak
      ownership AND matching canonical event coverage. An unrelated user hook
      (`{"command": "team-hook", "commandWindows": "team-hook.cmd"}`) MUST NOT cause POSIX
      surgical repair to insert `"commandWindows": " "`, and subsequent Windows surgical
      repair (1 repair) and Windows full merge (1 active TokenPak Windows command) both
      succeed cleanly (and symmetrically for Windows surgical repair with a user hook).
    - R23-B2: Script-existence checks in `hook_command_fault()` apply strictly to actual
      script file arguments (never `-X` option values like
      `python -X "pycache_prefix=./cache/`$test.py" -m tokenpak.companion.codex.hook_runner PreToolUse`)
      and preserve `has_ps_backtick` during path checks — yielding `indeterminate`, 0
      surgical repairs, and 0 blocking diagnostics alongside a verified sibling.
    - R23-B3: POSIX surgical repair opts out Windows fallback (`"commandWindows": " "`)
      for ANY POSIX replacement when a verified TokenPak Windows sibling already covers the
      event+matcher+sync mode, including macOS paths (`/Users/alex/.venv/bin/python3` and
      `/Library/Frameworks/Python.framework/Versions/3.12/bin/python3`), leaving 0 Windows
      blocking diagnostics via `classify_event_tokenpak_faults(..., is_windows=True)`.
    - R23-N1: Phase 1c on unmanaged events (`PermissionRequest`) seeds
      `unmanaged_preserved_current_keys` from ALL already-retained handlers (including
      Phase 1a blocking faults), so `[faulted dual-platform, User, identical blocking]`
      leaves strictly 1 current-platform command and 1 opposite-platform command while
      preserving User's index 1 across both platforms and both merge modes.
    - R23-N2: PowerShell `` `u{ `` closing-brace scanning is bounded to max 6 hex digits
      (`find("}", start, start + 7)`), keeping 65,536 repeated `` `u{ `` prefixes strictly
      O(N) linear time (< 500 ms).
    """
    import time

    from tokenpak._codex_hook_cmd import (
        SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP,
        assess_hook_startability,
        classify_event_tokenpak_faults,
        is_tokenpak_hook_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
    )

    class _WinOS:
        name = "nt"

    class _PosixOS:
        name = "posix"

    def _effective_cmds(groups: list[dict], *, is_win: bool) -> list[str]:
        out: list[str] = []
        for grp in groups:
            for h in grp.get("hooks", []):
                if isinstance(h, dict):
                    _, cmd = select_codex_effective_command(h, is_windows=is_win)
                    if cmd:
                        out.append(cmd)
        return out

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{_use_windows_python(tmp_path, monkeypatch)}'"

    posix_bash_cmds = {
        ev: f"bash /opt/tokenpak/tokenpak/companion/codex/{script}"
        for script, ev in SUPPORTED_TOKENPAK_BASH_HOOK_EVENT_MAP.items()
    }
    posix_bash_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": cmd}]}]
            for ev, cmd in posix_bash_cmds.items()
        }
    }
    host_win_doc = {
        "hooks": {
            ev: [{"hooks": [{"type": "command", "command": codex_hook_command(ev, windows=True)}]}]
            for ev in ("PreToolUse", "PostToolUse", "SessionStart", "UserPromptSubmit", "Stop")
        }
    }
    valid_win_sib = codex_hook_command("PreToolUse", windows=True)

    # --- R23-B1: Unrelated user hook MUST NOT opt out Windows during POSIX surgical repair ---
    b1_dir = tmp_path / "r23_b1_user_sib"
    b1_dir.mkdir()
    b1_hp = b1_dir / "hooks.json"
    broken_posix_cmd = (
        "/opt/nonexistent/venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_dual_hook = {
        "type": "command",
        "command": "team-hook",
        "commandWindows": "team-hook.cmd",
    }
    b1_doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": broken_posix_cmd},
                        dict(user_dual_hook),
                    ]
                }
            ]
        }
    }
    b1_hp.write_text(json.dumps(b1_doc, indent=2) + "\n", encoding="utf-8")
    fake_posix_rep = (
        "/opt/team-venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_posix_rep if windows is False else valid_win_sib,
        )
        b1_txt, b1_n, b1_err = build_repaired_hooks_json(
            b1_hp, windows=False, env=py_env, cwd=b1_dir
        )
    assert b1_err is None and b1_n == 1 and b1_txt is not None
    b1_after_posix = json.loads(b1_txt)
    h0_b1 = b1_after_posix["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b1["command"] == fake_posix_rep
    assert "commandWindows" not in h0_b1, h0_b1

    # Subsequent Windows surgical repair proposes 1 repair, and Windows full merge installs 1 active TokenPak command:
    b1_hp.write_text(b1_txt, encoding="utf-8")
    b1w_txt, b1w_n, b1w_err = build_repaired_hooks_json(b1_hp, windows=True, env=py_env, cwd=b1_dir)
    assert b1w_err is None and b1w_n == 1 and b1w_txt is not None
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks, "os", _WinOS())
        m_b1w = codex_hooks._merge_hooks(b1_after_posix, host_win_doc, only_broken=False)
    active_tpk_win = [
        c
        for c in _effective_cmds(m_b1w["hooks"]["PreToolUse"], is_win=True)
        if is_tokenpak_hook_command(c, windows=True)
    ]
    assert len(active_tpk_win) == 1, (active_tpk_win, m_b1w)

    # Also verify a wrong-event TokenPak Windows sibling (`Stop` inside `PreToolUse`) does NOT opt out Windows:
    wrong_ev_win_sib = codex_hook_command("Stop", windows=True)
    b1_wrong_hp = b1_dir / "wrong_ev.json"
    b1_wrong_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": broken_posix_cmd},
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": wrong_ev_win_sib,
                                },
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_posix_rep if windows is False else valid_win_sib,
        )
        bw_txt, bw_n, bw_err = build_repaired_hooks_json(
            b1_wrong_hp, windows=False, env=py_env, cwd=b1_dir
        )
    assert bw_err is None and bw_n == 1 and bw_txt is not None
    assert "commandWindows" not in json.loads(bw_txt)["hooks"]["PreToolUse"][0]["hooks"][0]

    # --- R23-B2: `-X "pycache_prefix=./cache/`$test.py"` stays `indeterminate`, 0 repairs, 0 blocking ---
    b2_cmd = (
        f'{py_name} -X "pycache_prefix=./cache/`$test.py" '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    b2_dir = tmp_path / "r23_b2_backtick_opt"
    b2_dir.mkdir()
    st_b2, _ = assess_hook_startability(
        b2_cmd, windows=True, env=py_env, cwd=b2_dir, expected_event="PreToolUse"
    )
    assert st_b2 == "indeterminate", st_b2
    b2_hp = b2_dir / "hooks.json"
    b2_hp.write_text(
        json.dumps(
            {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": b2_cmd}]}]}},
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    _, b2_n, b2_err = build_repaired_hooks_json(b2_hp, windows=True, env=py_env, cwd=b2_dir)
    assert b2_err is None and b2_n == 0, (b2_n, b2_err)
    valid_ps_sib = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    rep_b2, blk_b2 = classify_event_tokenpak_faults(
        "PreToolUse",
        [
            {
                "hooks": [
                    {"type": "command", "command": b2_cmd, "onFailure": "block"},
                    {"type": "command", "command": valid_ps_sib},
                ]
            }
        ],
        is_windows=True,
        env=py_env,
        cwd=b2_dir,
    )
    assert rep_b2 == [] and blk_b2 == [], (rep_b2, blk_b2)
    # Non-backtick `-X pycache_prefix=./cache/test.py` also does NOT falsely fail missing script file:
    b2_plain_cmd = (
        f'{ps_cur_py} -X "pycache_prefix=./cache/test.py" '
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            b2_plain_cmd, windows=True, env=py_env, cwd=b2_dir, expected_event="PreToolUse"
        )[0]
        == "verified"
    )

    # --- R23-B3: macOS generated POSIX paths opt out Windows when valid TokenPak Windows sibling exists ---
    apos_curly_cmd = (
        "/Users/O\u2019Neil/AppData/Local/Programs/Python/Python310/python "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    b3_dir = tmp_path / "r23_b3_macos"
    b3_dir.mkdir()
    for mac_lbl, mac_py in (
        ("macos_users", "/Users/alex/.venv/bin/python3"),
        ("macos_library", "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3"),
    ):
        mac_cmd = f"{mac_py} -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
        hp_mac = b3_dir / f"{mac_lbl}.json"
        hp_mac.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": apos_curly_cmd,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "",
                                        "commandWindows": valid_win_sib,
                                    },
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None, _mc=mac_cmd: (
                    _mc if windows is False else valid_win_sib
                ),
            )
            mac_txt, mac_n, mac_err = build_repaired_hooks_json(
                hp_mac, windows=False, env=py_env, cwd=b3_dir
            )
        assert mac_err is None and mac_n == 1 and mac_txt is not None, (mac_lbl, mac_n, mac_err)
        mac_rep = json.loads(mac_txt)
        h0_mac = mac_rep["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_mac["command"] == mac_cmd and h0_mac.get("commandWindows") == " ", (
            mac_lbl,
            h0_mac,
        )
        rep_mw, blk_mw = classify_event_tokenpak_faults(
            "PreToolUse",
            mac_rep["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
            cwd=b3_dir,
        )
        assert rep_mw == [] and blk_mw == [], (mac_lbl, rep_mw, blk_mw, mac_rep)

    # --- R23-N1: Unmanaged `[faulted dual-platform, User, identical blocking]` -> 1 curr & 1 other ---
    user_hook = {"type": "command", "command": "my-team-hook --strict"}
    ps_win_cmd = (
        r"& 'C:\Program Files\Python312\python.exe' -X utf8 -P "
        r"-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    stale_win_bash = r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh"
    for n1_lbl, sim_os, sim_is_win, exp_curr, exp_other, faulted_h, new_doc in (
        (
            "win",
            _WinOS(),
            True,
            stale_win_bash,
            posix_bash_cmds["PreToolUse"],
            {
                "type": "command",
                "command": posix_bash_cmds["PreToolUse"],
                "commandWindows": stale_win_bash,
            },
            host_win_doc,
        ),
        (
            "posix",
            _PosixOS(),
            False,
            broken_posix_cmd,
            ps_win_cmd,
            {
                "type": "command",
                "command": broken_posix_cmd,
                "commandWindows": ps_win_cmd,
            },
            posix_bash_doc,
        ),
    ):
        blocking_h = {**faulted_h, "onFailure": "block"}
        doc_n1 = {
            "hooks": {
                "PermissionRequest": [
                    {"hooks": [dict(faulted_h), dict(user_hook), dict(blocking_h)]}
                ]
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks, "os", sim_os)
            for only_broken in (True, False):
                m_n1 = codex_hooks._merge_hooks(doc_n1, new_doc, only_broken=only_broken)
                pr_hooks = m_n1["hooks"]["PermissionRequest"][0]["hooks"]
                assert len(pr_hooks) == 3, (n1_lbl, only_broken, m_n1)
                assert pr_hooks[1] == user_hook, (n1_lbl, only_broken, m_n1)
                assert pr_hooks[2] == blocking_h, (n1_lbl, only_broken, m_n1)
                eff_curr = [
                    c
                    for c in _effective_cmds(m_n1["hooks"]["PermissionRequest"], is_win=sim_is_win)
                    if c == exp_curr
                ]
                eff_other = [
                    c
                    for c in _effective_cmds(
                        m_n1["hooks"]["PermissionRequest"], is_win=not sim_is_win
                    )
                    if c == exp_other
                ]
                assert eff_curr == [exp_curr], (n1_lbl, only_broken, eff_curr, m_n1)
                assert eff_other == [exp_other], (n1_lbl, only_broken, eff_other, m_n1)

    # --- R23-N2: 65,536 repeated `` `u{ `` prefixes stay strictly O(N) linear time (< 500 ms) ---
    many_u_cmd = (
        f'{ps_cur_py} -X "{"`u{" * 65536}" -m tokenpak.companion.codex.hook_runner PreToolUse'
    )
    t0 = time.perf_counter()
    st_u, _ = assess_hook_startability(
        many_u_cmd, windows=True, env=py_env, expected_event="PreToolUse"
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert st_u == "indeterminate", st_u
    if elapsed_ms >= 500.0:
        # A slow computer: compare with equally long text that has no closing brace to look for.
        # Linear time is about 1.5 times as long, a search through the whole rest 6 times or more.
        def _best_ms(prefix: str) -> float:
            cmd = many_u_cmd.replace("`u{" * 65536, prefix * 131072)
            times = []
            for _ in range(2):
                start = time.perf_counter()
                assess_hook_startability(cmd, windows=True, env=py_env, expected_event="PreToolUse")
                times.append((time.perf_counter() - start) * 1000.0)
            return min(times)

        u_ms, other_ms = _best_ms("`u{"), _best_ms("`x{")
        assert u_ms < 3.0 * other_ms, f"Quadratic `u{{ regression: {u_ms:.1f} vs {other_ms:.1f} ms"


def test_dr2_r24_b1_b2_b3_n1_attached_c_utf8_fatal_macos_pre_preserve_and_script_opts(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 24 regression suite:
    - R24-B1: Attached Python options (`-c...`, `-m...`, `-X...`, `-W...`) are recognized
      BEFORE matching direct script paths. User hook
      `python.exe "-cprint('team') # ./tokenpak/companion/codex/hook_runner.py" PreToolUse`
      is NOT TokenPak-owned, does NOT opt out Windows during macOS/POSIX surgical repair,
      and is preserved untouched by subsequent Windows surgical repair across BOTH
      `commandWindows` and `command_windows` aliases.
    - R24-B2: Invalid literal `-X utf8=<val>` values (`-X utf8=2`, `-X utf8=`, `-X utf8=yes`,
      `-X utf8= 1`) classify as `fault` (CPython 3.10 & 3.12 accept only `utf8`, `utf8=0`,
      `utf8=1`, with first-occurrence-wins semantics), do NOT qualify as valid opposite-platform
      sibling coverage during POSIX surgical repair, and get repaired cleanly on Windows.
    - R24-B3: Surgical repair checks verified TokenPak opposite-platform sibling coverage
      BEFORE `preserve_implicit_win`, so repairing a blocking handler with deleted
      `/Users/alex/old/bin/python3` alongside a verified Windows-only TokenPak sibling sets
      `"commandWindows": " "` (never copying the deleted macOS interpreter into
      `commandWindows`) and leaves 0 Windows blocking diagnostics.
    - R24-N1: Script-argument scanner consumes values after Python `--check-hash-based-pycs`
      and Bash `-O`, `+O`, `--rcfile`, `--init-file` so missing scripts after those options
      classify as `fault`.
    """
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        has_fatal_python_hook_syntax_or_options,
        is_tokenpak_hook_command,
    )
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{_use_windows_python(tmp_path, monkeypatch)}'"
    valid_win_sib = codex_hook_command("PreToolUse", windows=True)

    # --- R24-B1: Attached `-c...` user hook with `hook_runner.py` comment is NOT TokenPak-owned ---
    user_attached_c = (
        f"{py_name} \"-cprint('team') # ./tokenpak/companion/codex/hook_runner.py\" PreToolUse"
    )
    user_bundled_uc = (
        f"{py_name} \"-ucprint('team') # ./tokenpak/companion/codex/hook_runner.py\" PreToolUse"
    )
    user_attached_m = (
        f"{py_name} -mteam.wrapper ./tokenpak/companion/codex/hook_runner.py PreToolUse"
    )
    user_attached_w = f'{py_name} "-Wignore # ./tokenpak/companion/codex/hook_runner.py" PreToolUse'
    for is_win in (True, False):
        assert is_tokenpak_hook_command(user_attached_c, windows=is_win) is False, is_win
        assert is_tokenpak_hook_command(user_bundled_uc, windows=is_win) is False, is_win
        assert is_tokenpak_hook_command(user_attached_m, windows=is_win) is False, is_win
        assert is_tokenpak_hook_command(user_attached_w, windows=is_win) is False, is_win
        # Genuine attached TokenPak `-m` and `-c` forms remain positively owned:
        assert (
            is_tokenpak_hook_command(
                f"{py_name} -mtokenpak.companion.codex.hook_runner PreToolUse",
                windows=is_win,
            )
            is True
        )
        assert (
            is_tokenpak_hook_command(
                f'{py_name} "-cimport sys; from tokenpak.companion.codex.hook_runner import main; '
                'sys.exit(main())" PreToolUse',
                windows=is_win,
            )
            is True
        )

    broken_posix_cmd = (
        "/opt/deleted-venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    b1_dir = tmp_path / "r24_b1_attached_c"
    b1_dir.mkdir()
    for win_alias in ("commandWindows", "command_windows"):
        user_sib = {
            "type": "command",
            "command": "team-hook.sh",
            win_alias: user_attached_c,
        }
        hp = b1_dir / f"hooks_{win_alias}.json"
        hp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": broken_posix_cmd},
                                    dict(user_sib),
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_sib
                ),
            )
            p_txt, p_n, p_err = build_repaired_hooks_json(hp, windows=False, env=py_env, cwd=b1_dir)
        assert p_err is None and p_n == 1 and p_txt is not None, (win_alias, p_n, p_err)
        after_posix = json.loads(p_txt)
        h0_p = after_posix["hooks"]["PreToolUse"][0]["hooks"][0]
        assert "commandWindows" not in h0_p and "command_windows" not in h0_p, (win_alias, h0_p)
        assert after_posix["hooks"]["PreToolUse"][0]["hooks"][1] == user_sib

        # Subsequent Windows repair repairs slot 0 and preserves user hook at slot 1 untouched:
        hp.write_text(p_txt, encoding="utf-8")
        w_txt, w_n, w_err = build_repaired_hooks_json(hp, windows=True, env=py_env, cwd=b1_dir)
        assert w_err is None and w_n == 1 and w_txt is not None, (win_alias, w_n, w_err)
        after_win = json.loads(w_txt)
        assert after_win["hooks"]["PreToolUse"][0]["hooks"][1] == user_sib, (
            win_alias,
            after_win,
        )

    # --- R24-B2: Invalid literal `-X utf8=...` (and `-X tracemalloc=...`) are `fault` ---
    for bad_utf8 in ("utf8=2", "utf8=", "utf8=yes", "utf8= 1", "utf8=1 ", "utf8=+1", "utf8=01"):
        for is_win, py_pref in ((True, ps_cur_py), (False, py_name)):
            u_cmd = f'{py_pref} -X "{bad_utf8}" -m tokenpak.companion.codex.hook_runner PreToolUse'
            st_u, _ = assess_hook_startability(
                u_cmd, windows=is_win, env=py_env, expected_event="PreToolUse"
            )
            assert st_u == "fault", (bad_utf8, is_win, st_u)
            assert has_fatal_python_hook_syntax_or_options(u_cmd, windows=is_win) is True, (
                bad_utf8,
                is_win,
            )
    # Attached `-Xutf8=2` and Windows single-quoted `-X 'utf8=2'` also classify as `fault`:
    for u_extra in (
        f"{ps_cur_py} -Xutf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse",
        f"{ps_cur_py} -X 'utf8=2' -m tokenpak.companion.codex.hook_runner PreToolUse",
    ):
        assert (
            assess_hook_startability(
                u_extra, windows=True, env=py_env, expected_event="PreToolUse"
            )[0]
            == "fault"
        ), u_extra
        assert has_fatal_python_hook_syntax_or_options(u_extra, windows=True) is True, u_extra
    # Valid `-X utf8`, `-X utf8=0`, `-X utf8=1`, and first-occurrence-wins `-X utf8=1 -X utf8=2`:
    for good_u_args in (
        "-X utf8",
        "-X utf8=0",
        "-X utf8=1",
        "-X utf8 -X utf8=2",
        "-X utf8=0 -X utf8=2",
        "-X utf8=1 -X utf8=2",
    ):
        g_cmd = f"{ps_cur_py} {good_u_args} -m tokenpak.companion.codex.hook_runner PreToolUse"
        assert (
            assess_hook_startability(g_cmd, windows=True, env=py_env, expected_event="PreToolUse")[
                0
            ]
            == "verified"
        ), good_u_args
    # Fatal-first `-X utf8=2 -X utf8=1` and `-X utf8=2 -X utf8` stay `fault`:
    for bad_first in ("-X utf8=2 -X utf8=1", "-X utf8=2 -X utf8"):
        assert (
            assess_hook_startability(
                f"{ps_cur_py} {bad_first} -m tokenpak.companion.codex.hook_runner PreToolUse",
                windows=True,
                env=py_env,
                expected_event="PreToolUse",
            )[0]
            == "fault"
        ), bad_first
    # Digit-only POSIX special params: `"utf$?"` / `"utf$?=1"` can become `utf8` when `$? == 8`
    # (conservative `indeterminate`), whereas `"$$"` and `"utf8$?"` can never form `utf8` (`fault`):
    for pos_u_cmd, expected_st in (
        (
            f'{py_name} -X "utf$?" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse',
            "indeterminate",
        ),
        (
            f'{py_name} -X "utf$?=1" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse',
            "indeterminate",
        ),
        (
            f'{py_name} -X "$$" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse',
            "fault",
        ),
        (
            f'{py_name} -X "utf8$?" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse',
            "fault",
        ),
    ):
        assert (
            assess_hook_startability(
                pos_u_cmd, windows=False, env=py_env, expected_event="PreToolUse"
            )[0]
            == expected_st
        ), (pos_u_cmd, expected_st)
    # Invalid `-X tracemalloc=<val>` also classifies as `fault` with first-occurrence-wins:
    for tm_bad in ("tracemalloc=-1", "tracemalloc=abc", "tracemalloc=1 ", "tracemalloc=2147483648"):
        tm_bad_cmd = f'{ps_cur_py} -X "{tm_bad}" -m tokenpak.companion.codex.hook_runner PreToolUse'
        assert (
            assess_hook_startability(
                tm_bad_cmd, windows=True, env=py_env, expected_event="PreToolUse"
            )[0]
            == "fault"
        ), tm_bad
        assert has_fatal_python_hook_syntax_or_options(tm_bad_cmd, windows=True) is True, tm_bad
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X tracemalloc=1 -X tracemalloc=abc -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X tracemalloc=abc -X tracemalloc=1 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "fault"
    )
    # Broken `-X utf8=2` Windows sibling does NOT qualify for macOS surgical opt-out (both aliases):
    bad_utf8_win_sib = f"{py_name} -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b2_dir = tmp_path / "r24_b2_utf8_sib"
    b2_dir.mkdir()
    for win_alias in ("commandWindows", "command_windows"):
        b2_hp = b2_dir / f"hooks_{win_alias}.json"
        b2_hp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": broken_posix_cmd},
                                    {
                                        "type": "command",
                                        "command": "",
                                        win_alias: bad_utf8_win_sib,
                                    },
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_sib
                ),
            )
            b2p_txt, b2p_n, b2p_err = build_repaired_hooks_json(
                b2_hp, windows=False, env=py_env, cwd=b2_dir
            )
        assert b2p_err is None and b2p_n == 1 and b2p_txt is not None, (win_alias, b2p_n, b2p_err)
        h0_b2 = json.loads(b2p_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
        assert "commandWindows" not in h0_b2 and "command_windows" not in h0_b2, (win_alias, h0_b2)
        # Subsequent Windows repair proposes 1 repair and leaves 1 verified Windows handler & 0 faults:
        b2_hp.write_text(b2p_txt, encoding="utf-8")
        b2w_txt, b2w_n, b2w_err = build_repaired_hooks_json(
            b2_hp, windows=True, env=py_env, cwd=b2_dir
        )
        assert b2w_err is None and b2w_n == 1 and b2w_txt is not None, (win_alias, b2w_n, b2w_err)
        b2w_doc = json.loads(b2w_txt)
        rep_b2w, blk_b2w = classify_event_tokenpak_faults(
            "PreToolUse",
            b2w_doc["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
            cwd=b2_dir,
        )
        assert rep_b2w == [] and blk_b2w == [], (win_alias, rep_b2w, blk_b2w, b2w_doc)
        verified_win_count = sum(
            1
            for h in b2w_doc["hooks"]["PreToolUse"][0]["hooks"]
            if assess_hook_startability(
                str(h.get("commandWindows") or h.get("command_windows") or h.get("command") or ""),
                windows=True,
                env=py_env,
                cwd=b2_dir,
                expected_event="PreToolUse",
            )[0]
            == "verified"
        )
        assert verified_win_count == 1, (win_alias, verified_win_count, b2w_doc)

    # --- R24-B3 + R26-B1: Deleted macOS `/Library/...` opts out immediately on POSIX, while
    # `/Users/alex/old/bin/python3` (indistinguishable from Windows `uv` shims on POSIX) is
    # preserved on POSIX and cleanly disabled on Windows with 0 blocking diagnostics ---
    deleted_macos_cmd = (
        "/Users/alex/old/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    deleted_macos_lib_cmd = (
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3 "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    b3_dir = tmp_path / "r24_b3_deleted_macos"
    b3_dir.mkdir()
    for win_alias in ("commandWindows", "command_windows"):
        # 1. `/Library/...` (exclusively macOS root) opts out immediately during POSIX repair:
        b3_lib_hp = b3_dir / f"hooks_lib_{win_alias}.json"
        b3_lib_hp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": deleted_macos_lib_cmd,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "",
                                        win_alias: valid_win_sib,
                                    },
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_sib
                ),
            )
            b3l_txt, b3l_n, b3l_err = build_repaired_hooks_json(
                b3_lib_hp, windows=False, env=py_env, cwd=b3_dir
            )
        assert b3l_err is None and b3l_n == 1 and b3l_txt is not None, (win_alias, b3l_n, b3l_err)
        b3l_rep = json.loads(b3l_txt)
        h0_b3l = b3l_rep["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_b3l["command"] == fake_macos_rep and h0_b3l.get("commandWindows") == " ", (
            win_alias,
            h0_b3l,
        )
        rep_b3lw, blk_b3lw = classify_event_tokenpak_faults(
            "PreToolUse", b3l_rep["hooks"]["PreToolUse"], is_windows=True, env=py_env, cwd=b3_dir
        )
        assert rep_b3lw == [] and blk_b3lw == [], (win_alias, rep_b3lw, blk_b3lw, b3l_rep)

        # 2. `/Users/alex/old/bin/python3`: POSIX repair preserves (cannot stat Windows FS),
        # then Windows diagnostics classify it as repairable (0 manual-blocking) and Windows
        # repair disables ONLY `commandWindows: " "` leaving 0 Windows diagnostics & 0 repairs:
        b3_hp = b3_dir / f"hooks_{win_alias}.json"
        b3_hp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": deleted_macos_cmd,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "",
                                        win_alias: valid_win_sib,
                                        "onFailure": "block",
                                    },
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_sib
                ),
            )
            b3_txt, b3_n, b3_err = build_repaired_hooks_json(
                b3_hp, windows=False, env=py_env, cwd=b3_dir
            )
        assert b3_err is None and b3_n == 1 and b3_txt is not None, (win_alias, b3_n, b3_err)
        b3_after_posix = json.loads(b3_txt)
        # R27-B1: Exercise production default `cwd=None` (not an explicit `cwd=b3_dir`)
        # so Windows drive-root-relative `/Users/alex/old/bin/python3` is diagnosed and
        # cleaned up identically through CLI defaults (`tokenpak doctor --fix`).
        rep_mid, blk_mid = classify_event_tokenpak_faults(
            "PreToolUse",
            b3_after_posix["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
        )
        assert len(rep_mid) == 1 and blk_mid == [], (win_alias, rep_mid, blk_mid, b3_after_posix)
        b3_hp.write_text(b3_txt, encoding="utf-8")
        b3w_txt, b3w_n, b3w_err = build_repaired_hooks_json(b3_hp, windows=True, env=py_env)
        assert b3w_err is None and b3w_n == 1 and b3w_txt is not None, (win_alias, b3w_n, b3w_err)
        b3_repaired = json.loads(b3w_txt)
        h0_b3 = b3_repaired["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_b3["command"] == fake_macos_rep and h0_b3.get("commandWindows") == " ", (
            win_alias,
            h0_b3,
        )
        rep_b3w, blk_b3w = classify_event_tokenpak_faults(
            "PreToolUse",
            b3_repaired["hooks"]["PreToolUse"],
            is_windows=True,
            env=py_env,
        )
        assert rep_b3w == [] and blk_b3w == [], (win_alias, rep_b3w, blk_b3w, b3_repaired)
    # Slot 0 with explicit `"command_windows": null` updates that key in-place (no duplicate alias):
    b3_null_hp = b3_dir / "hooks_null_snake.json"
    b3_null_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": deleted_macos_lib_cmd,
                                    "command_windows": None,
                                    "onFailure": "block",
                                },
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": valid_win_sib,
                                },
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_macos_rep if windows is False else valid_win_sib,
        )
        b3n_txt, b3n_n, b3n_err = build_repaired_hooks_json(
            b3_null_hp, windows=False, env=py_env, cwd=b3_dir
        )
    assert b3n_err is None and b3n_n == 1 and b3n_txt is not None
    h0_b3n = json.loads(b3n_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b3n.get("command_windows") == " " and "commandWindows" not in h0_b3n, h0_b3n
    # Genuine Windows-only slot 0 (`C:\...`) is NOT discarded when slot 1 is a broken `/Users/...` command:
    b3_guard_hp = b3_dir / "hooks_guard_win_only.json"
    win_only_slot0 = (
        r"C:\Users\alex\venv\Scripts\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    b3_guard_hp.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": win_only_slot0},
                                {"type": "command", "command": deleted_macos_cmd},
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_macos_rep if windows is False else valid_win_sib,
        )
        b3g_txt, b3g_n, b3g_err = build_repaired_hooks_json(
            b3_guard_hp, windows=False, env=py_env, cwd=b3_dir
        )
    assert b3g_err is None and b3g_n == 1 and b3g_txt is not None
    h0_b3g = json.loads(b3g_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b3g["command"] == fake_macos_rep and h0_b3g.get("commandWindows") == win_only_slot0, (
        h0_b3g
    )

    # --- R24-N1: Value-consuming Python & Bash options still detect missing script files ---
    n1_dir = tmp_path / "r24_n1_script_opts"
    n1_dir.mkdir()
    fake_bash_bin = n1_dir / "bin"
    fake_bash_bin.mkdir()
    fake_bash = fake_bash_bin / "bash.exe"
    fake_bash.write_text("stub", encoding="utf-8")
    os.chmod(fake_bash, 0o755)
    n1_bash_env = {"PATH": str(fake_bash_bin)}
    for n1_lbl, is_win, env_arg, cmd in (
        (
            "py_check_hash_based_pycs",
            True,
            py_env,
            f"{py_name} --check-hash-based-pycs always ./missing/worker.py",
        ),
        (
            "py_bundled_uW",
            True,
            py_env,
            f"{py_name} -uW ignore ./missing/worker.py",
        ),
        (
            "py_bundled_uX",
            True,
            py_env,
            f"{py_name} -uX utf8 ./missing/worker.py",
        ),
        (
            "py_attached_X_with_m",
            True,
            py_env,
            f"{py_name} -Xmy_opt ./missing/worker.py",
        ),
        (
            "bash_opt_O",
            False,
            n1_bash_env,
            "bash.exe -O extglob ./missing/worker.sh",
        ),
        (
            "bash_plus_O",
            False,
            n1_bash_env,
            "bash.exe +O extglob ./missing/worker.sh",
        ),
        (
            "bash_bundled_eO",
            False,
            n1_bash_env,
            "bash.exe -eO extglob ./missing/worker.sh",
        ),
        (
            "bash_bundled_eo",
            False,
            n1_bash_env,
            "bash.exe -eo errexit ./missing/worker.sh",
        ),
        (
            "bash_rcfile",
            False,
            n1_bash_env,
            "bash.exe --rcfile ./localrc ./missing/worker.sh",
        ),
        (
            "bash_init_file",
            False,
            n1_bash_env,
            "bash.exe --init-file ./localrc ./missing/worker.sh",
        ),
        (
            "bash_single_dash_end_opts",
            False,
            n1_bash_env,
            "bash.exe - ./missing/worker.sh",
        ),
        (
            "win_explicit_bash_opt_O",
            True,
            py_env,
            f"& '{fake_bash}' -O extglob ./missing/worker.sh",
        ),
        (
            "win_explicit_bash_rcfile",
            True,
            py_env,
            f"& '{fake_bash}' --rcfile ./localrc ./missing/worker.sh",
        ),
    ):
        st_n1, rsn_n1 = assess_hook_startability(cmd, windows=is_win, env=env_arg, cwd=n1_dir)
        assert st_n1 == "fault" and rsn_n1 and "there is no file ./missing/worker." in rsn_n1, (
            n1_lbl,
            st_n1,
            rsn_n1,
            cmd,
        )
    # Stdin-reading modes (`python - ./missing/worker.py`, `bash -s ./missing/worker.sh`)
    # pass trailing paths as argv/$1 rather than opening them as scripts -> `indeterminate`:
    for stdin_lbl, is_win, env_arg, cmd in (
        ("py_stdin_dash", True, py_env, f"{py_name} - ./missing/worker.py"),
        ("bash_stdin_s", False, n1_bash_env, "bash.exe -s ./missing/worker.sh"),
        ("bash_stdin_es", False, n1_bash_env, "bash.exe -es ./missing/worker.sh"),
    ):
        st_in, rsn_in = assess_hook_startability(cmd, windows=is_win, env=env_arg, cwd=n1_dir)
        assert st_in == "indeterminate", (stdin_lbl, st_in, rsn_in, cmd)


def test_dr2_r25_b1_b2_b3_b4_n1_n2_preserve_working_opposite_tracemalloc_unicode_escaped_num_bash_plus_s_and_py_launcher(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 25 regression suite:
    - R25-B1: Surgical repair preserves a distinct, potentially working opposite-platform
      command in slot 0 when slot 1's opposite-platform interpreter cannot be verified
      (e.g. working Windows slot 0 + deleted Windows slot 1 across implicit and both
      `commandWindows`/`command_windows` aliases during POSIX repair, AND reverse
      direction: working POSIX slot 0 + deleted POSIX slot 1 during Windows repair),
      while still opting out genuinely POSIX-only macOS paths (`/Users/alex/old/bin/python3`,
      `/Users/alex/.pyenv/shims/python3`, `/Library/Frameworks/...`) for R24-B3.
    - R25-B2: `-X tracemalloc=<val>` enforces CPython's exact 65,535-frame maximum
      (`65536`, `100000`, `2147483647`, `６５５３６`, `١٠٠٠٠٠` -> `fault` across both
      Windows override aliases, with first-occurrence-wins semantics).
    - R25-B3: Working platform-dependent Unicode numeric forms (`tracemalloc=１`,
      `tracemalloc=١`, `tracemalloc=６５５３５`, `int_max_str_digits=６４０`) stay
      conservatively `indeterminate` and are NEVER overwritten by surgical repair.
    - R25-B4: Tokenizer tracks exact decoded spans of unescaped digit-only POSIX special
      parameters (`$$`, `$?`, `$#`, `${$}`, `${?}`, `${#}`), so escaped
      `python3 -X "utf\$?=$CACHE" -X utf8=2` and single-quoted `python3 -X 'utf$?'"=$CACHE" -X utf8=2`
      classify as `fault` (and fail opposite-platform sibling qualification), while
      genuine unescaped `python3 -X "utf$?=$CACHE" -X utf8=2` stays `indeterminate`.
    - R25-N1: Bash `+s`, `+es`, and `+c` stop script-file scanning like `-s`/`-c` so
      trailing missing paths stay `indeterminate`.
    - R25-N2: `assess_hook_startability` checks fatal Python options BEFORE the `py`
      dynamic-launcher early return so `py -3.10 -X utf8=2 -m ...` returns `fault`
      and gets diagnosed/repaired, while valid `py -3.10 -X utf8 -m ...` stays `indeterminate`.
    """
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        has_fatal_python_hook_syntax_or_options,
        looks_posix_only_command,
    )
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    py_name = cur_py.name
    ps_cur_py = f"& '{cur_py}'"
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    deleted_win_cmd = (
        r"C:\Deleted\venv\Scripts\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    )

    # --- R25-B1: Preserve working opposite-platform coverage on slot 0 (both directions) ---
    b1_dir = tmp_path / "r25_b1_preserve_working"
    b1_dir.mkdir()
    working_win_slot0 = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    for sib_lbl, slot1 in (
        ("implicit", {"type": "command", "command": deleted_win_cmd}),
        ("commandWindows", {"type": "command", "command": "", "commandWindows": deleted_win_cmd}),
        ("command_windows", {"type": "command", "command": "", "command_windows": deleted_win_cmd}),
    ):
        hp = b1_dir / f"posix_rep_{sib_lbl}.json"
        hp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": working_win_slot0},
                                    dict(slot1),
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_cmd
                ),
            )
            p_txt, p_n, p_err = build_repaired_hooks_json(hp, windows=False, env=py_env, cwd=b1_dir)
        assert p_err is None and p_n == 1 and p_txt is not None, (sib_lbl, p_n, p_err)
        after_p = json.loads(p_txt)
        h0_p = after_p["hooks"]["PreToolUse"][0]["hooks"][0]
        assert (
            h0_p["command"] == fake_macos_rep and h0_p.get("commandWindows") == working_win_slot0
        ), (sib_lbl, h0_p)
        # Subsequent Windows repair requires 0 repairs because slot 0's working Windows command survived:
        hp.write_text(p_txt, encoding="utf-8")
        _, w_n, w_err = build_repaired_hooks_json(hp, windows=True, env=py_env, cwd=b1_dir)
        assert w_err is None and w_n == 0, (sib_lbl, w_n, w_err)

    # Reverse direction (Windows repair: working POSIX slot 0 + deleted POSIX slot 1):
    # R26-B4: Use an isolated Windows-only PATH fixture (`win_only_env`, containing ONLY
    # `python.exe` and NEVER an extensionless `python3`) so this test never depends on
    # host `sys.executable.parent` layout (e.g. Ubuntu CI where `/usr/bin/python3` exists).
    from tokenpak import _codex_hook_cmd as hook_cmd_mod

    win_only_bin = b1_dir / "isolated_win_bin"
    win_only_bin.mkdir()
    (win_only_bin / "python.exe").write_text("stub", encoding="utf-8")
    win_only_env = {"PATH": str(win_only_bin)}

    posix_sim_bin = b1_dir / "working_posix" / "bin"
    posix_sim_bin.mkdir(parents=True)
    working_posix_py = posix_sim_bin / "python3"
    working_posix_py.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(working_posix_py, 0o755)
    posix_path_env = {"PATH": str(posix_sim_bin)}
    working_posix_abs = (
        "/opt/working-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    deleted_posix_slot1 = (
        "/opt/deleted-venv/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for rev_lbl, slot0_cmd, slot1, sim_abs in (
        (
            "abs_implicit",
            working_posix_abs,
            {"type": "command", "command": deleted_posix_slot1},
            True,
        ),
        (
            "abs_explicit_win_disabled",
            working_posix_abs,
            {"type": "command", "command": deleted_posix_slot1, "commandWindows": " "},
            True,
        ),
        (
            "path_python3_explicit_win_disabled",
            "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse",
            {"type": "command", "command": deleted_posix_slot1, "commandWindows": " "},
            False,
        ),
    ):
        hp_rev = b1_dir / f"win_rep_{rev_lbl}.json"
        hp_rev.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": slot0_cmd},
                                    dict(slot1),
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
        w_txt, w_n, w_err = build_repaired_hooks_json(
            hp_rev, windows=True, env=win_only_env, cwd=b1_dir
        )
        assert w_err is None and w_n == 1 and w_txt is not None, (rev_lbl, w_n, w_err)
        after_w = json.loads(w_txt)
        h0_w = after_w["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_w["command"] == slot0_cmd and h0_w.get("commandWindows") == valid_win_cmd, (
            rev_lbl,
            h0_w,
        )
        # Subsequent POSIX repair requires 0 repairs because slot 0's working POSIX command survived:
        hp_rev.write_text(w_txt, encoding="utf-8")
        if sim_abs:
            orig_is_exec = hook_cmd_mod._is_executable_file
            with monkeypatch.context() as mp:
                mp.setattr(
                    hook_cmd_mod,
                    "_is_executable_file",
                    lambda p, *, is_windows, _o=orig_is_exec: (
                        True
                        if (not is_windows and p == "/opt/working-venv/bin/python3")
                        else _o(p, is_windows=is_windows)
                    ),
                )
                _, p_rev_n, p_rev_err = build_repaired_hooks_json(
                    hp_rev, windows=False, env=posix_path_env, cwd=b1_dir
                )
        else:
            _, p_rev_n, p_rev_err = build_repaired_hooks_json(
                hp_rev, windows=False, env=posix_path_env, cwd=b1_dir
            )
        assert p_rev_err is None and p_rev_n == 0, (rev_lbl, p_rev_n, p_rev_err)

    # Confirm exclusively Unix/macOS system roots (`/Library/...`, `/opt/...`) classify as
    # POSIX-only while Windows `/Users/<user>/...` paths (including Windows `uv` shims like
    # `/Users/example/.local/bin/python3.11`) do NOT (R26-B1):
    assert looks_posix_only_command(
        "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert looks_posix_only_command(
        "/opt/deleted-venv/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert not looks_posix_only_command(
        "/Users/example/.local/bin/python3.11 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert not looks_posix_only_command(
        "/Users/example/AppData/Local/Programs/Python/Python312/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )

    # --- R25-B2: `-X tracemalloc` enforces CPython's 65,535-frame maximum ---
    for tm_fatal in (
        "65536",
        "100000",
        "2147483647",
        "2147483648",
        "-1",
        "-\uff11",
        "\uff16\uff15\uff15\uff13\uff16",
        "\u0661\u0660\u0660\u0660\u0660\u0660",
        "\u00b2",
        "1_0",
        "0x1",
    ):
        cmd_tm = (
            f'{ps_cur_py} -X "tracemalloc={tm_fatal}" '
            "-m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        assert (
            assess_hook_startability(cmd_tm, windows=True, env=py_env, expected_event="PreToolUse")[
                0
            ]
            == "fault"
        ), tm_fatal
        assert has_fatal_python_hook_syntax_or_options(cmd_tm, windows=True) is True, tm_fatal
    # Broken `-X tracemalloc=65536` Windows sibling does NOT opt out Windows across both aliases:
    broken_posix_cmd = (
        "/opt/deleted-venv/bin/python -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    tm_fatal_sib = (
        f"{py_name} -X tracemalloc=65536 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    b2_dir = tmp_path / "r25_b2_tracemalloc_limit"
    b2_dir.mkdir()
    for win_alias in ("commandWindows", "command_windows"):
        hp2 = b2_dir / f"hooks_{win_alias}.json"
        hp2.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {"type": "command", "command": broken_posix_cmd},
                                    {"type": "command", "command": "", win_alias: tm_fatal_sib},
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_cmd
                ),
            )
            p2_txt, p2_n, p2_err = build_repaired_hooks_json(
                hp2, windows=False, env=py_env, cwd=b2_dir
            )
        assert p2_err is None and p2_n == 1 and p2_txt is not None, (win_alias, p2_n, p2_err)
        h0_p2 = json.loads(p2_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
        assert "commandWindows" not in h0_p2 and "command_windows" not in h0_p2, (win_alias, h0_p2)
        hp2.write_text(p2_txt, encoding="utf-8")
        _, w2_n, w2_err = build_repaired_hooks_json(hp2, windows=True, env=py_env, cwd=b2_dir)
        assert w2_err is None and w2_n == 1, (win_alias, w2_n, w2_err)

    # First-occurrence-wins for tracemalloc=65535 vs 65536:
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X tracemalloc=65535 -X tracemalloc=65536 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X tracemalloc=65536 -X tracemalloc=1 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "fault"
    )

    # --- R25-B3: Working Unicode numeric tracemalloc / int_max_str_digits stay `indeterminate` ---
    b3_dir = tmp_path / "r25_b3_unicode_tm"
    b3_dir.mkdir()
    for tm_ok in (
        "0",
        "1",
        "65535",
        "\uff11",
        "\u0661",
        "\uff16\uff15\uff15\uff13\uff15",
        "-\uff10",
    ):
        u_tm_cmd = (
            f"{ps_cur_py} -X tracemalloc={tm_ok} -m tokenpak.companion.codex.hook_runner PreToolUse"
        )
        assert (
            assess_hook_startability(
                u_tm_cmd, windows=True, env=py_env, expected_event="PreToolUse"
            )[0]
            == "indeterminate"
        ), tm_ok
        assert has_fatal_python_hook_syntax_or_options(u_tm_cmd, windows=True) is False, tm_ok
    # Confirm surgical repair proposes 0 replacements for `tracemalloc=１` and `tracemalloc=١` across both aliases:
    for idx, uni_val in enumerate(("\uff11", "\u0661")):
        uni_cmd = f"{ps_cur_py} -X tracemalloc={uni_val} -m tokenpak.companion.codex.hook_runner PreToolUse"
        for win_alias in ("commandWindows", "command_windows"):
            hp3 = b3_dir / f"uni_{idx}_{win_alias}.json"
            hp3.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {"hooks": [{"type": "command", "command": "", win_alias: uni_cmd}]}
                            ]
                        }
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _, n3, err3 = build_repaired_hooks_json(hp3, windows=True, env=py_env, cwd=b3_dir)
            assert err3 is None and n3 == 0, (uni_val, win_alias, n3, err3)
    # Working Unicode `int_max_str_digits=６４０` also stays `indeterminate` (while `６３９` faults):
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X int_max_str_digits=\uff16\uff14\uff10 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )
    assert (
        assess_hook_startability(
            f"{ps_cur_py} -X int_max_str_digits=\uff16\uff13\uff19 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            expected_event="PreToolUse",
        )[0]
        == "fault"
    )

    # --- R25-B4: Escaped `\$?` and single-quoted `'$?'` do NOT conceal fatal `-X utf8=2` ---
    b4_dir = tmp_path / "r25_b4_escaped_num"
    b4_dir.mkdir()
    escaped_posix_fatal = f'{py_name} -X "utf\\$?=$CACHE" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse'
    single_quoted_posix_fatal = f"{py_name} -X 'utf$?'\"=$CACHE\" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse"
    escaped_braced_fatal = f'{py_name} -X "utf\\${{?}}=$CACHE" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse'
    unescaped_posix_indet = (
        f'{py_name} -X "utf$?=$CACHE" -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse'
    )
    for b4_cmd in (escaped_posix_fatal, single_quoted_posix_fatal, escaped_braced_fatal):
        assert (
            assess_hook_startability(
                b4_cmd, windows=False, env=py_env, expected_event="PreToolUse"
            )[0]
            == "fault"
        ), b4_cmd
        assert has_fatal_python_hook_syntax_or_options(b4_cmd, windows=False) is True, b4_cmd
    assert (
        assess_hook_startability(
            unescaped_posix_indet, windows=False, env=py_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )
    # Escaped-`\$?` broken POSIX sibling MUST NOT trigger POSIX opt-out during Windows repair:
    hp4 = b4_dir / "hooks.json"
    hp4.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": deleted_win_cmd},
                                {
                                    "type": "command",
                                    "command": escaped_posix_fatal,
                                    "commandWindows": " ",
                                },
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
    w4_txt, w4_n, w4_err = build_repaired_hooks_json(hp4, windows=True, env=py_env, cwd=b4_dir)
    assert w4_err is None and w4_n == 1 and w4_txt is not None
    h0_w4 = json.loads(w4_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_w4["command"] == valid_win_cmd and "commandWindows" not in h0_w4, h0_w4

    # --- R25-N1: Bash `+s`, `+es`, `+c` read stdin/command string -> `indeterminate` ---
    n1_dir = tmp_path / "r25_n1_bash_plus_s"
    n1_dir.mkdir()
    fake_bash_bin = n1_dir / "bin"
    fake_bash_bin.mkdir()
    fake_bash = fake_bash_bin / "bash.exe"
    fake_bash.write_text("stub", encoding="utf-8")
    os.chmod(fake_bash, 0o755)
    n1_env = {"PATH": str(fake_bash_bin)}
    for plus_cmd in (
        "bash.exe +s ./missing/worker.sh",
        "bash.exe +es ./missing/worker.sh",
        'bash.exe +c "echo ok" ./missing/worker.sh',
        "bash.exe -O extglob +s ./missing/worker.sh",
    ):
        st_ps, rsn_ps = assess_hook_startability(plus_cmd, windows=False, env=n1_env, cwd=n1_dir)
        assert st_ps == "indeterminate", (plus_cmd, st_ps, rsn_ps)

    # --- R25-N2: `py -3.10 -X utf8=2` returns `fault`, reports diagnostic, and repairs ---
    n2_dir = tmp_path / "r25_n2_py_launcher"
    n2_dir.mkdir()
    fake_py_bin = n2_dir / "bin"
    fake_py_bin.mkdir()
    fake_py_exe = fake_py_bin / "py.exe"
    fake_py_exe.write_text("stub", encoding="utf-8")
    py_launcher_env = {"PATH": str(fake_py_bin)}
    py_fatal_cmd = "py -3.10 -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse"
    py_valid_cmd = "py -3.10 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert (
        assess_hook_startability(
            py_fatal_cmd, windows=True, env=py_launcher_env, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            py_valid_cmd, windows=True, env=py_launcher_env, expected_event="PreToolUse"
        )[0]
        == "indeterminate"
    )
    n2_groups = [{"hooks": [{"type": "command", "command": py_fatal_cmd}]}]
    rep_n2, blk_n2 = classify_event_tokenpak_faults(
        "PreToolUse", n2_groups, is_windows=True, env=py_launcher_env, cwd=n2_dir
    )
    assert len(rep_n2) == 1 and blk_n2 == [], (rep_n2, blk_n2)
    hp_n2 = n2_dir / "hooks.json"
    hp_n2.write_text(
        json.dumps({"hooks": {"PreToolUse": n2_groups}}, indent=2) + "\n", encoding="utf-8"
    )
    _, n2_cnt, n2_err = build_repaired_hooks_json(
        hp_n2, windows=True, env=py_launcher_env, cwd=n2_dir
    )
    assert n2_err is None and n2_cnt == 1, (n2_cnt, n2_err)


def test_dr2_r26_b1_b2_b3_b4_n1_n2_uv_users_bin_exact_event_py_mismatch_isolated_path_matcher_dedup_and_ucrt_digits(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 26 regression suite:
    - R26-B1: Windows drive-root `uv` paths under `/Users/<user>/.local/bin/python3.11` are
      NOT classified as POSIX-only; POSIX repair preserves them in `commandWindows` (0
      subsequent Windows repairs), while blocking dual-platform fault overrides alongside a
      verified sibling are surgically disabled in place on the target OS (0 blocking
      diagnostics, closing R24-B3 cleanly in both directions).
    - R26-B2: `handler_other_platform_command()` requires exact canonical event matching for
      implicit preservation (`None` / missing event, `pre_tool_use`, `--event=pretooluse` are
      NEVER preserved into `commandWindows` / `command`), leaving 0 blocking diagnostics in
      both repair directions.
    - R26-B3: `assess_hook_startability()` validates static event mismatches (wrong event,
      missing event) BEFORE returning `indeterminate` for dynamic `py`/`py.exe`/`pyw.exe`
      launchers.
    - R26-B4: Isolated Windows PATH fixture passes even when a simulated Linux PATH directory
      contains an extensionless `python3`.
    - R26-N1: Identical-command deduplication during implicit preservation uses semantic
      matcher coverage (omitted matcher vs `matcher: "*"` and restricted candidates covered
      by unconditional siblings) in both directions.
    - R26-N2: `_parse_cpython_int_opt` matches the exact 18 Windows UCRT-accepted BMP decimal
      digit blocks: `tracemalloc=𝟏` (U+1D7CF), `tracemalloc=߁` (U+07C1), and
      `int_max_str_digits=𝟏000` classify as `fault` (never qualifying as opposite-platform
      siblings), while supported Windows Unicode forms (`１`, `١`, `६`) stay `indeterminate`.
    """
    from tokenpak import _codex_hook_cmd as hook_cmd_mod
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        handler_other_platform_command,
        has_fatal_python_hook_syntax_or_options,
        looks_posix_only_command,
        select_codex_effective_command,
    )
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    ps_cur_py = f"& '{_use_windows_python(tmp_path, monkeypatch)}'"
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"

    # --- R26-B1: Windows `uv` `/Users/<user>/.local/bin/python3.11` preserved on POSIX repair ---
    uv_win_path = "/Users/demo/.local/bin/python3.11"
    uv_win_cmd = f"{uv_win_path} -m tokenpak.companion.codex.hook_runner PreToolUse"
    assert not looks_posix_only_command(uv_win_cmd)
    b1_dir = tmp_path / "r26_b1_uv_win"
    b1_dir.mkdir()
    hp_uv = b1_dir / "hooks_uv.json"
    hp_uv.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": uv_win_cmd},
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                                },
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_macos_rep if windows is False else valid_win_cmd,
        )
        uv_p_txt, uv_p_n, uv_p_err = build_repaired_hooks_json(
            hp_uv, windows=False, env=py_env, cwd=b1_dir
        )
    assert uv_p_err is None and uv_p_n == 1 and uv_p_txt is not None
    h0_uv = json.loads(uv_p_txt)["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_uv["command"] == fake_macos_rep and h0_uv.get("commandWindows") == uv_win_cmd, h0_uv
    # Simulate Windows where `/Users/demo/.local/bin/python3.11` resolves to a real executable:
    hp_uv.write_text(uv_p_txt, encoding="utf-8")
    orig_resolve_explicit = hook_cmd_mod._resolve_explicit_file
    with monkeypatch.context() as mp:
        mp.setattr(
            hook_cmd_mod,
            "_resolve_explicit_file",
            lambda p, *, is_windows, pathext, _o=orig_resolve_explicit: (
                p
                if (
                    is_windows
                    and p.replace("\\", "/").endswith("/Users/demo/.local/bin/python3.11")
                )
                else _o(p, is_windows=is_windows, pathext=pathext)
            ),
        )
        _, uv_w_n, uv_w_err = build_repaired_hooks_json(hp_uv, windows=True, env=py_env, cwd=b1_dir)
    assert uv_w_err is None and uv_w_n == 0, (uv_w_n, uv_w_err)

    # Symmetric POSIX blocking-override cleanup alongside verified POSIX sibling:
    posix_bin = b1_dir / "posix_bin"
    posix_bin.mkdir()
    (posix_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(posix_bin / "python3", 0o755)
    posix_env = {"PATH": str(posix_bin)}
    hp_sym = b1_dir / "hooks_sym_posix_blk.json"
    hp_sym.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/opt/deleted-venv/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                    "commandWindows": valid_win_cmd,
                                    "onFailure": "block",
                                },
                                {
                                    "type": "command",
                                    "command": "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                    "commandWindows": " ",
                                    "onFailure": "block",
                                },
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
    sym_txt, sym_n, sym_err = build_repaired_hooks_json(
        hp_sym, windows=False, env=posix_env, cwd=b1_dir
    )
    assert sym_err is None and sym_n == 1 and sym_txt is not None
    sym_doc = json.loads(sym_txt)
    h0_sym = sym_doc["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_sym["command"] == "" and h0_sym["commandWindows"] == valid_win_cmd, h0_sym
    rep_sym, blk_sym = classify_event_tokenpak_faults(
        "PreToolUse", sym_doc["hooks"]["PreToolUse"], is_windows=False, env=posix_env, cwd=b1_dir
    )
    assert rep_sym == [] and blk_sym == [], (rep_sym, blk_sym)
    # Mixed-ownership blocking handler (`team-hook.sh` + broken TokenPak `commandWindows`)
    # stays in `blocking_manual` (not `repairable`) so `_merge_hooks(only_broken=True)` never loops:
    mixed_blk_groups = [
        {
            "hooks": [
                {
                    "type": "command",
                    "command": "team-hook.sh",
                    "commandWindows": "/Users/alex/old/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                    "onFailure": "block",
                },
                {"type": "command", "command": "", "commandWindows": valid_win_cmd},
            ]
        }
    ]
    rep_mix, blk_mix = classify_event_tokenpak_faults(
        "PreToolUse", mixed_blk_groups, is_windows=True, env=py_env, cwd=b1_dir
    )
    assert rep_mix == [] and len(blk_mix) == 1, (rep_mix, blk_mix)

    # --- R26-B2: Missing/wrong-case events NEVER preserved implicitly (both directions) ---
    b2_dir = tmp_path / "r26_b2_exact_event"
    b2_dir.mkdir()
    for bad_ev_suffix in ("", " pre_tool_use", " --event=pretooluse"):
        bad_win_cand = f"{ps_cur_py} -m tokenpak.companion.codex.hook_runner{bad_ev_suffix}"
        assert (
            handler_other_platform_command(
                {"type": "command", "command": bad_win_cand},
                is_windows=False,
                canon_ev="PreToolUse",
            )
            == ""
        ), bad_ev_suffix
        hp_p = b2_dir / f"posix_bad_ev_{len(bad_ev_suffix)}.json"
        hp_p.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": bad_win_cand,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "",
                                        "commandWindows": valid_win_cmd,
                                    },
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
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_cmd
                ),
            )
            p_txt, p_n, p_err = build_repaired_hooks_json(
                hp_p, windows=False, env=py_env, cwd=b2_dir
            )
        assert p_err is None and p_n == 1 and p_txt is not None
        p_doc = json.loads(p_txt)
        assert p_doc["hooks"]["PreToolUse"][0]["hooks"][0].get("commandWindows") == " ", (
            bad_ev_suffix,
            p_doc,
        )
        rep_w, blk_w = classify_event_tokenpak_faults(
            "PreToolUse", p_doc["hooks"]["PreToolUse"], is_windows=True, env=py_env, cwd=b2_dir
        )
        assert rep_w == [] and blk_w == [], (bad_ev_suffix, rep_w, blk_w)

        bad_posix_cand = f"python3 -m tokenpak.companion.codex.hook_runner{bad_ev_suffix}"
        assert (
            handler_other_platform_command(
                {"type": "command", "command": bad_posix_cand},
                is_windows=True,
                canon_ev="PreToolUse",
            )
            == ""
        ), bad_ev_suffix
        hp_w = b2_dir / f"win_bad_ev_{len(bad_ev_suffix)}.json"
        hp_w.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": bad_posix_cand,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                        "commandWindows": " ",
                                    },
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
        win_iso_env = {"PATH": str(b2_dir)}
        w_txt, w_n, w_err = build_repaired_hooks_json(
            hp_w, windows=True, env=win_iso_env, cwd=b2_dir
        )
        assert w_err is None and w_n == 1 and w_txt is not None
        w_doc = json.loads(w_txt)
        h0_b2w = w_doc["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_b2w["command"] == "" and h0_b2w.get("commandWindows") == valid_win_cmd, (
            bad_ev_suffix,
            h0_b2w,
        )
        rep_p, blk_p = classify_event_tokenpak_faults(
            "PreToolUse", w_doc["hooks"]["PreToolUse"], is_windows=False, env=posix_env, cwd=b2_dir
        )
        assert rep_p == [] and blk_p == [], (bad_ev_suffix, rep_p, blk_p)

    # --- R26-B3: `py`/`py.exe`/`pyw.exe` report `fault` on wrong or missing event ---
    b3_dir = tmp_path / "r26_b3_py_event_mismatch"
    b3_dir.mkdir()
    fake_py_exe = b3_dir / "py.exe"
    fake_pyw_exe = b3_dir / "pyw.exe"
    fake_py_exe.write_text("stub", encoding="utf-8")
    fake_pyw_exe.write_text("stub", encoding="utf-8")
    py_dir_env = {"PATH": str(b3_dir)}
    for py_bad_cmd in (
        f"& '{fake_py_exe}' -3.10 -m tokenpak.companion.codex.hook_runner Stop",
        f"& '{fake_pyw_exe}' -3.10 -m tokenpak.companion.codex.hook_runner Stop",
        f"& '{fake_py_exe}' -3.10 -m tokenpak.companion.codex.hook_runner",
        "py -3.10 -m tokenpak.companion.codex.hook_runner Stop",
        "pyw -3.10 -m tokenpak.companion.codex.hook_runner",
    ):
        st_pb, _ = assess_hook_startability(
            py_bad_cmd, windows=True, env=py_dir_env, expected_event="PreToolUse"
        )
        assert st_pb == "fault", (py_bad_cmd, st_pb)
        hp_pb = b3_dir / "hooks_py_bad.json"
        hp_pb.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [{"hooks": [{"type": "command", "command": py_bad_cmd}]}]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n_pb, err_pb = build_repaired_hooks_json(hp_pb, windows=True, env=py_dir_env, cwd=b3_dir)
        assert err_pb is None and n_pb == 1, (py_bad_cmd, n_pb, err_pb)
    # Matching event with `py.exe` still stays `indeterminate` (never falsely repaired):
    assert (
        assess_hook_startability(
            f"& '{fake_py_exe}' -3.10 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_dir_env,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )

    # --- R26-B4: Simulated Linux PATH containing extensionless `python3` does not break isolated env ---
    b4_dir = tmp_path / "r26_b4_linux_path"
    b4_dir.mkdir()
    linux_like_bin = b4_dir / "linux_bin"
    linux_like_bin.mkdir()
    (linux_like_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(linux_like_bin / "python3", 0o755)
    isolated_win_bin = b4_dir / "win_bin"
    isolated_win_bin.mkdir()
    (isolated_win_bin / "python.exe").write_text("stub", encoding="utf-8")
    # Confirm extensionless `python3` WOULD resolve under linux_like_bin, while isolated_win_bin fails cleanly:
    assert (
        assess_hook_startability(
            "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env={"PATH": str(linux_like_bin)},
            expected_event="PreToolUse",
        )[0]
        == "verified"
    )
    assert (
        assess_hook_startability(
            "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env={"PATH": str(isolated_win_bin)},
            expected_event="PreToolUse",
        )[0]
        == "fault"
    )

    # --- R26-N1: Semantic matcher coverage deduplicates identical commands across omitted vs `*` & restricted ---
    n1_dir = tmp_path / "r26_n1_matcher_dedup"
    n1_dir.mkdir()
    shared_win_cmd = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    shared_posix_cmd = (
        "/opt/shared-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    # 1. POSIX repair: omitted matcher (slot 0) + `matcher: "*"` (slot 1) with identical Windows cmd -> 1 Win exec:
    for case_lbl, g0, g1 in (
        (
            "omitted_vs_star",
            {"hooks": [{"type": "command", "command": shared_win_cmd}]},
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": "", "commandWindows": shared_win_cmd}],
            },
        ),
        (
            "restricted_vs_uncond",
            {"matcher": "^Bash$", "hooks": [{"type": "command", "command": shared_win_cmd}]},
            {"hooks": [{"type": "command", "command": "", "commandWindows": shared_win_cmd}]},
        ),
    ):
        hp_n1p = n1_dir / f"posix_{case_lbl}.json"
        hp_n1p.write_text(json.dumps({"hooks": {"PreToolUse": [g0, g1]}}, indent=2) + "\n")
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_cmd
                ),
            )
            txt_p, n_p, err_p = build_repaired_hooks_json(
                hp_n1p, windows=False, env=py_env, cwd=n1_dir
            )
        assert err_p is None and n_p == 1 and txt_p is not None, (case_lbl, n_p, err_p)
        doc_p = json.loads(txt_p)
        win_eff = [
            select_codex_effective_command(h, is_windows=True)[1]
            for grp in doc_p["hooks"]["PreToolUse"]
            for h in grp["hooks"]
            if select_codex_effective_command(h, is_windows=True)[1]
        ]
        assert win_eff == [shared_win_cmd], (case_lbl, win_eff, doc_p)

    # 2. Windows repair: omitted matcher vs `matcher: "*"` and restricted vs unconditional -> 1 POSIX exec:
    for case_lbl, g0, g1 in (
        (
            "omitted_vs_star",
            {"hooks": [{"type": "command", "command": shared_posix_cmd}]},
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": shared_posix_cmd, "commandWindows": " "}],
            },
        ),
        (
            "restricted_vs_uncond",
            {"matcher": "^Bash$", "hooks": [{"type": "command", "command": shared_posix_cmd}]},
            {"hooks": [{"type": "command", "command": shared_posix_cmd, "commandWindows": " "}]},
        ),
    ):
        hp_n1w = n1_dir / f"win_{case_lbl}.json"
        hp_n1w.write_text(json.dumps({"hooks": {"PreToolUse": [g0, g1]}}, indent=2) + "\n")
        txt_w, n_w, err_w = build_repaired_hooks_json(
            hp_n1w, windows=True, env={"PATH": str(isolated_win_bin)}, cwd=n1_dir
        )
        assert err_w is None and n_w == 1 and txt_w is not None, (case_lbl, n_w, err_w)
        doc_w = json.loads(txt_w)
        posix_eff = [
            select_codex_effective_command(h, is_windows=False)[1]
            for grp in doc_w["hooks"]["PreToolUse"]
            for h in grp["hooks"]
            if select_codex_effective_command(h, is_windows=False)[1]
        ]
        assert posix_eff == [shared_posix_cmd], (case_lbl, posix_eff, doc_w)

    # --- R26-N2: Exact 18 UCRT decimal blocks — reject NKo/astral digits, preserve BMP UCRT digits ---
    for non_ucrt_opt in (
        "tracemalloc=\U0001d7cf",  # Mathematical Bold Digit One (U+1D7CF)
        "tracemalloc=\u07c1",  # NKo Digit One (U+07C1)
        "int_max_str_digits=\U0001d7cf000",  # U+1D7CF + ASCII 000
        "int_max_str_digits=\u07c1000",  # U+07C1 + ASCII 000
    ):
        cmd_nu = f"{ps_cur_py} -X {non_ucrt_opt} -m tokenpak.companion.codex.hook_runner PreToolUse"
        assert (
            assess_hook_startability(cmd_nu, windows=True, env=py_env, expected_event="PreToolUse")[
                0
            ]
            == "fault"
        ), non_ucrt_opt
        assert has_fatal_python_hook_syntax_or_options(cmd_nu, windows=True) is True, non_ucrt_opt
    for ucrt_ok_opt in (
        "tracemalloc=\uff11",  # Fullwidth 1
        "tracemalloc=\u0661",  # Arabic-Indic 1
        "tracemalloc=\u096c",  # Devanagari 6
        "int_max_str_digits=\uff16\uff14\uff10",
    ):
        cmd_ok = f"{ps_cur_py} -X {ucrt_ok_opt} -m tokenpak.companion.codex.hook_runner PreToolUse"
        assert (
            assess_hook_startability(cmd_ok, windows=True, env=py_env, expected_event="PreToolUse")[
                0
            ]
            == "indeterminate"
        ), ucrt_ok_opt
        assert has_fatal_python_hook_syntax_or_options(cmd_ok, windows=True) is False, ucrt_ok_opt


def test_dr2_r27_b1_b2_b3_n1_drive_root_cwd_none_failure_policy_dedup_quoted_event_and_merge_matcher_parity(
    tmp_path: Path, monkeypatch, capsys
):
    r"""DR-2 Round 27 regression suite:
    - R27-B1: Windows drive-root-relative paths (`/Users/...`, `\Users\...`) resolve against
      the active Windows drive anchor even under production default `cwd=None`:
      * Deleted `/Users/alex/old/bin/python3` (`onFailure: "block"`) alongside a verified
        Windows sibling fails companion doctor, emits a launcher warning, and repairs in 1
        pass via `repair_stale_codex_hooks(..., cwd=None)` leaving 0 stale blocking handlers.
      * Working Windows `uv` shims (`/Users/demo/.local/bin/python3.11`) verify cleanly
        with `cwd=None` (0 follow-up Windows repairs).
      * Cwd-relative `./...` paths remain conservatively `indeterminate` with `cwd=None`.
    - R27-B2: Deduplication in surgical repair preserves stronger `onFailure` policy in BOTH
      directions (`onFailure: "block"` omitted matcher + `onFailure: "continue"` `matcher: "*"`
      keeps blocking protection active; `continue` candidate covered by `block` sibling and
      `block` covered by `block` deduplicate cleanly to 1).
    - R27-B3: Independently provable static event mismatches (`Stop`, missing event,
      `pre_tool_use`, `--event=Stop`) return `fault` BEFORE the Windows single-quoted arg
      early return (`py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner Stop` ->
      `fault`, 1 diagnostic, 1 repair), while matching events and shell-expanding options
      stay conservatively `indeterminate`.
    - R27-N1: Companion merge (`_merge_hooks`, BOTH `only_broken=True` and `only_broken=False`)
      applies the exact same semantic matcher + `onFailure` coverage rules as surgical repair
      (omitted vs `*` and restricted vs unconditional -> strictly 1 Windows execution;
      differing `onFailure: "block"` vs `"continue"` preserves blocking protection and stays
      idempotent).
    """
    from tokenpak import _codex_hook_cmd as hook_cmd_mod
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
        repair_stale_codex_hooks,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    ps_cur_py = f"& '{cur_py}'"
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"

    # --- R27-B1: Drive-root-relative Windows paths under production default `cwd=None` ---
    b1_dir = tmp_path / "r27_b1_drive_root_cwd_none"
    b1_dir.mkdir()
    deleted_macos_cmd = (
        "/Users/alex/old/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    deleted_bs_cmd = (
        r"\Users\alex\old\bin\python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    assert (
        assess_hook_startability(
            deleted_macos_cmd, windows=True, env=py_env, cwd=None, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    assert (
        assess_hook_startability(
            deleted_bs_cmd, windows=True, env=py_env, cwd=None, expected_event="PreToolUse"
        )[0]
        == "fault"
    )
    # Cwd-relative path MUST stay conservative `indeterminate` when `cwd=None`:
    assert (
        assess_hook_startability(
            "./.venv/Scripts/python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=py_env,
            cwd=None,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )

    codex_home_b1 = b1_dir / "codex_home"
    codex_home_b1.mkdir()
    hooks_b1 = codex_home_b1 / "hooks.json"
    hooks_b1.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": deleted_macos_cmd,
                                    "onFailure": "block",
                                },
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": valid_win_cmd,
                                    "onFailure": "block",
                                },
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_macos_rep if windows is False else valid_win_cmd,
        )
        p_txt, p_n, p_err = build_repaired_hooks_json(hooks_b1, windows=False, env=py_env, cwd=None)
    assert p_err is None and p_n == 1 and p_txt is not None
    hooks_b1.write_text(p_txt, encoding="utf-8")

    # On Windows with default `cwd=None`: companion doctor fails, launcher warns, and
    # `repair_stale_codex_hooks(..., cwd=None)` cleans up the stale blocking override in 1 pass:
    b1_env = {**py_env, "CODEX_HOME": str(codex_home_b1)}
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks.os, "name", "nt")
        mp.setattr(companion_doctor, "_selected_codex_home", lambda: codex_home_b1)
        tok = companion_doctor._ACTIVE_PER_LAUNCH_SHARED.set(True)
        try:
            ok_before, msg_before = companion_doctor.check_hooks_json()
        finally:
            companion_doctor._ACTIVE_PER_LAUNCH_SHARED.reset(tok)
    assert ok_before is False and "PreToolUse" in msg_before, (ok_before, msg_before)

    capsys.readouterr()
    windows_launcher._warn_stale_hooks(b1_env)
    warn_before = capsys.readouterr().err
    assert "doctor --fix" in warn_before, warn_before

    repaired_n, repaired_path, repair_err = repair_stale_codex_hooks(
        codex_home_b1, env=b1_env, cwd=None, windows=True
    )
    assert repair_err is None and repaired_n == 1 and repaired_path == hooks_b1, (
        repaired_n,
        repaired_path,
        repair_err,
    )
    after_doc = json.loads(hooks_b1.read_text(encoding="utf-8"))
    h0_after = after_doc["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_after["command"] == fake_macos_rep and h0_after["commandWindows"] == " ", h0_after

    # Post-repair verification with default `cwd=None`: 0 repairs, 0 warnings, doctor passes!
    rep_after, blk_after = classify_event_tokenpak_faults(
        "PreToolUse", after_doc["hooks"]["PreToolUse"], is_windows=True, env=b1_env
    )
    assert rep_after == [] and blk_after == [], (rep_after, blk_after)
    assert repair_stale_codex_hooks(codex_home_b1, env=b1_env, cwd=None, windows=True)[0] == 0
    with monkeypatch.context() as mp:
        mp.setattr(codex_hooks.os, "name", "nt")
        mp.setattr(companion_doctor, "_selected_codex_home", lambda: codex_home_b1)
        tok = companion_doctor._ACTIVE_PER_LAUNCH_SHARED.set(True)
        try:
            ok_after, msg_after = companion_doctor.check_hooks_json()
        finally:
            companion_doctor._ACTIVE_PER_LAUNCH_SHARED.reset(tok)
    assert ok_after is True, (ok_after, msg_after)
    capsys.readouterr()
    windows_launcher._warn_stale_hooks(b1_env)
    assert capsys.readouterr().err == ""

    # Working Windows `uv` shim under `/Users/demo/.local/bin/python3.11` still verifies
    # cleanly with default `cwd=None` (0 follow-up Windows repairs):
    uv_win_cmd = (
        "/Users/demo/.local/bin/python3.11 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    hooks_uv = b1_dir / "hooks_uv_cwd_none.json"
    hooks_uv.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": fake_macos_rep,
                                    "commandWindows": uv_win_cmd,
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
    orig_resolve_explicit = hook_cmd_mod._resolve_explicit_file
    with monkeypatch.context() as mp:
        mp.setattr(
            hook_cmd_mod,
            "_resolve_explicit_file",
            lambda p, *, is_windows, pathext, _o=orig_resolve_explicit: (
                p + ".exe"
                if (
                    is_windows
                    and p.replace("\\", "/").endswith("/Users/demo/.local/bin/python3.11")
                )
                else _o(p, is_windows=is_windows, pathext=pathext)
            ),
        )
        st_uv, _ = assess_hook_startability(
            uv_win_cmd, windows=True, env=py_env, cwd=None, expected_event="PreToolUse"
        )
        assert st_uv == "verified", st_uv
        _, uv_n, uv_err = build_repaired_hooks_json(hooks_uv, windows=True, env=py_env, cwd=None)
        assert uv_err is None and uv_n == 0, (uv_n, uv_err)

    # --- R27-B2: Deduplication preserves stronger `onFailure` policy in BOTH directions ---
    b2_dir = tmp_path / "r27_b2_onfailure_dedup"
    b2_dir.mkdir()
    isolated_win_bin = b2_dir / "win_bin"
    isolated_win_bin.mkdir()
    (isolated_win_bin / "python.exe").write_text("stub", encoding="utf-8")
    iso_win_env = {"PATH": str(isolated_win_bin)}
    shared_win_cmd = f"{ps_cur_py} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    shared_posix_cmd = (
        "/opt/shared-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )

    # 1. POSIX repair: omitted matcher (`onFailure: "block"`) + `matcher: "*"` (`onFailure: "continue"`)
    # MUST keep blocking handler active on Windows (NEVER suppress to `" "`).
    hp_b2p_keep = b2_dir / "posix_block_vs_continue.json"
    hp_b2p_keep.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": shared_win_cmd,
                                    "onFailure": "block",
                                }
                            ]
                        },
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": shared_win_cmd,
                                    "onFailure": "continue",
                                }
                            ],
                        },
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda event, *, windows=None: fake_macos_rep if windows is False else valid_win_cmd,
        )
        txt_b2p, n_b2p, err_b2p = build_repaired_hooks_json(
            hp_b2p_keep, windows=False, env=py_env, cwd=None
        )
    assert err_b2p is None and n_b2p == 1 and txt_b2p is not None
    doc_b2p = json.loads(txt_b2p)
    h0_b2p = doc_b2p["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b2p.get("commandWindows") == shared_win_cmd and h0_b2p.get("onFailure") == "block", (
        h0_b2p
    )

    # 2. Windows repair (reverse direction): omitted matcher (`onFailure: "block"`) +
    # `matcher: "*"` (`onFailure: "continue"`) MUST keep blocking handler active on POSIX.
    hp_b2w_keep = b2_dir / "win_block_vs_continue.json"
    hp_b2w_keep.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": shared_posix_cmd,
                                    "onFailure": "block",
                                }
                            ]
                        },
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": shared_posix_cmd,
                                    "commandWindows": " ",
                                    "onFailure": "continue",
                                }
                            ],
                        },
                    ]
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    txt_b2w, n_b2w, err_b2w = build_repaired_hooks_json(
        hp_b2w_keep, windows=True, env=iso_win_env, cwd=None
    )
    assert err_b2w is None and n_b2w == 1 and txt_b2w is not None
    doc_b2w = json.loads(txt_b2w)
    h0_b2w = doc_b2w["hooks"]["PreToolUse"][0]["hooks"][0]
    assert h0_b2w["command"] == shared_posix_cmd and h0_b2w.get("onFailure") == "block", h0_b2w

    # 3. Controls: `continue` covered by `block` AND `block` covered by `block` DO deduplicate
    # cleanly to 1 execution (with blocking protection preserved!) in BOTH directions:
    for cand_fail, sib_fail in (("continue", "block"), ("block", "block")):
        hp_ctl_p = b2_dir / f"posix_ctl_{cand_fail}_{sib_fail}.json"
        hp_ctl_p.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": shared_win_cmd,
                                        "onFailure": cand_fail,
                                    }
                                ]
                            },
                            {
                                "matcher": "*",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "",
                                        "commandWindows": shared_win_cmd,
                                        "onFailure": sib_fail,
                                    }
                                ],
                            },
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda event, *, windows=None: (
                    fake_macos_rep if windows is False else valid_win_cmd
                ),
            )
            t_cp, n_cp, e_cp = build_repaired_hooks_json(
                hp_ctl_p, windows=False, env=py_env, cwd=None
            )
        assert e_cp is None and n_cp == 1 and t_cp is not None
        d_cp = json.loads(t_cp)
        active_win_cp = [
            h
            for g in d_cp["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if select_codex_effective_command(h, is_windows=True)[1]
        ]
        assert len(active_win_cp) == 1 and active_win_cp[0].get("onFailure") == "block", (
            cand_fail,
            sib_fail,
            active_win_cp,
        )

        hp_ctl_w = b2_dir / f"win_ctl_{cand_fail}_{sib_fail}.json"
        hp_ctl_w.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": shared_posix_cmd,
                                        "onFailure": cand_fail,
                                    }
                                ]
                            },
                            {
                                "matcher": "*",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": shared_posix_cmd,
                                        "commandWindows": " ",
                                        "onFailure": sib_fail,
                                    }
                                ],
                            },
                        ]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        t_cw, n_cw, e_cw = build_repaired_hooks_json(
            hp_ctl_w, windows=True, env=iso_win_env, cwd=None
        )
        assert e_cw is None and n_cw == 1 and t_cw is not None
        d_cw = json.loads(t_cw)
        active_pos_cw = [
            h
            for g in d_cw["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if select_codex_effective_command(h, is_windows=False)[1]
        ]
        assert len(active_pos_cw) == 1 and active_pos_cw[0].get("onFailure") == "block", (
            cand_fail,
            sib_fail,
            active_pos_cw,
        )

    # --- R27-B3: Quoted launcher options must NOT conceal static event faults ---
    b3_dir = tmp_path / "r27_b3_quoted_launcher_event"
    b3_dir.mkdir()
    fake_py_exe = b3_dir / "py.exe"
    fake_py_exe.write_text("stub", encoding="utf-8")
    py_launcher_env = {"PATH": str(b3_dir)}
    for bad_q_cmd in (
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner Stop",
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner",
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner pre_tool_use",
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner --event=Stop",
        f"{ps_cur_py} -X 'utf8' -m tokenpak.companion.codex.hook_runner Stop",
    ):
        env_use = py_env if bad_q_cmd.startswith("&") else py_launcher_env
        st_q, rsn_q = assess_hook_startability(
            bad_q_cmd, windows=True, env=env_use, cwd=None, expected_event="PreToolUse"
        )
        assert st_q == "fault", (bad_q_cmd, st_q, rsn_q)
        rep_q, blk_q = classify_event_tokenpak_faults(
            "PreToolUse",
            [{"hooks": [{"type": "command", "command": bad_q_cmd}]}],
            is_windows=True,
            env=env_use,
        )
        assert len(rep_q) == 1 and blk_q == [], (bad_q_cmd, rep_q, blk_q)
        hp_q = b3_dir / "hooks_q.json"
        hp_q.write_text(
            json.dumps(
                {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": bad_q_cmd}]}]}},
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n_q, err_q = build_repaired_hooks_json(hp_q, windows=True, env=env_use, cwd=None)
        assert err_q is None and n_q == 1, (bad_q_cmd, n_q, err_q)

    # Matching event (including single-quoted `'PreToolUse'`) & shell-expanding options stay
    # conservatively `indeterminate` (0 false repairs):
    for ok_q_cmd in (
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner PreToolUse",
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner 'PreToolUse'",
        'py -3.10 -X "$OPT" -m tokenpak.companion.codex.hook_runner Stop',
    ):
        st_okq, rsn_okq = assess_hook_startability(
            ok_q_cmd, windows=True, env=py_launcher_env, cwd=None, expected_event="PreToolUse"
        )
        assert st_okq == "indeterminate", (ok_q_cmd, st_okq, rsn_okq)

    # --- R27-N1: Companion merge semantic matcher & `onFailure` parity with surgical repair ---
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": fake_macos_rep,
                        }
                    ]
                }
            ]
        }
    }
    for case_lbl, g0, g1 in (
        (
            "omitted_vs_star",
            {"hooks": [{"type": "command", "command": uv_win_cmd}]},
            {
                "matcher": "*",
                "hooks": [{"type": "command", "command": "", "commandWindows": uv_win_cmd}],
            },
        ),
        (
            "restricted_vs_uncond",
            {"matcher": "^Bash$", "hooks": [{"type": "command", "command": uv_win_cmd}]},
            {"hooks": [{"type": "command", "command": "", "commandWindows": uv_win_cmd}]},
        ),
    ):
        doc_n1 = {"hooks": {"PreToolUse": [g0, g1]}}
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", "posix")
                merged = codex_hooks._merge_hooks(doc_n1, posix_new_doc, only_broken=only_broken)
                # Confirm idempotency on second pass:
                merged_again = codex_hooks._merge_hooks(
                    merged, posix_new_doc, only_broken=only_broken
                )
            assert merged_again == merged, (case_lbl, only_broken)
            win_eff = [
                select_codex_effective_command(h, is_windows=True)[1]
                for grp in merged["hooks"]["PreToolUse"]
                for h in grp["hooks"]
                if select_codex_effective_command(h, is_windows=True)[1]
            ]
            assert win_eff == [uv_win_cmd], (case_lbl, only_broken, win_eff, merged)

    # Companion merge ALSO preserves `onFailure: "block"` against an `onFailure: "continue"`
    # sibling under omitted vs `*` matchers across both `only_broken=True` and `False`:
    doc_n1_blk = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": uv_win_cmd,
                            "onFailure": "block",
                        }
                    ]
                },
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": uv_win_cmd,
                            "onFailure": "continue",
                        }
                    ],
                },
            ]
        }
    }
    for only_broken in (True, False):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "posix")
            merged_blk = codex_hooks._merge_hooks(
                doc_n1_blk, posix_new_doc, only_broken=only_broken
            )
            assert (
                codex_hooks._merge_hooks(merged_blk, posix_new_doc, only_broken=only_broken)
                == merged_blk
            ), only_broken
        blocking_win = [
            h
            for grp in merged_blk["hooks"]["PreToolUse"]
            for h in grp["hooks"]
            if select_codex_effective_command(h, is_windows=True)[1] == uv_win_cmd
            and is_blocking_failure_handler(h)
        ]
        assert len(blocking_win) == 1, (only_broken, merged_blk)


def test_dr2_r28_b1_b2_b3_n1_active_blocking_position_direct_win_null_override_order_independent_merge_and_rel_path_event_fault(
    tmp_path: Path, monkeypatch, capsys
):
    r"""DR-2 Round 28 regression suite:
    - R28-B1: Companion merge preserves `onFailure: "block"` on the active platform
      replacement AND retains its original slot position BEFORE subsequent user hooks
      across BOTH merge modes (`only_broken=True`/`False`) and BOTH directions
      (`is_windows=True` & `False`), without splitting synchronous blocking handlers.
    - R28-B2: Direct Windows diagnostics and repair (`cwd=None`, NO prior POSIX repair)
      clean up a stale blocking `/Users/alex/old/bin/python3` handler alongside a verified
      Windows sibling when `commandWindows` is absent, `"commandWindows": null`, or
      `"command_windows": null`, leaving `command` byte-identical for POSIX and `0`
      remaining blocking faults.
    - R28-B3: Opposite-platform deduplication in companion merge is order-independent and
      single-pass idempotent across `[continue, block]` vs `[block, continue]` (strictly 1
      opposite-platform execution with `onFailure: "block"` on Pass 1 and Pass 2) in BOTH
      merge modes and BOTH repair directions.
    - R28-N1: Independently provable static event mismatches (`py -3.10 -X 'utf8' -m ... Stop`
      and missing-event variant) return `fault` (1 diagnostic, 1 repair) even with a
      relative `PATH` entry (`PATH=.;C:\Windows`) and `cwd=None`, while matching events
      stay conservatively `indeterminate`.
    """
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import doctor as companion_doctor
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.companion.codex import windows_launcher
    from tokenpak.harnesses.codex import (
        build_repaired_hooks_json,
        codex_hook_command,
        repair_stale_codex_hooks,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    uv_win_cmd = (
        "/Users/demo/.local/bin/python3.11 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_hook = {"type": "command", "command": "team-audit-hook"}

    posix_new_doc = {
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": fake_macos_rep}]}]}
    }
    win_new_doc = {
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": valid_win_cmd}]}]}
    }

    # --- R28-B1: Active blocking policy + slot position preserved across both modes & OSes ---
    # 1. POSIX merge (`is_windows=False`): broken blocking handler before user_hook
    doc_b1_posix = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": uv_win_cmd, "onFailure": "block"},
                        user_hook,
                    ]
                }
            ]
        }
    }
    for only_broken in (True, False):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "posix")
            m_p = codex_hooks._merge_hooks(doc_b1_posix, posix_new_doc, only_broken=only_broken)
            assert codex_hooks._merge_hooks(m_p, posix_new_doc, only_broken=only_broken) == m_p
        slots_p = m_p["hooks"]["PreToolUse"][0]["hooks"]
        assert len(slots_p) == 2 and slots_p[1] == user_hook, (only_broken, slots_p)
        assert slots_p[0]["command"] == fake_macos_rep, (only_broken, slots_p[0])
        assert slots_p[0].get("commandWindows") == uv_win_cmd, (only_broken, slots_p[0])
        assert is_blocking_failure_handler(slots_p[0]), (only_broken, slots_p[0])

    # 2. Windows merge (`is_windows=True`): broken AND already-working blocking handler before user_hook
    for state_lbl, win_slot in (
        (
            "broken_win_slot",
            {
                "type": "command",
                "command": fake_macos_rep,
                "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "working_win_slot",
            {
                "type": "command",
                "command": fake_macos_rep,
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        doc_b1_win = {"hooks": {"PreToolUse": [{"hooks": [win_slot, user_hook]}]}}
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", "nt")
                m_w = codex_hooks._merge_hooks(doc_b1_win, win_new_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_w, win_new_doc, only_broken=only_broken) == m_w
            slots_w = m_w["hooks"]["PreToolUse"][0]["hooks"]
            assert len(slots_w) == 2 and slots_w[1] == user_hook, (state_lbl, only_broken, slots_w)
            assert slots_w[0]["command"] == fake_macos_rep, (state_lbl, only_broken, slots_w[0])
            assert slots_w[0].get("commandWindows") == valid_win_cmd, (
                state_lbl,
                only_broken,
                slots_w[0],
            )
            assert is_blocking_failure_handler(slots_w[0]), (state_lbl, only_broken, slots_w[0])

    # --- R28-B2: Direct Windows repair (`cwd=None`, NO prior POSIX repair) for absent & null overrides ---
    deleted_macos_cmd = (
        "/Users/alex/old/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for case_name, extra_fields, expected_win_key in (
        ("absent_override", {}, "commandWindows"),
        ("null_camel", {"commandWindows": None}, "commandWindows"),
        ("null_snake", {"command_windows": None}, "command_windows"),
    ):
        case_home = tmp_path / f"r28_b2_{case_name}"
        case_home.mkdir()
        hooks_path = case_home / "hooks.json"
        hooks_path.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": deleted_macos_cmd,
                                        **extra_fields,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "",
                                        "commandWindows": valid_win_cmd,
                                        "onFailure": "block",
                                    },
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
        case_env = {**py_env, "CODEX_HOME": str(case_home)}
        doc_pre = json.loads(hooks_path.read_text(encoding="utf-8"))
        rep_pre, blk_pre = classify_event_tokenpak_faults(
            "PreToolUse", doc_pre["hooks"]["PreToolUse"], is_windows=True, env=case_env, cwd=None
        )
        assert len(rep_pre) == 1 and blk_pre == [], (case_name, rep_pre, blk_pre)

        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setattr(companion_doctor, "_selected_codex_home", lambda _h=case_home: _h)
            tok = companion_doctor._ACTIVE_PER_LAUNCH_SHARED.set(True)
            try:
                ok_pre, msg_pre = companion_doctor.check_hooks_json()
            finally:
                companion_doctor._ACTIVE_PER_LAUNCH_SHARED.reset(tok)
        assert ok_pre is False and "doctor --fix" in msg_pre and "manually" not in msg_pre, (
            case_name,
            ok_pre,
            msg_pre,
        )

        capsys.readouterr()
        windows_launcher._warn_stale_hooks(case_env)
        warn_pre = capsys.readouterr().err
        assert "doctor --fix" in warn_pre and "manual cleanup" not in warn_pre, (
            case_name,
            warn_pre,
        )

        repaired_n, repaired_p, repair_err = repair_stale_codex_hooks(
            case_home, env=case_env, cwd=None, windows=True
        )
        assert repair_err is None and repaired_n == 1 and repaired_p == hooks_path, (
            case_name,
            repaired_n,
            repair_err,
        )
        doc_post = json.loads(hooks_path.read_text(encoding="utf-8"))
        h0_post = doc_post["hooks"]["PreToolUse"][0]["hooks"][0]
        assert h0_post["command"] == deleted_macos_cmd, (case_name, h0_post)
        assert h0_post.get(expected_win_key) == " ", (case_name, h0_post)
        assert not ("commandWindows" in h0_post and "command_windows" in h0_post), (
            case_name,
            h0_post,
        )
        assert h0_post.get("onFailure") == "block", (case_name, h0_post)

        rep_post, blk_post = classify_event_tokenpak_faults(
            "PreToolUse", doc_post["hooks"]["PreToolUse"], is_windows=True, env=case_env, cwd=None
        )
        assert rep_post == [] and blk_post == [], (case_name, rep_post, blk_post)
        assert repair_stale_codex_hooks(case_home, env=case_env, cwd=None, windows=True)[0] == 0

    # --- R28-B3: Order-independent & single-pass idempotent `[continue, block]` vs `[block, continue]` ---
    shared_posix_cmd = (
        "/opt/shared-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    for os_name, target_doc, shared_cmd, other_is_win in (
        ("posix", posix_new_doc, uv_win_cmd, True),
        ("nt", win_new_doc, shared_posix_cmd, False),
    ):
        for order_lbl, pair in (
            ("continue_then_block", ("continue", "block")),
            ("block_then_continue", ("block", "continue")),
        ):
            doc_ord = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": shared_cmd, "onFailure": pair[0]},
                                {"type": "command", "command": shared_cmd, "onFailure": pair[1]},
                            ]
                        }
                    ]
                }
            }
            for only_broken in (True, False):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    m1 = codex_hooks._merge_hooks(doc_ord, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                    m2_full = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
                assert m2 == m1, (os_name, order_lbl, only_broken, m1, m2)
                other_active_1 = [
                    h
                    for grp in m1["hooks"]["PreToolUse"]
                    for h in grp["hooks"]
                    if select_codex_effective_command(h, is_windows=other_is_win)[1]
                ]
                other_active_2 = [
                    h
                    for grp in m2_full["hooks"]["PreToolUse"]
                    for h in grp["hooks"]
                    if select_codex_effective_command(h, is_windows=other_is_win)[1]
                ]
                assert len(other_active_1) == 1 and is_blocking_failure_handler(
                    other_active_1[0]
                ), (os_name, order_lbl, only_broken, other_active_1, m1)
                assert len(other_active_2) == 1 and is_blocking_failure_handler(
                    other_active_2[0]
                ), (os_name, order_lbl, only_broken, other_active_2, m2_full)

    # --- R28-N1: Static event mismatch faults BEFORE relative-PATH early return (`cwd=None`) ---
    rel_path_env = {"PATH": r".;C:\Windows"}
    n1_dir = tmp_path / "r28_n1_rel_path"
    n1_dir.mkdir()
    for bad_rel_cmd in (
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner Stop",
        "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner",
        "py -3.10 -X utf8=2 -m tokenpak.companion.codex.hook_runner PreToolUse",
    ):
        st_rp, rsn_rp = assess_hook_startability(
            bad_rel_cmd, windows=True, env=rel_path_env, cwd=None, expected_event="PreToolUse"
        )
        assert st_rp == "fault", (bad_rel_cmd, st_rp, rsn_rp)
        rep_rp, blk_rp = classify_event_tokenpak_faults(
            "PreToolUse",
            [{"hooks": [{"type": "command", "command": bad_rel_cmd}]}],
            is_windows=True,
            env=rel_path_env,
            cwd=None,
        )
        assert len(rep_rp) == 1 and blk_rp == [], (bad_rel_cmd, rep_rp, blk_rp)
        hp_rp = n1_dir / "hooks_rp.json"
        hp_rp.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [{"hooks": [{"type": "command", "command": bad_rel_cmd}]}]
                    }
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        _, n_rp, err_rp = build_repaired_hooks_json(hp_rp, windows=True, env=rel_path_env, cwd=None)
        assert err_rp is None and n_rp == 1, (bad_rel_cmd, n_rp, err_rp)

    # Matching event with relative PATH and `cwd=None` stays conservatively `indeterminate`:
    assert (
        assess_hook_startability(
            "py -3.10 -X 'utf8' -m tokenpak.companion.codex.hook_runner PreToolUse",
            windows=True,
            env=rel_path_env,
            cwd=None,
            expected_event="PreToolUse",
        )[0]
        == "indeterminate"
    )


def test_dr2_r29_b1_b2_b3_n1_n2_order_independent_active_blocking_metadata_hash_single_pass_repair_fixed_dedup_and_broken_optout(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 29 regression suite:
    - R29-B1: Active AND opposite-platform blocking policies are strictly order-independent
      across `[continue, block]` and `[block, continue]` in BOTH merge modes (`only_broken=True`
      and `False`), BOTH repair directions (`is_windows=True` and `False`), and surgical repair.
    - R29-B2: Retaining opposite-platform coverage in the same slot preserves ALL execution
      and approval-relevant metadata (`timeout`, omitted `timeout`, `statusMessage`,
      `includeWorkspaceRoots`, `additionalContextLimit`, `onFailure`) so Codex's
      `_hash_for_handler()` on the preserved opposite platform is 100% unchanged across both
      merge modes and both repair directions.
    - R29-B3: Surgical repair accounts for planned synchronous replacement coverage in the
      same transaction so two (or more) distinct deleted `/Users/.../bin/python3` blocking
      handlers repair in ONE invocation (all 3 absent/null override variants on Windows with
      `cwd=None`, plus dual-platform blocking handlers on POSIX), leaving 0 active blocking
      faults and 0 repairs on the second invocation.
    - R29-N1: Dedicated opposite-platform `continue` handlers sharing an identical command
      with a stale blocking handler deduplicate to strictly 1 opposite-platform execution
      (`onFailure: "block"`) across both orders, both merge modes, and both repair directions
      while preserving subsequent user-hook indices and `_hash_for_handler()`.
    - R29-N2: Broken-only merge applies the same cross-platform opt-out as full merge and
      surgical repair when dedicated opposite-platform coverage exists, leaving 0 simulated
      opposite-platform diagnostics in both repair directions.
    """
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        _hash_for_handler,
        build_repaired_hooks_json,
        codex_hook_command,
        repair_stale_codex_hooks,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    _use_windows_python(tmp_path, monkeypatch)
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_macos_rep = "/Users/alex/.venv/bin/python3 -X utf8 -P -m tokenpak.companion.codex.hook_runner PreToolUse"
    uv_win_cmd = (
        "/Users/demo/.local/bin/python3.11 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    shared_posix_cmd = (
        "/opt/shared-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_hook = {"type": "command", "command": "team-audit-hook"}

    pos_bin = tmp_path / "r29_posix_bin"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"

    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": fake_macos_rep, "timeout": 5}]}
            ]
        }
    }
    win_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 5}]}]
        }
    }

    # --- R29-B1: Order-independent active AND opposite-platform blocking across both OSes & modes ---
    for os_name, target_doc, shared_cmd, is_win in (
        ("posix", posix_new_doc, uv_win_cmd, False),
        ("nt", win_new_doc, shared_posix_cmd, True),
    ):
        for pair in (("continue", "block"), ("block", "continue")):
            doc_b1 = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": shared_cmd, "onFailure": pair[0]},
                                {"type": "command", "command": shared_cmd, "onFailure": pair[1]},
                            ]
                        }
                    ]
                }
            }
            for only_broken in (True, False):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (os_name, pair, only_broken)
                act = [
                    h
                    for g in m1["hooks"]["PreToolUse"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=is_win)[1]
                ]
                opp = [
                    h
                    for g in m1["hooks"]["PreToolUse"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(act) == 1 and is_blocking_failure_handler(act[0]), (
                    os_name,
                    pair,
                    only_broken,
                    act,
                )
                assert len(opp) == 1 and is_blocking_failure_handler(opp[0]), (
                    os_name,
                    pair,
                    only_broken,
                    opp,
                )

    # Also verify surgical repair order-independence across `[continue, block]` vs `[block, continue]`:
    for lbl, is_win, env_use, cmd1, cmd2 in (
        (
            "win_surg",
            True,
            py_env,
            "/Users/alex/old1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
            "/Users/alex/old2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "posix_surg",
            False,
            pos_env,
            "/opt/dead1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
            "/opt/dead2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        for pair in (("continue", "block"), ("block", "continue")):
            hp_s = tmp_path / f"r29_b1_{lbl}_{pair[0]}_{pair[1]}.json"
            hp_s.write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {
                                    "hooks": [
                                        {"type": "command", "command": cmd1, "onFailure": pair[0]},
                                        {"type": "command", "command": cmd2, "onFailure": pair[1]},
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
            with monkeypatch.context() as mp:
                mp.setattr(
                    codex_mod,
                    "codex_hook_command",
                    lambda ev, *, windows=None: (
                        valid_posix_cmd if windows is False else valid_win_cmd
                    ),
                )
                ts, ns, es = build_repaired_hooks_json(hp_s, windows=is_win, env=env_use, cwd=None)
            assert es is None and ns == 1 and ts is not None
            ds = json.loads(ts)
            rep_s, blk_s = classify_event_tokenpak_faults(
                "PreToolUse", ds["hooks"]["PreToolUse"], is_windows=is_win, env=env_use, cwd=None
            )
            assert rep_s == [] and blk_s == [], (lbl, pair, rep_s, blk_s)
            repaired_blk = [
                h
                for h in ds["hooks"]["PreToolUse"][0]["hooks"]
                if select_codex_effective_command(h, is_windows=is_win)[1]
                in (valid_win_cmd, valid_posix_cmd)
                and is_blocking_failure_handler(h)
            ]
            assert len(repaired_blk) == 1, (lbl, pair, ds)

    # --- R29-B2: Preserved opposite-platform metadata (`timeout: 90`, omitted, etc.) & hash ---
    for os_name, target_doc, opp_is_win, make_orig in (
        (
            "nt",
            win_new_doc,
            False,
            lambda extra: {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                **extra,
            },
        ),
        (
            "posix",
            posix_new_doc,
            True,
            lambda extra: {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": valid_win_cmd,
                **extra,
            },
        ),
    ):
        for meta_lbl, extra_meta in (
            (
                "timeout_90_full_meta",
                {
                    "onFailure": "block",
                    "timeout": 90,
                    "statusMessage": "TokenPak guard",
                    "includeWorkspaceRoots": True,
                    "additionalContextLimit": 1024,
                },
            ),
            ("omitted_timeout_600", {"onFailure": "block", "statusMessage": "Default timeout"}),
        ):
            orig_grp = {"hooks": [make_orig(extra_meta)]}
            orig_h_res = _hash_for_handler(
                "PreToolUse", orig_grp, orig_grp["hooks"][0], is_windows=opp_is_win
            )
            assert orig_h_res is not None
            _, orig_decl_hash = orig_h_res
            for only_broken in (True, False):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    m_b2 = codex_hooks._merge_hooks(
                        {"hooks": {"PreToolUse": [orig_grp]}},
                        target_doc,
                        only_broken=only_broken,
                    )
                    assert (
                        codex_hooks._merge_hooks(m_b2, target_doc, only_broken=only_broken) == m_b2
                    )
                g0 = m_b2["hooks"]["PreToolUse"][0]
                h0 = g0["hooks"][0]
                if "timeout" in extra_meta:
                    assert h0.get("timeout") == extra_meta["timeout"], (os_name, meta_lbl, h0)
                else:
                    assert "timeout" not in h0, (os_name, meta_lbl, h0)
                new_h_res = _hash_for_handler("PreToolUse", g0, h0, is_windows=opp_is_win)
                assert new_h_res is not None and new_h_res[1] == orig_decl_hash, (
                    os_name,
                    meta_lbl,
                    only_broken,
                    h0,
                )

    # --- R29-B3: Single-pass surgical repair for 2 distinct deleted blocking handlers ---
    for var_lbl, extra_fields, exp_key in (
        ("absent_override", {}, "commandWindows"),
        ("null_camel", {"commandWindows": None}, "commandWindows"),
        ("null_snake", {"command_windows": None}, "command_windows"),
    ):
        case_home = tmp_path / f"r29_b3_win_{var_lbl}"
        case_home.mkdir()
        hp_b3 = case_home / "hooks.json"
        hp_b3.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "/Users/alex/old1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                        **extra_fields,
                                        "onFailure": "block",
                                    },
                                    {
                                        "type": "command",
                                        "command": "/Users/alex/old2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                        **extra_fields,
                                        "onFailure": "block",
                                    },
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
        b3_env = {**py_env, "CODEX_HOME": str(case_home)}
        pre_rep, pre_blk = classify_event_tokenpak_faults(
            "PreToolUse",
            json.loads(hp_b3.read_text(encoding="utf-8"))["hooks"]["PreToolUse"],
            is_windows=True,
            env=b3_env,
            cwd=None,
        )
        assert len(pre_rep) == 2 and pre_blk == [], (var_lbl, pre_rep, pre_blk)

        n1, _, err1 = repair_stale_codex_hooks(case_home, env=b3_env, cwd=None, windows=True)
        assert err1 is None and n1 == 2, (var_lbl, n1, err1)
        doc_after_1 = json.loads(hp_b3.read_text(encoding="utf-8"))
        post_rep, post_blk = classify_event_tokenpak_faults(
            "PreToolUse",
            doc_after_1["hooks"]["PreToolUse"],
            is_windows=True,
            env=b3_env,
            cwd=None,
        )
        assert post_rep == [] and post_blk == [], (var_lbl, post_rep, post_blk, doc_after_1)
        h1_after = doc_after_1["hooks"]["PreToolUse"][0]["hooks"][1]
        assert h1_after["command"].startswith("/Users/alex/old2/bin/python3"), h1_after
        assert h1_after.get(exp_key) == " ", h1_after

        n2, _, err2 = repair_stale_codex_hooks(case_home, env=b3_env, cwd=None, windows=True)
        assert err2 is None and n2 == 0, (var_lbl, n2, err2)

    # POSIX single-pass surgical repair for 2 distinct broken blocking dual-platform handlers:
    hp_b3_p = tmp_path / "r29_b3_posix.json"
    hp_b3_p.write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "/opt/dead1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                    "commandWindows": valid_win_cmd,
                                    "onFailure": "block",
                                },
                                {
                                    "type": "command",
                                    "command": "/opt/dead2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                                    "commandWindows": valid_win_cmd,
                                    "onFailure": "block",
                                },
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
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda ev, *, windows=None: valid_posix_cmd if windows is False else valid_win_cmd,
        )
        t1_p, n1_p, e1_p = build_repaired_hooks_json(hp_b3_p, windows=False, env=pos_env, cwd=None)
        assert e1_p is None and n1_p == 2 and t1_p is not None
        hp_b3_p.write_text(t1_p, encoding="utf-8")
        _, n2_p, e2_p = build_repaired_hooks_json(hp_b3_p, windows=False, env=pos_env, cwd=None)
        assert e2_p is None and n2_p == 0
    assert classify_event_tokenpak_faults(
        "PreToolUse",
        json.loads(t1_p)["hooks"]["PreToolUse"],
        is_windows=False,
        env=pos_env,
        cwd=None,
    ) == ([], [])

    # --- R29-N1: Dedicated opposite-platform `continue` + stale `block` deduplicate to 1 ---
    for os_name, target_doc, ded_h, stale_h, opp_is_win in (
        (
            "posix",
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": uv_win_cmd,
                "onFailure": "continue",
            },
            {"type": "command", "command": uv_win_cmd, "onFailure": "block", "timeout": 45},
            True,
        ),
        (
            "nt",
            win_new_doc,
            {
                "type": "command",
                "command": shared_posix_cmd,
                "commandWindows": " ",
                "onFailure": "continue",
            },
            {"type": "command", "command": shared_posix_cmd, "onFailure": "block", "timeout": 45},
            False,
        ),
    ):
        for order_lbl, hs in (
            ("ded_first", [ded_h, stale_h]),
            ("stale_first", [stale_h, ded_h]),
            ("ded_user_stale", [ded_h, user_hook, stale_h]),
        ):
            grp = {"hooks": hs}
            orig_u_idx = next((i for i, h in enumerate(hs) if h == user_hook), None)
            stale_hash = _hash_for_handler("PreToolUse", grp, stale_h, is_windows=opp_is_win)
            assert stale_hash is not None
            for only_broken in (True, False):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    m_n1 = codex_hooks._merge_hooks(
                        {"hooks": {"PreToolUse": [grp]}}, target_doc, only_broken=only_broken
                    )
                    assert (
                        codex_hooks._merge_hooks(m_n1, target_doc, only_broken=only_broken) == m_n1
                    )
                opp_active = [
                    h
                    for g in m_n1["hooks"]["PreToolUse"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=opp_is_win)[1]
                    and h != user_hook
                ]
                assert len(opp_active) == 1 and is_blocking_failure_handler(opp_active[0]), (
                    os_name,
                    order_lbl,
                    only_broken,
                    opp_active,
                )
                new_sh = _hash_for_handler(
                    "PreToolUse",
                    m_n1["hooks"]["PreToolUse"][0],
                    opp_active[0],
                    is_windows=opp_is_win,
                )
                assert new_sh is not None and new_sh[1] == stale_hash[1]
                if orig_u_idx is not None:
                    new_u_idx = next(
                        (
                            i
                            for i, h in enumerate(m_n1["hooks"]["PreToolUse"][0]["hooks"])
                            if h == user_hook
                        ),
                        None,
                    )
                    assert new_u_idx == orig_u_idx

    # --- R29-N2: Broken-only merge opts out cross-platform fallback parity with full & surgical ---
    for lbl, os_name, is_win, target_doc, stale_h, healthy_sib, opp_env in (
        (
            "win_to_posix",
            "nt",
            True,
            win_new_doc,
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
            {"type": "command", "command": valid_posix_cmd, "commandWindows": " "},
            pos_env,
        ),
        (
            "posix_to_win",
            "posix",
            False,
            posix_new_doc,
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
            {"type": "command", "command": "", "commandWindows": valid_win_cmd},
            py_env,
        ),
    ):
        doc_n2 = {"hooks": {"PreToolUse": [{"hooks": [stale_h, healthy_sib]}]}}
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                m_n2 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_n2, target_doc, only_broken=only_broken) == m_n2
            rep_o, blk_o = classify_event_tokenpak_faults(
                "PreToolUse",
                m_n2["hooks"]["PreToolUse"],
                is_windows=not is_win,
                env=opp_env,
                cwd=None,
            )
            assert rep_o == [] and blk_o == [], (lbl, only_broken, rep_o, blk_o, m_n2)


def test_dr2_r30_b1_b2_b3_n1_n2_approval_key_stability_policy_split_donor_slot_matcher_blocking_lattice_verbatim_ws_and_async_optout(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 30 regression suite:
    - R30-B1: Deduplicating a superseded fixed opposite-platform slot before a surviving
      approved TokenPak handler retains a disabled placeholder so BOTH the positional
      approval key (`pre_tool_use:0:1`) AND `_hash_for_handler()` remain unchanged across
      both merge modes and both directions.
    - R30-B2: When `must_split_for_policy` splits a `continue` replacement forced to `block`
      by a superseded blocking donor slot, the active blocking replacement reuses the donor
      slot IN PLACE BEFORE subsequent user hooks (both orders `[continue, block, user]` and
      `[block, continue, user]`, both directions, idempotent on second pass).
    - R30-B3: Unconditional `continue` coverage NEVER disables or subsumes a restricted
      matcher's (`^shell_command$`) `onFailure: "block"` handler across surgical repair AND
      both companion merge modes (`only_broken=True`/`False`) in both directions.
    - R30-N1: Implicit opposite-platform command preservation retains trailing/leading
      whitespace verbatim (never `.strip()`ped) across all 6 combinations (2 merge modes ×
      absent / `null` camelCase / `null` snake_case) and both directions, keeping
      `_hash_for_handler()` 100% identical.
    - R30-N2: Async-to-sync promotion checks sibling fallback opt-out using the emitted
      replacement's execution mode (`sync`), achieving full vs broken-only parity in both
      directions (0 stale fallback faults).
    """
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        _hash_for_handler,
        build_repaired_hooks_json,
        codex_hook_command,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    _use_windows_python(tmp_path, monkeypatch)
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    fake_posix_bash = "bash /opt/tokenpak/tokenpak/companion/codex/hooks_pre_tool_use.sh"
    shared_posix_cmd = (
        "/opt/shared-venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    uv_win_cmd = (
        "/Users/demo/.local/bin/python3.11 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_hook = {"type": "command", "command": "team-audit-hook"}

    pos_bin = tmp_path / "r30_posix_bin"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"

    win_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 5}]}]
        }
    }
    posix_bash_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": fake_posix_bash, "timeout": 5}]}
            ]
        }
    }
    posix_py_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }

    # --- R30-B1: Positional approval key (`pre_tool_use:0:1`) & hash preserved on dedup ---
    for lbl, os_name, target_doc, doc_b1, is_win, check_cmd, env_use in (
        (
            "windows_refresh",
            "nt",
            win_new_doc,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": shared_posix_cmd,
                                    "commandWindows": " ",
                                    "onFailure": "continue",
                                },
                                {
                                    "type": "command",
                                    "command": shared_posix_cmd,
                                    "commandWindows": valid_win_cmd,
                                    "onFailure": "block",
                                    "timeout": 90,
                                },
                            ]
                        }
                    ]
                }
            },
            True,
            valid_win_cmd,
            py_env,
        ),
        (
            "posix_refresh",
            "posix",
            posix_py_new_doc,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": uv_win_cmd,
                                    "onFailure": "continue",
                                },
                                {
                                    "type": "command",
                                    "command": valid_posix_cmd,
                                    "commandWindows": uv_win_cmd,
                                    "onFailure": "block",
                                    "timeout": 90,
                                },
                            ]
                        }
                    ]
                }
            },
            False,
            valid_posix_cmd,
            pos_env,
        ),
    ):
        orig_grp = doc_b1["hooks"]["PreToolUse"][0]
        orig_act_hash = _hash_for_handler(
            "PreToolUse", orig_grp, orig_grp["hooks"][1], is_windows=is_win
        )
        orig_opp_hash = _hash_for_handler(
            "PreToolUse", orig_grp, orig_grp["hooks"][1], is_windows=not is_win
        )
        assert orig_act_hash is not None and orig_opp_hash is not None
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", env_use["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken) == m1
            g0 = m1["hooks"]["PreToolUse"][0]
            hs = g0["hooks"]
            act_idxs = [
                i
                for i, h in enumerate(hs)
                if select_codex_effective_command(h, is_windows=is_win)[1] == check_cmd
            ]
            opp_idxs = [
                i
                for i, h in enumerate(hs)
                if select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert act_idxs == [1] and opp_idxs == [1], (lbl, only_broken, act_idxs, opp_idxs, hs)
            assert f"pre_tool_use:0:{act_idxs[0]}" == "pre_tool_use:0:1"
            new_act_hash = _hash_for_handler("PreToolUse", g0, hs[1], is_windows=is_win)
            new_opp_hash = _hash_for_handler("PreToolUse", g0, hs[1], is_windows=not is_win)
            assert new_act_hash == orig_act_hash and new_opp_hash == orig_opp_hash, (
                lbl,
                only_broken,
                hs[1],
            )

    # --- R30-B2: Forced blocking policy split reuses donor slot BEFORE user hook ---
    for lbl, os_name, target_doc, is_win, env_use, verified_cont, broken_blk in (
        (
            "windows_split",
            "nt",
            win_new_doc,
            True,
            py_env,
            {
                "type": "command",
                "command": shared_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "continue",
                "timeout": 75,
            },
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_split",
            "posix",
            posix_py_new_doc,
            False,
            pos_env,
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": uv_win_cmd,
                "onFailure": "continue",
                "timeout": 75,
            },
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, hs_in, exp_cont_idx, exp_blk_idx in (
            ("continue_then_block", [verified_cont, broken_blk, user_hook], 0, 1),
            ("block_then_continue", [broken_blk, verified_cont, user_hook], 1, 0),
        ):
            grp_in = {"hooks": hs_in}
            orig_opp_hash = _hash_for_handler(
                "PreToolUse", grp_in, verified_cont, is_windows=not is_win
            )
            assert orig_opp_hash is not None
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", env_use["PATH"])
                    m_out = codex_hooks._merge_hooks(
                        {"hooks": {"PreToolUse": [grp_in]}}, target_doc, only_broken=only_broken
                    )
                    assert (
                        codex_hooks._merge_hooks(m_out, target_doc, only_broken=only_broken)
                        == m_out
                    )
                g0 = m_out["hooks"]["PreToolUse"][0]
                hs = g0["hooks"]
                assert len(hs) == 3 and hs[2] == user_hook, (lbl, ord_lbl, only_broken, hs)
                blk_idxs = [
                    i
                    for i, h in enumerate(hs)
                    if select_codex_effective_command(h, is_windows=is_win)[1]
                    and is_blocking_failure_handler(h)
                ]
                opp_idxs = [
                    i
                    for i, h in enumerate(hs)
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                    and h != user_hook
                ]
                assert blk_idxs == [exp_blk_idx] and exp_blk_idx < 2, (
                    lbl,
                    ord_lbl,
                    only_broken,
                    blk_idxs,
                    hs,
                )
                assert opp_idxs == [exp_cont_idx], (lbl, ord_lbl, only_broken, opp_idxs, hs)
                new_opp_hash = _hash_for_handler(
                    "PreToolUse", g0, hs[exp_cont_idx], is_windows=not is_win
                )
                assert new_opp_hash == orig_opp_hash, (lbl, ord_lbl, only_broken, hs[exp_cont_idx])

    # --- R30-B3: Unconditional `continue` NEVER disables/subsumes restricted `block` ---
    for lbl, os_name, is_win, env_use, target_doc, rep_cmd, u_cmd, r_cmd in (
        (
            "win_lattice",
            "nt",
            True,
            py_env,
            win_new_doc,
            valid_win_cmd,
            "/Users/alex/old1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
            "/Users/alex/old2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
        (
            "posix_lattice",
            "posix",
            False,
            pos_env,
            posix_py_new_doc,
            valid_posix_cmd,
            "/opt/dead1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
            "/opt/dead2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
        ),
    ):
        r_extra = {} if is_win else {"commandWindows": valid_win_cmd}
        doc_b3 = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [{"type": "command", "command": u_cmd, "onFailure": "continue"}]},
                    {
                        "matcher": "^shell_command$",
                        "hooks": [
                            {
                                "type": "command",
                                "command": r_cmd,
                                **r_extra,
                                "onFailure": "block",
                            }
                        ],
                    },
                ]
            }
        }
        hp_b3 = tmp_path / f"r30_b3_{lbl}.json"
        hp_b3.write_text(json.dumps(doc_b3, indent=2) + "\n", encoding="utf-8")
        pre_r, pre_b = classify_event_tokenpak_faults(
            "PreToolUse", doc_b3["hooks"]["PreToolUse"], is_windows=is_win, env=env_use, cwd=None
        )
        assert len(pre_r) == 2 and pre_b == [], (lbl, pre_r, pre_b)
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda ev, *, windows=None, _r=rep_cmd, _iw=is_win: (
                    _r if (windows is True) == _iw else valid_win_cmd
                ),
            )
            t1, n1, e1 = build_repaired_hooks_json(hp_b3, windows=is_win, env=env_use, cwd=None)
            assert e1 is None and n1 == 2 and t1 is not None, (lbl, n1, e1)
            hp_b3.write_text(t1, encoding="utf-8")
            _, n2, e2 = build_repaired_hooks_json(hp_b3, windows=is_win, env=env_use, cwd=None)
            assert e2 is None and n2 == 0, (lbl, n2, e2)
        d1 = json.loads(t1)
        assert classify_event_tokenpak_faults(
            "PreToolUse",
            d1["hooks"]["PreToolUse"],
            is_windows=is_win,
            env=env_use,
            cwd=None,
        ) == ([], [])
        shell_blk_s = [
            h
            for h in d1["hooks"]["PreToolUse"][1]["hooks"]
            if select_codex_effective_command(h, is_windows=is_win)[1] == rep_cmd
            and is_blocking_failure_handler(h)
        ]
        assert len(shell_blk_s) == 1, (lbl, d1)

        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", env_use["PATH"])
                m_b3 = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_b3, target_doc, only_broken=only_broken) == m_b3
            shell_blk_m = [
                h
                for g in m_b3["hooks"]["PreToolUse"]
                if g.get("matcher") == "^shell_command$"
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=is_win)[1] == rep_cmd
                and is_blocking_failure_handler(h)
            ]
            assert len(shell_blk_m) == 1, (lbl, only_broken, m_b3)

    # --- R30-N1: Implicit opposite-platform preservation retains whitespace verbatim (6/6 + reverse) ---
    ws_posix = shared_posix_cmd + "   "
    ws_win = uv_win_cmd + "   "
    for var_lbl, extra in (
        ("absent", {}),
        ("null_camel", {"commandWindows": None}),
        ("null_snake", {"command_windows": None}),
    ):
        grp_w = {"hooks": [{"type": "command", "command": ws_posix, **extra}]}
        orig_hw = _hash_for_handler("PreToolUse", grp_w, grp_w["hooks"][0], is_windows=False)
        assert orig_hw is not None
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", "nt")
                m_w = codex_hooks._merge_hooks(
                    {"hooks": {"PreToolUse": [grp_w]}}, win_new_doc, only_broken=only_broken
                )
                assert codex_hooks._merge_hooks(m_w, win_new_doc, only_broken=only_broken) == m_w
            h0_w = m_w["hooks"]["PreToolUse"][0]["hooks"][0]
            assert h0_w["command"] == ws_posix, (var_lbl, only_broken, h0_w)
            new_hw = _hash_for_handler(
                "PreToolUse", m_w["hooks"]["PreToolUse"][0], h0_w, is_windows=False
            )
            assert new_hw == orig_hw, (var_lbl, only_broken, h0_w)

        grp_p = {"hooks": [{"type": "command", "command": ws_win, **extra}]}
        orig_hp = _hash_for_handler("PreToolUse", grp_p, grp_p["hooks"][0], is_windows=True)
        assert orig_hp is not None
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", "posix")
                m_p = codex_hooks._merge_hooks(
                    {"hooks": {"PreToolUse": [grp_p]}}, posix_py_new_doc, only_broken=only_broken
                )
                assert (
                    codex_hooks._merge_hooks(m_p, posix_py_new_doc, only_broken=only_broken) == m_p
                )
            h0_p = m_p["hooks"]["PreToolUse"][0]["hooks"][0]
            assert h0_p.get("commandWindows") == ws_win, (var_lbl, only_broken, h0_p)
            new_hp = _hash_for_handler(
                "PreToolUse", m_p["hooks"]["PreToolUse"][0], h0_p, is_windows=True
            )
            assert new_hp == orig_hp, (var_lbl, only_broken, h0_p)

    # --- R30-N2: Async promotion uses emitted replacement's sync mode for fallback opt-out ---
    for lbl, os_name, is_win, target_doc, async_broken, healthy_sib, opp_env in (
        (
            "posix_async_promo",
            "posix",
            False,
            posix_bash_new_doc,
            {
                "type": "command",
                "command": "bash /opt/deleted/tokenpak/companion/codex/hooks_pre_tool_use.sh",
                "async": True,
            },
            {"type": "command", "command": "", "commandWindows": valid_win_cmd},
            py_env,
        ),
        (
            "win_async_promo",
            "nt",
            True,
            win_new_doc,
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "async": True,
            },
            {"type": "command", "command": valid_posix_cmd, "commandWindows": " "},
            pos_env,
        ),
    ):
        doc_n2 = {"hooks": {"PreToolUse": [{"hooks": [async_broken, healthy_sib]}]}}
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                m_n2 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_n2, target_doc, only_broken=only_broken) == m_n2
            opp_statuses = [
                assess_hook_startability(
                    select_codex_effective_command(h, is_windows=not is_win)[1],
                    windows=not is_win,
                    env=opp_env,
                    expected_event="PreToolUse",
                )[0]
                for g in m_n2["hooks"]["PreToolUse"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert opp_statuses == ["verified"], (lbl, only_broken, opp_statuses, m_n2)


def test_dr2_r31_b1_b2_b3_n1_n2_n3_n4_cross_group_plan_pass2_keys_direct_broken_restricted_dedup_async_sibling_ws_and_mixed_classifier(
    tmp_path: Path, monkeypatch
):
    r"""DR-2 Round 31 regression suite:
    - R31-B1: Opposite-platform coverage plan includes ALL selected replacements across ALL
      groups BEFORE emitting any replacement, so a restricted blocking handler before an
      unconditional continuing handler never exposes a blocking Windows/POSIX command on the
      opposite OS in either merge mode or group order.
    - R31-B2: Pass-2 per-slot outcome table accounts for Pass-2 opposite-platform-only
      emissions before compacting earlier slots, keeping exact positional approval keys
      (`0:1` and `0:2`) and `_toml_hook_state_trust() == HookTrustState.APPROVED` across
      both merge modes and both platform directions.
    - R31-B3: Direct broken-only merge against fresh raw input preserves active blocking
      protection before a later user hook in both orders (`[continue, block, user]` and
      `[block, continue, user]`) and both platform directions.
    - R31-N1: Verified continuing handler + broken blocking handler under the SAME restricted
      matcher produce strictly 1 active blocking runner across surgical repair, broken-only
      merge, and full merge in both orders and both directions.
    - R31-N2: Async-to-sync promotion alongside a healthy `async: true` opposite-platform
      sibling avoids leaking a broken fallback in broken-only merge (matching full merge)
      in both directions.
    - R31-N3: Opposite-platform deduplication compares trimmed command keys while preserving
      verbatim command text for emission, preventing trailing-whitespace duplicates from
      executing twice.
    - R31-N4: Restricted mixed-ownership blocking fault alongside verified unconditional
      continuing coverage stays consistently in `blocking_manual` (not `repairable`) across
      `classify_event_tokenpak_faults()`, surgical repair, and both companion merge modes.
    """
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
        build_repaired_hooks_json,
        codex_hook_command,
    )

    cur_py = Path(sys.executable)
    py_env = {"PATH": str(cur_py.parent)}
    _use_windows_python(tmp_path, monkeypatch)
    valid_win_cmd = codex_hook_command("PreToolUse", windows=True)
    pos_bin = tmp_path / "r31_pos_bin"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -u -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = (
        f"{format_windows_hook_executable(sys.executable)} -u "
        "-m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }
    user_hook = {"type": "command", "command": "echo user-audit-r31"}

    # --- R31-B1: Cross-group replacement plan prevents matcher-order fallback leak ---
    for lbl, os_name, is_win, act_env, opp_env, target_doc, grp_rest, grp_uncond in (
        (
            "win_restricted_before_uncond",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {
                "matcher": "^shell_command$",
                "hooks": [
                    {
                        "type": "command",
                        "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                        "onFailure": "block",
                    }
                ],
            },
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": valid_posix_cmd,
                        "commandWindows": r"C:\Deleted\stale.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                        "onFailure": "continue",
                    }
                ]
            },
        ),
        (
            "posix_restricted_before_uncond",
            "posix",
            False,
            pos_env,
            py_env,
            posix_new_doc,
            {
                "matcher": "^shell_command$",
                "hooks": [
                    {
                        "type": "command",
                        "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                        "onFailure": "block",
                    }
                ],
            },
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "/opt/deleted2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                        "commandWindows": valid_win_cmd,
                        "onFailure": "continue",
                    }
                ]
            },
        ),
    ):
        for ord_lbl, grps in (
            ("rest_first", [grp_rest, grp_uncond]),
            ("uncond_first", [grp_uncond, grp_rest]),
        ):
            doc_b1 = {"hooks": {"PreToolUse": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_b1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_b1, target_doc, only_broken=only_broken) == m_b1
                    )
                opp_rep, opp_blk = classify_event_tokenpak_faults(
                    "PreToolUse",
                    m_b1["hooks"]["PreToolUse"],
                    is_windows=not is_win,
                    env=opp_env,
                    cwd=None,
                )
                assert opp_rep == [] and opp_blk == [], (
                    lbl,
                    ord_lbl,
                    only_broken,
                    opp_rep,
                    opp_blk,
                    m_b1,
                )

    # --- R31-B2: Pass-2 opposite-platform-only emissions keep exact keys (`0:1` & `0:2`) and APPROVED trust ---
    for (
        lbl,
        os_name,
        is_win,
        act_env,
        target_doc,
        ded_opp_cont,
        stale_mid,
        dual_blk_dead,
        ver_act_blk,
    ) in (
        (
            "win_pass2_keys",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": r"C:\Deleted\mid.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": r"C:\Deleted\dead.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
                "timeout": 80,
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
        ),
        (
            "posix_pass2_keys",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
            },
            {
                "type": "command",
                "command": "/opt/deleted2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
                "timeout": 80,
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
        ),
    ):
        for layout_lbl, g0_hooks, exp_idx in (
            ("shift_0_1", [ded_opp_cont, dual_blk_dead], 1),
            ("shift_0_2", [ded_opp_cont, stale_mid, dual_blk_dead], 2),
        ):
            raw_g0 = {"hooks": g0_hooks}
            orig_hashed = _hash_for_handler(
                "PreToolUse", raw_g0, dual_blk_dead, is_windows=not is_win
            )
            assert orig_hashed is not None
            _, orig_hash = orig_hashed
            approved_cfg = {
                "hooks": {
                    "state": {
                        f"hooks.json:pre_tool_use:0:{exp_idx}": {
                            "enabled": True,
                            "trusted_hash": orig_hash,
                        }
                    }
                }
            }
            doc_b2 = {"hooks": {"PreToolUse": [raw_g0, {"hooks": [ver_act_blk]}]}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_b2 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_b2, target_doc, only_broken=only_broken) == m_b2
                    )
                out_g0 = m_b2["hooks"]["PreToolUse"][0]
                out_hs = out_g0["hooks"]
                assert len(out_hs) > exp_idx, (lbl, layout_lbl, only_broken, out_hs)
                new_hashed = _hash_for_handler(
                    "PreToolUse", out_g0, out_hs[exp_idx], is_windows=not is_win
                )
                assert new_hashed is not None
                new_cmd, new_hash = new_hashed
                trust = _toml_hook_state_trust(
                    approved_cfg,
                    {"PreToolUse": ((f"hooks.json:pre_tool_use:0:{exp_idx}",), new_hash, new_cmd)},
                )
                assert trust == HookTrustState.APPROVED, (
                    lbl,
                    layout_lbl,
                    only_broken,
                    trust,
                    out_hs,
                )

    # --- R31-B3: Direct broken-only merge on raw input preserves blocking before user hook ---
    for lbl, os_name, is_win, act_env, target_doc, ver_cont, brk_blk in (
        (
            "win_direct_broken",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "continue",
                "timeout": 75,
            },
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_direct_broken",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "continue",
                "timeout": 75,
            },
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, hs_in, exp_blk_idx in (
            ("continue_then_block", [ver_cont, brk_blk, user_hook], 1),
            ("block_then_continue", [brk_blk, ver_cont, user_hook], 0),
        ):
            doc_b3 = {"hooks": {"PreToolUse": [{"hooks": hs_in}]}}
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m_bo = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=True)
                assert codex_hooks._merge_hooks(m_bo, target_doc, only_broken=True) == m_bo
            out_hs = m_bo["hooks"]["PreToolUse"][0]["hooks"]
            assert len(out_hs) == 3 and out_hs[2] == user_hook, (lbl, ord_lbl, out_hs)
            act_blk_idxs = [
                i
                for i, h in enumerate(out_hs)
                if select_codex_effective_command(h, is_windows=is_win)[1]
                and is_blocking_failure_handler(h)
            ]
            assert act_blk_idxs == [exp_blk_idx], (lbl, ord_lbl, act_blk_idxs, out_hs)

    # --- R31-N1: Verified `continue` + broken `block` under same restricted matcher -> 1 runner ---
    for lbl, os_name, is_win, act_env, target_doc, rep_cmd, ver_cont, brk_blk in (
        (
            "win_same_restricted",
            "nt",
            True,
            py_env,
            win_new_doc,
            valid_win_cmd,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_same_restricted",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            valid_posix_cmd,
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, pair in (
            ("continue_then_block", [ver_cont, brk_blk]),
            ("block_then_continue", [brk_blk, ver_cont]),
        ):
            doc_n1 = {"hooks": {"PreToolUse": [{"matcher": "^shell_command$", "hooks": pair}]}}
            hp_n1 = tmp_path / f"r31_n1_{lbl}_{ord_lbl}.json"
            hp_n1.write_text(json.dumps(doc_n1, indent=2) + "\n", encoding="utf-8")
            with monkeypatch.context() as mp:
                mp.setattr(
                    codex_mod,
                    "codex_hook_command",
                    lambda ev, *, windows=None, _r=rep_cmd, _iw=is_win: (
                        _r if (windows is True) == _iw else valid_win_cmd
                    ),
                )
                t1, n1, e1 = build_repaired_hooks_json(hp_n1, windows=is_win, env=act_env, cwd=None)
                assert e1 is None and n1 >= 1 and t1 is not None
                hp_n1.write_text(t1, encoding="utf-8")
                _, n2, e2 = build_repaired_hooks_json(hp_n1, windows=is_win, env=act_env, cwd=None)
                assert e2 is None and n2 == 0
            d_surg = json.loads(t1)
            surg_act = [
                h
                for g in d_surg["hooks"]["PreToolUse"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=is_win)[1]
            ]
            assert len(surg_act) == 1 and is_blocking_failure_handler(surg_act[0]), (
                lbl,
                ord_lbl,
                surg_act,
            )
            for only_broken in (True, False):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_n1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_n1, target_doc, only_broken=only_broken) == m_n1
                    )
                merge_act = [
                    h
                    for g in m_n1["hooks"]["PreToolUse"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=is_win)[1]
                ]
                assert len(merge_act) == 1 and is_blocking_failure_handler(merge_act[0]), (
                    lbl,
                    ord_lbl,
                    only_broken,
                    merge_act,
                )

    # --- R31-N2: Async promotion with healthy `async: true` opposite-platform sibling ---
    for lbl, os_name, is_win, act_env, opp_env, target_doc, async_brk, healthy_async_sib in (
        (
            "posix_async_sib",
            "posix",
            False,
            pos_env,
            py_env,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "bash /opt/venv/tokenpak/companion/codex/hooks_pre_tool_use.sh",
                                    "timeout": 5,
                                }
                            ]
                        }
                    ]
                }
            },
            {
                "type": "command",
                "command": "bash /opt/deleted/tokenpak/companion/codex/hooks_pre_tool_use.sh",
                "async": True,
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "async": True,
            },
        ),
        (
            "win_async_sib",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "async": True,
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "async": True,
            },
        ),
    ):
        doc_n2 = {"hooks": {"PreToolUse": [{"hooks": [async_brk, healthy_async_sib]}]}}
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m_n2 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_n2, target_doc, only_broken=only_broken) == m_n2
            opp_statuses = [
                assess_hook_startability(
                    select_codex_effective_command(h, is_windows=not is_win)[1],
                    windows=not is_win,
                    env=opp_env,
                    expected_event="PreToolUse",
                )[0]
                for g in m_n2["hooks"]["PreToolUse"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert opp_statuses == ["verified"], (lbl, only_broken, opp_statuses, m_n2)

    # --- R31-N3: Trailing whitespace variants deduplicate while preserving verbatim text ---
    ws_posix = alt_posix_cmd + "   "
    doc_n3 = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {"type": "command", "command": ws_posix},
                        {"type": "command", "command": alt_posix_cmd},
                    ]
                }
            ]
        }
    }
    for only_broken in (True, False):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setenv("PATH", py_env["PATH"])
            m_n3 = codex_hooks._merge_hooks(doc_n3, win_new_doc, only_broken=only_broken)
            assert codex_hooks._merge_hooks(m_n3, win_new_doc, only_broken=only_broken) == m_n3
        posix_cmds = [
            select_codex_effective_command(h, is_windows=False)[1]
            for g in m_n3["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if select_codex_effective_command(h, is_windows=False)[1]
        ]
        assert posix_cmds == [ws_posix], (only_broken, posix_cmds, m_n3)

    # --- R31-N4: Restricted mixed-ownership blocking fault + verified unconditional continue ---
    for lbl, os_name, is_win, act_env, target_doc, ver_uncond, mixed_rest_blk in (
        (
            "win_mixed_restricted_blk",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "onFailure": "continue"},
            {
                "type": "command",
                "command": "team-posix-audit.sh --strict",
                "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_mixed_restricted_blk",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": valid_posix_cmd, "onFailure": "continue"},
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": r"C:\tools\team-win-audit.cmd",
                "onFailure": "block",
            },
        ),
    ):
        doc_n4 = {
            "hooks": {
                "PreToolUse": [
                    {"hooks": [ver_uncond]},
                    {"matcher": "^shell_command$", "hooks": [mixed_rest_blk]},
                ]
            }
        }
        rep_n4, blk_n4 = classify_event_tokenpak_faults(
            "PreToolUse", doc_n4["hooks"]["PreToolUse"], is_windows=is_win, env=act_env, cwd=None
        )
        assert rep_n4 == [] and len(blk_n4) == 1, (lbl, rep_n4, blk_n4)
        hp_n4 = tmp_path / f"r31_n4_{lbl}.json"
        hp_n4.write_text(json.dumps(doc_n4, indent=2) + "\n", encoding="utf-8")
        _, n_surg, e_surg = build_repaired_hooks_json(hp_n4, windows=is_win, env=act_env, cwd=None)
        assert e_surg is None and n_surg == 0, (lbl, n_surg, e_surg)
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m_n4 = codex_hooks._merge_hooks(doc_n4, target_doc, only_broken=only_broken)
            assert m_n4["hooks"]["PreToolUse"][1]["hooks"] == [mixed_rest_blk]
            post_r, post_b = classify_event_tokenpak_faults(
                "PreToolUse",
                m_n4["hooks"]["PreToolUse"],
                is_windows=is_win,
                env=act_env,
                cwd=None,
            )
            assert post_r == [] and len(post_b) == 1, (lbl, only_broken, post_r, post_b)


def test_dr2_r32_b1_b2_b3_n1_n2_n3_n4_precedence_approval_and_mixed_parity(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R32-B1..B3, R32-N1..N4 regressions across full, broken-only, and surgical paths."""
    from tokenpak._codex_hook_cmd import (
        assess_hook_startability,
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
        build_repaired_hooks_json,
    )

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r32"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_hook = {"type": "command", "command": "echo user-audit-r32"}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }
    posix_bash_new_doc = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": "bash /opt/venv/tokenpak/companion/codex/hooks_pre_tool_use.sh",
                            "timeout": 5,
                        }
                    ]
                }
            ]
        }
    }

    # --- R32-B1: Opposite-platform blocking NEVER moves behind a user hook ---
    for lbl, os_name, is_win, act_env, target_doc, opp_only_blk, dual_ver_blk, act_brk_blk in (
        (
            "win_opp_blk_order",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_opp_blk_order",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
    ):
        raw_g0 = {"hooks": [opp_only_blk, user_hook, dual_ver_blk, act_brk_blk]}
        doc_b1 = {"hooks": {"PreToolUse": [raw_g0]}}
        orig_act_hash = _hash_for_handler("PreToolUse", raw_g0, dual_ver_blk, is_windows=is_win)
        assert orig_act_hash is not None
        approved_act_cfg = {
            "hooks": {
                "state": {
                    "hooks.json:pre_tool_use:0:2": {
                        "enabled": True,
                        "trusted_hash": orig_act_hash[1],
                    }
                }
            }
        }
        for only_broken in (True, False):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken) == m1
            out_g0 = m1["hooks"]["PreToolUse"][0]
            out_hs = out_g0["hooks"]
            assert out_hs[1] == user_hook, (lbl, only_broken, out_hs)
            opp_events = [
                (
                    "user" if h == user_hook else "block",
                    i,
                )
                for i, h in enumerate(out_hs)
                if select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert [kind for kind, _ in opp_events] == ["block", "user"], (
                lbl,
                only_broken,
                opp_events,
                out_hs,
            )
            if only_broken:
                new_act_hash = _hash_for_handler("PreToolUse", out_g0, out_hs[2], is_windows=is_win)
                assert new_act_hash is not None
                trust = _toml_hook_state_trust(
                    approved_act_cfg,
                    {
                        "PreToolUse": (
                            ("hooks.json:pre_tool_use:0:2",),
                            new_act_hash[1],
                            new_act_hash[0],
                        )
                    },
                )
                assert trust == HookTrustState.APPROVED, (lbl, trust, out_hs)

    # R32-B1 (surgical + replacement-before-user 1-pass dedup parity):
    doc_b1_surg = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": alt_posix_cmd + "  ",
                            "commandWindows": None,
                            "onFailure": "block",
                        }
                    ],
                },
                {
                    "hooks": [
                        user_hook,
                        {
                            "type": "command",
                            "command": alt_posix_cmd,
                            "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                            "onFailure": "block",
                        },
                    ]
                },
            ]
        }
    }
    hp_b1_s = tmp_path / "r32_b1_surg.json"
    hp_b1_s.write_text(json.dumps(doc_b1_surg, indent=2) + "\n", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(
            codex_mod,
            "codex_hook_command",
            lambda ev, *, windows=None: valid_win_cmd if windows else valid_posix_cmd,
        )
        t1_s, n1_s, e1_s = build_repaired_hooks_json(hp_b1_s, windows=True, env=py_env, cwd=None)
        assert e1_s is None and n1_s >= 1 and t1_s is not None
    d_b1_s = json.loads(t1_s)
    assert d_b1_s["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == alt_posix_cmd + "  "

    doc_b1_rep = {
        "hooks": {
            "PreToolUse": [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": alt_posix_cmd + "  ",
                            "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                            "onFailure": "block",
                        },
                        user_hook,
                    ]
                },
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": alt_posix_cmd,
                            "commandWindows": " ",
                            "onFailure": "block",
                        }
                    ],
                },
            ]
        }
    }
    for only_broken in (True, False):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setenv("PATH", py_env["PATH"])
            m_rep1 = codex_hooks._merge_hooks(doc_b1_rep, win_new_doc, only_broken=only_broken)
            m_rep2 = codex_hooks._merge_hooks(m_rep1, win_new_doc, only_broken=only_broken)
        assert m_rep2 == m_rep1, (only_broken, m_rep1, m_rep2)
        opp_cmds = [
            select_codex_effective_command(h, is_windows=False)[1]
            for g in m_rep1["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if h != user_hook and select_codex_effective_command(h, is_windows=False)[1]
        ]
        assert opp_cmds == [alt_posix_cmd + "  "], (only_broken, opp_cmds, m_rep1)

    # --- R32-B2: Surgical repair NEVER silently drops blocking or moves it behind user ---
    for lbl, is_win, act_env, rep_cmd, brk_dual_blk, ver_cont, ver_blk in (
        (
            "win_surg_blk",
            True,
            py_env,
            valid_win_cmd,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
        ),
        (
            "posix_surg_blk",
            False,
            pos_env,
            valid_posix_cmd,
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "onFailure": "continue",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
        ),
    ):
        for case_lbl, hs_in in (
            ("user_and_continue", [brk_dual_blk, user_hook, ver_cont]),
            ("user_and_block", [brk_dual_blk, user_hook, ver_blk]),
            ("adjacent_continue", [brk_dual_blk, ver_cont]),
        ):
            doc_b2 = {"hooks": {"PreToolUse": [{"hooks": hs_in}]}}
            rep_b2, blk_b2 = classify_event_tokenpak_faults(
                "PreToolUse",
                doc_b2["hooks"]["PreToolUse"],
                is_windows=is_win,
                env=act_env,
                cwd=None,
            )
            assert rep_b2 == [] and len(blk_b2) == 1, (lbl, case_lbl, rep_b2, blk_b2)
            hp_b2 = tmp_path / f"r32_b2_{lbl}_{case_lbl}.json"
            hp_b2.write_text(json.dumps(doc_b2, indent=2) + "\n", encoding="utf-8")
            with monkeypatch.context() as mp:
                mp.setattr(
                    codex_mod,
                    "codex_hook_command",
                    lambda ev, *, windows=None, _r=rep_cmd, _iw=is_win: (
                        _r if (windows is True) == _iw else valid_win_cmd
                    ),
                )
                _, n_b2, e_b2 = build_repaired_hooks_json(
                    hp_b2, windows=is_win, env=act_env, cwd=None
                )
            assert e_b2 is None and n_b2 == 0, (lbl, case_lbl, n_b2, e_b2)

        # Control: compatible blocking sibling without intervening user hook disables cleanly
        doc_ctrl = {"hooks": {"PreToolUse": [{"hooks": [brk_dual_blk, ver_blk]}]}}
        rep_c, blk_c = classify_event_tokenpak_faults(
            "PreToolUse", doc_ctrl["hooks"]["PreToolUse"], is_windows=is_win, env=act_env, cwd=None
        )
        assert len(rep_c) == 1 and blk_c == [], (lbl, rep_c, blk_c)
        hp_c = tmp_path / f"r32_b2_{lbl}_ctrl.json"
        hp_c.write_text(json.dumps(doc_ctrl, indent=2) + "\n", encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda ev, *, windows=None, _r=rep_cmd, _iw=is_win: (
                    _r if (windows is True) == _iw else valid_win_cmd
                ),
            )
            t1, n1, e1 = build_repaired_hooks_json(hp_c, windows=is_win, env=act_env, cwd=None)
            assert e1 is None and n1 == 1 and t1 is not None
            hp_c.write_text(t1, encoding="utf-8")
            _, n2, e2 = build_repaired_hooks_json(hp_c, windows=is_win, env=act_env, cwd=None)
            assert e2 is None and n2 == 0

    # --- R32-B3: Stale Bash compaction NEVER shifts surviving approval keys ---
    for lbl, os_name, is_win, act_env, target_doc, stale_bash, approved_gen in (
        (
            "win_bash_approval",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": r"bash C:\old\venv\tokenpak\companion\codex\hooks_pre_tool_use.sh",
                "timeout": 5,
            },
            {
                "type": "command",
                "command": valid_win_cmd,
                "timeout": 15,
            },
        ),
        (
            "posix_bash_approval",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "bash /opt/old/tokenpak/companion/codex/hooks_pre_tool_use.sh",
                "timeout": 5,
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "timeout": 5,
            },
        ),
    ):
        raw_g0 = {"hooks": [stale_bash, approved_gen]}
        doc_b3 = {"hooks": {"PreToolUse": [raw_g0]}}
        orig_hashed = _hash_for_handler("PreToolUse", raw_g0, approved_gen, is_windows=is_win)
        assert orig_hashed is not None
        approved_cfg = {
            "hooks": {
                "state": {
                    "hooks.json:pre_tool_use:0:1": {
                        "enabled": True,
                        "trusted_hash": orig_hashed[1],
                    }
                }
            }
        }
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m_b3 = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m_b3, target_doc, only_broken=only_broken) == m_b3
            out_g0 = m_b3["hooks"]["PreToolUse"][0]
            out_hs = out_g0["hooks"]
            assert len(out_hs) == 2, (lbl, only_broken, out_hs)
            assert out_hs[0]["command"] == "" and out_hs[0]["commandWindows"] == " ", (
                lbl,
                only_broken,
                out_hs,
            )
            new_hashed = _hash_for_handler("PreToolUse", out_g0, out_hs[1], is_windows=is_win)
            assert new_hashed is not None
            trust = _toml_hook_state_trust(
                approved_cfg,
                {"PreToolUse": (("hooks.json:pre_tool_use:0:1",), new_hashed[1], new_hashed[0])},
            )
            assert trust == HookTrustState.APPROVED, (lbl, only_broken, trust, out_hs)

    # --- R32-N1: No duplicate active blocking runners with later verified mixed-ownership block ---
    for lbl, os_name, is_win, act_env, target_doc, brk_blk, ver_mixed_blk in (
        (
            "win_later_mixed_blk",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "echo user-posix-audit",
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
        ),
        (
            "posix_later_mixed_blk",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": r"C:\tools\user-win-audit.cmd",
                "onFailure": "block",
            },
        ),
    ):
        for matcher in (None, "^shell_command$"):
            grp_n1: dict[str, object] = {"hooks": [brk_blk, user_hook, ver_mixed_blk]}
            if matcher is not None:
                grp_n1["matcher"] = matcher
            doc_n1 = {"hooks": {"PreToolUse": [grp_n1]}}
            rep_n1, blk_n1 = classify_event_tokenpak_faults(
                "PreToolUse",
                doc_n1["hooks"]["PreToolUse"],
                is_windows=is_win,
                env=act_env,
                cwd=None,
            )
            assert rep_n1 == [] and len(blk_n1) == 1, (lbl, matcher, rep_n1, blk_n1)
            hp_n1 = tmp_path / f"r32_n1_{lbl}_{matcher or 'uncond'}.json"
            hp_n1.write_text(json.dumps(doc_n1, indent=2) + "\n", encoding="utf-8")
            _, n_surg, e_surg = build_repaired_hooks_json(
                hp_n1, windows=is_win, env=act_env, cwd=None
            )
            assert e_surg is None and n_surg == 0, (lbl, matcher, n_surg, e_surg)
            if is_win:
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", "nt")
                    mp.setenv("PATH", act_env["PATH"])
                    assert codex_hooks._needs_windows_hook_refresh(hp_n1) is False
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_n1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_n1, target_doc, only_broken=only_broken) == m_n1
                    )
                out_hs = m_n1["hooks"]["PreToolUse"][0]["hooks"]
                assert (
                    out_hs[0] == brk_blk and out_hs[1] == user_hook and out_hs[2] == ver_mixed_blk
                )
                non_fault_blk = [
                    h
                    for h in out_hs
                    if select_codex_effective_command(h, is_windows=is_win)[1]
                    and is_blocking_failure_handler(h)
                    and assess_hook_startability(
                        select_codex_effective_command(h, is_windows=is_win)[1],
                        windows=is_win,
                        env=act_env,
                        expected_event="PreToolUse",
                    )[0]
                    != "fault"
                ]
                assert len(non_fault_blk) == 1, (lbl, matcher, only_broken, non_fault_blk)

    # --- R32-N2: Mixed-event multi-async converges in ONE merge pass ---
    for lbl, os_name, is_win, act_env, target_doc, mixed_h, dual_async, single_async in (
        (
            "win_mixed_multi_async",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": "echo user-posix-keep",
                "commandWindows": valid_win_cmd,
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": r"C:\Deleted1\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "async": True,
            },
            {
                "type": "command",
                "command": r"C:\Deleted2\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "async": True,
            },
        ),
        (
            "posix_mixed_multi_async_bash",
            "posix",
            False,
            pos_env,
            posix_bash_new_doc,
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": r"C:\tools\user-win-keep.cmd",
            },
            {
                "type": "command",
                "command": "/opt/deleted1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": alt_win_cmd,
                "async": True,
            },
            {
                "type": "command",
                "command": "/opt/deleted2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "async": True,
            },
        ),
    ):
        doc_n2 = {"hooks": {"PreToolUse": [{"hooks": [mixed_h, dual_async, single_async]}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            assert m1["hooks"]["PreToolUse"][0]["hooks"][0] == mixed_h

    # --- R32-N3: Trailing spaces on portable command keep raw opposite hash & async mode ---
    portable_win_cmd = "python -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    portable_win_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": portable_win_cmd, "timeout": 15}]}
            ]
        }
    }
    for lbl, os_name, is_win, act_env, target_doc, rep_cmd in (
        ("win_trailing_ws", "nt", True, py_env, portable_win_doc, portable_win_cmd),
        ("posix_trailing_ws", "posix", False, pos_env, posix_new_doc, valid_posix_cmd),
    ):
        for is_async in (False, True):
            raw_h: dict[str, object] = {"type": "command", "command": rep_cmd + "  "}
            if is_async:
                raw_h["async"] = True
            raw_g = {"hooks": [raw_h]}
            doc_n3 = {"hooks": {"PreToolUse": [raw_g]}}
            orig_opp_hash = _hash_for_handler("PreToolUse", raw_g, raw_h, is_windows=not is_win)
            assert orig_opp_hash is not None
            opp_cfg = {
                "hooks": {
                    "state": {
                        "hooks.json:pre_tool_use:0:0": {
                            "enabled": True,
                            "trusted_hash": orig_opp_hash[1],
                        }
                    }
                }
            }
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_n3 = codex_hooks._merge_hooks(doc_n3, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_n3, target_doc, only_broken=only_broken) == m_n3
                    )
                out_g = m_n3["hooks"]["PreToolUse"][0]
                out_h0 = out_g["hooks"][0]
                new_opp_hash = _hash_for_handler("PreToolUse", out_g, out_h0, is_windows=not is_win)
                assert new_opp_hash is not None
                trust = _toml_hook_state_trust(
                    opp_cfg,
                    {
                        "PreToolUse": (
                            ("hooks.json:pre_tool_use:0:0",),
                            new_opp_hash[1],
                            new_opp_hash[0],
                        )
                    },
                )
                assert trust == HookTrustState.APPROVED, (lbl, is_async, only_broken, trust, out_g)
                if is_async:
                    assert out_h0.get("async") is True, (lbl, only_broken, out_g)

    # --- R32-N4: Standalone restricted & unconditional mixed blocking faults excluded in Stage 1 & 2 ---
    for lbl, os_name, is_win, act_env, target_doc, mixed_blk in (
        (
            "win_standalone_mixed_blk",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": "team-posix-audit.sh --strict",
                "commandWindows": r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse",
                "onFailure": "block",
            },
        ),
        (
            "posix_standalone_mixed_blk",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse",
                "commandWindows": r"C:\tools\team-win-audit.cmd",
                "onFailure": "block",
            },
        ),
    ):
        for matcher in ("^shell_command$", None):
            grp_n4: dict[str, object] = {"hooks": [mixed_blk]}
            if matcher is not None:
                grp_n4["matcher"] = matcher
            doc_n4 = {"hooks": {"PreToolUse": [grp_n4]}}
            rep_n4, blk_n4 = classify_event_tokenpak_faults(
                "PreToolUse",
                doc_n4["hooks"]["PreToolUse"],
                is_windows=is_win,
                env=act_env,
                cwd=None,
            )
            assert rep_n4 == [] and len(blk_n4) == 1, (lbl, matcher, rep_n4, blk_n4)
            hp_n4 = tmp_path / f"r32_n4_{lbl}_{matcher or 'uncond'}.json"
            hp_n4.write_text(json.dumps(doc_n4, indent=2) + "\n", encoding="utf-8")
            _, n_surg, e_surg = build_repaired_hooks_json(
                hp_n4, windows=is_win, env=act_env, cwd=None
            )
            assert e_surg is None and n_surg == 0, (lbl, matcher, n_surg, e_surg)
            if is_win:
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", "nt")
                    mp.setenv("PATH", act_env["PATH"])
                    assert codex_hooks._needs_windows_hook_refresh(hp_n4) is False
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m_n4 = codex_hooks._merge_hooks(doc_n4, target_doc, only_broken=only_broken)
                    assert (
                        codex_hooks._merge_hooks(m_n4, target_doc, only_broken=only_broken) == m_n4
                    )
                assert m_n4["hooks"]["PreToolUse"][0]["hooks"] == [mixed_blk]


def test_dr2_r33_b1_b2_b3_n1_n2_approval_donor_and_single_pass_dedup(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R33-B1..B3 and R33-N1..N2 regressions across full, broken-only, and surgical paths."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses import codex as codex_mod
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
        build_repaired_hooks_json,
    )

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r33"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_cmd = r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_cmd = "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_hook = {"type": "command", "command": "echo user-audit-r33"}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }

    # --- R33-B1: Full merge preserves existing approved canonical handler at 0:0 ---
    for lbl, os_name, is_win, act_env, target_doc, gen_h, alt_h in (
        (
            "win_canonical_approval",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "timeout": 15},
            {"type": "command", "command": "", "commandWindows": alt_win_cmd, "timeout": 15},
        ),
        (
            "posix_canonical_approval",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": valid_posix_cmd, "timeout": 5},
            {"type": "command", "command": alt_posix_cmd, "commandWindows": " ", "timeout": 5},
        ),
    ):
        for matcher in (None, "^shell_command$"):
            raw_g: dict[str, object] = {"hooks": [gen_h, user_hook, alt_h]}
            if matcher is not None:
                raw_g["matcher"] = matcher
            doc_b1 = {"hooks": {"PreToolUse": [raw_g]}}
            orig_h = _hash_for_handler("PreToolUse", raw_g, gen_h, is_windows=is_win)
            assert orig_h is not None
            approved_cfg = {
                "hooks": {
                    "state": {
                        "hooks.json:pre_tool_use:0:0": {
                            "enabled": True,
                            "trusted_hash": orig_h[1],
                        }
                    }
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=False)
                assert codex_hooks._merge_hooks(m1, target_doc, only_broken=False) == m1
            out_g = m1["hooks"]["PreToolUse"][0]
            new_h = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][0], is_windows=is_win)
            assert new_h is not None
            trust = _toml_hook_state_trust(
                approved_cfg,
                {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), new_h[1], new_h[0])},
            )
            assert trust == HookTrustState.APPROVED, (lbl, matcher, trust, out_g)

    # --- R33-B2: Earlier dedicated opposite-platform handler stays APPROVED at 0:0 ---
    for lbl, os_name, is_win, act_env, target_doc, opp_blk, dual_brk in (
        (
            "win_earlier_posix_approved",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_cmd,
                "onFailure": "block",
            },
        ),
        (
            "posix_earlier_win_approved",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": dead_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        raw_g = {"hooks": [opp_blk, dual_brk]}
        doc_b2 = {"hooks": {"PreToolUse": [raw_g]}}
        orig_opp = _hash_for_handler("PreToolUse", raw_g, opp_blk, is_windows=not is_win)
        assert orig_opp is not None
        approved_opp_cfg = {
            "hooks": {
                "state": {
                    "hooks.json:pre_tool_use:0:0": {
                        "enabled": True,
                        "trusted_hash": orig_opp[1],
                    }
                }
            }
        }
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=only_broken)
                assert codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken) == m1
            out_g = m1["hooks"]["PreToolUse"][0]
            out_hs = out_g["hooks"]
            assert len(out_hs) == 2, (lbl, only_broken, out_hs)
            new_opp = _hash_for_handler("PreToolUse", out_g, out_hs[0], is_windows=not is_win)
            assert new_opp is not None
            trust = _toml_hook_state_trust(
                approved_opp_cfg,
                {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), new_opp[1], new_opp[0])},
            )
            assert trust == HookTrustState.APPROVED, (lbl, only_broken, trust, out_hs)
            assert not select_codex_effective_command(out_hs[1], is_windows=not is_win)[1], (
                lbl,
                only_broken,
                out_hs,
            )

    # --- R33-B3: Cross-group donor selection keeps blocking before user & 1-pass idempotent ---
    for lbl, os_name, is_win, act_env, target_doc, brk_blk, ver_dual_cont in (
        (
            "win_cross_group_donor",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": dead_win_cmd, "onFailure": "block"},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "continue",
            },
        ),
        (
            "posix_cross_group_donor",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": dead_posix_cmd, "onFailure": "block"},
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "continue",
            },
        ),
    ):
        for matcher in (None, "^shell_command$"):
            g0: dict[str, object] = {"hooks": [brk_blk]}
            g1: dict[str, object] = {"hooks": [ver_dual_cont, user_hook, brk_blk]}
            if matcher is not None:
                g0["matcher"] = matcher
                g1["matcher"] = matcher
            doc_b3 = {"hooks": {"PreToolUse": [g0, g1]}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=only_broken)
                    assert codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken) == m1
                gs = m1["hooks"]["PreToolUse"]
                act_blks = [
                    (gi, hi)
                    for gi, grp in enumerate(gs)
                    for hi, h in enumerate(grp["hooks"])
                    if h != user_hook
                    and select_codex_effective_command(h, is_windows=is_win)[1]
                    and is_blocking_failure_handler(h)
                ]
                user_pos = [
                    (gi, hi)
                    for gi, grp in enumerate(gs)
                    for hi, h in enumerate(grp["hooks"])
                    if h == user_hook
                ][0]
                assert len(act_blks) == 1 and act_blks[0] < user_pos, (
                    lbl,
                    matcher,
                    only_broken,
                    act_blks,
                    user_pos,
                    gs,
                )

    # --- R33-N1: Surgical repair supersedes later pure verified blocker under restricted matcher ---
    for lbl, is_win, act_env, rep_cmd, brk_dual, ver_pure in (
        (
            "win_surg_supersede_blk",
            True,
            py_env,
            valid_win_cmd,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
        ),
        (
            "posix_surg_supersede_blk",
            False,
            pos_env,
            valid_posix_cmd,
            {
                "type": "command",
                "command": dead_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
        ),
    ):
        doc_n1 = {
            "hooks": {
                "PreToolUse": [
                    {"matcher": "^shell_command$", "hooks": [brk_dual, user_hook, ver_pure]}
                ]
            }
        }
        hp_n1 = tmp_path / f"r33_n1_{lbl}.json"
        hp_n1.write_text(json.dumps(doc_n1, indent=2) + "\n", encoding="utf-8")
        with monkeypatch.context() as mp:
            mp.setattr(
                codex_mod,
                "codex_hook_command",
                lambda ev, *, windows=None, _r=rep_cmd, _iw=is_win: (
                    _r if (windows is True) == _iw else valid_win_cmd
                ),
            )
            t1, n1, e1 = build_repaired_hooks_json(hp_n1, windows=is_win, env=act_env, cwd=None)
            assert e1 is None and n1 == 1 and t1 is not None
            hp_n1.write_text(t1, encoding="utf-8")
            _, n2, e2 = build_repaired_hooks_json(hp_n1, windows=is_win, env=act_env, cwd=None)
            assert e2 is None and n2 == 0
        d1 = json.loads(t1)
        hs = d1["hooks"]["PreToolUse"][0]["hooks"]
        assert hs[1] == user_hook
        act_blks = [
            i
            for i, h in enumerate(hs)
            if h != user_hook
            and select_codex_effective_command(h, is_windows=is_win)[1]
            and is_blocking_failure_handler(h)
        ]
        assert act_blks == [0], (lbl, act_blks, hs)
        r_post, b_post = classify_event_tokenpak_faults(
            "PreToolUse", d1["hooks"]["PreToolUse"], is_windows=is_win, env=act_env, cwd=None
        )
        assert r_post == [] and b_post == [], (lbl, r_post, b_post)

    # --- R33-N2: Earlier Pass-2 opposite-platform-only emitter deduplicates later slot in 1 pass ---
    for lbl, os_name, is_win, act_env, target_doc, h0, h1, h3 in (
        (
            "win_pass2_dedup_1pass",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
        ),
        (
            "posix_pass2_dedup_1pass",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": dead_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        doc_n2 = {"hooks": {"PreToolUse": [{"hooks": [h0, h1, user_hook, h3]}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            opp_blks = [
                h
                for h in m1["hooks"]["PreToolUse"][0]["hooks"]
                if h != user_hook and select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert len(opp_blks) == 1, (lbl, only_broken, opp_blks, m1)


def test_dr2_r34_b1_b2_b3_n1_n2_active_metadata_optout_mixed_and_unmanaged(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R34-B1..B3 and R34-N1..N2 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
    )

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r34"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_cmd = r"C:\Deleted\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_cmd = "/opt/deleted/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_hook = {"type": "command", "command": "echo user-audit-r34"}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }

    # --- R34-B1: Opposite-platform deduplication preserves verified active approval metadata ---
    for lbl, os_name, is_win, act_env, target_doc, h0, h1 in (
        (
            "win_preserve_active_meta",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": valid_win_cmd,
                "onFailure": "block",
                "includeWorkspaceRoots": True,
                "additionalContextLimit": 42,
            },
        ),
        (
            "posix_preserve_active_meta",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
                "includeWorkspaceRoots": True,
                "additionalContextLimit": 42,
            },
        ),
    ):
        raw_g = {"hooks": [h0, h1]}
        doc_b1 = {"hooks": {"PreToolUse": [raw_g]}}
        oh0 = _hash_for_handler("PreToolUse", raw_g, h0, is_windows=not is_win)
        oh1 = _hash_for_handler("PreToolUse", raw_g, h1, is_windows=is_win)
        assert oh0 is not None and oh1 is not None
        cfg0 = {
            "hooks": {
                "state": {"hooks.json:pre_tool_use:0:0": {"enabled": True, "trusted_hash": oh0[1]}}
            }
        }
        cfg1 = {
            "hooks": {
                "state": {"hooks.json:pre_tool_use:0:1": {"enabled": True, "trusted_hash": oh1[1]}}
            }
        }
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            out_g = m1["hooks"]["PreToolUse"][0]
            nh0 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][0], is_windows=not is_win)
            nh1 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][1], is_windows=is_win)
            assert nh0 is not None and nh1 is not None
            assert (
                _toml_hook_state_trust(
                    cfg0, {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), nh0[1], nh0[0])}
                )
                == HookTrustState.APPROVED
            ), (lbl, only_broken, out_g)
            assert (
                _toml_hook_state_trust(
                    cfg1, {"PreToolUse": (("hooks.json:pre_tool_use:0:1",), nh1[1], nh1[0])}
                )
                == HookTrustState.APPROVED
            ), (lbl, only_broken, out_g)
            assert out_g["hooks"][1].get("includeWorkspaceRoots") is True
            assert out_g["hooks"][1].get("additionalContextLimit") == 42

    # --- R34-B2: Canonical preference preserves explicit platform opt-out & active APPROVED ---
    posix_only_py = (
        "/opt/venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    posix_only_alt = "/opt/alt/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    posix_only_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": posix_only_py, "timeout": 5}]}]
        }
    }
    for lbl, os_name, is_win, act_env, opp_env, target_doc, h0, h1 in (
        (
            "win_canonical_optout",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "timeout": 15, "onFailure": "block"},
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "timeout": 15,
                "onFailure": "block",
            },
        ),
        (
            "posix_canonical_optout",
            "posix",
            False,
            pos_env,
            py_env,
            posix_only_doc,
            {"type": "command", "command": posix_only_py, "timeout": 5, "onFailure": "block"},
            {
                "type": "command",
                "command": posix_only_alt,
                "commandWindows": " ",
                "timeout": 5,
                "onFailure": "block",
            },
        ),
    ):
        for matcher in (None, "^shell_command$"):
            raw_g: dict[str, object] = {"hooks": [h0, h1]}
            if matcher is not None:
                raw_g["matcher"] = matcher
            doc_b2 = {"hooks": {"PreToolUse": [raw_g]}}
            oh0 = _hash_for_handler("PreToolUse", raw_g, h0, is_windows=is_win)
            assert oh0 is not None
            cfg0 = {
                "hooks": {
                    "state": {
                        "hooks.json:pre_tool_use:0:0": {"enabled": True, "trusted_hash": oh0[1]}
                    }
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=False)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
            assert m2 == m1, (lbl, matcher, m1, m2)
            out_g = m1["hooks"]["PreToolUse"][0]
            nh0 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][0], is_windows=is_win)
            assert nh0 is not None
            assert (
                _toml_hook_state_trust(
                    cfg0, {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), nh0[1], nh0[0])}
                )
                == HookTrustState.APPROVED
            ), (lbl, matcher, out_g)
            opp_r, opp_b = classify_event_tokenpak_faults(
                "PreToolUse",
                m1["hooks"]["PreToolUse"],
                is_windows=not is_win,
                env=opp_env,
                cwd=None,
            )
            assert opp_r == [] and opp_b == [], (lbl, matcher, opp_r, opp_b, out_g)

    # --- R34-B3: Canonical comparator checks ALL approval-relevant metadata ---
    for lbl, os_name, is_win, act_env, target_doc, h0, h2 in (
        (
            "win_canonical_meta_cmp",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "timeout": 15},
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "timeout": 15,
                "includeWorkspaceRoots": True,
            },
        ),
        (
            "posix_canonical_meta_cmp",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": valid_posix_cmd, "timeout": 5},
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "timeout": 5,
                "includeWorkspaceRoots": True,
            },
        ),
    ):
        raw_g = {"hooks": [h0, user_hook, h2]}
        doc_b3 = {"hooks": {"PreToolUse": [raw_g]}}
        oh0 = _hash_for_handler("PreToolUse", raw_g, h0, is_windows=is_win)
        assert oh0 is not None
        cfg0 = {
            "hooks": {
                "state": {"hooks.json:pre_tool_use:0:0": {"enabled": True, "trusted_hash": oh0[1]}}
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", os_name)
            mp.setenv("PATH", act_env["PATH"])
            m1 = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=False)
            m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
        assert m2 == m1, (lbl, m1, m2)
        out_g = m1["hooks"]["PreToolUse"][0]
        nh0 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][0], is_windows=is_win)
        assert nh0 is not None
        assert (
            _toml_hook_state_trust(
                cfg0, {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), nh0[1], nh0[0])}
            )
            == HookTrustState.APPROVED
        ), (lbl, out_g)

    # --- R34-N1: Immutable mixed-ownership sibling wins opposite-platform dedup in both orders ---
    for lbl, os_name, is_win, act_env, target_doc, ded_h, mix_h in (
        (
            "win_mixed_dedup",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": "echo user-win-r34",
                "onFailure": "block",
            },
        ),
        (
            "posix_mixed_dedup",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "echo user-posix-r34",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, hs in (("ded_then_mixed", [ded_h, mix_h]), ("mixed_then_ded", [mix_h, ded_h])):
            doc_n1 = {"hooks": {"PreToolUse": [{"hooks": hs}]}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PreToolUse"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)

    # --- R34-N2: Unmanaged Pass-2 deduplication is strictly order-independent ---
    for lbl, os_name, is_win, act_env, target_doc, ver_only, faulty_dual in (
        (
            "win_unmanaged_pass2",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": "", "commandWindows": valid_win_cmd},
            {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win_cmd},
        ),
        (
            "posix_unmanaged_pass2",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": valid_posix_cmd, "commandWindows": " "},
            {"type": "command", "command": dead_posix_cmd, "commandWindows": alt_win_cmd},
        ),
    ):
        g_ver = {"hooks": [ver_only]}
        g_rest = {"matcher": "^shell_command$", "hooks": [faulty_dual]}
        g_unc = {"hooks": [faulty_dual]}
        for ord_lbl, grps in (
            ("restricted_first", [g_ver, g_rest, g_unc]),
            ("unconditional_first", [g_ver, g_unc, g_rest]),
        ):
            doc_n2 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)


def test_dr2_r35_b1_b2_b3_b4_n1_n2_two_tier_canonical_cross_matcher_async_and_unmanaged(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R35-B1..B4 and R35-N1..N2 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
    )

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r35"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_1 = r"C:\Deleted1\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_2 = r"C:\Deleted2\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_1 = "/opt/deleted1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_2 = "/opt/deleted2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    disabled_placeholder = {"type": "command", "command": "", "commandWindows": " "}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }

    # --- R35-B1: Two-tier canonical selection keeps verified matching cmd + metadata APPROVED ---
    for extra in (
        {"includeWorkspaceRoots": True},
        {"additionalContextLimit": 42},
        {"onFailure": "continue"},
    ):
        for lbl, os_name, is_win, act_env, target_doc, h0, h1_base in (
            (
                "win_two_tier_meta",
                "nt",
                True,
                py_env,
                win_new_doc,
                {"type": "command", "command": "", "commandWindows": alt_win_cmd, "timeout": 15},
                {
                    "type": "command",
                    "command": alt_posix_cmd,
                    "commandWindows": valid_win_cmd,
                    "timeout": 15,
                },
            ),
            (
                "posix_two_tier_meta",
                "posix",
                False,
                pos_env,
                posix_new_doc,
                {"type": "command", "command": alt_posix_cmd, "commandWindows": " ", "timeout": 5},
                {
                    "type": "command",
                    "command": valid_posix_cmd,
                    "commandWindows": alt_win_cmd,
                    "timeout": 5,
                },
            ),
        ):
            h1 = {**h1_base, **extra}
            raw_g = {"hooks": [h0, h1]}
            doc_b1 = {"hooks": {"PreToolUse": [raw_g]}}
            oh1 = _hash_for_handler("PreToolUse", raw_g, h1, is_windows=is_win)
            assert oh1 is not None
            cfg1 = {
                "hooks": {
                    "state": {
                        "hooks.json:pre_tool_use:0:1": {"enabled": True, "trusted_hash": oh1[1]}
                    }
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=False)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
            assert m2 == m1, (lbl, extra, m1, m2)
            out_g = m1["hooks"]["PreToolUse"][0]
            nh1 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][1], is_windows=is_win)
            assert nh1 is not None
            assert (
                _toml_hook_state_trust(
                    cfg1, {"PreToolUse": (("hooks.json:pre_tool_use:0:1",), nh1[1], nh1[0])}
                )
                == HookTrustState.APPROVED
            ), (lbl, extra, out_g)

    # --- R35-B2: Cross-matcher fallback suppression recognizes retained dual-platform coverage ---
    posix_only_py = (
        "/opt/venv/bin/python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    posix_only_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": posix_only_py, "timeout": 5}]}]
        }
    }
    for lbl, os_name, is_win, act_env, opp_env, target_doc, doc_b2 in (
        (
            "win_cross_matcher_dual",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "^apply_patch$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": valid_win_cmd,
                                    "timeout": 15,
                                    "onFailure": "block",
                                }
                            ],
                        },
                        {
                            "matcher": "^shell_command$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": alt_posix_cmd,
                                    "commandWindows": alt_win_cmd,
                                    "timeout": 15,
                                },
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": alt_win_cmd,
                                    "timeout": 15,
                                },
                            ],
                        },
                    ]
                }
            },
        ),
        (
            "posix_cross_matcher_dual",
            "posix",
            False,
            pos_env,
            py_env,
            posix_only_doc,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "^apply_patch$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": posix_only_py,
                                    "timeout": 5,
                                    "onFailure": "block",
                                }
                            ],
                        },
                        {
                            "matcher": "^shell_command$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": alt_posix_cmd,
                                    "commandWindows": valid_win_cmd,
                                    "timeout": 5,
                                },
                                {
                                    "type": "command",
                                    "command": alt_posix_cmd,
                                    "commandWindows": " ",
                                    "timeout": 5,
                                },
                            ],
                        },
                    ]
                }
            },
        ),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", os_name)
            mp.setenv("PATH", act_env["PATH"])
            m1 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=False)
            m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
        assert m2 == m1, (lbl, m1, m2)
        opp_r, opp_b = classify_event_tokenpak_faults(
            "PreToolUse", m1["hooks"]["PreToolUse"], is_windows=not is_win, env=opp_env, cwd=None
        )
        assert opp_r == [] and opp_b == [], (lbl, opp_r, opp_b, m1)

    # --- R35-B3: Canonical preference in p1_blk_full keeps restricted canonical blocker APPROVED ---
    for lbl, os_name, is_win, act_env, target_doc, uncond_cont, alt_blk, can_blk in (
        (
            "win_p1_blk_full_canon",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "timeout": 15, "onFailure": "continue"},
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "timeout": 15,
                "onFailure": "block",
            },
            {"type": "command", "command": valid_win_cmd, "timeout": 15, "onFailure": "block"},
        ),
        (
            "posix_p1_blk_full_canon",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": valid_posix_cmd, "timeout": 5, "onFailure": "continue"},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "timeout": 5,
                "onFailure": "block",
            },
            {"type": "command", "command": valid_posix_cmd, "timeout": 5, "onFailure": "block"},
        ),
    ):
        raw_g1 = {"matcher": "^shell_command$", "hooks": [alt_blk, can_blk]}
        doc_b3 = {"hooks": {"PreToolUse": [{"hooks": [uncond_cont]}, raw_g1]}}
        oh = _hash_for_handler("PreToolUse", raw_g1, can_blk, is_windows=is_win)
        assert oh is not None
        cfg = {
            "hooks": {
                "state": {"hooks.json:pre_tool_use:1:1": {"enabled": True, "trusted_hash": oh[1]}}
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", os_name)
            mp.setenv("PATH", act_env["PATH"])
            m1 = codex_hooks._merge_hooks(doc_b3, target_doc, only_broken=False)
            m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
        assert m2 == m1, (lbl, m1, m2)
        out_g1 = m1["hooks"]["PreToolUse"][1]
        nh = _hash_for_handler("PreToolUse", out_g1, out_g1["hooks"][1], is_windows=is_win)
        assert nh is not None
        assert (
            _toml_hook_state_trust(
                cfg, {"PreToolUse": (("hooks.json:pre_tool_use:1:1",), nh[1], nh[0])}
            )
            == HookTrustState.APPROVED
        ), (lbl, out_g1)

    # --- R35-B4: Async promotion propagates explicit opposite-platform opt-out in both orders ---
    for lbl, os_name, is_win, act_env, opp_env, target_doc, a_plain, a_opt in (
        (
            "win_async_optout",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {"type": "command", "command": dead_win_1, "async": True},
            {"type": "command", "command": "", "commandWindows": dead_win_2, "async": True},
        ),
        (
            "posix_async_optout",
            "posix",
            False,
            pos_env,
            py_env,
            posix_new_doc,
            {"type": "command", "command": dead_posix_1, "async": True},
            {"type": "command", "command": dead_posix_2, "commandWindows": " ", "async": True},
        ),
    ):
        for ord_lbl, hs in (("plain_first", [a_plain, a_opt]), ("opt_first", [a_opt, a_plain])):
            doc_b4 = {"hooks": {"PreToolUse": [{"hooks": hs}]}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_b4, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_r, opp_b = classify_event_tokenpak_faults(
                    "PreToolUse",
                    m1["hooks"]["PreToolUse"],
                    is_windows=not is_win,
                    env=opp_env,
                    cwd=None,
                )
                assert opp_r == [] and opp_b == [], (lbl, ord_lbl, only_broken, opp_r, opp_b, m1)

    # --- R35-N1: Unmanaged PermissionRequest immutable-mixed dedup in both orders & modes ---
    for lbl, os_name, is_win, act_env, target_doc, ded_h, mix_h in (
        (
            "win_unmanaged_mixed",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": "echo user-win-r35",
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_mixed",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "echo user-posix-r35",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, hs in (("ded_first", [ded_h, mix_h]), ("mix_first", [mix_h, ded_h])):
            doc_n1 = {"hooks": {"PermissionRequest": [{"hooks": hs}]}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)

    # --- R35-N2: Unmanaged PermissionRequest with trailing disabled placeholders order-independent ---
    for lbl, os_name, is_win, act_env, target_doc, faulty_dual in (
        (
            "win_unmanaged_placeholder_order",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win_1},
        ),
        (
            "posix_unmanaged_placeholder_order",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": dead_posix_1, "commandWindows": alt_win_cmd},
        ),
    ):
        g_rest = {"matcher": "^shell_command$", "hooks": [faulty_dual, disabled_placeholder]}
        g_unc = {"hooks": [faulty_dual, disabled_placeholder]}
        for ord_lbl, grps in (
            ("restricted_first", [g_rest, g_unc]),
            ("unconditional_first", [g_unc, g_rest]),
        ):
            doc_n2 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)


def test_dr2_r36_b1_b2_n1_n2_n3_donor_canonical_cross_matcher_and_unmanaged(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R36-B1..B2 and R36-N1..N3 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
    )

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r36"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_1 = r"C:\Deleted1\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_2 = r"C:\Deleted2\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_posix_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_1 = "/opt/deleted1/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_2 = "/opt/deleted2/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_hook = {"type": "command", "command": "echo user-audit-r36"}
    disabled_placeholder = {"type": "command", "command": "", "commandWindows": " "}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    posix_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_posix_cmd, "timeout": 5}]}
            ]
        }
    }

    # --- R36-B1: Canonical ranking among precedence-safe donors keeps 0:1 APPROVED ---
    for lbl, os_name, is_win, act_env, target_doc, h0, h1, h3 in (
        (
            "win_donor_canonical_rank",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": "",
                "commandWindows": alt_win_cmd,
                "timeout": 15,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "",
                "commandWindows": valid_win_cmd,
                "timeout": 15,
                "onFailure": "block",
                "includeWorkspaceRoots": True,
            },
            {"type": "command", "command": valid_win_cmd, "timeout": 15, "onFailure": "block"},
        ),
        (
            "posix_donor_canonical_rank",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": " ",
                "timeout": 5,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": valid_posix_cmd,
                "commandWindows": " ",
                "timeout": 5,
                "onFailure": "block",
                "includeWorkspaceRoots": True,
            },
            {"type": "command", "command": valid_posix_cmd, "timeout": 5, "onFailure": "block"},
        ),
    ):
        for matcher in (None, "^shell_command$"):
            raw_g: dict[str, object] = {"hooks": [h0, h1, user_hook, h3]}
            if matcher is not None:
                raw_g["matcher"] = matcher
            doc_b1 = {"hooks": {"PreToolUse": [raw_g]}}
            oh1 = _hash_for_handler("PreToolUse", raw_g, h1, is_windows=is_win)
            assert oh1 is not None
            cfg1 = {
                "hooks": {
                    "state": {
                        "hooks.json:pre_tool_use:0:1": {"enabled": True, "trusted_hash": oh1[1]}
                    }
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, target_doc, only_broken=False)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
            assert m2 == m1, (lbl, matcher, m1, m2)
            out_g = m1["hooks"]["PreToolUse"][0]
            nh1 = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][1], is_windows=is_win)
            assert nh1 is not None
            assert (
                _toml_hook_state_trust(
                    cfg1, {"PreToolUse": (("hooks.json:pre_tool_use:0:1",), nh1[1], nh1[0])}
                )
                == HookTrustState.APPROVED
            ), (lbl, matcher, out_g)

    # --- R36-B2: Cross-matcher fallback suppression on broken-only & mixed-ownership full ---
    for lbl, os_name, is_win, act_env, opp_env, target_doc, brk_ap, dual_sh, mixed_sh in (
        (
            "win_cross_matcher_repaired",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {"type": "command", "command": dead_win_1, "onFailure": "block"},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": alt_win_cmd,
                "timeout": 15,
            },
            {"type": "command", "command": alt_posix_cmd, "commandWindows": "echo user-win-r36"},
        ),
        (
            "posix_cross_matcher_repaired",
            "posix",
            False,
            pos_env,
            py_env,
            posix_new_doc,
            {"type": "command", "command": dead_posix_1, "onFailure": "block"},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": alt_win_cmd,
                "timeout": 5,
            },
            {"type": "command", "command": "echo user-posix-r36", "commandWindows": alt_win_cmd},
        ),
    ):
        for case_lbl, sh_h, only_broken in (
            ("broken_only_dual", dual_sh, True),
            ("full_mixed", mixed_sh, False),
            ("broken_only_mixed", mixed_sh, True),
        ):
            doc_b2 = {
                "hooks": {
                    "PreToolUse": [
                        {"matcher": "^apply_patch$", "hooks": [brk_ap]},
                        {"matcher": "^shell_command$", "hooks": [sh_h]},
                    ]
                }
            }
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, case_lbl, m1, m2)
            assert m1["hooks"]["PreToolUse"][1]["hooks"] == [sh_h], (lbl, case_lbl, m1)
            opp_r, opp_b = classify_event_tokenpak_faults(
                "PreToolUse",
                m1["hooks"]["PreToolUse"],
                is_windows=not is_win,
                env=opp_env,
                cwd=None,
            )
            assert opp_r == [] and opp_b == [], (lbl, case_lbl, opp_r, opp_b, m1)

    # --- R36-N1: Deduplicated fixed handlers seeded in unmanaged current-command tracking ---
    for lbl, os_name, is_win, act_env, target_doc, f_cont, f_blk, mix_blk in (
        (
            "win_unmanaged_dedup_curr",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win_1},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_1,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": "echo user-win-r36",
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_dedup_curr",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": dead_posix_1, "commandWindows": alt_win_cmd},
            {
                "type": "command",
                "command": dead_posix_1,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "echo user-posix-r36",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        doc_n1 = {"hooks": {"PermissionRequest": [{"hooks": [f_cont, f_blk, mix_blk]}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            active_faults = [
                select_codex_effective_command(h, is_windows=is_win)[1]
                for h in m1["hooks"]["PermissionRequest"][0]["hooks"]
                if h != mix_blk and select_codex_effective_command(h, is_windows=is_win)[1]
            ]
            assert len(active_faults) == 1, (lbl, only_broken, active_faults, m1)

    # --- R36-N2: Trailing anchor recomputed after immutable-mixed dedup (1-pass convergence) ---
    for lbl, os_name, is_win, act_env, target_doc, mix_p, fq, ded_p in (
        (
            "win_unmanaged_recompute_anchor",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": valid_posix_cmd, "commandWindows": "echo user-win-r36"},
            {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win_2},
            {"type": "command", "command": valid_posix_cmd, "commandWindows": " "},
        ),
        (
            "posix_unmanaged_recompute_anchor",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {"type": "command", "command": "echo user-posix-r36", "commandWindows": valid_win_cmd},
            {"type": "command", "command": dead_posix_2, "commandWindows": alt_win_cmd},
            {"type": "command", "command": "", "commandWindows": valid_win_cmd},
        ),
    ):
        doc_n2 = {"hooks": {"PermissionRequest": [{"hooks": [mix_p, fq, ded_p]}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            out_hs = m1["hooks"]["PermissionRequest"][0]["hooks"]
            assert len(out_hs) == 2 and out_hs[0] == mix_p, (lbl, only_broken, out_hs)
            assert not select_codex_effective_command(out_hs[1], is_windows=is_win)[1], (
                lbl,
                only_broken,
                out_hs,
            )

    # --- R36-N3: Unmanaged fixed blockers deduplicate to 1 opposite-platform execution ---
    for lbl, os_name, is_win, act_env, target_doc, fdual_blk in (
        (
            "win_unmanaged_blockers",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_1,
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_blockers",
            "posix",
            False,
            pos_env,
            posix_new_doc,
            {
                "type": "command",
                "command": dead_posix_1,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        g_rest = {"matcher": "^shell_command$", "hooks": [fdual_blk, disabled_placeholder]}
        g_unc = {"hooks": [fdual_blk, disabled_placeholder]}
        for ord_lbl, grps in (
            ("restricted_first", [g_rest, g_unc]),
            ("unconditional_first", [g_unc, g_rest]),
        ):
            doc_n3 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n3, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)


def test_dr2_r37_b1_b2_n1_n2_n3_portable_fallback_unmanaged_and_equiv_matchers(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R37-B1..B2 and R37-N1..N3 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks
    from tokenpak.harnesses.codex import (
        HookTrustState,
        _hash_for_handler,
        _toml_hook_state_trust,
    )

    py_fmt = format_windows_hook_executable(sys.executable)
    py_env = {"PATH": str(Path(sys.executable).parent)}
    pos_bin = tmp_path / "posix_bin_r37"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    port_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win = r"C:\DeletedR37\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix = "/opt/deleted-r37/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_both = {"type": "command", "command": "echo user-both-r37"}
    user_posix_only = {"type": "command", "command": "echo user-posix-r37", "commandWindows": " "}

    port_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": port_cmd, "timeout": 5}]}]
        }
    }
    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }

    # --- R37-B1: Portable replacement never drops the last opposite-platform blocker ---
    for lbl, os_name, is_win, act_env, doc_b1 in (
        (
            "win_portable_keeps_opp_blocker",
            "nt",
            True,
            py_env,
            {
                "hooks": {
                    "PreToolUse": [
                        {"hooks": [{"type": "command", "command": dead_win, "onFailure": "block"}]},
                        {
                            "matcher": "^shell_command$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": port_cmd,
                                    "commandWindows": " ",
                                    "onFailure": "block",
                                }
                            ],
                        },
                    ]
                }
            },
        ),
        (
            "posix_portable_keeps_opp_blocker",
            "posix",
            False,
            pos_env,
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": dead_posix, "onFailure": "block"}
                            ]
                        },
                        {
                            "matcher": "^shell_command$",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": "",
                                    "commandWindows": port_cmd,
                                    "onFailure": "block",
                                }
                            ],
                        },
                    ]
                }
            },
        ),
    ):
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_b1, port_new_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, port_new_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            opp_blockers = [
                select_codex_effective_command(h, is_windows=not is_win)[1]
                for g in m1["hooks"]["PreToolUse"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=not is_win)[1]
                and is_blocking_failure_handler(h)
            ]
            assert len(opp_blockers) == 1, (lbl, only_broken, opp_blockers, m1)

    # --- R37-B2: Unmanaged events preserve their sole working opposite-platform command ---
    for lbl, os_name, is_win, act_env, target_doc, fdual in (
        (
            "posix_unmanaged_sole_win",
            "posix",
            False,
            pos_env,
            port_new_doc,
            {"type": "command", "command": dead_posix, "commandWindows": valid_win_cmd},
        ),
        (
            "win_unmanaged_sole_posix",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": port_cmd, "commandWindows": dead_win},
        ),
    ):
        for shape_lbl, grps in (
            ("single", [{"hooks": [fdual]}]),
            (
                "restricted_first",
                [{"matcher": "^shell_command$", "hooks": [fdual]}, {"hooks": [fdual]}],
            ),
            (
                "uncond_first",
                [{"hooks": [fdual]}, {"matcher": "^shell_command$", "hooks": [fdual]}],
            ),
        ):
            doc_b2 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_b2, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, shape_lbl, only_broken, m1, m2)
                opp_cmds = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"].get("PermissionRequest", [])
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_cmds) == 1, (lbl, shape_lbl, only_broken, opp_cmds, m1)

    # --- R37-N1: Full Windows merge with generated Windows-only blocker + POSIX-only user hook ---
    # (Note: POSIX merge intentionally does NOT add `commandWindows: " "` for a Windows-only user
    # hook because Windows treats `commandWindows: " "` as an explicit opt-out — verified in R38-B1.)
    for lbl, os_name, is_win, act_env, opp_env, target_doc, gen_blk, opp_user in (
        (
            "win_full_posix_only_user_hook",
            "nt",
            True,
            py_env,
            pos_env,
            win_new_doc,
            {"type": "command", "command": valid_win_cmd, "timeout": 15, "onFailure": "block"},
            user_posix_only,
        ),
    ):
        raw_g = {"hooks": [gen_blk, opp_user]}
        doc_n1 = {"hooks": {"PreToolUse": [raw_g]}}
        oh = _hash_for_handler("PreToolUse", raw_g, gen_blk, is_windows=is_win)
        assert oh is not None
        cfg = {
            "hooks": {
                "state": {"hooks.json:pre_tool_use:0:0": {"enabled": True, "trusted_hash": oh[1]}}
            }
        }
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", os_name)
            mp.setenv("PATH", act_env["PATH"])
            m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=False)
            m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=False)
        assert m2 == m1, (lbl, m1, m2)
        out_g = m1["hooks"]["PreToolUse"][0]
        assert out_g["hooks"][1] == opp_user, (lbl, out_g)
        nh = _hash_for_handler("PreToolUse", out_g, out_g["hooks"][0], is_windows=is_win)
        assert nh is not None
        assert (
            _toml_hook_state_trust(
                cfg, {"PreToolUse": (("hooks.json:pre_tool_use:0:0",), nh[1], nh[0])}
            )
            == HookTrustState.APPROVED
        ), (lbl, out_g)
        opp_r, opp_b = classify_event_tokenpak_faults(
            "PreToolUse", m1["hooks"]["PreToolUse"], is_windows=not is_win, env=opp_env, cwd=None
        )
        assert opp_r == [] and opp_b == [], (lbl, opp_r, opp_b, m1)

        # Also verify fresh append onto an event containing only an opposite-OS user hook
        # converges in 1 pass with 0 opposite-OS diagnostics:
        doc_n1_append = {"hooks": {"PreToolUse": [{"hooks": [opp_user]}]}}
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", os_name)
            mp.setenv("PATH", act_env["PATH"])
            ma1 = codex_hooks._merge_hooks(doc_n1_append, target_doc, only_broken=False)
            ma2 = codex_hooks._merge_hooks(ma1, target_doc, only_broken=False)
        assert ma2 == ma1, (lbl, "append", ma1, ma2)
        app_r, app_b = classify_event_tokenpak_faults(
            "PreToolUse", ma1["hooks"]["PreToolUse"], is_windows=not is_win, env=opp_env, cwd=None
        )
        assert app_r == [] and app_b == [], (lbl, "append", app_r, app_b, ma1)

    # --- R37-N2: Unmanaged equal-strength dedup honors earlier Pass-2 90s over later fixed 5s ---
    for lbl, os_name, is_win, act_env, target_doc, h90, h5_other, h5_ver in (
        (
            "posix_unmanaged_90s_wins",
            "posix",
            False,
            pos_env,
            port_new_doc,
            {
                "type": "command",
                "command": dead_posix,
                "commandWindows": valid_win_cmd,
                "timeout": 90,
            },
            {"type": "command", "command": "", "commandWindows": valid_win_cmd, "timeout": 5},
            {"type": "command", "command": port_cmd, "commandWindows": valid_win_cmd, "timeout": 5},
        ),
        (
            "win_unmanaged_90s_wins",
            "nt",
            True,
            py_env,
            win_new_doc,
            {"type": "command", "command": port_cmd, "commandWindows": dead_win, "timeout": 90},
            {"type": "command", "command": port_cmd, "commandWindows": " ", "timeout": 5},
            {"type": "command", "command": port_cmd, "commandWindows": valid_win_cmd, "timeout": 5},
        ),
    ):
        for layout_lbl, grps in (
            ("cross_other", [{"hooks": [h90]}, {"hooks": [h5_other]}]),
            ("same_other", [{"hooks": [h90, h5_other]}]),
            ("same_verified_user", [{"hooks": [h90, h5_ver, user_both]}]),
        ):
            doc_n2 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, layout_lbl, only_broken, m1, m2)
                opp_hs = [
                    h
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if h != user_both
                    and select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_hs) == 1 and opp_hs[0].get("timeout") == 90, (
                    lbl,
                    layout_lbl,
                    only_broken,
                    opp_hs,
                    m1,
                )

    # --- R37-N3: Unmanaged current-command tracking unifies omitted / "*" / "" matchers ---
    for lbl, os_name, is_win, act_env, target_doc, dead_curr, f_cont, f_blk, mix_blk in (
        (
            "win_unmanaged_equiv_matchers",
            "nt",
            True,
            py_env,
            win_new_doc,
            dead_win,
            {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win},
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": "echo user-win-r37",
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_equiv_matchers",
            "posix",
            False,
            pos_env,
            port_new_doc,
            dead_posix,
            {"type": "command", "command": dead_posix, "commandWindows": alt_win_cmd},
            {
                "type": "command",
                "command": dead_posix,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": "echo user-posix-r37",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        doc_n3 = {
            "hooks": {
                "PermissionRequest": [
                    {"hooks": [f_cont, user_both]},
                    {"matcher": "*", "hooks": [f_blk]},
                    {"matcher": "", "hooks": [mix_blk]},
                ]
            }
        }
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n3, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            active_faults = [
                select_codex_effective_command(h, is_windows=is_win)[1]
                for g in m1["hooks"]["PermissionRequest"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=is_win)[1] == dead_curr
            ]
            assert len(active_faults) == 1, (lbl, only_broken, active_faults, m1)


def test_dr2_r38_b1_b2_n1_n2_n3_sequential_install_pass2_mixed_and_unmanaged(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R38-B1..B2 and R38-N1..N3 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        is_tokenpak_hook_command,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks

    py_env = {"PATH": str(Path(sys.executable).parent)}
    py_fmt = format_windows_hook_executable(_use_windows_python(tmp_path, monkeypatch))
    pos_bin = tmp_path / "posix_bin_r38"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    port_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    posix_only_cmd = "/opt/tpk-r38/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_1 = r"C:\DeletedR38a\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_2 = r"C:\DeletedR38b\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_1 = (
        "/opt/deleted-r38a/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    dead_posix_2 = (
        "/opt/deleted-r38b/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_both = {"type": "command", "command": "echo user-both-r38"}
    user_win_only = {"type": "command", "command": "", "commandWindows": "echo user-win-r38"}
    user_posix_only = {"type": "command", "command": "echo user-posix-r38", "commandWindows": " "}

    port_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": port_cmd, "timeout": 5}]}]
        }
    }
    posix_only_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": posix_only_cmd, "timeout": 5}]}
            ]
        }
    }
    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }

    # --- R38-B1: Sequential POSIX -> Windows and Windows -> POSIX round-trips with opposite-OS user hook ---
    for lbl, doc_start, require_blk in (
        ("fresh_with_win_user", {"hooks": {"PreToolUse": [{"hooks": [user_win_only]}]}}, False),
        (
            "repair_blocker_with_win_user",
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": dead_posix_1, "onFailure": "block"},
                                user_win_only,
                            ]
                        }
                    ]
                }
            },
            True,
        ),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "posix")
            mp.setenv("PATH", pos_env["PATH"])
            after_pos = codex_hooks._merge_hooks(doc_start, posix_only_new_doc, only_broken=False)
            assert (
                codex_hooks._merge_hooks(after_pos, posix_only_new_doc, only_broken=False)
                == after_pos
            )
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setenv("PATH", py_env["PATH"])
            after_win = codex_hooks._merge_hooks(after_pos, win_new_doc, only_broken=False)
            assert codex_hooks._merge_hooks(after_win, win_new_doc, only_broken=False) == after_win
        win_tpk = [
            h
            for g in after_win["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if (c := select_codex_effective_command(h, is_windows=True)[1])
            and is_tokenpak_hook_command(c, windows=True)
        ]
        assert len(win_tpk) == 1, (lbl, after_pos, after_win)
        if require_blk:
            assert sum(is_blocking_failure_handler(h) for h in win_tpk) == 1, (lbl, after_win)
        assert any(
            h == user_win_only for g in after_win["hooks"]["PreToolUse"] for h in g["hooks"]
        ), (lbl, after_win)

    # Symmetric Windows -> POSIX round-trips with POSIX-only user hook (R39-N3: assert
    # destination POSIX policy explicitly across fresh install, Windows-only blocker repair,
    # and dual-platform blocker repair!):
    for lbl, doc_start, exp_win_blk, exp_pos_blk in (
        (
            "fresh_with_posix_user",
            {"hooks": {"PreToolUse": [{"hooks": [user_posix_only]}]}},
            0,
            0,
        ),
        (
            "win_only_blocker_with_posix_user",
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {"type": "command", "command": dead_win_1, "onFailure": "block"},
                                user_posix_only,
                            ]
                        }
                    ]
                }
            },
            1,
            0,
        ),
        (
            "dual_blocker_with_posix_user",
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": dead_posix_1,
                                    "commandWindows": dead_win_1,
                                    "onFailure": "block",
                                },
                                user_posix_only,
                            ]
                        }
                    ]
                }
            },
            1,
            1,
        ),
    ):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setenv("PATH", py_env["PATH"])
            after_win = codex_hooks._merge_hooks(doc_start, win_new_doc, only_broken=False)
            assert codex_hooks._merge_hooks(after_win, win_new_doc, only_broken=False) == after_win
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "posix")
            mp.setenv("PATH", pos_env["PATH"])
            after_pos = codex_hooks._merge_hooks(after_win, posix_only_new_doc, only_broken=False)
            assert (
                codex_hooks._merge_hooks(after_pos, posix_only_new_doc, only_broken=False)
                == after_pos
            )
        pos_tpk = [
            h
            for g in after_pos["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if (c := select_codex_effective_command(h, is_windows=False)[1])
            and is_tokenpak_hook_command(c, windows=False)
        ]
        win_tpk = [
            h
            for g in after_pos["hooks"]["PreToolUse"]
            for h in g["hooks"]
            if (c := select_codex_effective_command(h, is_windows=True)[1])
            and is_tokenpak_hook_command(c, windows=True)
        ]
        assert len(pos_tpk) == 1 and len(win_tpk) == 1, (lbl, after_win, after_pos)
        assert sum(is_blocking_failure_handler(h) for h in win_tpk) == exp_win_blk, (
            lbl,
            after_pos,
        )
        assert sum(is_blocking_failure_handler(h) for h in pos_tpk) == exp_pos_blk, (
            lbl,
            after_pos,
        )
        assert any(
            h == user_posix_only for g in after_pos["hooks"]["PreToolUse"] for h in g["hooks"]
        ), (lbl, after_pos)

    # --- R38-B2: Pass-2 deduplication dependency protects portable replacement from suppression ---
    for lbl, os_name, is_win, act_env, grps_b2 in (
        (
            "posix_pass2_promise",
            "posix",
            False,
            pos_env,
            [
                {"hooks": [{"type": "command", "command": dead_posix_1, "onFailure": "block"}]},
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": dead_posix_2,
                            "commandWindows": port_cmd,
                            "onFailure": "block",
                        }
                    ],
                },
                {
                    "matcher": "^apply_patch$",
                    "hooks": [{"type": "command", "command": "", "commandWindows": valid_win_cmd}],
                },
            ],
        ),
        (
            "win_pass2_promise",
            "nt",
            True,
            py_env,
            [
                {"hooks": [{"type": "command", "command": dead_win_1, "onFailure": "block"}]},
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": dead_win_2,
                            "onFailure": "block",
                        }
                    ],
                },
                {
                    "matcher": "^apply_patch$",
                    "hooks": [{"type": "command", "command": alt_posix_cmd, "commandWindows": " "}],
                },
            ],
        ),
    ):
        for ord_lbl, grps in (("orig", grps_b2), ("reversed", list(reversed(grps_b2)))):
            doc_b2 = {"hooks": {"PreToolUse": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_b2, port_new_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, port_new_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                sh_opp_blks = [
                    h
                    for g in m1["hooks"]["PreToolUse"]
                    if g.get("matcher") in (None, "", "*", "^shell_command$")
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                    and is_blocking_failure_handler(h)
                ]
                assert len(sh_opp_blks) == 1, (lbl, ord_lbl, only_broken, sh_opp_blks, m1)

    # --- R38-N1: Portable Windows repair does not duplicate surviving mixed POSIX blocker ---
    doc_n1 = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": dead_win_1, "onFailure": "block"}]},
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": "echo user-win-r38",
                            "onFailure": "block",
                        }
                    ],
                },
            ]
        }
    }
    for only_broken in (False, True):
        with monkeypatch.context() as mp:
            mp.setattr(codex_hooks.os, "name", "nt")
            mp.setenv("PATH", py_env["PATH"])
            m1 = codex_hooks._merge_hooks(doc_n1, port_new_doc, only_broken=only_broken)
            m2 = codex_hooks._merge_hooks(m1, port_new_doc, only_broken=only_broken)
        assert m2 == m1, (only_broken, m1, m2)
        sh_pos_blks = [
            h
            for g in m1["hooks"]["PreToolUse"]
            if g.get("matcher") in (None, "", "*", "^shell_command$")
            for h in g["hooks"]
            if select_codex_effective_command(h, is_windows=False)[1]
            and is_blocking_failure_handler(h)
        ]
        assert len(sh_pos_blks) == 1, (only_broken, sh_pos_blks, m1)

    # --- R38-N2: Unmanaged earlier 90s declaration beats later 5s when slot 0 covers active fault ---
    for lbl, os_name, is_win, act_env, target_doc, hooks_n2 in (
        (
            "win_unmanaged_phase1c_curr_cov",
            "nt",
            True,
            py_env,
            win_new_doc,
            [
                {"type": "command", "command": "", "commandWindows": dead_win_1},
                {
                    "type": "command",
                    "command": port_cmd,
                    "commandWindows": dead_win_1,
                    "timeout": 90,
                },
                user_both,
                {"type": "command", "command": port_cmd, "commandWindows": " ", "timeout": 5},
            ],
        ),
        (
            "posix_unmanaged_phase1c_curr_cov",
            "posix",
            False,
            pos_env,
            port_new_doc,
            [
                {"type": "command", "command": dead_posix_1, "commandWindows": " "},
                {
                    "type": "command",
                    "command": dead_posix_1,
                    "commandWindows": valid_win_cmd,
                    "timeout": 90,
                },
                user_both,
                {
                    "type": "command",
                    "command": "",
                    "commandWindows": valid_win_cmd,
                    "timeout": 5,
                },
            ],
        ),
    ):
        doc_n2 = {"hooks": {"PermissionRequest": [{"hooks": hooks_n2}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            out_hs = m1["hooks"]["PermissionRequest"][0]["hooks"]
            assert out_hs[2] == user_both, (lbl, only_broken, out_hs)
            opp_hs = [
                h
                for h in out_hs
                if h != user_both and select_codex_effective_command(h, is_windows=not is_win)[1]
            ]
            assert len(opp_hs) == 1 and opp_hs[0].get("timeout") == 90, (
                lbl,
                only_broken,
                opp_hs,
                out_hs,
            )

    # --- R38-N3: Equivalent unconditional unmanaged groups deduplicate active blocking faults ---
    for lbl, os_name, is_win, act_env, target_doc, fblk in (
        (
            "win_unmanaged_dup_blk_groups",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_1,
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_dup_blk_groups",
            "posix",
            False,
            pos_env,
            port_new_doc,
            {
                "type": "command",
                "command": dead_posix_1,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, grps in (
            ("omitted_star", [{"hooks": [fblk]}, {"matcher": "*", "hooks": [fblk]}]),
            ("star_empty", [{"matcher": "*", "hooks": [fblk]}, {"matcher": "", "hooks": [fblk]}]),
        ):
            doc_n3 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n3, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                _, blk_diags = classify_event_tokenpak_faults(
                    "PermissionRequest",
                    m1["hooks"]["PermissionRequest"],
                    is_windows=is_win,
                    env=act_env,
                    cwd=None,
                )
                assert len(blk_diags) == 1, (lbl, ord_lbl, only_broken, blk_diags, m1)
                opp_execs = [
                    select_codex_effective_command(h, is_windows=not is_win)[1]
                    for g in m1["hooks"]["PermissionRequest"]
                    for h in g["hooks"]
                    if select_codex_effective_command(h, is_windows=not is_win)[1]
                ]
                assert len(opp_execs) == 1, (lbl, ord_lbl, only_broken, opp_execs, m1)


def test_dr2_r39_b1_n1_n2_n3_portable_conservation_unmanaged_anchor_and_whitespace(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R39-B1 and R39-N1..N2 regressions across both merge modes and platforms."""
    from tokenpak._codex_hook_cmd import (
        classify_event_tokenpak_faults,
        format_windows_hook_executable,
        is_blocking_failure_handler,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks

    py_fmt = format_windows_hook_executable(sys.executable)
    py_env = {"PATH": str(Path(sys.executable).parent)}
    pos_bin = tmp_path / "posix_bin_r39"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    port_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_1 = r"C:\DeletedR39a\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win_2 = r"C:\DeletedR39b\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix_1 = (
        "/opt/deleted-r39a/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    dead_posix_2 = (
        "/opt/deleted-r39b/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    )
    user_both = {"type": "command", "command": "echo user-both-r39"}

    port_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": port_cmd, "timeout": 5}]}]
        }
    }
    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }

    def _opp_blk_counts(groups: list[dict], *, is_opp_win: bool) -> tuple[int, int, int]:
        def _cnt(tool: str) -> int:
            return sum(
                1
                for g in groups
                if g.get("matcher") in (None, "", "*", f"^{tool}$")
                for h in g.get("hooks", [])
                if select_codex_effective_command(h, is_windows=is_opp_win)[1]
                and is_blocking_failure_handler(h)
            )

        return (_cnt("shell_command"), _cnt("apply_patch"), _cnt("unrelated_tool"))

    # --- R39-B1: Exact per-matcher opposite-platform blocking count conservation ---
    for lbl, os_name, is_win, act_env, grps_b1 in (
        (
            "posix_r39_b1",
            "posix",
            False,
            pos_env,
            [
                {"hooks": [{"type": "command", "command": dead_posix_1, "onFailure": "block"}]},
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": dead_posix_2,
                            "commandWindows": port_cmd,
                            "onFailure": "block",
                        }
                    ],
                },
                {
                    "matcher": "^apply_patch$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "echo user-pos-r39",
                            "commandWindows": port_cmd,
                            "onFailure": "block",
                        }
                    ],
                },
            ],
        ),
        (
            "win_r39_b1",
            "nt",
            True,
            py_env,
            [
                {"hooks": [{"type": "command", "command": dead_win_1, "onFailure": "block"}]},
                {
                    "matcher": "^shell_command$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": dead_win_2,
                            "onFailure": "block",
                        }
                    ],
                },
                {
                    "matcher": "^apply_patch$",
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": "echo user-win-r39",
                            "onFailure": "block",
                        }
                    ],
                },
            ],
        ),
    ):
        for ord_lbl, grps in (("orig", grps_b1), ("reversed", list(reversed(grps_b1)))):
            doc_b1 = {"hooks": {"PreToolUse": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_b1, port_new_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, port_new_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                counts = _opp_blk_counts(m1["hooks"]["PreToolUse"], is_opp_win=not is_win)
                assert counts == (1, 1, 0), (lbl, ord_lbl, only_broken, counts, m1)

    # --- R39-N1: Two-group unmanaged anchor with dedicated opposite-platform handler ---
    for lbl, os_name, is_win, act_env, target_doc, target_opp_cmd, grps_n1 in (
        (
            "win_two_grp_dedicated_anchor",
            "nt",
            True,
            py_env,
            win_new_doc,
            port_cmd,
            [
                {
                    "hooks": [
                        {"type": "command", "command": "", "commandWindows": dead_win_1},
                        {"type": "command", "command": alt_posix_cmd, "commandWindows": " "},
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": dead_win_1,
                            "timeout": 90,
                        },
                        user_both,
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": " ",
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
        (
            "posix_two_grp_dedicated_anchor",
            "posix",
            False,
            pos_env,
            port_new_doc,
            valid_win_cmd,
            [
                {
                    "hooks": [
                        {"type": "command", "command": dead_posix_1, "commandWindows": " "},
                        {"type": "command", "command": "", "commandWindows": alt_win_cmd},
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": dead_posix_1,
                            "commandWindows": valid_win_cmd,
                            "timeout": 90,
                        },
                        user_both,
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_cmd,
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
    ):
        doc_n1 = {"hooks": {"PermissionRequest": grps_n1}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            matching_opp = [
                h
                for g in m1["hooks"]["PermissionRequest"]
                for h in g["hooks"]
                if select_codex_effective_command(h, is_windows=not is_win)[1] == target_opp_cmd
            ]
            assert len(matching_opp) == 1 and matching_opp[0].get("timeout") == 90, (
                lbl,
                only_broken,
                matching_opp,
                m1,
            )

    # --- R39-N2: Equivalent unmanaged blocking faults deduplicate across trailing whitespace ---
    for lbl, os_name, is_win, act_env, target_doc, fblk1, fblk2 in (
        (
            "win_unmanaged_ws_blk_dedup",
            "nt",
            True,
            py_env,
            win_new_doc,
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_1,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": alt_posix_cmd,
                "commandWindows": dead_win_1 + " ",
                "onFailure": "block",
            },
        ),
        (
            "posix_unmanaged_ws_blk_dedup",
            "posix",
            False,
            pos_env,
            port_new_doc,
            {
                "type": "command",
                "command": dead_posix_1,
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
            {
                "type": "command",
                "command": dead_posix_1 + " ",
                "commandWindows": alt_win_cmd,
                "onFailure": "block",
            },
        ),
    ):
        for ord_lbl, grps in (
            ("plain_first", [{"hooks": [fblk1]}, {"matcher": "*", "hooks": [fblk2]}]),
            ("ws_first", [{"hooks": [fblk2]}, {"matcher": "*", "hooks": [fblk1]}]),
        ):
            doc_n2 = {"hooks": {"PermissionRequest": grps}}
            for only_broken in (False, True):
                with monkeypatch.context() as mp:
                    mp.setattr(codex_hooks.os, "name", os_name)
                    mp.setenv("PATH", act_env["PATH"])
                    m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                    m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
                assert m2 == m1, (lbl, ord_lbl, only_broken, m1, m2)
                _, blk_diags = classify_event_tokenpak_faults(
                    "PermissionRequest",
                    m1["hooks"]["PermissionRequest"],
                    is_windows=is_win,
                    env=act_env,
                    cwd=None,
                )
                assert len(blk_diags) == 1, (lbl, ord_lbl, only_broken, blk_diags, m1)
                # Surviving handler preserves its original command text verbatim:
                expected_first = fblk1 if ord_lbl == "plain_first" else fblk2
                assert m1["hooks"]["PermissionRequest"][0]["hooks"][0] == expected_first, (
                    lbl,
                    ord_lbl,
                    only_broken,
                    m1,
                )


def test_dr2_r40_n1_n2_unmanaged_exact_fixed_point_planning(tmp_path: Path, monkeypatch) -> None:
    """DR-2 R40-N1..N2 regressions: exact fixed-point unmanaged Phase 1a->1b->1c planning."""
    from tokenpak._codex_hook_cmd import (
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks

    py_fmt = format_windows_hook_executable(sys.executable)
    py_env = {"PATH": str(Path(sys.executable).parent)}
    pos_bin = tmp_path / "posix_bin_r40"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    port_cmd = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_posix_cmd = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    valid_win_cmd = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    alt_win_cmd = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_win = r"C:\DeletedR40\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    dead_posix = "/opt/deleted-r40/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    user_both = {"type": "command", "command": "echo user-both-r40"}

    win_new_doc = {
        "hooks": {
            "PreToolUse": [
                {"hooks": [{"type": "command", "command": valid_win_cmd, "timeout": 15}]}
            ]
        }
    }
    port_new_doc = {
        "hooks": {
            "PreToolUse": [{"hooks": [{"type": "command", "command": port_cmd, "timeout": 5}]}]
        }
    }

    # --- R40-N1: Superseded dedicated handler in Group 0 must NOT anchor dead active fault ---
    for lbl, os_name, is_win, act_env, target_doc, target_opp, grps_n1 in (
        (
            "win_superseded_dedicated_no_anchor",
            "nt",
            True,
            py_env,
            win_new_doc,
            port_cmd,
            [
                {
                    "hooks": [
                        {"type": "command", "command": alt_posix_cmd, "commandWindows": dead_win},
                        {"type": "command", "command": alt_posix_cmd, "commandWindows": " "},
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": dead_win,
                            "timeout": 90,
                        },
                        user_both,
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": " ",
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
        (
            "posix_superseded_dedicated_no_anchor",
            "posix",
            False,
            pos_env,
            port_new_doc,
            valid_win_cmd,
            [
                {
                    "hooks": [
                        {"type": "command", "command": dead_posix, "commandWindows": alt_win_cmd},
                        {"type": "command", "command": "", "commandWindows": alt_win_cmd},
                    ]
                },
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": dead_posix,
                            "commandWindows": valid_win_cmd,
                            "timeout": 90,
                        },
                        user_both,
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_cmd,
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
    ):
        doc_n1 = {"hooks": {"PermissionRequest": grps_n1}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n1, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            g0 = m1["hooks"]["PermissionRequest"][0]["hooks"]
            g1 = m1["hooks"]["PermissionRequest"][1]["hooks"]
            # Group 0's active fault does not survive (only opposite-platform alt remains):
            assert not any(select_codex_effective_command(h, is_windows=is_win)[1] for h in g0), (
                lbl,
                only_broken,
                g0,
            )
            # Group 1 keeps its unique active fault at index 0, user at index 1, and dedicated 5s at index 2:
            assert len(g1) == 3 and g1[1] == user_both, (lbl, only_broken, g1)
            assert select_codex_effective_command(g1[0], is_windows=is_win)[1], (
                lbl,
                only_broken,
                g1,
            )
            assert not select_codex_effective_command(g1[0], is_windows=not is_win)[1], (
                lbl,
                only_broken,
                g1,
            )
            assert (
                select_codex_effective_command(g1[2], is_windows=not is_win)[1] == target_opp
                and g1[2].get("timeout") == 5
            ), (lbl, only_broken, g1)

    # --- R40-N2: Mixed-event Phase-1b trailing fault retention covers Group 1 so 90s wins ---
    for lbl, os_name, is_win, act_env, target_doc, target_opp, mix_h, grps_n2 in (
        (
            "win_mixed_phase1b_covers_90s",
            "nt",
            True,
            py_env,
            win_new_doc,
            port_cmd,
            {"type": "command", "command": alt_posix_cmd, "commandWindows": "echo user-r40"},
            [
                {"hooks": [{"type": "command", "command": "", "commandWindows": dead_win}]},
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": dead_win,
                            "timeout": 90,
                        },
                        {
                            "type": "command",
                            "command": alt_posix_cmd,
                            "commandWindows": "echo user-r40",
                        },
                        {
                            "type": "command",
                            "command": port_cmd,
                            "commandWindows": " ",
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
        (
            "posix_mixed_phase1b_covers_90s",
            "posix",
            False,
            pos_env,
            port_new_doc,
            valid_win_cmd,
            {"type": "command", "command": "echo user-r40", "commandWindows": alt_win_cmd},
            [
                {"hooks": [{"type": "command", "command": dead_posix, "commandWindows": " "}]},
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": dead_posix,
                            "commandWindows": valid_win_cmd,
                            "timeout": 90,
                        },
                        {
                            "type": "command",
                            "command": "echo user-r40",
                            "commandWindows": alt_win_cmd,
                        },
                        {
                            "type": "command",
                            "command": "",
                            "commandWindows": valid_win_cmd,
                            "timeout": 5,
                        },
                    ]
                },
            ],
        ),
    ):
        doc_n2 = {"hooks": {"PermissionRequest": grps_n2}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_n2, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            g0 = m1["hooks"]["PermissionRequest"][0]["hooks"]
            g1 = m1["hooks"]["PermissionRequest"][1]["hooks"]
            # Group 0's trailing active fault survives via Phase 1b:
            assert any(select_codex_effective_command(h, is_windows=is_win)[1] for h in g0), (
                lbl,
                only_broken,
                g0,
            )
            # Group 1 keeps its earlier 90s opposite-platform declaration at index 0 before mixed at index 1:
            assert len(g1) == 2 and g1[1] == mix_h, (lbl, only_broken, g1)
            assert (
                select_codex_effective_command(g1[0], is_windows=not is_win)[1] == target_opp
                and g1[0].get("timeout") == 90
                and not select_codex_effective_command(g1[0], is_windows=is_win)[1]
            ), (lbl, only_broken, g1)


def test_dr2_r41_n1_discarded_pass2_candidate_does_not_supersede_dedicated(
    tmp_path: Path, monkeypatch
) -> None:
    """DR-2 R41-N1: A Pass-2 candidate covered by an earlier Phase-1c slot must not supersede a dedicated copy."""
    from tokenpak._codex_hook_cmd import (
        format_windows_hook_executable,
        select_codex_effective_command,
    )
    from tokenpak.companion.codex import hooks as codex_hooks

    py_fmt = format_windows_hook_executable(sys.executable)
    py_env = {"PATH": str(Path(sys.executable).parent)}
    pos_bin = tmp_path / "posix_bin_r41"
    pos_bin.mkdir()
    (pos_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(pos_bin / "python3", 0o755)
    pos_env = {"PATH": str(pos_bin)}

    a_pos = "python3 -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b_pos = "python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    a_win = f"{py_fmt} -X utf8 -m tokenpak.companion.codex.hook_runner PreToolUse"
    b_win = f"{py_fmt} -m tokenpak.companion.codex.hook_runner PreToolUse"
    x_win = r"C:\DeadX41\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    y_win = r"C:\DeadY41\python.exe -m tokenpak.companion.codex.hook_runner PreToolUse"
    x_pos = "/opt/deadx41/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"
    y_pos = "/opt/deady41/bin/python3 -m tokenpak.companion.codex.hook_runner PreToolUse"

    win_new_doc = {
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": a_win, "timeout": 15}]}]}
    }
    pos_new_doc = {
        "hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": a_pos, "timeout": 5}]}]}
    }

    for lbl, os_name, is_win, act_env, target_doc, a_opp, hooks_in in (
        (
            "win_r41_n1",
            "nt",
            True,
            py_env,
            win_new_doc,
            a_pos,
            [
                {"type": "command", "command": a_pos, "commandWindows": x_win, "timeout": 2},
                {"type": "command", "command": a_pos, "commandWindows": y_win, "timeout": 90},
                {"type": "command", "command": "echo user-r41", "timeout": 20},
                {
                    "type": "command",
                    "command": b_pos,
                    "commandWindows": "echo user-w",
                    "timeout": 10,
                },
                {"type": "command", "command": a_pos, "commandWindows": " ", "timeout": 5},
                {"type": "command", "command": "", "commandWindows": y_win, "timeout": 30},
            ],
        ),
        (
            "posix_r41_n1",
            "posix",
            False,
            pos_env,
            pos_new_doc,
            a_win,
            [
                {"type": "command", "command": x_pos, "commandWindows": a_win, "timeout": 2},
                {"type": "command", "command": y_pos, "commandWindows": a_win, "timeout": 90},
                {"type": "command", "command": "echo user-r41", "timeout": 20},
                {
                    "type": "command",
                    "command": "echo user-p",
                    "commandWindows": b_win,
                    "timeout": 10,
                },
                {"type": "command", "command": "", "commandWindows": a_win, "timeout": 5},
                {"type": "command", "command": y_pos, "commandWindows": " ", "timeout": 30},
            ],
        ),
    ):
        doc_in = {"hooks": {"PermissionRequest": [{"hooks": hooks_in}]}}
        for only_broken in (False, True):
            with monkeypatch.context() as mp:
                mp.setattr(codex_hooks.os, "name", os_name)
                mp.setenv("PATH", act_env["PATH"])
                m1 = codex_hooks._merge_hooks(doc_in, target_doc, only_broken=only_broken)
                m2 = codex_hooks._merge_hooks(m1, target_doc, only_broken=only_broken)
            assert m2 == m1, (lbl, only_broken, m1, m2)
            out_hs = m1["hooks"]["PermissionRequest"][0]["hooks"]
            assert len(out_hs) == 6, (lbl, only_broken, out_hs)
            # Slot 0 keeps active X with opposite disabled; slot 1 becomes disabled placeholder;
            # slots 2 & 3 stay intact; slot 4 keeps dedicated A with 5s timeout AFTER user hook!
            assert not select_codex_effective_command(out_hs[0], is_windows=not is_win)[1], out_hs
            assert out_hs[1]["command"] == "" and out_hs[1]["commandWindows"] == " ", out_hs
            assert out_hs[2] == hooks_in[2] and out_hs[3] == hooks_in[3], out_hs
            a_slots = [
                (i, h.get("timeout"))
                for i, h in enumerate(out_hs)
                if select_codex_effective_command(h, is_windows=not is_win)[1] == a_opp
            ]
            assert a_slots == [(4, 5)], (lbl, only_broken, a_slots, out_hs)


@pytest.mark.parametrize("quotes", ['"', '"""', "'''"])
def test_legacy_leftovers_are_settings_and_no_text(tmp_path: Path, quotes: str) -> None:
    from tokenpak.harnesses.codex import _detect_legacy_leftovers

    line = "suppress_unstable_features_warning = true, codex_hooks, tokenpak-companion"
    text = f"text = {quotes}{line}{quotes}\n"
    if quotes != '"':
        text += f"more = {quotes}\n{line}\n[mcp_servers.tokenpak-companion]\n{quotes}\n"
    config = tmp_path / "config.toml"
    config.write_text(text, encoding="utf-8")
    assert _detect_legacy_leftovers(tmp_path)[0] == []
    config.write_text(
        text + "[features]\ncodex_hooks = true\n[mcp_servers.tokenpak-companion]\ncommand = 'x'\n",
        encoding="utf-8",
    )
    assert len(_detect_legacy_leftovers(tmp_path)[0]) == 2
    config.write_text(f"{line} = [", encoding="utf-8")
    assert len(_detect_legacy_leftovers(tmp_path)[0]) == 2, "nobody can read it, so it is named"
