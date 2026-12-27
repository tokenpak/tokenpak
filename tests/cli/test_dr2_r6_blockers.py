# SPDX-License-Identifier: Apache-2.0
"""DR-2 Round 6 regression tests for Codex R6-B1..B3, R6-N1..N2, and Claude B1, N1..N8."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tokenpak.cli.commands import doctor, install, integrate, permissions, setup, uninstall
from tokenpak.companion.codex import mcp_config as codex_mcp

PROXY_1 = "http://127.0.0.1:8766"
PROXY_2 = "http://127.0.0.1:9766"


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tokenpak"))
    monkeypatch.delenv("TOKENPAK_PROXY_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(setup, "detect_openai", lambda: False)
    monkeypatch.setattr(doctor, "CANONICAL_PROXY_URL", PROXY_1)
    monkeypatch.setattr(uninstall, "_teardown_codex", lambda: ("noop", "fixture"))
    monkeypatch.setattr(uninstall, "_stop_proxy", lambda: ("noop", "fixture"))
    return tmp_path


def _seed_legacy_claude(isolated: Path) -> tuple[Path, Path, Path]:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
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
# 1. Codex R6-B1 + Claude N2: verified pinned routing chain outranks newer
#    permissions-only or reverted same-marker backups
# ---------------------------------------------------------------------------


def test_r6_b1_permissions_backup_does_not_override_pinned_routing_chain(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ambiguous unrouted permissions backup (.4000) fails closed (never restores temporary-gw)."""
    # Step 1: Begin with default:1000 referencing https://original-gw.invalid.
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)

    # Step 2: Change proxy -> creates pinned backup (e.g. .3000) holding default:1000
    # and updates settings.json to route:<stamp> with PROXY_2.
    assert integrate._apply_claude_code(PROXY_2).ok is True
    after_route = json.loads(settings.read_bytes())
    route_marker = after_route["env"][install._INSTALLED_MODE_KEY]
    assert route_marker.startswith("route:")

    # Step 3: Temporarily select another gateway and apply a permissions tier ->
    # creates newer backup (e.g. .4000) carrying the same route:<stamp> marker.
    after_route["env"]["ANTHROPIC_BASE_URL"] = "https://temporary-gw.invalid"
    settings.write_text(json.dumps(after_route), encoding="utf-8")
    tier_res = permissions.apply_claude_tier("auto")
    assert tier_res.ok is True
    assert tier_res.backup_path is not None
    perm_bak_path = Path(tier_res.backup_path)
    perm_bak = json.loads(perm_bak_path.read_bytes())
    assert perm_bak["env"][install._INSTALLED_MODE_KEY] == route_marker
    assert perm_bak["env"]["ANTHROPIC_BASE_URL"] == "https://temporary-gw.invalid"

    # Step 4: Restore the managed proxy and run soft uninstall.
    # Because this on-disk state is bit-for-bit identical to a legacy
    # `integrate --apply --tier auto` reusing PROXY_2 over a manual user gateway
    # (Codex R8-B2), uninstall MUST fail closed rather than silently installing
    # temporary-gw.invalid or discarding a user gateway.
    live = json.loads(settings.read_bytes())
    live["env"]["ANTHROPIC_BASE_URL"] = PROXY_2
    settings.write_text(json.dumps(live), encoding="utf-8")

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    before = settings.read_bytes()
    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == []
    assert settings.read_bytes() == before
    receipt = json.loads(capsys.readouterr().out)
    claude_step = receipt["operations"][0]
    assert claude_step["outcome"] == "fail"
    assert perm_bak_path.name in claude_step["detail"]
    assert "temporary-gw.invalid" not in settings.read_text(encoding="utf-8")


@pytest.mark.parametrize("entrypoint", ["install", "integrate"])
def test_r6_claude_n2_apply_a_apply_b_revert_then_uninstall(
    isolated: Path, entrypoint: str
) -> None:
    """Apply A -> Apply B -> Revert leaves bak.T2 carrying route:T1; uninstall must ignore it."""
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"TOKENPAK_PROFILE": "user-custom-profile"}}),
        encoding="utf-8",
    )

    if entrypoint == "install":
        install.configure_settings(proxy_url=PROXY_1)
        install.configure_settings(proxy_url=PROXY_2)
    else:
        assert integrate._apply_claude_code(PROXY_1).ok is True
        assert integrate._apply_claude_code(PROXY_2).ok is True

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is True
    mid = json.loads(settings.read_bytes())
    assert mid["env"]["ANTHROPIC_BASE_URL"] == PROXY_1

    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 0
    after = json.loads(settings.read_bytes())
    assert after == {"env": {"TOKENPAK_PROFILE": "user-custom-profile"}}


