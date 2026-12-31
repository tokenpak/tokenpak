# SPDX-License-Identifier: Apache-2.0
"""The mode of the secret scan while the settings file is there and cannot be read.

``security.dlp_mode: block`` must not become the default because another line of the
file is damaged, or because another program holds the file.
"""

from __future__ import annotations

import json
import logging
import os
import time

import pytest

from tokenpak.core import config_loader
from tokenpak.proxy.config import get_dlp_mode
from tokenpak.security import dlp

#: The damaged line has a text that no message may repeat.
DAMAGED = "reroute: [private-note\n"
PASSWORD = "hunter2" + "Xy7" * 4
HEADERS = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}


def _setting(mode: str) -> str:
    return f"security:\n  dlp_mode: {mode}\n"


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """The settings file of a process that has not read it yet."""
    path = tmp_path / "settings.yaml"
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.setattr(dlp, "_file_mode", getattr(dlp, "_FileMode", tuple)(), raising=False)
    monkeypatch.setattr(dlp, "_SECOND_LOOK_SECONDS", 0, raising=False)
    return path


def _settle(path, seconds: float = 3) -> None:
    """As if nobody had changed the file since then."""
    then = time.time() - seconds
    os.utime(path, (then, then))


def _damage(path, how: str, monkeypatch) -> None:
    if how == "damaged":
        path.write_text(_setting("block") + DAMAGED)
    elif how == "folder":
        path.unlink(missing_ok=True)
        path.mkdir()
    else:  # Another program holds it.
        path.write_text(_setting("block") + "# changed\n")

        def held(_path):
            raise PermissionError(13, "held")

        monkeypatch.setattr(config_loader, "_content", held)


@pytest.mark.parametrize("how", ["damaged", "folder", "held"])
@pytest.mark.parametrize("mode", ["block", "redact", "warn", " Block "])
def test_the_mode_that_was_read_before_stays(settings, monkeypatch, mode, how):
    settings.write_text(_setting(f'"{mode}"'))
    assert get_dlp_mode() == mode.strip().lower()
    with monkeypatch.context() as local:
        _damage(settings, how, local)
        assert [get_dlp_mode() for _ in range(3)] == [mode.strip().lower()] * 3
    if how == "folder":
        settings.rmdir()
    settings.write_text(_setting("redact") + "port: 8766\n")
    assert get_dlp_mode() == "redact"  # It can be read again.


@pytest.mark.parametrize("how", ["damaged", "folder", "held"])
@pytest.mark.parametrize("before", [None, "port: 8766\n", _setting("strict"), _setting("")])
def test_without_a_mode_from_before_block_counts(settings, monkeypatch, before, how):
    if before is not None:
        settings.write_text(before)
        if "dlp_mode" in before:
            with pytest.raises(dlp.InvalidDLPModeError):  # As before: a wrong value refuses.
                get_dlp_mode()
        else:
            assert get_dlp_mode() == "block-keys"
    _damage(settings, how, monkeypatch)
    assert get_dlp_mode() == "block"
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert get_dlp_mode() == "warn"  # The variable wins, as before.
    assert dlp._settings_file_note() == ""


def test_without_a_file_the_default_counts(settings):
    assert get_dlp_mode() == "block-keys"
    settings.write_text(_setting("block") + DAMAGED)
    assert get_dlp_mode() == "block"
    settings.unlink()
    assert get_dlp_mode() == "block-keys"


@pytest.fixture
def homes(settings, monkeypatch, tmp_path):
    """The folder of the user without a settings file. Writes a file in the new or old home."""
    monkeypatch.delenv("TOKENPAK_CONFIG")
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))

    def write(place: str, text: str):
        path = tmp_path / place
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
        return path

    return write


OLDER = ".tpk/config.json"
OLDER_BLOCK = json.dumps({"security": {"dlp_mode": "block"}, "port": 8766})


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(
    ("other", "text"),
    [(".tpk/config.yaml", "# no settings\n"), (".tokenpak/config.yaml", _setting("warn"))],
    ids=["same-home", "older-home"],
)
def test_a_damaged_file_that_is_passed_over_can_have_the_mode(homes, before, other, text):
    """TokenPak then uses the other file, where the mode is missing or another one."""
    current = homes(other, text)
    if before:
        homes(OLDER, OLDER_BLOCK)
        assert get_dlp_mode() == "block"
    damaged = homes(OLDER, OLDER_BLOCK[:-1])
    assert [get_dlp_mode() for _ in range(3)] == ["block"] * 3
    assert "cannot be read" in dlp._settings_file_note()
    assert dlp._unread_settings_file() == f"{damaged} (damaged or locked)"
    damaged.write_text("{}")
    _settle(damaged)
    _settle(current)
    assert get_dlp_mode() == ("warn" if "warn" in text else "block-keys")
    assert dlp._settings_file_note() == ""


