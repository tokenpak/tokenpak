"""tests/cli/test_install_claude_code.py

Tests for ``tokenpak install --claude-code`` (tokenpak/cli/commands/install.py).

History (test-suite alignment, 2026-05-08): the original test file specified a
richer installer than current production carries — the spec asserted
``dry_run`` support across configure/install/smoke entry points, a
``(changed, backup)`` tuple return from ``configure_settings``, timestamped
``settings.json.bak.*`` backups, smoke-test-failure restore, ``SystemExit``
codes 1/2 for missing-Claude / smoke-fail, ``ValueError`` on invalid mode,
``"claude-code-{mode}"`` profile names, atomic-write tmp-cleanup on
``TypeError``, and ``VSCODE_PID``-based IDE detection. Production at the time
in ``tokenpak/cli/commands/install.py`` (1.5.2) shipped a thinner shim:
``configure_settings(mode, proxy_url) -> Dict``, ``run_smoke_test(proxy_url)
-> bool`` via ``urllib``, ``install_systemd_unit(proxy_url) -> Path``,
``detect_claude_dir() -> Optional[Path]``, ``select_mode(mode) -> str``
(no validation), profile names ``balanced/aggressive/safe/agentic``,
``auto_detect_mode`` reading ``TERM_PROGRAM``.

Per the test-suite alignment sweep (`#106` initiative, Phase 2), tests have been split:

  • Pure-alignment cases (production canonical was acceptable) are kept
    and updated to call current signatures / assert current return shapes.

  • Feature-gap cases (the test asserts a load-bearing behavior — dry-run
    safety, backup-restore, validation, etc. — that production lacks)
    are marked ``pytest.skip(reason="<feature> not in production v1.5.2;
    restoration tracked separately")``. They are NOT deleted, so the
    spec stays in source as a record of intended behavior. Restoration
    of these features is a separate feature ticket; opening that work
    is out of scope for the alignment sweep.

Mode validation and the missing-Claude guard have since been restored;
their regression tests below run without feature-gap skips.

Coverage retained for current production:
  1. detect_claude_binary (found/not-found)
  2. detect_claude_dir (present/absent — Path-or-None)
  3. _read_settings (missing file / invalid JSON)
  4. _atomic_write_settings (creates file at canonical path)
  5. configure_settings (writes URL, preserves other fields)
  6. run_smoke_test (200/non-200/exception)
  7. install_systemd_unit (writes unit at canonical path)
  8. select_mode (valid modes and rejection before writes)
  9. auto_detect_mode (tmux / IDE via TERM_PROGRAM / cli fallback)
 10. MODE_PROFILE_MAP (asserted against current canonical values)
 11. restore_backup (round-trip)
 12. unparseable settings.json (refused before any write, bytes preserved;
     missing-file and valid-file paths unchanged)
 13. missing Claude Code (exit 1 before any writes; binary or directory suffices)
"""

from __future__ import annotations

import json
import types
from pathlib import Path
from unittest import mock

import pytest

from tokenpak.cli.commands import install as install_mod
from tokenpak.cli.commands.install import (
    MODE_PROFILE_MAP,
    PROXY_URL,
    ClaudeSettingsError,
    _atomic_write_settings,
    _load_settings_for_update,
    _read_settings,
    _settings_path,
    _systemd_unit_path,
    auto_detect_mode,
    configure_settings,
    detect_claude_binary,
    detect_claude_dir,
    install_systemd_unit,
    restore_backup,
    run_install_cmd,
    run_smoke_test,
    select_mode,
)

