# SPDX-License-Identifier: Apache-2.0
"""Offline repair with a temporary settings tree and synthetic routes only."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest
import yaml

from tokenpak import _offline_repair as repair
from tokenpak.cli.commands import integrate

URL = "http://localhost:57962"
FILES = {
    "aider": b"# Keep exactly\r\nmodel: sonnet  # mine\r\nauto-commits: false\r\n",
    "continue": b'{"models":[{"title":"Mine","provider":"anthropic","apiBase":"https://gateway.invalid"}],"customCommands":[]}\n',
}
CALLS = {"aider": integrate._apply_aider, "continue": integrate._apply_continue}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    for client, original in FILES.items():
        path, _ = repair._paths(client)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(original)
    return tmp_path


def command(capsys, *args, expected=0):
    code = repair.main(list(args))
    captured = capsys.readouterr()
    assert code == expected, captured.out
    assert "gateway.invalid" not in captured.out and "mine" not in captured.out
    assert captured.err == ""
    return json.loads(captured.out)


def snapshot(root):
    return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_offline_preview_and_scoped_confirmation_repair_five_entries(home, capsys, monkeypatch):
    for apply in CALLS.values():
        assert apply(URL).ok
        assert apply(URL).ok

    def forbidden(*args, **kwargs):
        pytest.fail("external operation during repair")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    before = snapshot(home)
    report = command(capsys)
    assert snapshot(home) == before
    assert [r["changes"] for r in report["routes"]] == [2, 3]
    for row in report["routes"]:
        client = row["client"]
        path, receipt = repair._paths(client)
        other = repair._paths("aider" if client == "continue" else "continue")[0]
        before = snapshot(home)
        command(capsys, "--client", client, "--confirm", "0" * 64, expected=1)
        assert snapshot(home) == before
        result = command(capsys, "--client", client, "--confirm", row["confirmation"])
        assert result["proxy"] == "untouched" and result["retention"] == "untouched"
        assert path.read_bytes() == FILES[client]
        assert other.read_bytes() == before[other]
        assert b"gateway.invalid" not in receipt.read_bytes()
    assert all(row["status"] == "restored" for row in command(capsys)["routes"])


@pytest.mark.parametrize("client", CALLS)
def test_old_loopback_or_lookalike_without_a_receipt_stays_unmodified(home, capsys, client):
    path, _ = repair._paths(client)
    path.write_bytes(repair.installed(client, FILES[client], URL))
    path.with_name(path.name + ".bak.1").write_bytes(FILES[client])
    before = snapshot(home)
    report = command(capsys, "--client", client, expected=1)
    assert report["routes"][0]["status"] == "unverified"
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize(
    "change", ["receipt", "target", "backup", "moved_backup", "hard_link", "stale_token"]
)
def test_changed_inputs_are_not_repaired(home, capsys, client, change):
    result = CALLS[client](URL)
    assert result.ok
    path, record = repair._paths(client)
    token = repair._inspect(client)["confirmation"]
    if change == "receipt":
        record.write_text("null")
    if change == "target":
        path.write_bytes(path.read_bytes() + b" ")
    if change == "backup":
        Path(result.backup_path).write_text("{}")
    if change == "moved_backup":
        meta = json.loads(record.read_bytes())
        meta["backup"] = "../outside"
        record.write_text(json.dumps(meta))
    if change == "hard_link":
        os.link(path, home / "linked")
    if change == "stale_token":
        assert CALLS[client]("http://localhost:3456").ok
    before = snapshot(home)
    command(capsys, "--client", client, "--confirm", token, expected=1)
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_interruption_recovery_requires_another_preview(home, monkeypatch, client, fail_at):
    assert CALLS[client](URL).ok
    token = repair._inspect(client)["confirmation"]
    calls = 0
    original = repair._replace

    def interrupted(*args):
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise OSError("simulated full disk")
        return original(*args)

    with monkeypatch.context() as m:
        m.setattr(repair, "_replace", interrupted)
        with pytest.raises(OSError):
            repair._inspect(client, token)
    preview = repair._inspect(client)
    assert preview["status"] == "preview"
    assert repair._inspect(client, preview["confirmation"])["status"] == "restored"
    assert repair._paths(client)[0].read_bytes() == FILES[client]


def test_edited_item_remains_partial_after_recovery(home, monkeypatch):
    assert CALLS["aider"](URL).ok
    target, receipt = repair._paths("aider")
    target.write_bytes(
        target.read_bytes().replace(
            b"ANTHROPIC_API_BASE=" + URL.encode(), b"ANTHROPIC_API_BASE=https://changed.invalid"
        )
    )
    token = repair._inspect("aider")["confirmation"]
    original = repair._replace

    def interrupted(path, data, old, *checks):
        if path == receipt and json.loads(data)["state"] == "partial":
            raise OSError("interrupted")
        original(path, data, old, *checks)

    with monkeypatch.context() as m:
        m.setattr(repair, "_replace", interrupted)
        with pytest.raises(OSError):
            repair._inspect("aider", token)
    follow = repair._inspect("aider")
    assert follow["unresolved"] == 1
    assert repair._inspect("aider", follow["confirmation"])["status"] == "partial"
    assert b"https://changed.invalid" in target.read_bytes()


@pytest.mark.parametrize("client", CALLS)
def test_repeated_install_keeps_original_prior_state(home, client):
    assert CALLS[client](URL).ok
    assert CALLS[client]("http://127.0.0.1:3302").ok
    token = repair._inspect(client)["confirmation"]
    assert repair._inspect(client, token)["status"] == "restored"
    assert repair._paths(client)[0].read_bytes() == FILES[client]


def test_replacing_route_retires_old_receipt(home, capsys):
    assert CALLS["aider"](URL).ok
    path, _ = repair._paths("aider")
    old = path.read_bytes()
    token = repair._inspect("aider")["confirmation"]
    assert CALLS["aider"]("https://another.invalid").ok
    path.write_bytes(old)
    command(capsys, "--client", "aider", "--confirm", token, expected=1)
    assert path.read_bytes() == old


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("stage", ["before", "after"])
def test_install_interrupted_never_creates_active_evidence(
    home, client, stage, monkeypatch, capsys
):
    path, receipt = repair._paths(client)
    original = repair._replace
    planned = repair.installed(client, FILES[client], URL)

    def crash(p, data, previous, *checks):
        if p == path:
            if stage == "after":
                original(p, data, previous, *checks)
            raise OSError("interrupted")
        return original(p, data, previous, *checks)

    with monkeypatch.context() as m:
        m.setattr(repair, "_replace", crash)
        assert not CALLS[client](URL).ok
    path.write_bytes(planned)
    before = snapshot(home)
    report = command(capsys, "--client", client, expected=1)["routes"][0]
    assert "confirmation" not in report
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
def test_revert_does_not_leave_stale_permission_to_repair(home, client, capsys):
    assert CALLS[client](URL).ok
    path, _ = repair._paths(client)
    installed = path.read_bytes()
    token = repair._inspect(client)["confirmation"]
    assert integrate._revert_integration(
        next(item for item in integrate.INTEGRATIONS if item.key == client)
    ).ok
    assert path.read_bytes() == FILES[client]
    path.write_bytes(installed)
    command(capsys, "--client", client, "--confirm", token, expected=1)
    assert path.read_bytes() == installed


@pytest.mark.parametrize("client", CALLS)
def test_changed_unrelated_key_does_not_make_an_older_proxy_the_restore_target(home, client):
    assert CALLS[client](URL).ok
    target, receipt = repair._paths(client)
    before = (
        target.read_bytes()
        .replace(b"sonnet  # mine", b"haiku  # mine")
        .replace(b'"Mine"', b'"Later"')
    )
    target.write_bytes(before)
    prior_proof = receipt.read_bytes()
    assert not CALLS[client]("http://localhost:3456").ok
    assert target.read_bytes() == before and receipt.read_bytes() == prior_proof
    confirmation = repair._inspect(client)["confirmation"]
    assert repair._inspect(client, confirmation)["status"] == "restored"
    assert URL.encode() not in target.read_bytes()
    assert (b"haiku  # mine" if client == "aider" else b'"Later"') in target.read_bytes()


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("address", [URL, "https://custom.invalid"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_user_edit_around_backup_survives_install(home, monkeypatch, client, address, timing):
    target, receipt = repair._paths(client)
    user = FILES[client] + b"\n "
    original = integrate._create_timestamped_backup

    def interleave(path):
        if timing == "before":
            path.write_bytes(user)
        backup = original(path)
        if timing == "after":
            path.write_bytes(user)
        return backup

    monkeypatch.setattr(integrate, "_create_timestamped_backup", interleave)
    assert not CALLS[client](address).ok
    assert target.read_bytes() == user and not receipt.exists()


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("address", [URL, "https://custom.invalid"])
@pytest.mark.parametrize("sidecar", [b'{"private":"user"}', b'{"state":"installed"}', b"{}"])
def test_unrecognized_existing_sidecar_cannot_be_overwritten(home, client, address, sidecar):
    target, receipt = repair._paths(client)
    receipt.write_bytes(sidecar)
    assert not CALLS[client](address).ok
    assert target.read_bytes() == FILES[client] and receipt.read_bytes() == sidecar


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("address", ["http://localhost:3456", "https://custom.invalid"])
def test_failed_route_write_keeps_original_install_repairable(home, monkeypatch, client, address):
    assert CALLS[client](URL).ok
    target, receipt = repair._paths(client)
    before = target.read_bytes(), receipt.read_bytes()
    original = repair._replace

    def fail_settings(path, data, previous, *checks):
        if path == target:
            raise OSError("cannot write settings")
        original(path, data, previous, *checks)

    monkeypatch.setattr(repair, "_replace", fail_settings)
    assert not CALLS[client](address).ok
    assert (target.read_bytes(), receipt.read_bytes()) == before
    assert repair._inspect(client)["status"] == "preview"


@pytest.mark.parametrize("client", CALLS)
def test_modified_active_record_cannot_be_overwritten(home, client):
    assert CALLS[client](URL).ok
    target, receipt = repair._paths(client)
    original = target.read_bytes()
    extra = repair._json(dict(json.loads(receipt.read_bytes()), unrelated="mine"))
    receipt.write_bytes(extra)
    assert not CALLS[client]("http://localhost:3456").ok
    assert target.read_bytes() == original and receipt.read_bytes() == extra
    with pytest.raises(ValueError):
        repair._inspect(client)


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("address", ["https://localhost:65535", "https://custom.invalid/second"])
@pytest.mark.parametrize("updating", [False, True])
def test_growing_past_read_limit_refuses_before_backup_or_replacement(
    home, monkeypatch, client, address, updating
):
    target, _ = repair._paths(client)
    padding = b"x" * 2048
    target.write_bytes(
        b"#" + padding + b"\n" if client == "aider" else b'{"note":"' + padding + b'"}\n'
    )
    if updating:
        assert CALLS[client]("http://localhost:1").ok
    before = snapshot(home)
    monkeypatch.setattr(repair, "_LIMIT", len(before[target]))
    assert len(repair.installed(client, before[target], address)) > repair._LIMIT
    assert not CALLS[client](address).ok
    assert snapshot(home) == before
    if updating:
        assert repair._inspect(client)["status"] == "preview"


@pytest.mark.parametrize("client", CALLS)
def test_oversized_repair_result_cannot_be_confirmed(home, monkeypatch, client):
    target, receipt = repair._paths(client)
    old = b"https://prior.invalid/" + b"x" * 1800
    prior = (
        b"openai-api-base: " + old + b"\n"
        if client == "aider"
        else b'{"models":[{"title":"tokenpak-opus","apiBase":"' + old + b'"}]}\n'
    )
    # Seed a legacy pre-TRU-02 installation over a prior custom gateway so
    # oversized-restore protection remains verified while new installs refuse it.
    target.write_bytes(prior)
    assert not CALLS[client](URL).ok
    assert target.read_bytes() == prior
    backup = target.with_name(target.name + ".bak.1000")
    backup.write_bytes(prior)
    applied = repair.installed(client, prior, URL)
    target.write_bytes(applied)
    receipt.write_bytes(repair._json(repair._entry(client, backup, URL, applied)))
    target.write_bytes(target.read_bytes() + b" " * 2048)
    old_token = repair._inspect(client)["confirmation"]
    before = snapshot(home)
    monkeypatch.setattr(repair, "_LIMIT", max(map(len, before.values())))
    with pytest.raises(ValueError):
        repair._inspect(client, old_token)
    assert target.read_bytes() == before[target] and receipt.read_bytes() == before[receipt]
    with pytest.raises(ValueError):
        repair._inspect(client)


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("failure", ["write", "changed_during_backup"])
def test_failed_first_apply_does_not_grant_revert_authority(home, monkeypatch, client, failure):
    target, receipt = repair._paths(client)
    later = (
        b"openai-api-base: https://later.invalid/v1\n"
        if client == "aider"
        else b'{"models":[{"title":"tokenpak-sonnet","apiBase":"https://later.invalid"}]}\n'
    )
    original_write = repair._replace
    original_backup = integrate._create_timestamped_backup

    def fail_write(path, data, previous, *checks):
        if path == target:
            raise OSError("settings unavailable")
        original_write(path, data, previous, *checks)

    def edit_during_backup(path):
        backup = original_backup(path)
        path.write_bytes(later)
        return backup

    with monkeypatch.context() as m:
        if failure == "write":
            m.setattr(repair, "_replace", fail_write)
        else:
            m.setattr(integrate, "_create_timestamped_backup", edit_during_backup)
        assert not CALLS[client](URL).ok
    if failure == "write":
        assert target.read_bytes() == FILES[client]
        target.write_bytes(later)
    assert target.read_bytes() == later and not receipt.exists()
    before = snapshot(home)
    assert repair._inspect(client)["status"] == "unverified"
    assert not integrate._revert_integration(integrate._find(client)).ok
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("suffix", [".bak", ".bak.1"])
@pytest.mark.parametrize("missing", [False, True])
def test_backup_alone_cannot_authorize_a_revert(home, client, suffix, missing):
    target, _ = repair._paths(client)
    target.with_name(target.name + suffix).write_bytes(FILES[client])
    if missing:
        target.unlink()
    else:
        target.write_bytes(repair.installed(client, FILES[client], URL))
    before = snapshot(home)
    result = integrate._revert_integration(integrate._find(client))
    assert not result.ok and result.error == "manual_review"
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
def test_owned_revert_uses_verified_original_despite_newer_backup(home, client):
    target, _ = repair._paths(client)
    first = CALLS[client](URL)
    assert first.ok and CALLS[client]("https://localhost:65535").ok
    newer = integrate._latest_file_backup(target)
    assert newer != Path(first.backup_path)
    unrelated = newer.read_bytes()
    assert integrate._revert_integration(integrate._find(client)).ok
    assert target.read_bytes() == FILES[client]
    assert newer.read_bytes() == unrelated


@pytest.mark.parametrize("client", CALLS)
def test_failed_final_receipt_cannot_be_reported_as_success_by_noop(home, monkeypatch, client):
    _, receipt = repair._paths(client)
    assert CALLS[client](URL).ok
    original = repair._replace

    def fail_last_write(path, data, old, *checks):
        if path == receipt and json.loads(data)["state"] == "installed":
            raise OSError("receipt unavailable")
        original(path, data, old, *checks)

    with monkeypatch.context() as m:
        m.setattr(repair, "_replace", fail_last_write)
        assert not CALLS[client]("https://localhost:65535").ok
    assert json.loads(receipt.read_bytes())["state"] == "preparing"
    before = snapshot(home)
    assert not CALLS[client]("https://localhost:65535").ok
    assert not integrate._revert_integration(integrate._find(client)).ok
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
def test_generated_backup_must_be_recognizable_by_repair(home, client):
    target, receipt = repair._paths(client)
    target.with_name(target.name + ".bak." + "9" * 20).write_bytes(b"unrelated")
    result = CALLS[client](URL)
    if result.ok:
        assert repair._inspect(client)["status"] == "preview"
    else:
        assert target.read_bytes() == FILES[client] and not receipt.exists()


@pytest.mark.parametrize("client", CALLS)
def test_update_refuses_when_receipt_disappears_during_backup(home, client, monkeypatch):
    target, receipt = repair._paths(client)
    assert CALLS[client](URL).ok
    previous = target.read_bytes()
    backup = integrate._create_timestamped_backup

    def lose_receipt(path):
        saved = backup(path)
        receipt.unlink()
        return saved

    monkeypatch.setattr(integrate, "_create_timestamped_backup", lose_receipt)
    assert not CALLS[client]("https://localhost:65535").ok
    assert not receipt.exists() and target.read_bytes() == previous


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("stage", ["preparing", "repairing"])
def test_changed_original_backup_after_staging_cannot_authorize_a_write(
    home, client, stage, monkeypatch
):
    target, receipt = repair._paths(client)
    first = CALLS[client](URL)
    assert first.ok
    before = target.read_bytes()
    evidence = receipt.read_bytes()
    token = repair._inspect(client)["confirmation"]
    original = repair._replace

    def after_stage(path, data, previous, *checks):
        original(path, data, previous, *checks)
        if path == receipt and json.loads(data)["state"] == stage:
            Path(first.backup_path).write_bytes(b"changed")

    monkeypatch.setattr(repair, "_replace", after_stage)
    if stage == "preparing":
        assert not CALLS[client]("https://localhost:65535").ok
        assert receipt.read_bytes() == evidence
    else:
        with pytest.raises(ValueError):
            repair._inspect(client, token)
    assert target.read_bytes() == before


@pytest.mark.parametrize("client", CALLS)
def test_no_backup_and_no_receipt_is_still_a_noop(home, client):
    before = snapshot(home)
    result = integrate._revert_integration(integrate._find(client))
    assert result.ok and "Nothing to revert" in result.summary
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("route", [URL, "https://custom.invalid"])
def test_unverified_route_without_backup_is_not_reported_as_reverted(home, client, route, capsys):
    target, _ = repair._paths(client)
    target.write_bytes(repair.installed(client, b"", route))
    before = snapshot(home)
    args = Namespace(client=client, apply=False, all=False, revert=True, proxy_url=route)
    assert integrate.run_integrate(args) == 1
    text = capsys.readouterr().out
    assert (
        "Partial" in text and "Nothing to revert" not in text and "proxy route active" not in text
    )
    assert snapshot(home) == before


@pytest.mark.parametrize("client", CALLS)
def test_guided_custom_address_names_its_undo(home, client, monkeypatch, capsys):
    monkeypatch.setattr(integrate, "_tty_confirm", lambda *a, **kw: True)
    assert integrate._run_guided_form(integrate._find(client), "https://custom.invalid") == 0
    output = capsys.readouterr().out
    assert f"tokenpak integrate {client} --revert" in output and "cp " not in output


_CUSTOM = "https://custom.invalid/DEMO_SECRET"


# The custom address cases run for all three clients.
_FILES = FILES | {"cursor": b'{"editor.fontSize": 14}\n'}
_CALLS = CALLS | {"cursor": integrate._apply_cursor}


@pytest.fixture
def home3(home, monkeypatch):
    path = home / "Cursor" / "User" / "settings.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(_FILES["cursor"])
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: path)
    return home


def _undo(client):
    args = Namespace(client=client, apply=False, all=False, revert=True, proxy_url=URL)
    return integrate.run_integrate(args)


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("earlier", ["file", "none", "local"])
def test_a_custom_address_can_be_undone_and_is_not_stored_or_shown(home3, client, earlier, capsys):
    target, receipt = repair._paths(client)
    if earlier == "none":
        target.unlink()
    elif earlier == "local":
        assert _CALLS[client](URL).ok
    args = Namespace(client=client, apply=True, all=False, revert=False, proxy_url=_CUSTOM)
    assert integrate.run_integrate(args) == 0
    assert _CUSTOM.encode() in target.read_bytes()
    assert (
        b"DEMO_SECRET" not in receipt.read_bytes() and b"custom.invalid" not in receipt.read_bytes()
    )
    assert repair._inspect(client)["status"] == "unverified"
    assert _undo(client) == 0
    empty = b"" if client == "aider" else b"{}\n"
    restored = target.read_bytes()
    assert restored == (empty if earlier == "none" else _FILES[client])
    assert "DEMO_SECRET" not in capsys.readouterr().out
    assert _undo(client) == 0 and target.read_bytes() == restored


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("damage", ["backup", "receipt", "other-gateway", "one-address"])
def test_an_undo_of_a_custom_address_overwrites_no_change(home3, client, damage):
    target, receipt = repair._paths(client)
    assert _CALLS[client](_CUSTOM).ok
    record = json.loads(receipt.read_bytes())
    if damage == "backup":
        target.with_name(record["backup"]).write_bytes(b"other")
    elif damage == "receipt":
        receipt.write_bytes(repair._json(dict(record, unrelated="mine")))
    else:
        changed = -1 if damage == "other-gateway" else 1
        target.write_bytes(target.read_bytes().replace(b"custom.invalid", b"mine.invalid", changed))
    before = snapshot(home3)
    assert _undo(client) == 1
    assert snapshot(home3) == before


def _edit(client, raw):
    """Change an unrelated setting, as the client or the user does it."""
    if client == "aider":
        return raw + b"dark-mode: true\n"
    return (json.dumps({**json.loads(raw), "later": 1}, indent=4) + "\n").encode()


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("address", [_CUSTOM, "https://custom.invalid/", "http://10.0.0.5:8766"])
def test_an_undo_of_a_custom_address_keeps_later_changes(home3, client, address):
    target, receipt = repair._paths(client)
    assert _CALLS[client](address).ok
    target.write_bytes(_edit(client, target.read_bytes()))
    assert _undo(client) == 0
    after, original = target.read_bytes(), _FILES[client]
    if client == "aider":
        assert after == _edit(client, original)
    else:
        assert json.loads(after) == {**json.loads(original), "later": 1}
    assert _undo(client) == 0 and target.read_bytes() == after


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("edited", [False, True])
def test_a_custom_address_can_be_applied_again(home3, client, edited):
    target, _ = repair._paths(client)
    assert _CALLS[client](_CUSTOM).ok
    if edited:
        target.write_bytes(_edit(client, target.read_bytes()))
    before = snapshot(home3)
    again = _CALLS[client](_CUSTOM)
    assert again.ok and not again.changes
    assert snapshot(home3) == before
    other = _CALLS[client]("https://other.invalid")
    if edited:  # One undo keeps the edit, then the other address goes in.
        assert not other.ok and "--revert" in other.error + other.summary
        assert target.read_bytes() == before[target]
        assert _undo(client) == 0 and _CALLS[client]("https://other.invalid").ok
    else:
        assert other.ok
    assert _undo(client) == 0
    after = target.read_bytes()
    assert b"other.invalid" not in after and b"custom.invalid" not in after
    assert edited or target.read_bytes() == _FILES[client]


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("address", [URL, _CUSTOM])
def test_an_edit_after_an_undo_does_not_stop_the_next_installation(home3, client, address):
    target, _ = repair._paths(client)
    assert _CALLS[client](address).ok and _undo(client) == 0
    edited = _edit(client, target.read_bytes())
    target.write_bytes(edited)
    assert _undo(client) == 0 and target.read_bytes() == edited
    assert _CALLS[client](address).ok and _undo(client) == 0
    assert target.read_bytes() == edited


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("address", [URL, _CUSTOM])
def test_settings_removed_after_an_undo_can_be_installed_again(home3, client, address):
    target, _ = repair._paths(client)
    assert _CALLS[client](address).ok and _undo(client) == 0
    target.unlink()
    assert _CALLS[client](address).ok and address.encode() in target.read_bytes()
    assert _undo(client) == 0 and address.encode() not in target.read_bytes()


_AIDER_LISTS = b"""---
read: [CONVENTIONS.md, "a: b.md"]  # mine
lint-cmd:
- "python: ruff check"
  # openai-api-base: a comment
