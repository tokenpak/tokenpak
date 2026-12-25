# SPDX-License-Identifier: Apache-2.0
"""Failing-first regression tests for DR-2 Round 4 findings (R4-B1..R4-B7, B-1..B-4, T-1..T-2)."""

from __future__ import annotations

import inspect
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import _offline_repair as repair
from tokenpak.cli.commands import install, integrate
from tokenpak.companion.codex import launcher as codex_launcher
from tokenpak.companion.codex import mcp_config as codex_mcp

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    for var in (
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_BASE",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "OPENAI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GEMINI_API_BASE",
        "TOKENPAK_PROXY_URL",
        "TOKENPAK_OPENAI_PROXY_URL",
        "TOKENPAK_PORT",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(integrate, "_is_interactive", lambda: False)
    return tmp_path


def _setup_client(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, client: str
) -> tuple[Path, Path]:
    if client == "aider":
        p = isolated / ".aider.conf.yml"
        p.write_bytes(b"# mine\nmodel: sonnet\n")
        assert integrate._apply_aider(PROXY_1).ok
        return repair._paths("aider")
    if client == "continue":
        p = isolated / ".continue" / "config.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'{"models": [{"title": "Mine", "provider": "anthropic"}]}\n')
        assert integrate._apply_continue(PROXY_1).ok
        return repair._paths("continue")
    p = isolated / "AppData" / "Cursor" / "User" / "settings.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b'{"editor.fontSize": 14}\n')
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: p)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: p)
    assert integrate._apply_cursor(PROXY_1).ok
    return repair._paths("cursor", target=p)


def _edit_one_route(client: str, target: Path) -> None:
    if client == "aider":
        edited = target.read_bytes().replace(
            f"anthropic-api-base: {PROXY_1}".encode(),
            b"anthropic-api-base: https://user-choice.invalid",
        )
        target.write_bytes(edited)
    elif client == "continue":
        data = json.loads(target.read_bytes())
        for entry in data["models"]:
            if entry.get("title") == "tokenpak-opus":
                entry["apiBase"] = "https://user-choice.invalid"
        target.write_bytes((json.dumps(data, indent=2) + "\n").encode())
    else:
        data = json.loads(target.read_bytes())
        data["cursor.general.anthropicBaseUrl"] = "https://user-choice.invalid"
        target.write_bytes((json.dumps(data, indent=2) + "\n").encode())


# ---------------------------------------------------------------------------
# 1. Codex R4-B1 + Claude T-1: consecutive interruptions & idempotent recount
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client", ["aider", "continue", "cursor"])
@pytest.mark.parametrize("partial", [False, True])
def test_r4_b1_consecutive_interruptions_during_final_receipt_write_recover(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, client: str, partial: bool
) -> None:
    target, receipt = _setup_client(isolated, monkeypatch, client)
    if partial:
        _edit_one_route(client, target)

    real_replace = repair._replace
    interrupts_remaining = 2

    def interrupt_final_receipt(path, data, previous, validate=None):
        nonlocal interrupts_remaining
        if path == receipt:
            state = json.loads(data).get("state")
            if state in ("restored", "partial") and interrupts_remaining > 0:
                interrupts_remaining -= 1
                raise OSError("simulated crash before final receipt write")
        return real_replace(path, data, previous, validate)

    monkeypatch.setattr(repair, "_replace", interrupt_final_receipt)

    # First attempt: target is replaced, crash before final receipt write.
    orig_input_hash = repair._hash(target.read_bytes())
    p1 = repair._inspect(client, target=target)
    assert p1["status"] == "preview"
    expected_changes = p1["changes"]
    with pytest.raises(OSError, match="simulated crash"):
        repair._inspect(client, p1["confirmation"], target=target)

    # Second attempt (consecutive interruption!): must preserve original pending
    # repairing receipt (input != result) and crash again only on finalization.
    p2 = repair._inspect(client, target=target)
    assert p2["status"] == "preview"
    with pytest.raises(OSError, match="simulated crash"):
        repair._inspect(client, p2["confirmation"], target=target)
    pending_after_second = json.loads(receipt.read_bytes())
    assert pending_after_second["state"] == "repairing"
    assert pending_after_second["input"] == orig_input_hash
    assert pending_after_second["changes"] == expected_changes

    # Third attempt: succeeds cleanly and preserves original changes count!
    p3 = repair._inspect(client, target=target)
    assert p3["status"] == "preview"
    final = repair._inspect(client, p3["confirmation"], target=target)
    assert final["changes"] == expected_changes
    if partial:
        assert final["status"] == "partial" and final["unresolved"] == 1
    else:
        assert final["status"] == "restored" and final["unresolved"] == 0