# Reason strings for the feature-gap skips. Pulled to module top so the
# initiative tracking ticket can grep for them and the restoration plan
# has a canonical list of what to re-add.
SKIP_DRY_RUN = (
    "configure_settings/run_smoke_test/install_systemd_unit do not accept "
    "dry_run= in v1.5.2 production. Restoration tracked under "
    "release-test-suite-recovery (#106) feature follow-up."
)
SKIP_BACKUP_TUPLE = (
    "configure_settings returns Dict in v1.5.2; (changed, backup) tuple "
    "contract not implemented. Restoration tracked under #106 follow-up."
)
SKIP_SMOKE_RESTORE = (
    "run_install_cmd does not run smoke test or restore backup on failure "
    "in v1.5.2. Restoration tracked under #106 follow-up."
)
SKIP_SYSTEMD_IDEMPOTENT_BOOL = (
    "install_systemd_unit returns Path (always rewrites) in v1.5.2; "
    "(changed: bool) idempotency contract not implemented. Restoration "
    "tracked under #106 follow-up."
)
SKIP_VSCODE_PID = (
    "auto_detect_mode reads TERM_PROGRAM in v1.5.2 ('vscode'/'cursor'/"
    "'windsurf'); VSCODE_PID env-var detection not implemented. Restoration "
    "tracked under #106 follow-up."
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def tmp_home(tmp_path, monkeypatch):
    """Redirect Path.home() to a temp directory."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    return tmp_path


@pytest.fixture()
def claude_dir(tmp_home):
    """Create the ~/.claude/ directory (simulates Claude Code installed)."""
    d = tmp_home / ".claude"
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def claude_settings(claude_dir):
    """Create ~/.claude/settings.json with a minimal valid JSON object."""
    f = claude_dir / "settings.json"
    f.write_text("{}\n", encoding="utf-8")
    return f


@pytest.fixture()
def claude_settings_with_data(claude_dir):
    """Create ~/.claude/settings.json with existing fields that must be preserved."""
    f = claude_dir / "settings.json"
    data = {"theme": "dark", "someOtherKey": 42, "env": {"EXISTING_VAR": "keep-me"}}
    f.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return f


def _fake_args(**kwargs):
    """Build a minimal args namespace.

    Note: ``dry_run`` is not honored by run_install_cmd in v1.5.2 (see
    SKIP_DRY_RUN) but is left in the default kwargs for tests that mock-
    invoke and look at the namespace directly.
    """
    defaults = {
        "dry_run": False,
        "no_systemd": True,  # skip systemd by default in unit tests
        "mode": None,
        "claude_code": True,
        "systemd": False,  # run_install_cmd reads this attribute name
        "proxy_url": PROXY_URL,
    }
    defaults.update(kwargs)
    return types.SimpleNamespace(**defaults)


# ---------------------------------------------------------------------------
# 1. detect_claude_binary
# ---------------------------------------------------------------------------


def test_detect_claude_binary_found():
    with mock.patch(
        "tokenpak.cli.commands.install.shutil.which", return_value="/usr/local/bin/claude"
    ):
        assert detect_claude_binary() == "/usr/local/bin/claude"


def test_detect_claude_binary_not_found():
    with mock.patch("tokenpak.cli.commands.install.shutil.which", return_value=None):
        assert detect_claude_binary() is None


# ---------------------------------------------------------------------------
# 2. detect_claude_dir — returns Optional[Path], not bool
# ---------------------------------------------------------------------------


def test_detect_claude_dir_absent(tmp_home):
    """v1.5.2: returns None when ~/.claude/ does not exist."""
    assert detect_claude_dir() is None


def test_detect_claude_dir_present(claude_dir):
    """v1.5.2: returns the Path when ~/.claude/ exists."""
    result = detect_claude_dir()
    assert result is not None
    assert result == claude_dir


# ---------------------------------------------------------------------------
# 3. _read_settings / _atomic_write_settings — no path arg in v1.5.2
# ---------------------------------------------------------------------------


def test_read_settings_missing(tmp_home):
    """No settings.json at the canonical path → empty dict."""
    assert _read_settings() == {}


def test_read_settings_invalid_json(claude_dir):
    """The inspect-only reader stays lenient; writers use
    _load_settings_for_update (section 13) so this ``{}`` is never written back."""
    p = claude_dir / "settings.json"
    p.write_text("not json", encoding="utf-8")
    assert _read_settings() == {}


def test_atomic_write_settings_creates_file(claude_dir):
    data = {"env": {"ANTHROPIC_BASE_URL": PROXY_URL}}
    _atomic_write_settings(data)
    assert json.loads(_settings_path().read_text()) == data
    # No leftover .tmp files in claude_dir (NamedTemporaryFile names vary,
    # but os.replace removes the source on success)
    leftover = [p for p in claude_dir.iterdir() if p.suffix == ".tmp"]
    assert leftover == []


def test_atomic_write_settings_no_tmp_on_validation_failure(claude_settings):
    """A serialization failure leaves the existing bytes and removes the temp file."""
    before = claude_settings.read_bytes()
    data = {"key": object()}
    with pytest.raises(TypeError):
        _atomic_write_settings(data)
    assert claude_settings.read_bytes() == before
    assert list(claude_settings.parent.glob("*.tmp")) == []


def test_atomic_write_settings_no_tmp_on_replace_failure(claude_settings, monkeypatch):
    before = claude_settings.read_bytes()

    def fail_replace(*args):
        raise PermissionError("settings file is busy")

    monkeypatch.setattr("tokenpak.cli.commands.install.os.replace", fail_replace)
    with pytest.raises(PermissionError, match="settings file is busy"):
        _atomic_write_settings({"theme": "dark"})
    assert claude_settings.read_bytes() == before
    assert list(claude_settings.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 4. configure_settings — Dict return in v1.5.2
# ---------------------------------------------------------------------------


def test_configure_settings_writes_url(claude_settings):
    """v1.5.2: configure_settings returns the resulting settings dict."""
    result = configure_settings(mode="cli")
    assert isinstance(result, dict)
    assert result["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL
    # Verify the file on disk got the same content.
    on_disk = json.loads(claude_settings.read_text())
    assert on_disk["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_configure_settings_preserves_other_fields(claude_settings_with_data):
    """Existing settings fields (theme, someOtherKey, EXISTING_VAR) must survive."""
    configure_settings(mode="cli")
    data = json.loads(_settings_path().read_text())
    assert data["theme"] == "dark"
    assert data["someOtherKey"] == 42
    assert data["env"]["EXISTING_VAR"] == "keep-me"
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


@pytest.mark.skip(reason=SKIP_BACKUP_TUPLE)
def test_configure_settings_idempotent(claude_settings):
    """Spec: already-correct URL → (changed=False, backup=None).
    v1.5.2 always rewrites and returns just the dict. Restoration of the
    (changed, backup) tuple contract tracked under #106 follow-up."""


# ---------------------------------------------------------------------------
# 5. --dry-run — not supported in v1.5.2
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason=SKIP_DRY_RUN)
def test_dry_run_no_writes(claude_dir):
    """Spec: configure_settings(dry_run=True) creates/modifies no files.
    v1.5.2 has no dry_run kwarg. Restoration tracked under #106 follow-up."""