- 'js: eslint'
alias:
    - "fast:gpt-4o"
file: [
one.md,
two.md
]
notes: |
  openai-api-base: a text
set-env:
  - A=1
"""


@pytest.mark.parametrize("address", [URL, _CUSTOM])
@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_lists_and_texts_of_aider_stay(home3, address, newline, when):
    """``read: [CONVENTIONS.md]`` is a usual setting of a project."""
    target, _ = repair._paths("aider")
    lists = _AIDER_LISTS.replace(b"\n", newline)
    start = lists if when == "before" else b"model: gpt-4o" + newline
    target.write_bytes(start)
    assert integrate._apply_aider(address).ok
    if when == "after":
        lists = lists.replace(b"---" + newline, b"")
        target.write_bytes(target.read_bytes() + lists)
    settings = yaml.safe_load(target.read_bytes())
    assert ("ANTHROPIC_API_BASE=" + address in settings["set-env"]) == (when == "before")
    assert settings["openai-api-base"] == f"{address}/v1"
    assert _undo("aider") == 0
    assert target.read_bytes() == (start if when == "before" else start + lists)


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("address", [URL, _CUSTOM])
def test_an_undo_gives_no_right_to_a_later_gateway_of_the_user(home3, client, address):
    target, _ = repair._paths(client)
    assert _CALLS[client](address).ok and _undo(client) == 0
    target.write_bytes(repair.installed(client, target.read_bytes(), "https://mine.invalid"))
    before = snapshot(home3)
    assert not _CALLS[client](address).ok
    assert _undo(client) == 1
    assert snapshot(home3) == before


@pytest.mark.parametrize("client", _CALLS)
@pytest.mark.parametrize("edited", [False, True])
def test_an_interrupted_undo_of_a_custom_address_can_finish(home3, client, monkeypatch, edited):
    target, receipt = repair._paths(client)
    assert _CALLS[client](_CUSTOM).ok
    if edited:
        target.write_bytes(_edit(client, target.read_bytes()))
    original = repair._replace

    def fail_receipt(path, *args):
        if path == receipt:
            raise OSError("interrupted")
        original(path, *args)

    with monkeypatch.context() as patched:
        patched.setattr(repair, "_replace", fail_receipt)
        assert _undo(client) == 1
    after = target.read_bytes()
    assert b"custom.invalid" not in after and (edited or after == _FILES[client])
    assert _undo(client) == 0 and target.read_bytes() == after


@pytest.mark.parametrize("client", CALLS)
def test_revert_reports_recovery_not_installation(home, client, capsys):
    assert CALLS[client](URL).ok
    change = CALLS[client]("http://localhost:55331")
    assert change.ok and change.rollback_cmd == f"tokenpak-repair --client {client}"
    args = Namespace(client=client, apply=False, all=False, revert=True, proxy_url=URL)
    assert integrate.run_integrate(args) == 0
    text = capsys.readouterr().out
    assert "(--revert)" in text and "Reverted" in text
    assert "Verify " not in text and "(--apply)" not in text and "proxy route active" not in text
    assert repair._paths(client)[0].read_bytes() == FILES[client]


@pytest.mark.parametrize("client", CALLS)
@pytest.mark.parametrize("change", ["receipt", "backup"])
@pytest.mark.parametrize("operation", ["update", "restore", "custom"])
def test_evidence_rechecked_after_settings_flush(home, client, monkeypatch, operation, change):
    assert CALLS[client](URL).ok
    target, receipt = repair._paths(client)
    before = target.read_bytes()
    token = repair._inspect(client)["confirmation"]
    to_edit = (
        receipt
        if change == "receipt"
        else target.with_name(json.loads(receipt.read_bytes())["backup"])
    )
    fsync = os.fsync
    count = 0

    def edit(fd):
        nonlocal count
        fsync(fd)
        # Only POSIX also flushes the folder after each replacement.
        count += not stat.S_ISDIR(os.fstat(fd).st_mode)
        if count == 2:
            to_edit.write_bytes(b"unrelated edit")

    monkeypatch.setattr(repair.os, "fsync", edit)
    if operation == "restore":
        with pytest.raises(ValueError):
            repair._inspect(client, token)
    else:
        address = "https://custom.invalid" if operation == "custom" else "http://localhost:55331"
        assert not CALLS[client](address).ok
    assert count >= 2 and target.read_bytes() == before
    assert to_edit.read_bytes() == b"unrelated edit"


def test_cursor_offline_repair_preview_confirm_interrupted_and_unknown(
    tmp_path, monkeypatch, capsys
):
    """Cursor supports offline preview, scoped confirmation, interruption recovery, and unknown safety."""
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / ".tpk"))
    cursor_path = tmp_path / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)

    original = b'{"editor.fontSize": 14, "workbench.colorTheme": "Nord"}\n'
    cursor_path.write_bytes(original)
    assert integrate._apply_cursor(URL).ok
    assert integrate._apply_cursor("http://127.0.0.1:57963").ok

    # Preview via CLI is read-only and reports 2 owned Cursor keys.
    before_preview = snapshot(tmp_path)
    preview = command(capsys, "--client", "cursor")
    assert snapshot(tmp_path) == before_preview
    assert preview["routes"] == [
        {
            "client": "cursor",
            "status": "preview",
            "changes": 2,
            "unresolved": 0,
            "confirmation": preview["routes"][0]["confirmation"],
        }
    ]

    # Simulated interruption during repair requires a fresh preview and still restores cleanly.
    token = preview["routes"][0]["confirmation"]
    real_replace = repair._replace
    calls = 0

    def fail_second(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("simulated interruption")
        return real_replace(*args)

    with monkeypatch.context() as m:
        m.setattr(repair, "_replace", fail_second)
        with pytest.raises(OSError):
            repair._inspect("cursor", token, target=cursor_path)

    repreview = command(capsys, "--client", "cursor")
    repaired = command(
        capsys, "--client", "cursor", "--confirm", repreview["routes"][0]["confirmation"]
    )
    assert repaired["routes"][0]["status"] == "restored"
    assert cursor_path.read_bytes() == original
    assert not repair.has_managed_route("cursor", cursor_path.read_bytes())

    # Unknown ownership (no receipt) stays untouched byte-for-byte.
    _, receipt = repair._paths("cursor", target=cursor_path)
    receipt.unlink()
    unowned = repair.installed("cursor", original, URL)
    cursor_path.write_bytes(unowned)
    before_unowned = snapshot(tmp_path)
    unverified = command(capsys, "--client", "cursor", expected=1)
    assert unverified["routes"][0]["status"] == "unverified"
    assert snapshot(tmp_path) == before_unowned


def test_runtime_offline_proof_via_sys_addaudithook(tmp_path, monkeypatch):
    """Subprocess proof with sys.addaudithook: zero network/DNS/subprocess events during repair."""
    import sqlite3
    import sys
    from contextlib import closing

    home = tmp_path / "home"
    home.mkdir()
    # The child process looks where Cursor keeps its settings on this system.
    cursor_root = {"win32": "AppData", "darwin": "Library/Application Support"}
    cursor_dir = home / cursor_root.get(sys.platform, ".config") / "Cursor" / "User"
    cursor_dir.mkdir(parents=True)
    cursor_settings = cursor_dir / "settings.json"
    cursor_original = b'{"editor.fontSize": 16}\n'
    cursor_settings.write_bytes(cursor_original)

    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tpk"))
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_settings)

    for client, original in FILES.items():
        path, _ = repair._paths(client)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(original)
        assert CALLS[client](URL).ok
    assert integrate._apply_cursor(URL).ok

    # Populate offline SQLite stores and upstream recovery JSON so inventory exercises all readers.
    tpk = home / ".tpk"
    tpk.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(tpk / "spend_guard.db")) as db:
        db.execute(
            "CREATE TABLE pending_requests(status TEXT, expires_at REAL, raw_request_blob BLOB)"
        )
        db.execute("INSERT INTO pending_requests VALUES ('expired', 1, ?)", (b"fixture",))
        db.commit()
    rec_dir = tpk / "recovery" / "upstream"
    rec_dir.mkdir(parents=True, exist_ok=True)
    (rec_dir / "req-1.json").write_text(
        json.dumps({"request_id": "req-1", "body_bytes": 4, "body_sha256": "a" * 64}),
        encoding="utf-8",
    )

    repo_root = str(Path(__file__).resolve().parents[2])
    probe = """