MODES = ("warn", "block-keys", "redact", "block")  # From weak to strict.


@pytest.mark.parametrize("in_use", [*MODES, None, "wrong"])
@pytest.mark.parametrize("damaged", MODES)
def test_a_damaged_file_never_gives_a_weaker_mode(homes, damaged, in_use):
    """YAML can still read this one. The product does not use it, so its mode is not known."""
    homes(OLDER, json.dumps({"security": {"dlp_mode": damaged}})[:-1] + ",}")
    current = homes(".tokenpak/config.yaml", _setting(in_use) if in_use else "port: 8766\n")
    if in_use == "wrong":
        with pytest.raises(dlp.InvalidDLPModeError):
            get_dlp_mode()
        return
    assert [get_dlp_mode() for _ in range(3)] == ["block"] * 3
    assert "the mode block counts" in dlp._settings_file_note()
    assert dlp._unread_settings_file().endswith("config.json (damaged or locked)")
    current.unlink()  # Alone, it is the file in use, for each setting in it.
    assert get_dlp_mode() == damaged


@pytest.mark.parametrize("in_use", MODES)
@pytest.mark.parametrize("before", MODES)
@pytest.mark.parametrize("ends", [",}", "", "]"])
def test_the_stricter_one_counts_when_a_file_becomes_damaged(homes, before, in_use, ends):
    homes(".tokenpak/config.yaml", _setting(in_use))
    text = json.dumps({"security": {"dlp_mode": before}})
    homes(OLDER, text)
    assert get_dlp_mode() == before
    homes(OLDER, text[:-1] + ends)
    stricter = max(before, in_use, key=MODES.index)
    assert [get_dlp_mode() for _ in range(3)] == [stricter] * 3
    homes(OLDER, text)
    assert get_dlp_mode() == before
    assert dlp._settings_file_note() == ""


def test_a_locked_file_that_is_passed_over_counts_as_damaged(homes, monkeypatch):
    homes(".tokenpak/config.yaml", _setting("warn"))
    older = homes(OLDER, OLDER_BLOCK)
    read = type(older).read_text

    def held(path, *args, **kwargs):
        if path == older:
            raise PermissionError(13, "held")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as local:
        local.setattr(type(older), "read_text", held)
        assert [get_dlp_mode() for _ in range(2)] == ["block"] * 2
    homes(OLDER, json.dumps({"security": {"dlp_mode": "redact"}}))
    assert get_dlp_mode() == "redact"


def test_an_older_file_that_has_no_effect_changes_nothing(homes):
    homes(".tpk/config.yaml", "port: 8766\n")
    for text in (OLDER_BLOCK, OLDER_BLOCK[:-1]):
        homes(OLDER, text)
        homes(".tokenpak/config.json", text)
        assert get_dlp_mode() == "block-keys"
    homes(".tpk/config.yaml", "# no settings\n")
    for text in ("", "{}", '{"debug": true}'):  # Without a setting, but not damaged.
        homes(OLDER, text)
        homes(".tokenpak/config.json", text)
        assert get_dlp_mode() == "block-keys"


@pytest.mark.parametrize("gone", ["", "security:\n", "port: 8766\n", "# later\n"])
@pytest.mark.parametrize("mode", MODES)
def test_a_mode_that_is_gone_counts_until_the_file_is_settled(settings, monkeypatch, mode, gone):
    settings.write_text(_setting(mode))
    assert get_dlp_mode() == mode
    monkeypatch.setattr(dlp.time, "sleep", lambda _seconds: pytest.fail("No request waits."))
    settings.write_text(gone)
    for seconds in (0, 0.5, 1):
        _settle(settings, seconds)
        assert [get_dlp_mode() for _ in range(3)] == [mode] * 3
    monkeypatch.setattr(dlp.time, "sleep", lambda _seconds: None)
    _settle(settings)
    assert [get_dlp_mode() for _ in range(3)] == ["block-keys"] * 3  # The user took it out.


@pytest.mark.parametrize("seconds", [3, -3600], ids=["old", "in-the-future"])
def test_a_mode_does_not_stay_for_ever(settings, seconds):
    settings.write_text(_setting("block"))
    assert get_dlp_mode() == "block"
    settings.write_text("port: 8766\n")
    _settle(settings, seconds)
    assert get_dlp_mode() == "block-keys"


@pytest.mark.parametrize("mode", MODES)
def test_an_older_file_that_is_written_again_is_not_empty(homes, mode):
    """Empty for a moment, it is passed over, and the next file has a weaker mode."""
    homes(".tokenpak/config.yaml", _setting("warn"))
    older = homes(OLDER, json.dumps({"security": {"dlp_mode": mode}}))
    assert get_dlp_mode() == mode
    older.write_text("")
    assert [get_dlp_mode() for _ in range(3)] == [mode] * 3
    _settle(older)
    assert get_dlp_mode() == "warn"