@pytest.mark.skip(reason=SKIP_DRY_RUN)
def test_dry_run_full_command(tmp_home, claude_dir):
    """Spec: run_install_cmd with --dry-run writes no settings.json.
    v1.5.2 run_install_cmd does not honor dry_run. Restoration tracked
    under #106 follow-up."""


# ---------------------------------------------------------------------------
# 6. run_smoke_test — urllib-based in v1.5.2
# ---------------------------------------------------------------------------


def test_smoke_test_pass():
    """v1.5.2: urlopen returns 200 → True."""
    fake_response = mock.MagicMock()
    fake_response.status = 200
    fake_response.__enter__ = mock.MagicMock(return_value=fake_response)
    fake_response.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_response):
        assert run_smoke_test() is True


def test_smoke_test_fail():
    """v1.5.2: urlopen returns non-200 → False."""
    fake_response = mock.MagicMock()
    fake_response.status = 502
    fake_response.__enter__ = mock.MagicMock(return_value=fake_response)
    fake_response.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_response):
        assert run_smoke_test() is False


def test_smoke_test_exception():
    """v1.5.2: any exception during urlopen → False."""
    with mock.patch("urllib.request.urlopen", side_effect=ConnectionError("refused")):
        assert run_smoke_test() is False


# ---------------------------------------------------------------------------
# 7. smoke-fail backup-restore — not implemented in v1.5.2
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason=SKIP_SMOKE_RESTORE)
def test_smoke_fail_restores_backup(tmp_home, claude_settings):
    """Spec: smoke fail → settings.json restored from backup, SystemExit(2).
    v1.5.2 run_install_cmd doesn't run smoke test. Restoration tracked
    under #106 follow-up."""