def test_r4_t1_recount_rejects_valid_counts_and_distinct_digests_when_routes_still_installed(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, receipt = _setup_client(isolated, monkeypatch, "aider")
    meta = json.loads(receipt.read_bytes())
    # Distinct valid digests (input != result == hash(current)) and changes=2 >= 1,
    # so _verified() accepts the record — the recount in _plan() MUST catch that
    # both Aider routes are still installed!
    current = target.read_bytes()
    fake_input_digest = "b" * 64
    assert fake_input_digest != repair._hash(current)
    bogus_repairing = {
        **{k: v for k, v in meta.items() if k != "state"},
        "state": "repairing",
        "input": fake_input_digest,
        "result": repair._hash(current),
        "changes": 2,
        "unresolved": 0,
    }
    raw = repair._json(bogus_repairing)
    receipt.write_bytes(raw)

    # Confirm _verified() accepts the schema/bounds so _plan()'s recount is exercised directly.
    repair._verified("aider", bogus_repairing, target=target)
    with pytest.raises(ValueError, match="inconsistent interrupted repair"):
        repair._plan("aider", target=target)
    assert receipt.read_bytes() == raw


# ---------------------------------------------------------------------------
# 2. Codex R4-B2 + Claude T-2: intended proxy URL resolved once + attached -s/-a + main()
# ---------------------------------------------------------------------------


def test_r4_b2_receipt_only_uses_intended_parent_proxy_url_consistently(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Explicit proxy_base_url=PROXY_2 (with ambient TOKENPAK_PROXY_URL unset)
    # must govern comparison against stripped env OPENAI_BASE_URL=PROXY_1/v1.
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    monkeypatch.setenv("OPENAI_BASE_URL", f"{PROXY_1}/v1")

    stripped = codex_launcher._vanilla_receipt_env()
    assert "TOKENPAK_PROXY_URL" not in stripped
    assert stripped["OPENAI_BASE_URL"] == f"{PROXY_1}/v1"

    monkeypatch.setattr(
        codex_launcher, "_local_proxy_is_healthy", lambda *a, **kw: pytest.fail("must not probe")
    )
    argv, routed = codex_launcher._with_tokenpak_proxy_route(
        ["exec", "hi"],
        env=stripped,
        config_path=isolated / ".codex" / "config.toml",
        proxy_base_url=PROXY_2,
    )
    assert routed is False
    assert argv == ["exec", "hi"]


def test_r4_b2_attached_short_s_and_a_permission_flags_suppress_launcher_default() -> None:
    argv_s, flags_s, skip_s, _ = codex_launcher._apply_launcher_mode(
        ["-sread-only", "exec", "hi"], "full-bypass"
    )
    assert flags_s == () and skip_s is not None and argv_s == ["-sread-only", "exec", "hi"]

    argv_a, flags_a, skip_a, _ = codex_launcher._apply_launcher_mode(
        ["-aon-request", "exec", "hi"], "approval-bypass"
    )
    assert flags_a == () and skip_a is not None and argv_a == ["-aon-request", "exec", "hi"]

    # After `--`, attached `-sread-only` is a literal argument, NOT a Codex flag.
    argv_post, flags_post, skip_post, _ = codex_launcher._apply_launcher_mode(
        ["exec", "--", "-sread-only"], "sandbox-bypass"
    )
    assert skip_post is None and flags_post == codex_launcher._SANDBOX_ARGS
    assert argv_post[:2] == list(codex_launcher._SANDBOX_ARGS)


def test_r4_t2_receipt_only_main_wires_selected_env_config_and_parent_proxy_url(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Place selected Codex home at a NON-default path (NOT ~/.codex) so omitting
    # config_path=paths.config or env=env in receipt-only main() fails immediately.
    codex_home = isolated / "custom_codex_home"
    codex_home.mkdir(parents=True, exist_ok=True)
    cfg = codex_home / "config.toml"
    cfg.write_text(
        'model_provider = "enterprise"\n\n'
        '[model_providers.enterprise]\nbase_url = "https://ent-gw.invalid/v1"\n',
        encoding="utf-8",
    )
    receipt_out = isolated / "receipt.json"
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("TOKENPAK_PROXY_URL", PROXY_2)

    class _FakePaths:
        mode = "shared"
        home = codex_home
        config = cfg
        mcp_config = cfg
        hooks = codex_home / "hooks.json"
        agents = codex_home / "AGENTS.md"
        skills_root = isolated / ".agents" / "skills"
        pid_sentinel = codex_home / "codex.pid"

        def report_rows(self):
            return []

        def environment(self, base):
            return {**base, "CODEX_HOME": str(self.home)}

    class _FakeLease:
        home_fd = None

        def assert_home_binding(self):
            pass

        def begin_transfer(self):
            pass

        def transfer_to(self, _pid):
            pass

        def release(self):
            return True

    fake_session_home = SimpleNamespace(
        MODE_ISOLATED="isolated",
        MODE_SHARED="shared",
        HomeInUseError=RuntimeError,
        InvalidSessionMode=ValueError,
        SessionLease=SimpleNamespace(acquire=lambda *a, **kw: _FakeLease()),
        select_paths=lambda *a, **kw: _FakePaths(),
        provision=lambda *a, **kw: SimpleNamespace(seeded=[], linked_credentials=[]),
        _generated_tokenpak_root=lambda _p: None,
        cleanup_isolated_homes=lambda *a, **kw: SimpleNamespace(removed=(), errors=()),
    )

    import sys

    import tokenpak.companion.codex as codex_pkg

    monkeypatch.setitem(sys.modules, "tokenpak.companion.codex.session_home", fake_session_home)
    monkeypatch.setattr(codex_pkg, "session_home", fake_session_home, raising=False)
    route_calls: list[dict[str, object]] = []
    real_with_route = codex_launcher._with_tokenpak_proxy_route

    def spy_with_route(argv, *args, env=None, config_path=None, proxy_base_url=None, **kwargs):
        route_calls.append(
            {"env": env, "config_path": config_path, "proxy_base_url": proxy_base_url}
        )
        return real_with_route(
            argv,
            *args,
            env=env,
            config_path=config_path,
            proxy_base_url=proxy_base_url,
            **kwargs,
        )

    monkeypatch.setattr(codex_launcher, "_with_tokenpak_proxy_route", spy_with_route)
    monkeypatch.setattr(
        codex_launcher,
        "_local_proxy_is_healthy",
        lambda *a, **kw: pytest.fail("enterprise gateway must prevent probing"),
    )
    captured_cmd: list[list[str]] = []

    def fake_run_codex(cmd, env, on_start=None):
        captured_cmd.append(list(cmd))
        return 0, codex_launcher.empty_usage()

    monkeypatch.setattr(codex_launcher, "_run_codex_process", fake_run_codex)
    monkeypatch.setattr(codex_launcher.shutil, "which", lambda _name: "/usr/bin/codex")

    # (a) Enterprise provider in selected home's config.toml with CODEX_HOME unset -> client_default.
    rc = codex_launcher.main(
        ["--receipt-only", "exec", "hi"],
        receipt_out=str(receipt_out),
        run_id="run-r4-t2-cfg",
    )
    assert rc == 0
    assert len(route_calls) == 1
    assert isinstance(route_calls[0]["env"], dict)
    assert route_calls[0]["env"].get("CODEX_HOME") == str(codex_home)
    assert "TOKENPAK_PROXY_URL" not in route_calls[0]["env"]
    assert route_calls[0]["config_path"] == cfg
    assert route_calls[0]["proxy_base_url"] == PROXY_2
    assert captured_cmd[-1] == ["codex", "exec", "hi"]
    saved = json.loads(receipt_out.read_text(encoding="utf-8"))
    assert saved["tokenpak_setup"]["traffic_routing"] == "client_default"

    # (b) Clean config.toml, OPENAI_BASE_URL=8766/v1, TOKENPAK_PROXY_URL=9766 ->
    # parent proxy URL must be resolved before _vanilla_receipt_env strips TOKENPAK_*!
    cfg.write_text('model = "gpt-5"\n', encoding="utf-8")
    monkeypatch.setenv("OPENAI_BASE_URL", f"{PROXY_1}/v1")
    monkeypatch.setenv("TOKENPAK_PROXY_URL", PROXY_2)
    rc2 = codex_launcher.main(
        ["--receipt-only", "exec", "hi"],
        receipt_out=str(receipt_out),
        run_id="run-r4-t2-env",
    )
    assert rc2 == 0
    assert len(route_calls) == 2
    assert isinstance(route_calls[1]["env"], dict)
    assert route_calls[1]["env"].get("OPENAI_BASE_URL") == f"{PROXY_1}/v1"
    assert route_calls[1]["config_path"] == cfg
    assert route_calls[1]["proxy_base_url"] == PROXY_2
    assert captured_cmd[-1] == ["codex", "exec", "hi"]
    saved2 = json.loads(receipt_out.read_text(encoding="utf-8"))
    assert saved2["tokenpak_setup"]["traffic_routing"] == "client_default"


# ---------------------------------------------------------------------------
# 3. Codex R4-B3 + R4-B4 + Claude B-3: legacy chain + pinned backup + 3rd revert no-op
# ---------------------------------------------------------------------------


def _seed_legacy_claude(isolated: Path) -> tuple[Path, Path, Path]:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    bak_1000 = settings.with_name("settings.json.bak.1000")
    bak_1000.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://original-gw.invalid"}}),
        encoding="utf-8",
    )
    bak_2000 = settings.with_name("settings.json.bak.2000")
    bak_2000.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://unrelated-gw.invalid"}}),
        encoding="utf-8",
    )
    profile = install.MODE_PROFILE_MAP[install.auto_detect_mode()]
    settings.write_text(
        json.dumps(
            {
                "env": {
                    "ANTHROPIC_BASE_URL": PROXY_1,
                    install._INSTALLED_BASE_URL_KEY: PROXY_1,
                    "TOKENPAK_PROFILE": profile,
                    install._INSTALLED_MODE_KEY: "default:1000",
                },
                "permissions": {"defaultMode": "default"},
            }
        ),
        encoding="utf-8",
    )
    return settings, bak_1000, bak_2000


def test_r4_b3_legacy_identical_reapply_reports_pinned_backup_not_unrelated_newer(
    isolated: Path,
) -> None:
    settings, bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    before = settings.read_bytes()
    res = integrate._apply_claude_code(PROXY_1, tier="strict")
    assert res.ok is True
    assert res.backup_path == str(bak_1000)
    assert settings.read_bytes() == before
    assert "ownership is unknown" in res.permission_warning


def test_r4_b3_legacy_proxy_change_advances_undo_chain_and_preserves_legacy_uncertainty(
    isolated: Path,
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    res = integrate._apply_claude_code(PROXY_2)
    assert res.ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_2
    assert "ownership is unknown" in res.permission_warning

    # First revert returns to PROXY_1 (not skipping straight to .1000!) and keeps legacy uncertainty.
    rev1 = integrate._revert_integration(integrate._find("claude-code"))
    assert rev1.ok is True
    after1 = json.loads(settings.read_bytes())
    assert after1["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert after1["env"][install._INSTALLED_MODE_KEY] == "default:1000"
    assert after1["permissions"]["defaultMode"] == "default"
    assert any("ownership is unknown" in c for c in rev1.changes)

    # Second revert returns to .1000 original gateway (NOT .2000!) and preserves defaultMode + note.
    rev2 = integrate._revert_integration(integrate._find("claude-code"))
    assert rev2.ok is True
    after2 = json.loads(settings.read_bytes())
    assert after2["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"
    assert after2["permissions"]["defaultMode"] == "default"
    assert any("ownership is unknown" in c for c in rev2.changes)


def test_r4_b3_claude_b3_legacy_tier_change_reverts_cleanly_to_original_gateway(
    isolated: Path,
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    res = integrate._apply_claude_code(PROXY_1, tier="auto")
    assert res.ok is True
    assert json.loads(settings.read_bytes())["permissions"]["defaultMode"] == "bypassPermissions"

    # First revert undoes auto -> restores default AND preserves legacy default:1000 pin!
    rev1 = integrate._revert_integration(integrate._find("claude-code"))
    assert rev1.ok is True
    after1 = json.loads(settings.read_bytes())
    assert after1["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert after1["permissions"]["defaultMode"] == "default"
    assert after1["env"][install._INSTALLED_MODE_KEY] == "default:1000"
    assert any("ownership is unknown" in c for c in rev1.changes)

    # Second revert follows default:1000 -> restores original gateway (NOT .2000!) + note.
    rev2 = integrate._revert_integration(integrate._find("claude-code"))
    assert rev2.ok is True
    after2 = json.loads(settings.read_bytes())
    assert after2["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"
    assert after2["permissions"]["defaultMode"] == "default"
    assert any("ownership is unknown" in c for c in rev2.changes)


def test_r4_b4_third_revert_after_exhausted_undo_chain_is_idempotent_noop(
    isolated: Path,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}", encoding="utf-8")
    claude = integrate._find("claude-code")

    assert integrate._apply_claude_code(PROXY_1).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    assert integrate._apply_claude_code(PROXY_2).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_2

    assert integrate._revert_integration(claude).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    assert integrate._revert_integration(claude).ok is True
    assert json.loads(settings.read_bytes()) == {}

    # Third revert MUST be an idempotent no-op — NEVER reinstall PROXY_1!
    rev3 = integrate._revert_integration(claude)
    assert rev3.ok is True
    assert json.loads(settings.read_bytes()) == {}


# ---------------------------------------------------------------------------
# 4. Codex R4-B5: full-copy fallback stages exact validated bytes & checks current permissions
# ---------------------------------------------------------------------------


def test_r4_b5_full_copy_fallback_rejects_backup_tampering_after_validation(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    routed_backup = {
        "env": {
            "ANTHROPIC_BASE_URL": PROXY_1,
            install._INSTALLED_BASE_URL_KEY: PROXY_1,
            "TOKENPAK_PROFILE": "balanced",
        }
    }
    bak = settings.with_name("settings.json.bak.1000")
    bak.write_text(json.dumps(routed_backup), encoding="utf-8")
    settings.write_text("{}", encoding="utf-8")

    tampered = json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}).encode()
    real_atomic = install._atomic_replacement
    from contextlib import contextmanager

    @contextmanager
    def tamper_backup_before_commit(path, *, before_replace=None):
        with real_atomic(path, before_replace=before_replace) as tmp:
            yield tmp
            # Attacker tampers with backup right before final validation/replace!
            bak.write_bytes(tampered)

    monkeypatch.setattr(install, "_atomic_replacement", tamper_backup_before_commit)
    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False
    assert "backup changed during revert" in (rev.error or "")
    assert json.loads(settings.read_bytes()) == {}


def test_r4_b5_full_copy_fallback_rejects_when_current_contains_permissions(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    bak = settings.with_name("settings.json.bak.1000")
    bak.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    settings.write_text(json.dumps({"permissions": {"defaultMode": "plan"}}), encoding="utf-8")

    def fake_surgical(*args, _validated_backup_out=None, **kwargs):
        if _validated_backup_out is not None:
            raw = bak.read_bytes()
            _validated_backup_out.append((raw, json.loads(raw)))
        return None

    monkeypatch.setattr(integrate, "_surgical_revert_claude_code", fake_surgical)

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False and rev.error == "manual_review"
    assert json.loads(settings.read_bytes()) == {"permissions": {"defaultMode": "plan"}}


# ---------------------------------------------------------------------------
# 5. Claude B-1 + Codex R4-B6 + R4-B7 + N-1/N-4: PATHEXT, exact server regex, portable mocks
# ---------------------------------------------------------------------------


def test_r4_claude_b1_windows_path_prefers_pathext_cmd_over_extensionless_and_skips_relative(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = isolated / "repo"
    work.mkdir()
    (work / "codex.cmd").write_text("@echo cwd-evil\n", encoding="utf-8")
    rel_bin = work / "node_modules" / ".bin"
    rel_bin.mkdir(parents=True)
    (rel_bin / "codex.cmd").write_text("@echo rel-evil\n", encoding="utf-8")

    npm_dir = isolated / "npm_global"
    npm_dir.mkdir()
    # Extensionless POSIX shell shim beside Windows .cmd wrapper (typical npm install!)
    (npm_dir / "codex").write_text("#!/bin/sh\n", encoding="utf-8")
    real_cmd = npm_dir / "codex.cmd"
    real_cmd.write_text("@echo ok\n", encoding="utf-8")

    monkeypatch.chdir(work)
    monkeypatch.setattr(codex_mcp, "_is_windows", lambda: True)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")
    monkeypatch.setenv("PATH", os.pathsep.join([str(Path("node_modules") / ".bin"), str(npm_dir)]))
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: str(work / "codex.cmd"))

    resolved = codex_mcp._codex_executable()
    assert resolved is not None
    assert Path(resolved).resolve() == real_cmd.resolve()

    # When only relative PATH / CWD shims exist (no safe absolute PATH binary), return None (never bare "codex")!
    monkeypatch.setenv("PATH", str(Path("node_modules") / ".bin"))
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: str(rel_bin / "codex.cmd"))
    assert codex_mcp._codex_executable() is None

    # When shutil.which returns None on Windows, return None (never bare "codex")!
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: None)
    assert codex_mcp._codex_executable() is None


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Error: No MCP server named 'tokenpak-companion' found.", codex_mcp.MCP_STATUS_ABSENT),
        ("No such MCP server: tokenpak-companion", codex_mcp.MCP_STATUS_ABSENT),
        (
            "Error: No MCP server named 'tokenpak-companion-dev' found.",
            codex_mcp.MCP_STATUS_UNAVAILABLE,
        ),
        ("No such MCP server: tokenpak-companion.test", codex_mcp.MCP_STATUS_UNAVAILABLE),
        (
            "No MCP server named 'my-tokenpak-companion' found",
            codex_mcp.MCP_STATUS_UNAVAILABLE,
        ),
    ],
)
def test_r4_b6_exact_server_name_matching_rejects_suffixes_and_prefixes(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, stderr: str, expected: str
) -> None:
    monkeypatch.setattr(codex_mcp, "_codex_executable", lambda: "/usr/bin/codex")

    def run(cmd, **kwargs):
        if cmd[1:3] == ["mcp", "get"]:
            return subprocess.CompletedProcess(cmd, 1, "", stderr)
        return subprocess.CompletedProcess(cmd, 1, "", "list unavailable")

    monkeypatch.setattr(
        codex_mcp,
        "subprocess",
        SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
    )
    assert codex_mcp._query_registration(isolated / ".codex") == expected


# ---------------------------------------------------------------------------
# 6. Claude B-4 + N-2: public restore_backup signature preserved & parent lock dir hardening
# ---------------------------------------------------------------------------


def test_r4_claude_b4_restore_backup_public_signature_is_unchanged() -> None:
    sig = inspect.signature(install.restore_backup)
    assert list(sig.parameters) == ["bak"]


def test_r4_n2_lock_parent_rejects_world_writable_without_sticky_bit(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = isolated / ".cache" / "tokenpak" / "locks"
    lock_dir.mkdir(parents=True)
    real_lstat = Path.lstat

    def fake_writable_parent(self):
        st = real_lstat(self)
        if self == isolated / ".cache":
            return os.stat_result(
                (0o40777, st.st_ino, st.st_dev, st.st_nlink, 0, 0, st.st_size, 0, 0, 0)
            )
        if self == lock_dir:
            return os.stat_result(
                (0o40700, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        return st

    monkeypatch.setattr(install, "_geteuid", lambda: 1000)
    monkeypatch.setattr(Path, "lstat", fake_writable_parent)
    with pytest.raises(install._SettingsChangedError, match="Unsafe lock directory"):
        install._claude_lock_dir()