# ---------------------------------------------------------------------------
# 2. Codex R6-B2 + Claude N1: incomplete pinned chain ALWAYS fails closed cleanly
#    (modern route:<stamp> AND intermediate route:<stamp> hiding legacy)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entrypoint", ["install", "integrate"])
@pytest.mark.parametrize(
    "fault",
    ["missing", "unreadable", "malformed_env", "recursion_error", "cyclic", "permission_error"],
)
def test_r6_b2_incomplete_modern_route_chain_fails_closed_and_is_retryable(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entrypoint: str,
    fault: str,
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"env": {"TOKENPAK_PROFILE": "my-custom-profile"}}),
        encoding="utf-8",
    )
    if entrypoint == "install":
        install.configure_settings(proxy_url=PROXY_1)
    else:
        assert integrate._apply_claude_code(PROXY_1).ok is True

    stamp = install._routing_backup_stamp(json.loads(settings.read_bytes()))
    assert stamp is not None and stamp != "0"
    bak = settings.with_name(f"settings.json.bak.{stamp}")
    original_bak_bytes = bak.read_bytes()

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("noop", "stopped")
    )

    real_is_file = Path.is_file
    real_snapshot = install._load_settings_snapshot
    if fault == "missing":
        bak.unlink()
    elif fault == "unreadable":
        bak.write_bytes(b"{not-json")
    elif fault == "malformed_env":
        bak.write_text(json.dumps({"env": "not-a-dict"}), encoding="utf-8")
    elif fault == "recursion_error":

        def boom_recursion(path=None):
            if path == bak:
                raise RecursionError("maximum recursion depth exceeded")
            return real_snapshot(path)

        monkeypatch.setattr(install, "_load_settings_snapshot", boom_recursion)
    elif fault == "cyclic":
        bak.write_text(
            json.dumps({"env": {install._INSTALLED_MODE_KEY: f"route:{stamp}"}}),
            encoding="utf-8",
        )
    elif fault == "permission_error":

        def deny_bak(self: Path) -> bool:
            if self == bak:
                raise PermissionError("simulated EACCES")
            return real_is_file(self)

        monkeypatch.setattr(Path, "is_file", deny_bak)

    before_settings = settings.read_bytes()
    plan_note, plan_detail = uninstall._routing_status()
    assert plan_note == "routing recovery incomplete"
    assert bak.name in plan_detail

    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc == 1
    assert stop_calls == [], "proxy stop must be skipped when routing recovery fails"
    assert settings.read_bytes() == before_settings

    receipt = json.loads(capsys.readouterr().out)
    assert receipt["operations"][0]["outcome"] == "fail"
    assert bak.name in receipt["operations"][0]["detail"]
    assert "ANTHROPIC_BASE_URL" in receipt["operations"][0]["detail"]

    # Restore backup and retry -> custom TOKENPAK_PROFILE is recovered cleanly!
    monkeypatch.setattr(Path, "is_file", real_is_file)
    monkeypatch.setattr(install, "_load_settings_snapshot", real_snapshot)
    bak.write_bytes(original_bak_bytes)
    rc2 = uninstall.run_uninstall(soft=True, output_json=True)
    assert rc2 == 0
    assert len(stop_calls) == 1
    assert json.loads(settings.read_bytes()) == {"env": {"TOKENPAK_PROFILE": "my-custom-profile"}}


@pytest.mark.parametrize("fault", ["missing", "unreadable", "malformed_env", "cyclic"])
def test_r6_b2_broken_intermediate_route_hiding_legacy_fails_closed(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    assert integrate._apply_claude_code(PROXY_2).ok is True

    mid_stamp = install._routing_backup_stamp(json.loads(settings.read_bytes()))
    assert mid_stamp is not None and mid_stamp != "1000"
    mid_bak = settings.with_name(f"settings.json.bak.{mid_stamp}")
    original_mid = mid_bak.read_bytes()

    stop_calls: list[str] = []
    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("noop", "stopped")
    )

    if fault == "missing":
        mid_bak.unlink()
    elif fault == "unreadable":
        mid_bak.write_bytes(b"{broken")
    elif fault == "malformed_env":
        mid_bak.write_text(json.dumps({"env": ["bad"]}), encoding="utf-8")
    elif fault == "cyclic":
        mid_bak.write_text(
            json.dumps({"env": {install._INSTALLED_MODE_KEY: f"route:{mid_stamp}"}}),
            encoding="utf-8",
        )

    before = settings.read_bytes()
    assert uninstall.run_uninstall(soft=True, output_json=True) == 1
    assert stop_calls == []
    assert settings.read_bytes() == before

    # Restoring the intermediate backup lets uninstall recover the underlying legacy gateway!
    mid_bak.write_bytes(original_mid)
    assert uninstall.run_uninstall(soft=True, output_json=True) == 0
    assert len(stop_calls) == 1
    restored = json.loads(settings.read_bytes())
    assert restored["env"]["ANTHROPIC_BASE_URL"] == "https://original-gw.invalid"