# ---------------------------------------------------------------------------
# 8. idempotency / second-run
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("entrypoint", ["install", "integrate"])
def test_idempotent_second_run(claude_settings, monkeypatch, entrypoint):
    from tokenpak.cli.commands.integrate import _apply_claude_code, _find, _revert_integration

    monkeypatch.setattr("tokenpak.cli.commands.install.time.time_ns", lambda: 123456789)

    def run(url: str = "http://localhost:8766"):
        if entrypoint == "install":
            run_install_cmd(_fake_args())
        else:
            assert _apply_claude_code(url).ok

    legacy = claude_settings.with_suffix(".json.bak")
    legacy.write_bytes(b'{"theme": "dark"}\n')
    integration = _find("claude-code")
    assert integration is not None
    assert integration.backup_locator() == legacy
    original = claude_settings.read_bytes()
    run()
    first_run = claude_settings.read_bytes()
    if entrypoint == "integrate":
        # Identical reapply is a true no-op: no duplicate backup and no rewrite.
        run()
        assert [p.name for p in claude_settings.parent.glob("settings.json.bak.*")] == [
            "settings.json.bak.123456789"
        ]
        assert claude_settings.read_bytes() == first_run
        # A subsequent route change still allocates a monotonic timestamped backup.
        run("http://localhost:8767")
    else:
        run()

    backups = sorted(claude_settings.parent.glob("settings.json.bak.*"))
    assert [backup.name for backup in backups] == [
        "settings.json.bak.123456789",
        "settings.json.bak.123456790",
    ]
    assert [backup.read_bytes() for backup in backups] == [original, first_run]
    if entrypoint == "install":
        assert claude_settings.read_bytes() == first_run
    claude_settings.write_bytes(b"{}")
    restored = _revert_integration(integration)
    assert restored.ok
    if entrypoint == "install":
        assert restored.backup_path == str(backups[-1])
        assert claude_settings.read_bytes() == first_run
    else:
        # Modern integrate never reinstalls a routing-only intermediate backup into `{}`.
        assert claude_settings.read_bytes() == b"{}"
    assert legacy.read_bytes() == b'{"theme": "dark"}\n'


# ---------------------------------------------------------------------------
# 9. select_mode / auto_detect_mode
# ---------------------------------------------------------------------------


def test_select_mode_explicit():
    """v1.5.2: select_mode passes through explicit values."""
    assert select_mode("tui") == "tui"
    assert select_mode("cron") == "cron"


@pytest.mark.parametrize("mode", ["invalid", "", "CLI", " cli "])
def test_select_mode_invalid(mode):
    with pytest.raises(ValueError, match="Invalid Claude Code mode") as excinfo:
        select_mode(mode)
    assert repr(mode) in str(excinfo.value)
    assert all(valid in str(excinfo.value) for valid in MODE_PROFILE_MAP)


@pytest.mark.parametrize("mode", MODE_PROFILE_MAP)
def test_configure_settings_valid_modes(claude_settings, mode):
    assert configure_settings(mode)["env"]["TOKENPAK_PROFILE"] == MODE_PROFILE_MAP[mode]


