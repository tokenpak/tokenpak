# SPDX-License-Identifier: Apache-2.0
"""Regression tests for DR-2 Round 5 findings (R5-B1..B4, R5-N1..N4, Claude B1..B3, N1..N4)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.cli.commands import install, integrate, uninstall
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


# ---------------------------------------------------------------------------
# 1. Claude B1 + N4 + Codex R5-B3 + R5-N2 + R5-N3 (MCP Windows PATH & exact case)
# ---------------------------------------------------------------------------


def test_r5_b3_n4_windows_pathext_case_insensitive_and_rejects_extensionless_which(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = isolated / "repo"
    work.mkdir()
    early_dir = isolated / "early_npm"
    early_dir.mkdir()
    # Earlier PATH dir contains ONLY an extensionless shell shim (no .cmd/.exe).
    shell_only = early_dir / "codex"
    shell_only.write_text("#!/bin/sh\n", encoding="utf-8")

    real_dir = isolated / "real_npm"
    real_dir.mkdir()
    # Uppercase .CMD on disk tested against lowercase PATHEXT, and vice-versa.
    real_cmd = real_dir / "codex.CMD"
    real_cmd.write_text("@echo ok\n", encoding="utf-8")

    monkeypatch.chdir(work)
    monkeypatch.setattr(codex_mcp, "_is_windows", lambda: True)
    monkeypatch.setenv("PATHEXT", ".com;.exe;.bat;.cmd")
    monkeypatch.setenv("PATH", os.pathsep.join([str(early_dir), str(real_dir)]))
    # Simulate Python 3.12+ shutil.which returning extensionless shell script from early_dir!
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: str(shell_only))

    resolved = codex_mcp._codex_executable()
    assert resolved is not None
    assert Path(resolved).resolve() == real_cmd.resolve()


def test_r5_n2_windows_path_rejects_drive_relative_rooted_entries(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_mcp, "_is_windows", lambda: True)
    assert codex_mcp._is_safe_absolute_windows_path(r"\tools\codex.CMD") is False
    assert codex_mcp._is_safe_absolute_windows_path(r"\tools") is False
    assert codex_mcp._is_safe_absolute_windows_path(r"C:relative\bin") is False
    assert codex_mcp._is_safe_absolute_windows_path(r"node_modules\.bin") is False
    assert codex_mcp._is_safe_absolute_windows_path(r"C:\npm\codex.CMD") is True

    monkeypatch.setenv("PATH", r"\tools")
    monkeypatch.setattr(codex_mcp.shutil, "which", lambda _name, **_kw: r"\tools\codex.CMD")
    assert codex_mcp._codex_executable() is None


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("Error: No MCP server named 'tokenpak-companion' found.", codex_mcp.MCP_STATUS_ABSENT),
        (
            "Error: No MCP server named 'TOKENPAK-COMPANION' found.",
            codex_mcp.MCP_STATUS_UNAVAILABLE,
        ),
        ("No such MCP server: TOKENPAK-COMPANION", codex_mcp.MCP_STATUS_UNAVAILABLE),
        (
            "MCP server 'TokenPak-Companion' not found",
            codex_mcp.MCP_STATUS_UNAVAILABLE,
        ),
    ],
)
def test_r5_n3_mcp_absence_server_name_is_case_sensitive(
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
# 2. Claude B2: allow 0o775 group-writable ~/.cache (reject world-writable 0o777)
# ---------------------------------------------------------------------------


def test_r5_claude_b2_group_writable_0775_cache_parent_succeeds(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_dir = isolated / ".cache" / "tokenpak" / "locks"
    lock_dir.mkdir(parents=True)
    real_lstat = Path.lstat

    def fake_0775_cache(self):
        st = real_lstat(self)
        if self in (isolated / ".cache", isolated / ".cache" / "tokenpak"):
            return os.stat_result(
                (0o40775, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        if self == lock_dir:
            return os.stat_result(
                (0o40700, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        return st

    monkeypatch.setattr(install, "_geteuid", lambda: 1000)
    monkeypatch.setattr(Path, "lstat", fake_0775_cache)
    assert install._claude_lock_dir() == lock_dir


# ---------------------------------------------------------------------------
# 3. Claude B3: 5-step Apply A -> Apply B -> Revert x3 idempotent for BOTH integrate & install
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entrypoint", ["integrate", "install"])
def test_r5_claude_b3_five_step_revert_idempotent_for_both_integrate_and_install(
    isolated: Path, entrypoint: str
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}", encoding="utf-8")
    claude = integrate._find("claude-code")

    def apply_url(url: str) -> None:
        if entrypoint == "integrate":
            assert integrate._apply_claude_code(url).ok is True
        else:
            install.configure_settings(mode="cli", proxy_url=url)

    apply_url(PROXY_1)
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    apply_url(PROXY_2)
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_2

    assert integrate._revert_integration(claude).ok is True
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    assert integrate._revert_integration(claude).ok is True
    assert json.loads(settings.read_bytes()) == {}

    # Third revert MUST stay idempotent and NEVER reinstall PROXY_1!
    rev3 = integrate._revert_integration(claude)
    assert rev3.ok is True
    assert json.loads(settings.read_bytes()) == {}


# ---------------------------------------------------------------------------
# 4. Codex R5-B1 + Claude N3: single backup byte read across surgical & fallback
# ---------------------------------------------------------------------------


def test_r5_b1_backup_mutated_between_surgical_classification_and_fallback_staging_is_rejected(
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

    # Mutate backup to unrelated gateway/theme settings RIGHT AFTER surgical
    # classification reads it and returns None — BEFORE fallback staging runs!
    real_surgical = integrate._surgical_revert_claude_code

    def mutate_after_surgical(*args, **kwargs):
        res = real_surgical(*args, **kwargs)
        assert res is None
        bak.write_text(
            json.dumps({"theme": "evil", "env": {"ANTHROPIC_BASE_URL": "https://evil.invalid"}}),
            encoding="utf-8",
        )
        return res

    monkeypatch.setattr(integrate, "_surgical_revert_claude_code", mutate_after_surgical)
    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False
    assert "backup changed during revert" in (rev.error or "")
    assert json.loads(settings.read_bytes()) == {}


# ---------------------------------------------------------------------------
# 5. Codex R5-B2 + R5-N4: single resolved proxy URL governs health probe AND provider injection
# ---------------------------------------------------------------------------


def test_r5_b2_receipt_only_health_probe_uses_single_resolved_proxy_url_on_port_change(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    codex_home = isolated / "isolated_codex"
    codex_home.mkdir(parents=True)
    cfg = codex_home / "config.toml"
    cfg.write_text('model = "gpt-5"\n', encoding="utf-8")
    receipt_out = isolated / "receipt.json"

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
    import tokenpak.companion.codex as codex_pkg

    monkeypatch.setitem(sys.modules, "tokenpak.companion.codex.session_home", fake_session_home)
    monkeypatch.setattr(codex_pkg, "session_home", fake_session_home, raising=False)

    # Simulate saved-port drift: first call returns 8766, any second call returns 9766!
    calls = 0

    def drifting_proxy_base_url(_env=None):
        nonlocal calls
        calls += 1
        return PROXY_1 if calls == 1 else PROXY_2

    monkeypatch.setattr(codex_launcher._endpoint, "proxy_base_url", drifting_proxy_base_url)

    probed_urls: list[str | None] = []

    def fake_health(timeout_seconds=None, *, proxy_base_url=None):
        probed_urls.append(proxy_base_url)
        return True

    captured_cmd: list[list[str]] = []
    captured_env: list[dict[str, str]] = []
    monkeypatch.setattr(codex_launcher, "_local_proxy_is_healthy", fake_health)
    monkeypatch.setattr(
        codex_launcher,
        "_run_codex_process",
        lambda cmd, env, on_start=None: (
            captured_cmd.append(list(cmd)) or captured_env.append(dict(env)) or 0,
            codex_launcher.empty_usage(),
        ),
    )
    monkeypatch.setattr(codex_launcher.shutil, "which", lambda _name: "/usr/bin/codex")

    rc = codex_launcher.main(
        ["--receipt-only", "exec", "hi"],
        receipt_out=str(receipt_out),
        run_id="run-r5-b2",
    )
    assert rc == 0
    # Proxy base URL must be resolved ONCE (Codex R6-N1), and health probe,
    # command, child env, and receipt must never observe drifted PROXY_2 (Claude N8).
    assert calls == 1
    assert probed_urls == [PROXY_1]
    assert any(f'base_url="{PROXY_1}/v1"' in arg for arg in captured_cmd[0])
    assert not any(PROXY_2 in arg for arg in captured_cmd[0])
    assert PROXY_2 not in json.dumps(captured_env[0])
    assert PROXY_2 not in receipt_out.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 6. Codex R5-B4 + R5-N1: soft uninstall follows pinned provenance & preserves warning
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mutation", ["direct", "route_change", "tier_change"])
def test_r5_b4_soft_uninstall_follows_pinned_legacy_provenance_not_unrelated_newer_backup(
    isolated: Path, mutation: str
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    if mutation == "route_change":
        assert integrate._apply_claude_code(PROXY_2).ok is True
    elif mutation == "tier_change":
        assert integrate._apply_claude_code(PROXY_1, tier="auto").ok is True

    outcome, detail = uninstall._unroute_settings()
    assert outcome == "done"
    assert "ownership is unknown" in detail
    after = json.loads(settings.read_bytes())
    assert after["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"
    assert after["permissions"]["defaultMode"] == "default"


def test_r5_b4_soft_uninstall_refuses_ambiguous_recovery_when_pinned_legacy_backup_missing(
    isolated: Path,
) -> None:
    settings, bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    bak_1000.unlink()
    before = settings.read_bytes()

    outcome, detail = uninstall._unroute_settings()
    assert outcome == "fail"
    assert "settings.json.bak.1000" in detail
    assert settings.read_bytes() == before


def test_r5_n1_reverting_tier_over_intermediate_route_preserves_legacy_warning(
    isolated: Path,
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    # Apply route change -> creates route:<ts> pointing to bak holding default:1000.
    assert integrate._apply_claude_code(PROXY_2).ok is True
    # Apply tier over that intermediate route-only record.
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    # Reverting tier back onto the intermediate route-only record MUST keep _UNKNOWN_MODE_NOTE!
    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is True
    assert any("ownership is unknown" in c for c in rev.changes)
    after = json.loads(settings.read_bytes())
    assert after["permissions"]["defaultMode"] == "default"
    assert after["env"]["ANTHROPIC_BASE_URL"] == PROXY_2