# ---------------------------------------------------------------------------
# 3. Claude B1 + Codex R6-B3: skip proxy stop (and hard purge / package removal)
#    when Claude routing recovery fails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hard", [False, True])
@pytest.mark.parametrize("output_json", [False, True])
def test_r6_b3_run_uninstall_skips_proxy_stop_and_hard_purge_when_claude_recovery_fails(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    hard: bool,
    output_json: bool,
) -> None:
    settings, bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    bak_1000.unlink()
    before_settings = settings.read_bytes()

    tpk_home = isolated / ".tokenpak"
    tpk_home.mkdir(parents=True, exist_ok=True)
    cfg = tpk_home / "config.yaml"
    cfg.write_text("port: 8766\n", encoding="utf-8")
    db = tpk_home / "monitor.db"
    db.write_bytes(b"sqlite-data")

    stop_calls: list[str] = []
    check_calls: list[str] = []
    pkg_calls: list[str] = []

    monkeypatch.setattr(
        uninstall, "_stop_proxy", lambda: stop_calls.append("stop") or ("done", "stopped")
    )
    monkeypatch.setattr(
        uninstall, "_check_no_proxy", lambda: check_calls.append("check") or ("noop", "none")
    )
    monkeypatch.setattr(
        uninstall,
        "_remove_package",
        lambda *a, **kw: pkg_calls.append("remove"),
    )

    capsys.readouterr()
    rc = uninstall.run_uninstall(soft=not hard, hard=hard, yes=hard, output_json=output_json)
    out = capsys.readouterr().out

    assert rc == 1
    assert stop_calls == [], "proxy MUST NOT be stopped while Claude still points at it"
    assert check_calls == [], "hard proxy check must be skipped when Claude recovery failed"
    assert pkg_calls == [], "package removal must be skipped when Claude recovery failed"
    assert settings.read_bytes() == before_settings
    assert json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert cfg.is_file() and db.is_file(), (
        "hard purge must NOT delete proxy state on failed recovery"
    )

    if output_json:
        receipt = json.loads(out)
        ops_by_op = {op["op"]: op for op in receipt["operations"]}
        assert receipt["operations"][0]["outcome"] == "fail"
        assert "settings.json.bak.1000" in receipt["operations"][0]["detail"]
        stop_op = ops_by_op["Stop running proxy (if any)"]
        assert stop_op["outcome"] == "skip"
        assert "ANTHROPIC_BASE_URL" in stop_op["detail"]
        assert "tokenpak uninstall" in stop_op["detail"]
        if hard:
            assert all(
                op["outcome"] == "skip" for op in receipt["operations"] if op["phase"] == "hard"
            )
    else:
        assert "settings.json.bak.1000" in out
        assert "ANTHROPIC_BASE_URL" in out
        assert "tokenpak uninstall" in out


# ---------------------------------------------------------------------------
# 4. Quick Polish: Claude N3, N4, N5, N6, N7
# ---------------------------------------------------------------------------


def test_r6_claude_n3_fallback_refuses_without_validated_backup_and_surgical_catches_recursion(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    bak = settings.with_name("settings.json.bak.1000")
    bak.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    settings.write_text("{}", encoding="utf-8")

    # (a) If surgical returns None without providing validated backup bytes,
    # fallback MUST refuse with manual_review without re-reading bak from disk.
    real_read_bytes = Path.read_bytes
    bak_reads: list[Path] = []

    def spy_read_bytes(self: Path) -> bytes:
        if self == bak:
            bak_reads.append(self)
        return real_read_bytes(self)

    monkeypatch.setattr(integrate, "_surgical_revert_claude_code", lambda *a, **kw: None)
    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is False and rev.error == "manual_review"
    assert bak_reads == []

    # (b) RecursionError inside _surgical_revert_claude_code's json.loads MUST
    # convert into ValueError -> clean ApplyResult(ok=False).
    monkeypatch.undo()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: isolated))
    real_loads = integrate.json.loads

    def boom_loads(raw, *a, **kw):
        if raw == bak.read_bytes():
            raise RecursionError("maximum recursion depth exceeded")
        return real_loads(raw, *a, **kw)

    monkeypatch.setattr(integrate.json, "loads", boom_loads)
    with pytest.raises(ValueError, match="not valid JSON"):
        integrate._surgical_revert_claude_code(settings, bak)
    rev2 = integrate._revert_integration(integrate._find("claude-code"))
    assert rev2.ok is False
    assert "not valid JSON" in (rev2.error or "")