def test_a_file_without_a_mode_beside_a_damaged_one_counts_when_it_is_settled(homes, monkeypatch):
    homes(OLDER, json.dumps({"security": {"dlp_mode": "warn"}}))
    assert get_dlp_mode() == "warn"
    homes(".tokenpak/config.yaml", "port: 8766\n")
    homes(OLDER, "{")
    assert [get_dlp_mode() for _ in range(3)] == ["warn"] * 3
    monkeypatch.setattr(dlp, "_SETTLED_NS", 0)
    assert [get_dlp_mode() for _ in range(3)] == ["block-keys"] * 3


@pytest.mark.parametrize("url", ["/v1/messages", "https://api.openai.com/v1/embeddings"])
def test_a_password_does_not_leave_while_the_file_is_half_written(
    recording_proxy, monkeypatch, settings, url
):
    monkeypatch.setenv("TOKENPAK_CONFIG", str(settings))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    text = f"password = '{PASSWORD}'"
    body = {"model": "text-embedding-3-small", "input": text}
    if "messages" in url:
        messages = [{"role": "user", "content": text}]
        body = {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages}
    settings.write_text(_setting("block"))
    assert recording_proxy.send("POST", url, body, HEADERS).status == 403
    settings.write_text("security:\n")
    assert recording_proxy.send("POST", url, body, HEADERS).status == 403
    assert recording_proxy.received == []
    _settle(settings)  # In the default mode, a password only gives a warning.
    assert recording_proxy.send("POST", url, body, HEADERS).status == 200


@pytest.mark.parametrize("moment", [_setting("block") + DAMAGED, None])
def test_a_file_that_an_editor_is_writing_changes_nothing(settings, monkeypatch, caplog, moment):
    settings.write_text(_setting("block"))
    assert get_dlp_mode() == "block"
    pauses = []

    def finish(seconds):
        pauses.append(seconds)
        settings.write_text(_setting("block") + "port: 8766\n")

    monkeypatch.setattr(dlp.time, "sleep", finish)
    if moment is None:
        settings.unlink()
    else:
        settings.write_text(moment)
    assert [get_dlp_mode() for _ in range(3)] == ["block"] * 3
    assert len(pauses) == 1
    assert caplog.text == ""


def test_a_value_that_is_no_mode_is_not_repeated(homes, caplog):
    """A damaged or wrong file can have any text there."""
    homes(OLDER, OLDER_BLOCK[:-1])
    homes(".tokenpak/config.yaml", _setting("private-note"))
    with pytest.raises(dlp.InvalidDLPModeError):
        get_dlp_mode()
    [line] = caplog.messages
    assert "settings file cannot be read" in line and "secret scan is (not valid)" in line
    assert "the mode (not valid) counts" in dlp._settings_file_note()
    assert "private-note" not in caplog.text + dlp._settings_file_note()


def test_the_log_names_each_change_once(settings, caplog):
    settings.write_text(_setting("block"))
    get_dlp_mode()
    for size in range(3):
        settings.write_text(_setting("block") + DAMAGED + "#" * size)
        for _ in range(3):
            get_dlp_mode()
    [line] = caplog.messages
    assert "settings file cannot be read" in line and "secret scan is block" in line
    settings.write_text(_setting("block"))
    for _ in range(3):
        get_dlp_mode()
    assert len(caplog.messages) == 2 and "can be read again" in caplog.messages[1]
    assert "private-note" not in caplog.text


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("url", ["/v1/messages", "https://api.openai.com/v1/embeddings"])
def test_a_password_does_not_leave_while_the_file_is_damaged(
    recording_proxy, monkeypatch, caplog, settings, url, before
):
    monkeypatch.setenv("TOKENPAK_CONFIG", str(settings))
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    text = f"password = '{PASSWORD}'"
    body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 16,
        "messages": [{"role": "user", "content": text}],
    }
    if "embeddings" in url:
        body = {"model": "text-embedding-3-small", "input": text}

    def error() -> str:
        answer = recording_proxy.send("POST", url, body, HEADERS)
        assert (answer.status, recording_proxy.received) == (403, [])
        found = json.loads(answer.body)["error"]
        assert (found["type"], found["rule_ids"]) == ("dlp_block", ["password"])
        for private in ("private-note", PASSWORD, str(settings), os.path.basename(settings)):
            assert private not in answer.body.decode()
        return found["message"]

    if before:
        settings.write_text(_setting("block"))
        assert "settings file" not in error()
    settings.write_text(_setting("block") + DAMAGED)
    with caplog.at_level(logging.INFO, logger=dlp.__name__):
        for _ in range(2):
            message = error()
            assert "settings file of TokenPak cannot be read" in message
            assert "the mode block counts" in message and "tokenpak doctor" in message
    assert sum("cannot be read" in line for line in caplog.messages) == 1
    settings.write_text(_setting("block"))
    assert "settings file" not in error()
