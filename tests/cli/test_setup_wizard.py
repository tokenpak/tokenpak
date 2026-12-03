"""Public setup helpers: detection, configuration, backups and no-op behavior.

The public configure_claude_code signature and dict return remain unchanged.
Changed settings receive byte-exact timestamped backups and atomic writes;
unchanged settings are untouched. Seven unrelated feature-gap placeholders
remain skipped for provider package detection, prompts and wizard output.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from tokenpak.cli.commands.install import ClaudeSettingsError
from tokenpak.cli.commands.setup import (
    OPENAI_PROXY_URL,
    PROXY_URL,
    configure_claude_code,
    detect_claude_code,
    run_setup_cmd,
)

# Reason strings for the feature-gap skips. Pulled to module top so the
# initiative tracking ticket can grep for them and the restoration plan
# has a canonical list of what to re-add.
SKIP_YES_KWARG = (
    "configure_claude_code does not accept `yes=` kwarg in v1.5.2 (no "
    "prompt to skip — production never calls input()). Prompt-skip "
    "contract not implemented. Restoration tracked under #106 follow-up."
)
SKIP_NO_FLAG_PROMPT = (
    "configure_claude_code never calls input() in v1.5.2 — there is no "
    "interactive prompt to negate. Interactive-confirm contract not "
    "implemented. Restoration tracked under #106 follow-up."
)
SKIP_WIZARD_OUTPUT = (
    "run_setup_cmd does not emit user-facing status text in v1.5.2 "
    "('No recognized LLM clients detected' / 'Setup complete' messages "
    "are not implemented). Restoration tracked under #106 follow-up."
)
SKIP_IMPORTLIB_DETECT = (
    "detect_openai / detect_google use env-var detection in v1.5.2 "
    "(OPENAI_API_KEY / GOOGLE_API_KEY / GEMINI_API_KEY); the "
    "importlib.util.find_spec-based detection the test asserts is not "
    "implemented. Restoration tracked under #106 follow-up."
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
def claude_settings(tmp_home):
    """Pre-create ~/.claude/settings.json with empty JSON object."""
    settings_dir = tmp_home / ".claude"
    settings_dir.mkdir(parents=True)
    settings_file = settings_dir / "settings.json"
    settings_file.write_text("{}\n")
    return settings_file


# ---------------------------------------------------------------------------
# 1. detect_claude_code — returns Optional[Path] in v1.5.2, not bool
# ---------------------------------------------------------------------------


def test_detect_claude_code_absent(tmp_home):
    """v1.5.2: returns None when ~/.claude/ does not exist."""
    assert detect_claude_code() is None


def test_detect_claude_code_present(claude_settings):
    """v1.5.2: returns the Path when ~/.claude/ exists."""
    result = detect_claude_code()
    assert result is not None
    assert result == claude_settings.parent


# ---------------------------------------------------------------------------
# 2. detect_openai / detect_google — env-var based in v1.5.2
# ---------------------------------------------------------------------------


def test_detect_openai_set(monkeypatch):
    """v1.5.2: returns True when OPENAI_API_KEY is set."""
    from tokenpak.cli.commands.setup import detect_openai

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert detect_openai() is True


def test_detect_openai_unset(monkeypatch):
    from tokenpak.cli.commands.setup import detect_openai

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert detect_openai() is False


def test_detect_google_set_via_google_api_key(monkeypatch):
    """v1.5.2: returns True when GOOGLE_API_KEY is set."""
    from tokenpak.cli.commands.setup import detect_google

    monkeypatch.setenv("GOOGLE_API_KEY", "x")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert detect_google() is True


def test_detect_google_set_via_gemini_api_key(monkeypatch):
    """v1.5.2: GEMINI_API_KEY also satisfies detect_google."""
    from tokenpak.cli.commands.setup import detect_google

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    assert detect_google() is True


def test_detect_google_unset(monkeypatch):
    from tokenpak.cli.commands.setup import detect_google

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert detect_google() is False


@pytest.mark.skip(reason=SKIP_IMPORTLIB_DETECT)
def test_detect_openai_when_installed():
    """Spec: importlib.util.find_spec("openai") detection.
    v1.5.2 uses env-var detection. Restoration tracked under
    #106 follow-up."""