def test_r6_claude_n4_configure_settings_rebinds_env_after_retire(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = isolated / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"env": {"KEEP": "yes"}}), encoding="utf-8")

    real_retire = install._retire_stale_mode

    def replacing_retire(doc: dict) -> None:
        real_retire(doc)
        doc["env"] = dict(doc.get("env") or {})

    monkeypatch.setattr(install, "_retire_stale_mode", replacing_retire)
    install.configure_settings(proxy_url=PROXY_1)
    saved = json.loads(settings.read_bytes())
    assert saved["env"]["ANTHROPIC_BASE_URL"] == PROXY_1
    assert saved["env"][install._INSTALLED_BASE_URL_KEY] == PROXY_1
    assert saved["env"]["KEEP"] == "yes"
    assert install._routing_backup_stamp(saved) is not None


@pytest.mark.parametrize(
    ("parent_mode", "leaf_mode", "expect_ok"),
    [
        pytest.param(0o40777, 0o40700, False, id="world-writable-parent-no-sticky-rejected"),
        pytest.param(0o41777, 0o40700, True, id="sticky-parent-01777-accepted"),
        pytest.param(0o40775, 0o40770, False, id="group-writable-leaf-0770-rejected"),
    ],
)
def test_r6_claude_n5_lock_dir_parent_sticky_and_leaf_0770_enforcement(
    isolated: Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_mode: int,
    leaf_mode: int,
    expect_ok: bool,
) -> None:
    lock_dir = isolated / ".cache" / "tokenpak" / "locks"
    lock_dir.mkdir(parents=True)
    real_lstat = Path.lstat

    def fake_lstat(self: Path):
        st = real_lstat(self)
        if self in (isolated / ".cache", isolated / ".cache" / "tokenpak"):
            return os.stat_result(
                (parent_mode, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        if self == lock_dir:
            return os.stat_result(
                (leaf_mode, st.st_ino, st.st_dev, st.st_nlink, 1000, 1000, st.st_size, 0, 0, 0)
            )
        return st

    monkeypatch.setattr(install, "_geteuid", lambda: 1000)
    monkeypatch.setattr(Path, "lstat", fake_lstat)
    if expect_ok:
        assert install._claude_lock_dir() == lock_dir
    else:
        with pytest.raises(
            install._SettingsChangedError, match="Unsafe lock directory permissions"
        ):
            install._claude_lock_dir()


def test_r6_claude_n6_windows_path_search_only_stats_matching_candidates(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = isolated / "bin"
    bin_dir.mkdir()
    for i in range(20):
        (bin_dir / f"unrelated_{i}.dll").write_text("x", encoding="utf-8")
    (bin_dir / "codex").write_text("#!/bin/sh\n", encoding="utf-8")
    target = bin_dir / "codex.CMD"
    target.write_text("@echo ok\n", encoding="utf-8")

    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    statted: list[str] = []
    real_is_file = Path.is_file

    def spy_is_file(self: Path) -> bool:
        statted.append(self.name)
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", spy_is_file)
    found = codex_mcp._search_windows_path_excluding_cwd("codex")
    assert found is not None and Path(found) == target
    assert statted == ["codex.CMD"], f"should only stat candidate filenames, got {statted}"

    # Deterministic ordering if a case-sensitive dir lists both codex.cmd and codex.CMD.
    monkeypatch.setattr(codex_mcp.os, "listdir", lambda _p: ["codex.cmd", "codex.CMD"])
    monkeypatch.setattr(Path, "is_file", lambda _self: True)
    found_det = codex_mcp._search_windows_path_excluding_cwd("codex")
    assert found_det is not None and Path(found_det).name == "codex.CMD"


def test_r6_claude_n7_unknown_mode_note_appears_once_on_revert_and_uninstall(
    isolated: Path,
) -> None:
    settings, _bak_1000, _bak_2000 = _seed_legacy_claude(isolated)
    assert integrate._apply_claude_code(PROXY_2).ok is True
    assert integrate._apply_claude_code(PROXY_2, tier="auto").ok is True

    rev = integrate._revert_integration(integrate._find("claude-code"))
    assert rev.ok is True
    assert "\n".join(rev.changes).count("ownership is unknown") == 1

    outcome, detail = uninstall._unroute_settings()
    assert outcome == "done"
    assert detail.count("ownership is unknown") == 1
    assert (
        json.loads(settings.read_bytes())["env"]["ANTHROPIC_BASE_URL"]
        == "https://original-gw.invalid"
    )