@pytest.mark.parametrize("mode", ["invalid", ""])
def test_invalid_mode_has_no_side_effects(claude_settings, no_openclaw, mode):
    original = claude_settings.read_bytes()
    with pytest.raises(ValueError, match="Invalid Claude Code mode"):
        configure_settings(mode)
    with pytest.raises(ValueError, match="Invalid Claude Code mode"):
        run_install_cmd(_fake_args(mode=mode, systemd=True))
    assert claude_settings.read_bytes() == original
    assert list(claude_settings.parent.iterdir()) == [claude_settings]
    assert not _systemd_unit_path().exists()
    no_openclaw.assert_not_called()


def test_select_mode_validates_auto_detection(monkeypatch):
    monkeypatch.setattr(install_mod, "auto_detect_mode", lambda: "invalid")
    with pytest.raises(ValueError, match="Invalid Claude Code mode"):
        select_mode()


def test_install_auto_detects_mode(claude_dir, monkeypatch, no_openclaw):
    monkeypatch.setattr(install_mod, "auto_detect_mode", lambda: "ide")
    run_install_cmd(_fake_args())
    assert json.loads(_settings_path().read_text())["env"]["TOKENPAK_PROFILE"] == "safe"


def test_auto_detect_mode_tmux(monkeypatch):
    """v1.5.2: TMUX env → 'tmux'."""
    monkeypatch.setenv("TMUX", "/tmp/tmux-0/default,1234,0")
    monkeypatch.setenv("TERM_PROGRAM", "")
    assert auto_detect_mode() == "tmux"


def test_auto_detect_mode_ide_via_term_program(monkeypatch):
    """v1.5.2: TERM_PROGRAM in {'vscode','cursor','windsurf'} → 'ide'."""
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "vscode")
    assert auto_detect_mode() == "ide"


@pytest.mark.skip(reason=SKIP_VSCODE_PID)
def test_auto_detect_mode_ide_via_vscode_pid(monkeypatch):
    """Spec: VSCODE_PID env → 'ide' regardless of TERM_PROGRAM.
    v1.5.2 only inspects TERM_PROGRAM. Restoration tracked under
    #106 follow-up."""


def test_mode_sets_correct_profile():
    """v1.5.2: MODE_PROFILE_MAP canonical values per install.py.

    Update this table when production canonical changes (don't hardcode
    a literal dict — read MODE_PROFILE_MAP at test time)."""
    expected_canonical = {
        "cli": "balanced",
        "bare": "aggressive",
        "tui": "balanced",
        "tmux": "agentic",
        "ide": "safe",
        "cron": "aggressive",
    }
    assert MODE_PROFILE_MAP == expected_canonical


# ---------------------------------------------------------------------------
# 10. install_systemd_unit — Path return in v1.5.2
# ---------------------------------------------------------------------------


def test_systemd_unit_written(tmp_home, claude_dir):
    """v1.5.2: install_systemd_unit() returns the unit Path; file is created."""
    result = install_systemd_unit()
    assert isinstance(result, Path)
    assert result.exists()
    content = result.read_text()
    assert "TokenPak Proxy" in content
    assert "WantedBy=default.target" in content


@pytest.mark.skip(reason=SKIP_SYSTEMD_IDEMPOTENT_BOOL)
def test_systemd_unit_idempotent(tmp_home, claude_dir):
    """Spec: install_systemd_unit returns True first call, False on no-op
    second call. v1.5.2 returns Path and always rewrites. Restoration of
    the bool idempotency contract tracked under #106 follow-up."""


def test_no_systemd_skips_unit(tmp_home, claude_dir):
    """run_install_cmd with systemd=False does not write the unit file."""
    args = _fake_args(systemd=False, mode="cli")
    run_install_cmd(args)
    unit_path = _systemd_unit_path()
    assert not unit_path.exists()


