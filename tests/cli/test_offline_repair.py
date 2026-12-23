# SPDX-License-Identifier: Apache-2.0
"""Offline repair with a temporary settings tree and synthetic routes only."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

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
            b"anthropic-api-base: " + URL.encode(), b"anthropic-api-base: https://changed.invalid"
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
    target.write_bytes(
        b"openai-api-base: " + old + b"\n"
        if client == "aider"
        else b'{"models":[{"title":"tokenpak-opus","apiBase":"' + old + b'"}]}\n'
    )
    applied = CALLS[client](URL)
    assert applied.ok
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
def test_guided_custom_address_requires_manual_review(home, client, monkeypatch, capsys):
    monkeypatch.setattr(integrate, "_tty_confirm", lambda *a, **kw: True)
    assert integrate._run_guided_form(integrate._find(client), "https://custom.invalid") == 0
    output = capsys.readouterr().out
    assert "--revert" not in output and "cp " not in output
    assert "manual" in output.lower()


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
        count += 1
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