import contextlib, io, json, sys

FORBIDDEN = (
    "socket.connect",
    "socket.create_connection",
    "socket.getaddrinfo",
    "subprocess.Popen",
    "os.system",
    "urllib.Request",
)
events = []

def hook(name, args):
    if name in FORBIDDEN:
        events.append(name)

sys.addaudithook(hook)

from tokenpak import _offline_repair as repair

def run_cli(argv):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = repair.main(argv)
    return code, json.loads(buf.getvalue())

inv_code, inv = run_cli([])
results = {"inventory_code": inv_code, "clients": {}}
for client in ("aider", "continue", "cursor"):
    p_code, preview = run_cli(["--client", client])
    token = preview["routes"][0]["confirmation"]
    c_code, confirmed = run_cli(["--client", client, "--confirm", token])
    results["clients"][client] = {
        "preview_code": p_code,
        "confirm_code": c_code,
        "status": confirmed["routes"][0]["status"],
        "changes": confirmed["routes"][0]["changes"],
    }
results["forbidden_events"] = events
print(json.dumps(results))
"""
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData"),
        "TOKENPAK_HOME": str(home / ".tpk"),
        "PYTHONPATH": repo_root,
    }
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["forbidden_events"] == [], (
        f"Unexpected external audit events: {data['forbidden_events']}"
    )
    assert data["clients"]["aider"] == {
        "preview_code": 0,
        "confirm_code": 0,
        "status": "restored",
        "changes": 2,
    }
    assert data["clients"]["continue"] == {
        "preview_code": 0,
        "confirm_code": 0,
        "status": "restored",
        "changes": 3,
    }
    assert data["clients"]["cursor"] == {
        "preview_code": 0,
        "confirm_code": 0,
        "status": "restored",
        "changes": 2,
    }
    assert (home / ".aider.conf.yml").read_bytes() == FILES["aider"]
    assert (home / ".continue" / "config.json").read_bytes() == FILES["continue"]
    assert cursor_settings.read_bytes() == cursor_original


def test_audit_hook_probe_is_not_vacuous():
    """Negative self-check proving sys.addaudithook catches socket/subprocess calls."""
    import sys

    probe = """