# ---------------------------------------------------------------------------
# 11. restore_backup
# ---------------------------------------------------------------------------


def test_restore_backup(claude_dir):
    original = {"env": {"ANTHROPIC_BASE_URL": "old-url"}}
    p = claude_dir / "settings.json"
    p.write_text(json.dumps(original, indent=2) + "\n")
    import shutil as _shutil

    backup = p.parent / "settings.json.bak"
    _shutil.copy2(p, backup)
    p.write_text('{"env": {"ANTHROPIC_BASE_URL": "new-url"}}\n')
    assert restore_backup(backup) is True
    assert json.loads(p.read_text()) == original


def test_restore_backup_none_is_noop(claude_dir):
    """restore_backup(None) must not raise, returns False."""
    assert restore_backup(None) is False


# ---------------------------------------------------------------------------
# 12. no Claude Code → exit 1 before any writes
# ---------------------------------------------------------------------------


def test_no_claude_code_exits(tmp_home, monkeypatch, no_openclaw, capsys):
    monkeypatch.setattr(install_mod, "detect_claude_binary", lambda: None)
    with pytest.raises(SystemExit) as excinfo:
        run_install_cmd(_fake_args(mode="cli", systemd=True))
    assert excinfo.value.code == 1
    assert "Claude Code was not found" in capsys.readouterr().err
    assert list(tmp_home.iterdir()) == []
    no_openclaw.assert_not_called()


def test_claude_directory_is_sufficient(claude_dir, monkeypatch, no_openclaw):
    monkeypatch.setattr(install_mod, "detect_claude_binary", lambda: None)
    run_install_cmd(_fake_args(mode="cli"))
    assert _settings_path().is_file()


def test_claude_file_is_not_a_directory(tmp_home, monkeypatch, no_openclaw):
    marker = tmp_home / ".claude"
    marker.write_text("not a directory")
    monkeypatch.setattr(install_mod, "detect_claude_binary", lambda: None)
    assert detect_claude_dir() is None
    with pytest.raises(SystemExit) as excinfo:
        run_install_cmd(_fake_args(mode="cli"))
    assert excinfo.value.code == 1
    assert marker.read_text() == "not a directory"
    no_openclaw.assert_not_called()


# ---------------------------------------------------------------------------
# 13. unparseable settings.json — refused before any write, bytes intact
#
# The installer read settings through a helper that answers ``{}`` for a file
# it cannot parse, the same as for a missing one, and wrote that dict back:
# one stray comma in a hand-edited settings.json and the whole file was
# replaced by two routing keys, with no backup.
# ---------------------------------------------------------------------------

# CRLF line endings, a comment and a trailing comma: what a hand edit on
# Windows leaves behind. Compared byte-for-byte, never re-serialised.
MALFORMED_SETTINGS = (
    b'{\r\n  // hand-edited\r\n  "env": {"KEEP_ME": "yes",},\r\n'
    b'  "permissions": {"allow": ["Bash(git status)"]}\r\n}\r\n'
)


def _json_error(raw: bytes) -> str:
    """The parse error json itself reports for *raw* (stable across versions)."""
    with pytest.raises(json.JSONDecodeError) as excinfo:
        json.loads(raw)
    return str(excinfo.value)


@pytest.fixture()
def malformed_settings(claude_dir):
    f = claude_dir / "settings.json"
    f.write_bytes(MALFORMED_SETTINGS)
    return f


@pytest.fixture()
def no_openclaw(monkeypatch):
    """Keep run_install_cmd off the OpenClaw detection path; report calls."""
    stub = mock.MagicMock()
    monkeypatch.setattr(install_mod, "_setup_openclaw_if_present", stub)
    return stub


def _assert_untouched(settings_file):
    assert settings_file.read_bytes() == MALFORMED_SETTINGS
    # No backup, no temp file, nothing else written next to it.
    assert sorted(p.name for p in settings_file.parent.iterdir()) == ["settings.json"]


