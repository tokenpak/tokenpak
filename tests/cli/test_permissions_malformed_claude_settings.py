# SPDX-License-Identifier: Apache-2.0
"""Direct Claude Code tier changes preserve settings that cannot be loaded."""

import json
from pathlib import Path

import pytest

from tokenpak.cli.commands.permissions import apply_claude_tier


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    path = tmp_path / ".claude" / "settings.json"
    path.parent.mkdir()
    return path


@pytest.mark.parametrize(
    ("original", "error"),
    [
        (b'{\r\n  "theme": "dark",\r\n}\r\n', None),
        (b"", "Expecting value"),
        (b"{\xff}", "invalid start byte"),
        (b'["dark"]\r\n', "expected a JSON object"),
        (b'{"permissions": []}\r\n', "permissions_not_dict"),
    ],
)
@pytest.mark.parametrize("existing_backup", [False, True])
def test_invalid_settings_preserved(settings_path, original, error, existing_backup):
    settings_path.write_bytes(original)
    expected = {settings_path.name: original}
    if existing_backup:
        backup = settings_path.with_suffix(".json.bak.123")
        backup_bytes = b'{\r\n  "theme": "light"\r\n}\r\n'
        backup.write_bytes(backup_bytes)
        expected[backup.name] = backup_bytes

    result = apply_claude_tier("standard")

    assert {path.name: path.read_bytes() for path in settings_path.parent.iterdir()} == expected
    assert not result.ok
    assert result.backup_path is None
    if error is None:
        with pytest.raises(json.JSONDecodeError) as exc_info:
            json.loads(original)
        error = str(exc_info.value)
    if error == "permissions_not_dict":
        assert result.error == error
    else:
        assert result.error.startswith(f"{settings_path} could not be parsed: ")
        assert error in result.error


def test_unreadable_settings_preserved(settings_path, monkeypatch):
    original = b'{"theme": "dark"}\n'
    settings_path.write_bytes(original)
    backup = settings_path.with_suffix(".json.bak.123")
    backup_bytes = b'{"theme": "light"}\n'
    backup.write_bytes(backup_bytes)
    read_bytes = Path.read_bytes

    def deny_settings_read(path):
        if path == settings_path:
            raise PermissionError("settings read denied")
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", deny_settings_read)
        result = apply_claude_tier("standard")

    assert not result.ok
    assert result.backup_path is None
    assert str(settings_path) in result.error
    assert "settings read denied" in result.error
    assert {path.name: path.read_bytes() for path in settings_path.parent.iterdir()} == {
        settings_path.name: original,
        backup.name: backup_bytes,
    }


def test_valid_settings_are_updated_and_backed_up(settings_path):
    original = '{"theme": "café", "permissions": {"allow": ["Read"]}}\r\n'.encode("utf-8")
    settings_path.write_bytes(original)

    result = apply_claude_tier("standard")

    assert result.ok
    assert Path(result.backup_path).read_bytes() == original
    assert json.loads(settings_path.read_bytes()) == {
        "theme": "café",
        "permissions": {"allow": ["Read"], "defaultMode": "acceptEdits"},
    }


def test_missing_settings_are_created_without_backup(settings_path):
    result = apply_claude_tier("standard")

    assert result.ok
    assert result.backup_path is None
    assert json.loads(settings_path.read_bytes()) == {"permissions": {"defaultMode": "acceptEdits"}}
    assert list(settings_path.parent.iterdir()) == [settings_path]
