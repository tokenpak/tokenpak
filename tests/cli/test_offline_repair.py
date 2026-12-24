# SPDX-License-Identifier: Apache-2.0
"""Offline repair with a temporary settings tree and synthetic routes only."""

from __future__ import annotations

import json
import os
import socket
import subprocess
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

    def interrupted(path, data, old):
        if path == receipt and json.loads(data)["state"] == "partial":
            raise OSError("interrupted")
        original(path, data, old)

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

    def crash(p, data, previous):
        if p == path:
            if stage == "after":
                original(p, data, previous)
            raise OSError("interrupted")
        return original(p, data, previous)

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

    def fail_settings(path, data, previous):
        if path == target:
            raise OSError("cannot write settings")
        original(path, data, previous)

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