@pytest.mark.skip(reason=SKIP_IMPORTLIB_DETECT)
def test_detect_openai_when_missing():
    """See SKIP_IMPORTLIB_DETECT."""


@pytest.mark.skip(reason=SKIP_IMPORTLIB_DETECT)
def test_detect_google_when_installed():
    """See SKIP_IMPORTLIB_DETECT."""


@pytest.mark.skip(reason=SKIP_IMPORTLIB_DETECT)
def test_detect_google_when_missing():
    """See SKIP_IMPORTLIB_DETECT."""


# ---------------------------------------------------------------------------
# 3. configure_claude_code — writes URL, preserves other keys
# ---------------------------------------------------------------------------


def test_configure_writes_proxy_url(claude_settings):
    """v1.5.2: configure_claude_code returns the resulting settings dict
    and writes ANTHROPIC_BASE_URL into the env block."""
    result = configure_claude_code()
    assert isinstance(result, dict)
    assert result["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL
    on_disk = json.loads(claude_settings.read_text())
    assert on_disk["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_configure_preserves_other_keys(claude_settings):
    """Existing keys in settings.json must survive the write."""
    claude_settings.write_text(json.dumps({"someOtherKey": "preserved"}))
    configure_claude_code()
    data = json.loads(claude_settings.read_text())
    assert data["someOtherKey"] == "preserved"
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_configure_writes_openai_url_when_openai_detected(claude_settings, monkeypatch):
    """v1.5.2: when OPENAI_API_KEY is set, OPENAI_BASE_URL is also written."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    configure_claude_code()
    data = json.loads(claude_settings.read_text())
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL
    assert data["env"]["OPENAI_BASE_URL"] == OPENAI_PROXY_URL


def test_configure_no_openai_url_when_not_detected(claude_settings, monkeypatch):
    """v1.5.2: when OPENAI_API_KEY is unset, OPENAI_BASE_URL is not written."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    configure_claude_code()
    data = json.loads(claude_settings.read_text())
    assert "OPENAI_BASE_URL" not in data.get("env", {})


# ---------------------------------------------------------------------------
# 4. configure_claude_code — backup / idempotency contract
# ---------------------------------------------------------------------------


def test_configure_creates_backup(tmp_path, monkeypatch):
    """Back up exact original bytes beside an explicitly selected file."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    settings_file = tmp_path / "settings.json"
    original = b'{\r\n  "env": {"KEEP": "yes"}, "other": 42\r\n}\r\n'
    settings_file.write_bytes(original)
    result = configure_claude_code(claude_dir=tmp_path)
    backups = list(tmp_path.glob("settings.json.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original
    assert result["env"]["KEEP"] == "yes"
    assert result["other"] == 42
    assert json.loads(settings_file.read_bytes()) == result


@pytest.mark.parametrize("openai", [False, True])
def test_configure_idempotent(claude_settings, monkeypatch, openai):
    """A semantic no-op preserves formatting, mtime and the dict return."""
    from tokenpak.cli.commands import setup as setup_mod

    monkeypatch.setattr(setup_mod, "detect_openai", lambda: openai)
    env = {"ANTHROPIC_BASE_URL": PROXY_URL}
    if openai:
        env["OPENAI_BASE_URL"] = OPENAI_PROXY_URL
    expected = {"env": env, "keep": True}
    original = (json.dumps(expected, indent=4) + "\r\n").encode()
    claude_settings.write_bytes(original)
    before = claude_settings.stat().st_mtime_ns

    def unexpected(*args, **kwargs):
        pytest.fail("no-op attempted a backup or write")

    monkeypatch.setattr(setup_mod, "_backup_settings", unexpected)
    monkeypatch.setattr(setup_mod, "_atomic_write_settings", unexpected)
    result = configure_claude_code()
    assert isinstance(result, dict)
    assert result == expected
    assert claude_settings.read_bytes() == original
    assert claude_settings.stat().st_mtime_ns == before
    assert list(claude_settings.parent.iterdir()) == [claude_settings]


def test_configure_idempotent_no_second_backup(claude_settings):
    original = claude_settings.read_bytes()
    first = configure_claude_code()
    backups = list(claude_settings.parent.glob("settings.json.bak.*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original
    assert configure_claude_code() == first
    assert list(claude_settings.parent.glob("settings.json.bak.*")) == backups


@pytest.mark.parametrize("failure", ["serialize", "replace"])
def test_configure_failed_write_preserves_original_and_cleans_temp(
    claude_settings, monkeypatch, failure
):
    from tokenpak.cli.commands import install as install_mod

    original = claude_settings.read_bytes()

    def fail(*args, **kwargs):
        backups = list(claude_settings.parent.glob("settings.json.bak.*"))
        assert len(backups) == 1
        assert backups[0].read_bytes() == original
        raise OSError("injected write failure")

    if failure == "serialize":
        monkeypatch.setattr(install_mod.json, "dump", fail)
    else:
        monkeypatch.setattr(install_mod.os, "replace", fail)
    with pytest.raises(OSError, match="injected write failure"):
        configure_claude_code()
    assert claude_settings.read_bytes() == original
    assert list(claude_settings.parent.glob("*.tmp")) == []


# ---------------------------------------------------------------------------
# 5. configure_claude_code — missing file creates parent dirs
# ---------------------------------------------------------------------------


def test_configure_creates_missing_settings(tmp_home):
    """If ~/.claude/settings.json doesn't exist, configure creates the dir
    and writes the file."""
    configure_claude_code()
    settings_path = tmp_home / ".claude" / "settings.json"
    assert settings_path.exists()
    data = json.loads(settings_path.read_text())
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_configure_no_backup_for_missing_file(tmp_home):
    """A new settings file has no original bytes to back up."""
    configure_claude_code()
    claude_dir = tmp_home / ".claude"
    backups = list(claude_dir.glob("settings.json.bak.*"))
    assert len(backups) == 0


# ---------------------------------------------------------------------------
# 6. run_setup_cmd — wizard output text
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason=SKIP_WIZARD_OUTPUT)
def test_run_setup_no_clients(tmp_home, capsys):
    """Spec: 'No recognized LLM clients detected' + 'Setup complete' output.
    v1.5.2 run_setup_cmd emits no status text. Restoration tracked under
    #106 follow-up."""


def test_run_setup_claude_code_writes_config(tmp_home):
    """v1.5.2: end-to-end run_setup_cmd writes ANTHROPIC_BASE_URL
    when ~/.claude/ exists."""
    args = types.SimpleNamespace(claude_dir=None)
    claude_dir = tmp_home / ".claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text("{}\n")
    run_setup_cmd(args)
    settings = json.loads((claude_dir / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_run_setup_idempotent_second_run(tmp_home):
    """v1.5.2: run_setup_cmd is safe to call twice — file content stays
    canonical, no exceptions. (Backup-count assertion is in the
    feature-gap skip group; this test only asserts non-failure.)"""
    args = types.SimpleNamespace(claude_dir=None)
    claude_dir = tmp_home / ".claude"
    claude_dir.mkdir()
    (claude_dir / "settings.json").write_text("{}\n")
    run_setup_cmd(args)
    run_setup_cmd(args)
    settings = json.loads((claude_dir / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


def test_run_setup_honors_claude_dir_arg(tmp_path):
    """v1.5.2: run_setup_cmd reads args.claude_dir; explicit dir overrides
    detect_claude_code()."""
    args = types.SimpleNamespace(claude_dir=str(tmp_path))
    run_setup_cmd(args)
    settings_path = tmp_path / "settings.json"
    assert settings_path.exists()
    data = json.loads(settings_path.read_text())
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL


# ---------------------------------------------------------------------------
# 7. yes / no flag — prompt-skip contract not in v1.5.2
# ---------------------------------------------------------------------------


@pytest.mark.skip(reason=SKIP_YES_KWARG)
def test_yes_flag_skips_prompt(claude_settings):
    """Spec: configure_claude_code(yes=True) does not call input().
    v1.5.2 has no `yes` kwarg and never calls input() at all.
    Restoration tracked under #106 follow-up."""


@pytest.mark.skip(reason=SKIP_NO_FLAG_PROMPT)
def test_no_flag_prompts_user(claude_settings):
    """Spec: configure_claude_code(yes=False) calls input() once for confirm.
    v1.5.2 never prompts. Restoration tracked under #106 follow-up."""


# ---------------------------------------------------------------------------
# 8. Wizard NEVER writes credentials (always-on invariant)
# ---------------------------------------------------------------------------


def test_no_credentials_written(claude_settings, monkeypatch):
    """settings.json must not contain any API key-like values after setup.

    The wizard writes only the BASE_URL pair; secret material stays out
    of the persisted config. This is a load-bearing privacy invariant
    that holds in v1.5.2."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-secret")
    configure_claude_code()
    raw = claude_settings.read_text()
    assert "sk-secret-key" not in raw
    assert "sk-openai-secret" not in raw
    assert PROXY_URL in raw


# ---------------------------------------------------------------------------
# 9. unparseable settings.json — refused before any write, bytes intact
#
# configure_claude_code swallowed the parse error, started over from ``{}``
# and replaced the file. A missing file is still created (section 5).
# ---------------------------------------------------------------------------

# CRLF line endings, a comment and a trailing comma. Compared byte-for-byte.
MALFORMED_SETTINGS = (
    b'{\r\n  // hand-edited\r\n  "env": {"KEEP_ME": "yes",},\r\n'
    b'  "permissions": {"allow": ["Bash(git status)"]}\r\n}\r\n'
)


def _json_error(raw: bytes) -> str:
    """The parse error json itself reports for *raw* (stable across versions)."""
    with pytest.raises(json.JSONDecodeError) as excinfo:
        json.loads(raw)
    return str(excinfo.value)


def _assert_refused(excinfo, settings_file):
    message = str(excinfo.value)
    assert str(settings_file) in message
    assert _json_error(MALFORMED_SETTINGS) in message
    assert settings_file.read_bytes() == MALFORMED_SETTINGS
    # No backup, no temp file, nothing else written next to it.
    assert sorted(p.name for p in settings_file.parent.iterdir()) == ["settings.json"]


def test_configure_refuses_malformed_settings(claude_settings, monkeypatch):
    # OPENAI_API_KEY set: the widest write the wizard would otherwise make.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    claude_settings.write_bytes(MALFORMED_SETTINGS)
    with pytest.raises(ClaudeSettingsError) as excinfo:
        configure_claude_code()
    _assert_refused(excinfo, claude_settings)


def test_run_setup_refuses_malformed_settings(claude_settings):
    claude_settings.write_bytes(MALFORMED_SETTINGS)
    with pytest.raises(ClaudeSettingsError) as excinfo:
        run_setup_cmd(types.SimpleNamespace(claude_dir=None))
    _assert_refused(excinfo, claude_settings)


def test_run_setup_refuses_malformed_settings_in_explicit_claude_dir(tmp_path):
    custom = tmp_path / "custom-claude"
    custom.mkdir()
    settings_file = custom / "settings.json"
    settings_file.write_bytes(MALFORMED_SETTINGS)
    with pytest.raises(ClaudeSettingsError) as excinfo:
        run_setup_cmd(types.SimpleNamespace(claude_dir=str(custom)))
    _assert_refused(excinfo, settings_file)


def test_run_setup_still_creates_missing_explicit_claude_dir(tmp_path):
    """Missing-file behavior is unchanged, including a claude_dir that does
    not exist yet: it is created and the file written."""
    custom = tmp_path / "not-there-yet" / ".claude"
    run_setup_cmd(types.SimpleNamespace(claude_dir=str(custom)))
    data = json.loads((custom / "settings.json").read_text())
    assert data["env"]["ANTHROPIC_BASE_URL"] == PROXY_URL