import json, socket, subprocess, sys
events = []
def hook(name, args):
    if name in ("socket.connect", "socket.create_connection", "socket.getaddrinfo", "subprocess.Popen"):
        events.append(name)
sys.addaudithook(hook)
try:
    socket.getaddrinfo("127.0.0.1", 80)
except OSError:
    pass
try:
    s = socket.socket()
    s.settimeout(0.01)
    try:
        s.connect(("127.0.0.1", 1))
    except OSError:
        pass
    finally:
        s.close()
except OSError:
    pass
try:
    subprocess.Popen([sys.executable, "-c", "pass"]).wait(timeout=5)
except OSError:
    pass
print(json.dumps(sorted(set(events))))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    caught = set(json.loads(proc.stdout))
    assert {"socket.connect", "socket.getaddrinfo", "subprocess.Popen"} <= caught


def test_all_six_clients_zero_stale_owned_routes_and_user_bytes_preserved(
    tmp_path, monkeypatch, capsys
):
    """TRU-03 matrix across Aider (2), Continue (3), Cursor (2), Claude, Codex, and Gemini."""
    from tokenpak.cli.commands import install, uninstall
    from tokenpak.companion.codex import agents_md as codex_agents_md
    from tokenpak.companion.codex import mcp_config as codex_mcp
    from tokenpak.companion.codex import uninstall as codex_uninstall
    from tokenpak.companion.config import CompanionConfig
    from tokenpak.companion.gemini import launcher as gemini_launcher
    from tokenpak.companion.gemini import uninstall as gemini_uninstall

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData"))
    monkeypatch.setenv("TOKENPAK_HOME", str(home / ".tpk"))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setenv("TOKENPAK_CODEX_SESSION_MODE", "shared")
    monkeypatch.setenv("TOKENPAK_GEMINI_CONFIG_DIR", str(home / ".gemini"))
    monkeypatch.setenv("TOKENPAK_ANTIGRAVITY_CONFIG_DIR", str(home / ".gemini" / "config"))
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(home / ".tpk" / "companion"))
    for var in ("ANTHROPIC_BASE_URL", "OPENAI_BASE_URL", "ANTHROPIC_API_BASE", "OPENAI_API_BASE"):
        monkeypatch.delenv(var, raising=False)

    # 1. Aider (2 routes) + 2. Continue (3 entries) + 3. Cursor (2 routes)
    cursor_path = home / "Cursor" / "User" / "settings.json"
    cursor_path.parent.mkdir(parents=True)
    monkeypatch.setattr(integrate, "_cursor_settings_path", lambda: cursor_path)
    monkeypatch.setattr(repair, "_cursor_settings_path", lambda: cursor_path)
    cursor_prior = b'{"editor.fontSize": 15}\n'
    cursor_path.write_bytes(cursor_prior)
    for client, raw in FILES.items():
        p, _ = repair._paths(client)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(raw)
        assert CALLS[client](URL).ok
        assert CALLS[client]("http://127.0.0.1:57964").ok
    assert integrate._apply_cursor(URL).ok
    assert integrate._apply_cursor("http://127.0.0.1:57964").ok
    for client in ("aider", "continue", "cursor"):
        prev = command(capsys, "--client", client)
        res = command(capsys, "--client", client, "--confirm", prev["routes"][0]["confirmation"])
        assert res["routes"][0]["status"] == "restored"
    assert (home / ".aider.conf.yml").read_bytes() == FILES["aider"]
    assert (home / ".continue" / "config.json").read_bytes() == FILES["continue"]
    assert cursor_path.read_bytes() == cursor_prior
    assert not repair.has_managed_route("aider", (home / ".aider.conf.yml").read_bytes())
    assert not repair.has_managed_route(
        "continue", (home / ".continue" / "config.json").read_bytes()
    )
    assert not repair.has_managed_route("cursor", cursor_path.read_bytes())

    # 4. Claude (install twice with tier -> user edit unrelated key -> soft uninstall -> zero owned keys)
    claude_path = home / ".claude" / "settings.json"
    claude_path.parent.mkdir(parents=True)
    claude_path.write_text(
        json.dumps({"env": {"KEEP": "yes"}, "permissions": {"defaultMode": "plan"}})
    )
    args = Namespace(
        client="claude-code",
        proxy_url=URL,
        apply=True,
        revert=False,
        all=False,
        tier="strict",
        yes=True,
    )
    assert integrate.run_integrate(args) == 0
    assert integrate.run_integrate(args) == 0
    live_claude = json.loads(claude_path.read_bytes())
    live_claude["theme"] = "light"
    claude_path.write_text(json.dumps(live_claude))
    status, _ = uninstall._unroute_settings()
    assert status == "done"
    after_claude = json.loads(claude_path.read_bytes())
    assert after_claude == {
        "env": {"KEEP": "yes"},
        "permissions": {"defaultMode": "plan"},
        "theme": "light",
    }

    # 5. Codex (appended user rule in AGENTS.md survives install + uninstall even when codex raises OSError)
    codex_home = home / ".codex"
    codex_home.mkdir(parents=True)
    agents_file = codex_agents_md._install_agents_md(target="global", codex_home=codex_home)
    user_rule = "\n# User appended rule\nAlways keep this rule intact.\n"
    agents_file.write_text(agents_file.read_text(encoding="utf-8") + user_rule, encoding="utf-8")
    codex_agents_md._install_agents_md(target="global", codex_home=codex_home)
    run = subprocess.run

    def without_codex(command, *args, **kwargs):
        # On macOS, the lease of the home runs ``ps``, and that works.
        if command[0] == "ps":
            return run(command, *args, **kwargs)
        raise PermissionError("unreadable PATH")

    monkeypatch.setattr(subprocess, "run", without_codex)
    rc = codex_uninstall._run_global()
    assert rc is None  # local cleanup succeeded, MCP reported as unchecked
    remaining_agents = agents_file.read_text(encoding="utf-8")
    assert "Always keep this rule intact." in remaining_agents
    assert "TokenPak" not in remaining_agents

    # 6. Gemini (provision MCP + hooks + GEMINI.md with user text -> uninstall -> zero TokenPak entries)
    gemini_dir = home / ".gemini"
    gemini_dir.mkdir(parents=True)
    gemini_settings = gemini_dir / "settings.json"
    gemini_settings.write_text(
        json.dumps({"theme": "dark", "mcpServers": {"user-mcp": {"command": "echo"}}})
    )
    gemini_md = gemini_dir / "GEMINI.md"
    gemini_md.write_text("# My Gemini Rules\nNever delete me.\n", encoding="utf-8")
    cfg = CompanionConfig.from_env()
    gemini_launcher.provision_client("gemini", cfg, proxy_url=URL)
    assert gemini_uninstall.run(client="gemini") == 0
    after_gemini = json.loads(gemini_settings.read_bytes())
    assert after_gemini.get("theme") == "dark"
    assert list(after_gemini.get("mcpServers", {})) == ["user-mcp"]
    assert "hooks" not in after_gemini
    assert gemini_md.read_text(encoding="utf-8") == "# My Gemini Rules\nNever delete me.\n"
