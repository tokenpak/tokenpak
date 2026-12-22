# SPDX-License-Identifier: Apache-2.0
"""Conformance and A1-A7 tests for the Codex CLI HarnessAdapter (PR-2.3a / D7 first slice)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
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
    CodexHarnessAdapter,
    build_repaired_hooks_json,
    codex_hook_command,
    find_stale_windows_bash_hooks,
    repair_stale_windows_hooks,
)

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib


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

    # All 5 lifecycle hooks declared via -c with canonical positional <Event> syntax.
    assert "features.codex_hooks=true" in joined
    for ev in ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        assert f"hooks.{ev}=" in joined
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
        ("--remote", "wss://example.invalid"),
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
        with pytest.raises(LaunchPlanRefusedError, match="remote attachment"):
            materialize_launch_plan(plan, request=req, tokenpak_home=tpk_home)

    # Headless + require_guard refuses before request 1 when hooks.state is missing.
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

    # hooks.state marking session-flags hooks as explicitly "untrusted" MUST STILL refuse.
    (codex_dir / "hooks.state").write_text(
        json.dumps(
            {
                "hooks": [
                    {
                        "key": "/<session-flags>/config.toml:sessionStart:0:0",
                        "source": "sessionFlags",
                        "trustStatus": "untrusted",
                        "command": "python -m tokenpak.companion.codex.hook_runner SessionStart",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED
    assert not adapter.launch_plan(hl_req).allowed

    # Once Codex records all 5 TokenPak session-flags hooks as "trusted", headless launch is allowed.
    all_five = [
        {
            "key": f"/<session-flags>/config.toml:{ev_camel}:0:0",
            "eventName": ev_camel,
            "source": "sessionFlags",
            "trustStatus": "trusted",
            "command": f"python -m tokenpak.companion.codex.hook_runner {ev_pascal}",
        }
        for ev_camel, ev_pascal in (
            ("sessionStart", "SessionStart"),
            ("userPromptSubmit", "UserPromptSubmit"),
            ("preToolUse", "PreToolUse"),
            ("postToolUse", "PostToolUse"),
            ("stop", "Stop"),
        )
    ]
    (codex_dir / "hooks.state").write_text(
        json.dumps({"hooks": all_five}),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED
    assert adapter.launch_plan(hl_req).allowed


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

    # Explicit `repair_stale_windows_hooks` (wired into `tokenpak doctor --fix`) heals in place.
    repaired_n, target, repair_err = repair_stale_windows_hooks(codex_dir, windows=True)
    assert repair_err is None
    assert repaired_n == 2
    assert target == hooks_path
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
        repair_checks = [c for c in payload["checks"] if c["check"] == "codex_windows_hooks_repair"]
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


def test_a6_inspect_and_doctor_disclose_p0_gaps_2d_and_4b_offline(tmp_path: Path) -> None:
    env, client_home, tpk_home = _isolated_env(tmp_path)
    codex_dir = client_home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text('approval_policy = "on-request"\n', encoding="utf-8")

    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)
    report = adapter.inspect()
    assert report.proxy_required is False
    assert report.requested_mode == IntegrationMode.PER_LAUNCH
    assert report.permission_changes == ("approval_policy=on-request",)
    assert any("2d" in w and "4b" in w for w in report.warnings)

    verify = adapter.verify()
    assert verify.ok is True
    gap_checks = [c for c in verify.checks if c.name == "codex-p0-disclosed-gaps"]
    assert len(gap_checks) == 1
    assert gap_checks[0].status == "warn"
    assert "2d" in gap_checks[0].detail and "4b" in gap_checks[0].detail
    assert "skills/extraRoots/set" in gap_checks[0].detail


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
        windows_launcher.subprocess,
        "call",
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
    assert windows_launcher.main(["--remote-agent"]) == 1
    assert calls == []
    assert "remote attachment" in capsys.readouterr().err.lower()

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
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home)

    def _entry(ev_camel: str, ev_pascal: str, status: str = "trusted", cmd: str | None = None):
        return {
            "key": f"/<session-flags>/config.toml:{ev_camel}:0:0",
            "eventName": ev_camel,
            "source": "sessionFlags",
            "trustStatus": status,
            "command": cmd
            if cmd is not None
            else f"python -m tokenpak.companion.codex.hook_runner {ev_pascal}",
        }

    events = (
        ("sessionStart", "SessionStart"),
        ("userPromptSubmit", "UserPromptSubmit"),
        ("preToolUse", "PreToolUse"),
        ("postToolUse", "PostToolUse"),
        ("stop", "Stop"),
    )

    # 1. Arbitrary trusted <session-flags> entry + hook_runner string elsewhere in JSON -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [_entry(c, p, status="trusted", cmd="echo other-hook") for c, p in events],
                "unrelated_note": "tokenpak.companion.codex.hook_runner",
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 2. Only 1 of 5 TokenPak events trusted (other 4 missing) -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps({"hooks": [_entry("sessionStart", "SessionStart")]}),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 3. 4 of 5 TokenPak events trusted -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps({"hooks": [_entry(c, p) for c, p in events[:4]]}),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 4. All 5 trusted + 1 extra untrusted TokenPak session-flag entry -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [
                    *[_entry(c, p) for c, p in events],
                    _entry("preToolUse", "PreToolUse", status="untrusted"),
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 5. Realistic command-less Codex key->status/hash map for all 5 events -> APPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "entries": {
                    f"C:\\<session-flags>\\config.toml:{c}:0:0": {
                        "trustStatus": "trusted",
                        "approvedHash": "sha256:abc123",
                    }
                    for c, _ in events
                }
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # 6. Command-less map with one event untrusted -> UNAPPROVED.
    hooks_state.write_text(
        json.dumps(
            {f"/<session-flags>/config.toml:{c}:0:0": (c != "preToolUse") for c, _ in events}
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.UNAPPROVED

    # 7. Explicit aggregate TokenPak entry covering all 5 lifecycle events -> APPROVED.
    hooks_state.write_text(
        json.dumps(
            {
                "hooks": [
                    {
                        "key": "/<session-flags>/config.toml",
                        "source": "sessionFlags",
                        "trustStatus": "trusted",
                        "command": "python -m tokenpak.companion.codex.hook_runner",
                        "events": [c for c, _ in events],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert adapter.inspect().hook_trust_state == HookTrustState.APPROVED

    # 8. Malformed / non-JSON hooks.state containing <session-flags> and hook_runner -> UNAPPROVED.
    hooks_state.write_text(
        "<session-flags> trusted tokenpak.companion.codex.hook_runner NOT-JSON",
        encoding="utf-8",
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

    custom_user_hook = {
        "type": "command",
        "command": r"bash C:\projects\tokenpak\my-custom-hook.sh",
    }
    genuine_stale_hook = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    dot_tokenpak_stale_hook = {
        "type": "command",
        "command": r"bash C:\Users\alice\.tokenpak\hooks\session_start.sh",
    }
    malicious_event_hook = {
        "type": "command",
        "command": r"bash C:\venv\tokenpak\companion\codex\hooks_stop.sh",
    }
    hooks_path.write_text(
        json.dumps(
            {
                "hooks": {
                    "SessionStart": [{"hooks": [dot_tokenpak_stale_hook]}],
                    "stop": [{"hooks": [custom_user_hook, genuine_stale_hook]}],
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

    # Detection finds ONLY the 2 genuine stale hooks under valid events (not the user hook, not the injected key).
    stale = find_stale_windows_bash_hooks(hooks_path, windows=True)
    assert len(stale) == 2

    repaired_text, count, err = build_repaired_hooks_json(hooks_path, windows=True)
    assert err is None
    assert count == 2
    assert repaired_text is not None
    repaired_doc = json.loads(repaired_text)
    # Unrelated user hook under C:\projects\tokenpak\ is preserved verbatim.
    assert repaired_doc["hooks"]["stop"][0]["hooks"][0] == custom_user_hook
    # Genuine stale hook under lowercase "stop" is repaired with canonical "Stop" argument.
    assert repaired_doc["hooks"]["stop"][0]["hooks"][1]["command"].endswith(" Stop")
    assert repaired_doc["hooks"]["SessionStart"][0]["hooks"][0]["command"].endswith(" SessionStart")
    # Malicious event key is left untouched — never interpolated into a generated Python command.
    assert repaired_doc["hooks"]["Stop & calc.exe"][0]["hooks"][0] == malicious_event_hook
    assert "calc.exe" not in repaired_doc["hooks"]["stop"][0]["hooks"][1]["command"]

    # Fix 5: verify() / inspect() stale-hook remediation directs ONLY to `tokenpak doctor --fix`.
    adapter = CodexHarnessAdapter(env=env, tokenpak_home=tpk_home, windows=True)
    report = adapter.inspect()
    stale_leftovers = [entry for entry in report.legacy_leftovers if "stale Windows bash" in entry]
    assert len(stale_leftovers) == 1
    assert "tokenpak doctor --fix" in stale_leftovers[0]
    assert "--default on" not in stale_leftovers[0]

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
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", lambda: True)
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
        windows_launcher.subprocess,
        "call",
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


def test_public_text_hygiene_codex_harness_files_contain_no_private_names() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    checked = [
        repo_root / "tokenpak" / "harnesses" / "__init__.py",
        repo_root / "tokenpak" / "harnesses" / "_common.py",
        repo_root / "tokenpak" / "harnesses" / "builtins.py",
        repo_root / "tokenpak" / "harnesses" / "codex.py",
    ]
    forbidden = ("or" + "ca", "v2." + "0.0")
    for path in checked:
        text = path.read_text(encoding="utf-8").lower()
        for word in forbidden:
            assert word not in text, f"Forbidden term {word!r} found in {path}"