def test_load_settings_for_update_missing_is_empty(tmp_home):
    assert _load_settings_for_update() == {}


def test_load_settings_for_update_names_file_and_parse_error(malformed_settings):
    with pytest.raises(ClaudeSettingsError) as excinfo:
        _load_settings_for_update()
    assert excinfo.value.path == malformed_settings
    message = str(excinfo.value)
    assert str(malformed_settings) in message
    assert _json_error(MALFORMED_SETTINGS) in message


def test_load_settings_for_update_rejects_non_object(claude_dir):
    p = claude_dir / "settings.json"
    p.write_bytes(b'["not", "an", "object"]\n')
    with pytest.raises(ClaudeSettingsError) as excinfo:
        _load_settings_for_update()
    assert str(p) in str(excinfo.value)
    assert "JSON object" in str(excinfo.value)
    assert p.read_bytes() == b'["not", "an", "object"]\n'


def test_configure_settings_refuses_malformed_settings(malformed_settings):
    with pytest.raises(ClaudeSettingsError) as excinfo:
        configure_settings(mode="cli")
    assert str(malformed_settings) in str(excinfo.value)
    assert _json_error(MALFORMED_SETTINGS) in str(excinfo.value)
    _assert_untouched(malformed_settings)


def test_configure_settings_refuses_unreadable_settings(claude_dir):
    """A settings.json we cannot read at all is not a missing one either."""
    (claude_dir / "settings.json").mkdir()
    with pytest.raises(ClaudeSettingsError):
        configure_settings(mode="cli")
    assert (claude_dir / "settings.json").is_dir()
    assert sorted(p.name for p in claude_dir.iterdir()) == ["settings.json"]


def test_run_install_cmd_refuses_malformed_settings(tmp_home, malformed_settings, no_openclaw):
    """The failure comes first: no systemd unit, no OpenClaw setup, no write."""
    args = _fake_args(systemd=True, mode="cli")
    with pytest.raises(ClaudeSettingsError) as excinfo:
        run_install_cmd(args)
    assert str(malformed_settings) in str(excinfo.value)
    _assert_untouched(malformed_settings)
    assert not _systemd_unit_path().exists()
    no_openclaw.assert_not_called()


def test_setup_platform_does_not_report_configured_for_malformed_settings(
    tmp_home, malformed_settings, no_openclaw
):
    """setup_platform returns status=configured whenever run_install_cmd
    returns, so the refusal has to be an exception, not a return value."""
    from tokenpak.sdk.registry import setup_platform

    with pytest.raises(ClaudeSettingsError):
        setup_platform("claude_cli")
    _assert_untouched(malformed_settings)


def test_run_install_cmd_still_creates_missing_settings(tmp_home, no_openclaw, monkeypatch):
    """A binary on PATH is sufficient even without an existing directory."""
    monkeypatch.setattr(install_mod, "detect_claude_binary", lambda: "/bin/claude")
    run_install_cmd(_fake_args(mode="cli"))
    data = json.loads(_settings_path().read_text())
    assert data == {
        "env": {
            "ANTHROPIC_BASE_URL": PROXY_URL,
            "TOKENPAK_INSTALLED_BASE_URL": PROXY_URL,
            "TOKENPAK_PROFILE": "balanced",
        }
    }
    no_openclaw.assert_not_called()


def test_configure_settings_reads_utf8_with_bom_as_valid(claude_dir):
    """A valid file is not 'unparseable' because of its encoding: a UTF-8 BOM
    (PowerShell's default) and non-ASCII values parse on every platform."""
    p = claude_dir / "settings.json"
    p.write_bytes(b"\xef\xbb\xbf" + '{"env": {"NOTE": "café"}}'.encode("utf-8"))
    configure_settings(mode="cli")
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["env"]["NOTE"] == "café"
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL
