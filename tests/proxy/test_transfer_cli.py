# SPDX-License-Identifier: Apache-2.0
"""``tokenpak reroute transfer`` as a person uses it, and ``load_pak`` in the new session."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from tests.proxy.test_handoff_transfer import (
    AWS_FAKE,
    TASK,
    _approval_count,
    _hold_row,
    _large_request,
    _seed_prior_spend,
    _store_hold,
    guarded_loopback_proxy,  # noqa: F401
    reader_files,
)
from tokenpak import _cli_core
from tokenpak._cli_core import build_parser
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.mcp import tools
from tokenpak.core import _shell_quote
from tokenpak.proxy import _handoff_transfer as transfer
from tokenpak.proxy import token_cache
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing

NO_TASK = {
    "model": "claude-sonnet-4-6",
    "max_tokens": 512,
    "messages": [
        {"role": "user", "content": "yes"},
        {"role": "assistant", "content": "Done. " + "ledger " * 22_000},
        {"role": "user", "content": "continue"},
    ],
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_REROUTE_HANDOFF_DIR", str(tmp_path / "handoffs"))
    return SimpleNamespace(
        root=tmp_path,
        db=tmp_path / "guard.db",
        transfers=tmp_path / "handoffs" / "checked" / "transfers",
    )


@pytest.fixture
def cli(capsys):
    def run(*argv):
        args = build_parser().parse_args(["reroute", "transfer", *argv])
        capsys.readouterr()
        code = args.func(args)
        done = capsys.readouterr()
        return SimpleNamespace(code=code, out=done.out, err=done.err)

    return run


def printed(out, *more):
    """The arguments of the command that the preview prints."""
    (line,) = [text for text in out.splitlines() if text.endswith(" --confirm")]
    words = shlex.split(line, posix=os.name != "nt")
    assert words[:3] == ["tokenpak", "reroute", "transfer"]
    return [*words[3:], *more]


def previewed(cli, hold_id, *more):
    shown = cli("--hold-id", hold_id, "--destination", "new-session", *more)
    assert shown.code == 0, shown.err
    return shown


def ask(hold_id):
    """What a restarted companion of the new session gets."""
    reset_schema_cache_for_testing()
    state = tools.CompanionState(session_id="new", config=CompanionConfig())
    single = tools._handle_load_capsule(state, {"session_id": hold_id})
    batch = tools._handle_load_capsule(state, {"session_ids": [hold_id]})
    kind = "Error" if "transfer_not_found" in single else "Pak"
    assert batch == f"[{kind}: {hold_id}]\n{single}"
    return single


SCHEMA_1_37_1 = """
CREATE TABLE pending_requests (
    pending_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, created_at REAL NOT NULL,
    expires_at REAL NOT NULL, request_hash TEXT NOT NULL, provider TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '', projected_tokens INTEGER NOT NULL DEFAULT 0,
    projected_cost_usd REAL NOT NULL DEFAULT 0.0, raw_request_blob BLOB NOT NULL,
    raw_request_headers TEXT NOT NULL DEFAULT '{}', target_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending', projected_input_tokens INTEGER, block_response BLOB
);
CREATE INDEX idx_pending_session ON pending_requests(session_id, status);
CREATE INDEX idx_pending_hash ON pending_requests(request_hash, status);
PRAGMA user_version = 2;
"""


@pytest.mark.parametrize("journal", ["wal", "delete"])
def test_a_preview_leaves_a_store_of_1_37_1_as_it_is(home, cli, journal):
    _store, held = _store_hold(home.root / "new.db")
    row = _hold_row(home.root / "new.db", held.pending_id)
    folder = home.root / "old"
    folder.mkdir()
    old = folder / "guard.db"
    with sqlite3.connect(old) as conn:
        conn.execute(f"PRAGMA journal_mode={journal}")
        conn.executescript(SCHEMA_1_37_1)
        names = [column[1] for column in conn.execute("PRAGMA table_info(pending_requests)")]
        marks = ", ".join("?" * len(names))
        values = [row[name] for name in names]
        conn.execute(f"INSERT INTO pending_requests VALUES ({marks})", values)
    conn.close()
    os.chmod(folder, 0o755)
    os.chmod(old, 0o644)
    before = files_of(folder), old.stat(), folder.stat().st_mode
    files = ("--db", str(old))
    assert held.pending_id in cli(*files).out
    shown = previewed(cli, held.pending_id, *files)
    assert TASK in shown.out
    after = files_of(folder), old.stat(), folder.stat().st_mode
    assert after[0] == before[0] and after[2] == before[2]
    assert (after[1].st_mode, after[1].st_mtime_ns) == (before[1].st_mode, before[1].st_mtime_ns)

    assert cli(*printed(shown.out)).code == 0  # The confirm writes, and the digest is the same.
    assert _hold_row(old, held.pending_id)["status"] == "transferred"


@pytest.mark.parametrize("own_folder", [True, False])
def test_no_unfinished_file_goes_from_a_folder_of_the_user(home, cli, own_folder):
    folder = home.root / "seeds" if own_folder else home.transfers
    folder.mkdir(parents=True)
    file = folder / ".tpk-handoff-original.tmp"
    file.write_text("mine")
    os.utime(file, (1, 1))
    _store, held = _store_hold(home.db)
    more = ("--transfer-dir", str(folder)) if own_folder else ()
    assert cli(*printed(previewed(cli, held.pending_id, *more).out)).code == 0
    assert file.exists() is own_folder


# ---------------------------------------------------------------------------
# Preview and the printed command
# ---------------------------------------------------------------------------


def test_a_preview_changes_nothing_and_its_command_transfers(home, cli):
    _store, held = _store_hold(home.db)
    before = _hold_row(home.db, held.pending_id)
    shown = previewed(cli, held.pending_id)
    assert TASK in shown.out and "Nothing is sent." in shown.out and "min" in shown.out
    assert _hold_row(home.db, held.pending_id) == before
    assert _approval_count(home.db) == 0
    assert not (home.root / "handoffs").exists()

    done = cli(*printed(shown.out))
    assert done.code == 0
    assert TASK in done.out and "Paste this into a new session" in done.out
    assert _hold_row(home.db, held.pending_id)["status"] == "transferred"

    # A second confirm transfers nothing again and names the way to the seed.
    again = cli(*printed(shown.out))
    assert again.code == 1 and "--retrieve" in again.err
    retrieved = cli("--hold-id", held.pending_id, "--retrieve").out
    assert TASK in retrieved and done.out.endswith(retrieved)


def test_nothing_is_made_where_no_store_is(home, cli):
    assert "No held request" in cli().out
    shown = cli("--hold-id", "tpg_0123456789abcdef", "--destination", "new-session")
    assert shown.code == 1 and "hold_not_found" in shown.err
    assert not home.db.exists() and not home.transfers.exists()


def test_the_preview_shows_the_total_of_the_held_session(home, cli, monkeypatch):
    ledger = home.root / "monitor.db"
    _seed_prior_spend(ledger, "sess-source", 1.75)
    monkeypatch.setattr(
        "tokenpak.proxy.tokenpak_guard.session_state._path",
        lambda: ledger,
    )
    _store, held = _store_hold(home.db)
    shown = previewed(cli, held.pending_id).out
    assert "$1.75" in shown and "new session starts its own total" in shown
    assert "A session limit starts again there. Rolling limits continue." in shown
    data = json.loads(previewed(cli, held.pending_id, "--json").out)
    assert data["held_session_cost_usd"] == pytest.approx(1.75) and data["has_task"] is True

    ledger.write_bytes(b"no database" * 200)
    assert "not known" in previewed(cli, held.pending_id).out


@pytest.mark.parametrize("change", ["digest", "destination", "generation", "expired", "cancelled"])
def test_a_stale_command_is_refused_and_changes_nothing(home, cli, change):
    _store, held = _store_hold(home.db)
    command = printed(previewed(cli, held.pending_id).out)
    if change == "digest":
        command[command.index("--confirmation-digest") + 1] = "0" * 64
    elif change == "destination":
        command[command.index("--destination") + 1] = "other-session"
    elif change == "cancelled":
        assert cli("--hold-id", held.pending_id, "--cancel").code == 0
    else:
        with sqlite3.connect(home.db) as conn:
            value = "rowid = rowid + 5" if change == "generation" else "expires_at = 5"
            conn.execute(f"UPDATE pending_requests SET {value}")
    before = _hold_row(home.db, held.pending_id)
    refused = cli(*command)
    assert refused.code == 1 and refused.out == "" and "refused" in refused.err
    assert TASK not in refused.err
    assert _hold_row(home.db, held.pending_id) == before
    assert not list(home.transfers.glob("*"))


def test_the_long_form_still_works_and_a_part_of_it_does_not(home, cli):
    _store, held = _store_hold(home.db)
    shown = previewed(cli, held.pending_id)
    b = json.loads(previewed(cli, held.pending_id, "--json").out)["binding"]
    assert cli(*printed(shown.out, "--generation", str(b["generation"]))).code == 2
    assert _hold_row(home.db, held.pending_id)["status"] == "pending"
    rest = ("--generation", str(b["generation"]), "--expires-at", repr(b["expires_at"]))
    done = cli(*printed(shown.out, *rest, "--seed-digest", b["seed_digest"]))
    assert done.code == 0 and TASK in done.out


NAMES = ["it's new $HOME `x` & more", "-dash", "@name", "plain:one", r"a\b"]
NAMES += ["it\u2019s", "\u2018a\u201a; b\u201b"]


def _shown_command(args, **values):
    from tokenpak.cli.commands.reroute import _transfer_command

    options = [(f"--{name}", value) for name, value in values.items()]
    return _transfer_command(SimpleNamespace(db=args, transfer_dir=None), *options)


@pytest.mark.parametrize("name", NAMES)
def test_the_command_is_quoted_for_posix(monkeypatch, name):
    monkeypatch.setattr(_shell_quote, "os", SimpleNamespace(name="posix"))
    words = shlex.split(_shown_command("/my files/guard.db", destination=name))
    args = build_parser().parse_args(words[1:])
    assert (args.destination, args.db) == (name, "/my files/guard.db")


@pytest.mark.skipif(os.name != "nt", reason="PowerShell of Windows")
@pytest.mark.parametrize("program", ["powershell", "pwsh"])
def test_the_command_is_quoted_for_powershell(tmp_path, program):
    usual = {
        "powershell": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        "pwsh": r"C:\Program Files\PowerShell\7\pwsh.exe",
    }
    shell = shutil.which(program) or usual[program]
    if not os.path.exists(shell):
        pytest.skip(f"no {program}")
    show = tmp_path / "show.py"
    show.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
    for name in NAMES:
        line = _shown_command(r"C:\my files\guard.db", destination=name)
        line = line.replace("tokenpak", f"& '{sys.executable}' '{show}'", 1)
        ran = subprocess.run([shell, "-NoProfile", "-Command", line], capture_output=True)
        args = build_parser().parse_args(json.loads(ran.stdout))
        assert (args.destination, args.db) == (name, r"C:\my files\guard.db")


def test_the_command_keeps_the_other_store_and_folder(home, cli):
    other = home.root / "other.db"
    _store, held = _store_hold(other)
    folder = home.root / "seeds"
    shown = previewed(cli, held.pending_id, "--db", str(other), "--transfer-dir", str(folder))
    assert cli(*printed(shown.out)).code == 0
    assert len(list(folder.glob("transfer_*.json"))) == 2 and not home.db.exists()


# ---------------------------------------------------------------------------
# Delivery, the list, and what cannot be transferred
# ---------------------------------------------------------------------------


def test_a_failed_file_still_shows_the_seed(home, cli):
    _store, held = _store_hold(home.db)
    command = printed(previewed(cli, held.pending_id).out)
    files = reader_files(home.root, held.session_id, "new-session")
    done = cli(*command, "--out", str(home.root / "missing" / "seed.json"), *files)
    assert done.code == 1 and "delivery_failed" in done.out and TASK in done.out
    assert TASK in cli("--hold-id", held.pending_id, "--retrieve").out


def test_a_terminal_without_the_characters_still_shows_the_command(home, cli, monkeypatch):
    _store, held = _store_hold(home.db, body=_large_request(TASK + " Add a \U0001f600 there."))
    old = SimpleNamespace(encoding="cp1252", text="", flush=lambda: None)

    def write(text):
        old.text += text.encode("cp1252").decode("cp1252")

    old.write = write
    args = build_parser().parse_args(
        ["reroute", "transfer", "--hold-id", held.pending_id, "--destination", "new-session"]
    )
    monkeypatch.setattr(sys, "stdout", old)
    assert args.func(args) == 0
    monkeypatch.undo()
    assert "\\U0001f600" in old.text and "--confirm" in old.text


def test_the_list_has_only_open_holds_and_changes_no_row(home, cli):
    _store, first = _store_hold(home.db, session_id="one")
    _store, second = _store_hold(home.db, session_id="two")
    _store, ended = _store_hold(home.db, session_id="three", ttl_seconds=-5)
    _store, stopped = _store_hold(home.db, session_id="four")
    assert cli("--hold-id", stopped.pending_id, "--cancel").code == 0
    holds = (first, second, ended, stopped)
    before = [_hold_row(home.db, hold.pending_id) for hold in holds]
    shown = cli()
    assert shown.code == 0 and TASK not in shown.out
    assert [line.split()[0] for line in shown.out.splitlines()[:-1]] == [
        first.pending_id,
        second.pending_id,
    ]
    assert "claude-sonnet-4-6" in shown.out and "left" in shown.out
    listed = json.loads(cli("--json").out)["holds"]
    assert [hold["hold_id"] for hold in listed] == [first.pending_id, second.pending_id]
    assert cli("--confirm").code == 2  # It never chooses a hold.
    assert [_hold_row(home.db, hold.pending_id) for hold in holds] == before


@pytest.mark.parametrize("field", ["session_id", "model"])
def test_the_list_repeats_no_credential(home, cli, field):
    _store, held = _store_hold(home.db)
    with sqlite3.connect(home.db) as conn:
        conn.execute(f"UPDATE pending_requests SET {field} = ?", (AWS_FAKE,))
    shown, data = cli().out, cli("--json").out
    assert AWS_FAKE not in shown + data
    assert held.pending_id in shown and "(not shown)" in shown
    (hold,) = json.loads(data)["holds"]
    assert hold[field] == "" and hold["hold_id"] == held.pending_id


def test_an_unknown_outcome_names_the_way_to_the_seed(home, cli, monkeypatch):
    _store, held = _store_hold(home.db)
    command = printed(previewed(cli, held.pending_id).out)
    result = transfer.TransferResult("rejected", "commit_outcome_unknown", held.pending_id)
    monkeypatch.setattr(transfer, "confirm_held_transfer", lambda *_a, **_k: result)
    done = cli(*command)
    assert done.code == 1 and "--retrieve" in done.err


# ---------------------------------------------------------------------------
# The real entry point
# ---------------------------------------------------------------------------


@pytest.fixture
def main(home, monkeypatch, capsys):
    """Run the program as in a terminal, with update checks on and no network."""
    tried = []

    def no_network(*args, **_kwargs):
        tried.append(args)
        raise OSError("no network in this test")

    for name in ("CI", "TOKENPAK_NONINTERACTIVE", "TOKENPAK_NO_UPDATE_CHECK", "NO_COLOR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(_cli_core, "_update_nudge_opted_out", lambda: False)
    monkeypatch.setattr(_cli_core, "_no_tui", lambda: False)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    vocabulary = SimpleNamespace(get_encoding=no_network)
    monkeypatch.setitem(sys.modules, "tiktoken", vocabulary)
    monkeypatch.setattr(token_cache, "_LOADED", False)
    monkeypatch.setattr(token_cache, "_ENC", None)
    assert _cli_core._set_automatic_update_checks(True)

    def run(*argv):
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["tokenpak", "reroute", *argv])
        for stream in (sys.stdin, sys.stdout):
            monkeypatch.setattr(stream, "isatty", lambda: True, raising=False)
        code = 0
        try:
            _cli_core.main()
        except SystemExit as stop:
            code = stop.code or 0
        done = capsys.readouterr()
        return SimpleNamespace(code=code, out=done.out, err=done.err)

    run.tried = tried
    return run


def files_of(folder):
    """Each file and its content, without the working files of SQLite."""
    return {
        path: path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


def test_the_program_sends_nothing_and_a_preview_writes_nothing(home, main):
    _store, held = _store_hold(home.db)
    base = ("transfer", "--hold-id", held.pending_id)
    before = files_of(home.root)
    assert held.pending_id in main("transfer").out
    shown = main(*base, "--destination", "new-session")
    assert shown.code == 0 and TASK in shown.out and "Welcome" not in shown.out
    assert main(*base, "--destination", "new-session", "--json").code == 0
    assert files_of(home.root) == before and main.tried == []

    done = main("transfer", *printed(shown.out))
    assert done.code == 0 and TASK in done.out
    assert main(*base, "--retrieve").code == 0
    assert main.tried == []
    new = set(files_of(home.root)) - set(before)
    assert new and all(path.parent == home.transfers for path in new)


def test_the_program_still_checks_after_another_command(main):
    """The fixture above can see a check."""
    main("status")
    assert main.tried


def test_a_vocabulary_does_not_change_the_digest(home, cli, monkeypatch):
    _store, held = _store_hold(home.db)
    first = printed(previewed(cli, held.pending_id).out)
    monkeypatch.setattr(token_cache, "_LOADED", True)
    monkeypatch.setattr(token_cache, "_ENC", SimpleNamespace(encode_ordinary=lambda text: [1]))
    assert printed(previewed(cli, held.pending_id).out) == first


@pytest.mark.parametrize("name", ["sess-source", "SESS-SOURCE", "session:sess-source"])
def test_the_held_session_is_no_destination(home, cli, name):
    _store, held = _store_hold(home.db)
    shown = cli("--hold-id", held.pending_id, "--destination", name)
    assert shown.code == 1 and "destination_is_held_session" in shown.err
    good = json.loads(previewed(cli, held.pending_id, "--json").out)["binding"]
    values = {**good, "destination": name}
    values.pop("confirmation_digest")
    binding = transfer.TransferBinding(
        **values, confirmation_digest=transfer.compute_confirmation_digest(**values)
    )
    result = transfer.confirm_held_transfer(binding, audit_db_path=str(home.db))
    assert (result.status, result.reason) == ("rejected", "destination_is_held_session")
    assert _hold_row(home.db, held.pending_id)["status"] == "pending"


@pytest.mark.parametrize("system", ["", "Private rules."])
def test_a_seed_without_a_task_cannot_be_confirmed(home, cli, system):
    body = {**NO_TASK, "system": system} if system else NO_TASK
    _store, held = _store_hold(home.db, body=body)
    shown = previewed(cli, held.pending_id)
    assert "cannot be confirmed" in shown.out and "--confirm " not in shown.out + " "
    b = json.loads(previewed(cli, held.pending_id, "--json").out)["binding"]
    digest = b["confirmation_digest"]
    base = ("--hold-id", held.pending_id, "--destination", "new-session")
    refused = cli(*base, "--confirm", "--confirmation-digest", digest)
    assert refused.code == 1 and "no_task" in refused.err
    assert _hold_row(home.db, held.pending_id)["status"] == "pending"
    assert not list(home.transfers.glob("*"))


def test_a_seed_with_several_candidates_can_be_confirmed(home, cli):
    body = _large_request()
    body["system"] = "Private rules."
    _store, held = _store_hold(home.db, body=body)
    done = cli(*printed(previewed(cli, held.pending_id).out))
    assert done.code == 0 and "Not selected" in done.out and TASK in done.out


def test_a_credential_stops_the_transfer_without_showing_it(home, cli):
    _store, held = _store_hold(home.db, body=_large_request(f"Use the key {AWS_FAKE}."))
    shown = cli("--hold-id", held.pending_id, "--destination", "new-session")
    assert shown.code == 1 and AWS_FAKE not in shown.out + shown.err
    assert _hold_row(home.db, held.pending_id)["status"] == "pending"


# ---------------------------------------------------------------------------
# A process that stops between the steps
# ---------------------------------------------------------------------------


def stop_confirm(cli, monkeypatch, command, where):
    """Run *command* until *where* and stop like a killed process."""
    commit = PendingStore._commit_transfer

    def interrupted(*args, **kwargs):
        if where == "after the commit":
            assert commit(*args, **kwargs)[0]
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        if where == "after the delivery":
            patch.setattr(transfer, "_write_delivery_status", interrupted)
        else:
            patch.setattr(PendingStore, "_commit_transfer", interrupted)
        with pytest.raises(KeyboardInterrupt):
            cli(*command)


@pytest.mark.parametrize("end", ["cancel", "expire", "send"])
def test_a_stop_before_the_commit_leaves_the_hold_and_later_no_file(home, cli, monkeypatch, end):
    store, held = _store_hold(home.db, session_id="one")
    command = printed(previewed(cli, held.pending_id).out)
    stop_confirm(cli, monkeypatch, command, "before the commit")
    (left,) = home.transfers.glob("staging_*.json")
    assert TASK in left.read_text(encoding="utf-8")
    if os.name != "nt":
        assert left.stat().st_mode & 0o077 == 0 and home.transfers.stat().st_mode & 0o077 == 0
    assert _hold_row(home.db, held.pending_id)["status"] == "pending"
    foreign = json.loads(left.read_text(encoding="utf-8"))
    foreign["store_fingerprint"] = "0" * 16
    other_store = left.with_name(left.name.replace(".json", "0.json"))
    other_store.write_text(json.dumps(foreign), encoding="utf-8")

    def confirm_another():
        _store, other = _store_hold(home.db, session_id="two")
        previewed(cli, other.pending_id)
        kept = left.exists()  # A preview removes nothing.
        assert cli(*printed(previewed(cli, other.pending_id).out)).code == 0
        return kept

    assert confirm_another() and left.exists()  # The hold is still open.
    if end == "cancel":
        assert cli("--hold-id", held.pending_id, "--cancel").code == 0
    elif end == "send":
        assert store.consume(held.pending_id) is not None
    else:
        with sqlite3.connect(home.db) as conn:
            conn.execute(
                "UPDATE pending_requests SET expires_at = 5 WHERE pending_id = ?",
                (held.pending_id,),
            )
        assert confirm_another() and left.exists()  # Only its time is over.
        assert store.expire_old() == 1
    copy = left.with_name(left.name.replace(".json", " - Copy.json"))
    notes = left.with_name(".tpk-handoff-notes.tmp")
    for mine in (copy, notes):
        shutil.copy(left, mine)
        os.utime(mine, (1, 1))
    assert confirm_another() and not left.exists()
    assert other_store.exists() and copy.exists() and notes.exists()
    assert len(list(home.transfers.glob("transfer_*.status.json"))) == 2 + (end == "expire")


# The process stops inside the transaction, after its last statement and before the COMMIT.
SLOW_CONFIRM = """
import sys
from tokenpak.proxy import _handoff_transfer as transfer
from tokenpak.proxy.tokenpak_guard import pending

hold_id, db, folder = sys.argv[1:]
forget = pending._forget

def paused(conn, pending_id):
    forget(conn, pending_id)
    print("paused", flush=True)
    sys.stdin.readline()

pending._forget = paused
preview = transfer.preview_held_transfer(hold_id, destination="new", audit_db_path=db)
result = transfer.confirm_held_transfer(preview.binding, audit_db_path=db, transfer_dir=folder)
print(result.status, result.seed_retrievable, flush=True)
"""


def test_the_cleanup_leaves_the_file_of_a_process_that_commits_late(home, monkeypatch):
    store, held = _store_hold(home.db)
    assert store._get_transfer_commit_record(held.pending_id)[0] == "absent"  # The store is open.
    program = [sys.executable, "-c", SLOW_CONFIRM, held.pending_id, home.db, home.transfers]
    with subprocess.Popen(
        [str(word) for word in program],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as other:
        try:
            assert other.stdout.readline().strip() == "paused"
            (stage,) = home.transfers.glob("staging_*.json")
            # Here the time of the hold is over, and the other process has not committed.
            later = SimpleNamespace(time=lambda: held.expires_at + 1, sleep=time.sleep)
            with monkeypatch.context() as patch:
                patch.setattr(transfer, "time", later)
                transfer.remove_ended_stages(str(home.db), home.transfers)
            assert stage.exists()
            assert other.communicate("go\n", timeout=60)[0].split() == ["transferred", "True"]
        finally:
            other.kill()
    found = transfer.retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(home.db), transfer_dir=home.transfers
    )
    assert TASK in found.seed_prompt


# The process ends at once: no exception, no ROLLBACK and no other cleanup of its own.
KILLED_CONFIRM = """
import os, sys
from tokenpak.proxy import _handoff_transfer as transfer
from tokenpak.proxy.tokenpak_guard import pending

where, hold_id, db, folder = sys.argv[1:]

def then_die(owner, name):
    original = getattr(owner, name)
    def wrapped(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(77)
    setattr(owner, name, wrapped)

if where == "seed staged":
    then_die(transfer, "_write_immutable_seed")
elif where == "in the transaction":
    then_die(pending, "_forget")
elif where == "committed":
    then_die(pending.PendingStore, "_commit_transfer")
else:
    then_die(transfer, "_promote_staged_seed")
preview = transfer.preview_held_transfer(hold_id, destination="new", audit_db_path=db)
transfer.confirm_held_transfer(preview.binding, audit_db_path=db, transfer_dir=folder)
"""


@pytest.mark.parametrize(
    ("where", "status"),
    [
        ("seed staged", "pending"),
        ("in the transaction", "pending"),
        ("committed", "transferred"),
        ("seed in place", "transferred"),
    ],
)
def test_a_killed_confirm_leaves_the_request_or_the_handoff(home, where, status):
    _store, held = _store_hold(home.db)
    words = [sys.executable, "-c", KILLED_CONFIRM, where, held.pending_id, home.db, home.transfers]
    assert subprocess.run([str(word) for word in words], timeout=60).returncode == 77
    assert _hold_row(home.db, held.pending_id)["status"] == status
    found = transfer.retrieve_committed_transfer(
        held.pending_id, audit_db_path=str(home.db), transfer_dir=home.transfers
    )
    sent = PendingStore(str(home.db)).consume(held.pending_id)
    if status == "pending":
        assert found is None and TASK.encode() in sent.raw_request_blob
    else:
        assert sent is None and TASK in found.seed_prompt


def test_a_refused_confirm_also_removes_the_file(home, cli, monkeypatch):
    _store, held = _store_hold(home.db)
    command = printed(previewed(cli, held.pending_id).out)
    stop_confirm(cli, monkeypatch, command, "before the commit")
    assert cli("--hold-id", held.pending_id, "--cancel").code == 0
    assert list(home.transfers.glob("staging_*.json"))
    assert cli(*command).code == 1
    assert not list(home.transfers.glob("staging_*.json"))


def test_the_command_works_again_after_a_stop_before_the_commit(home, cli, monkeypatch):
    _store, held = _store_hold(home.db)
    command = printed(previewed(cli, held.pending_id).out)
    stop_confirm(cli, monkeypatch, command, "before the commit")
    assert TASK in cli(*command).out
    assert not list(home.transfers.glob("staging_*.json"))


@pytest.mark.parametrize("where", ["after the commit", "after the delivery"])
def test_a_stop_after_the_commit_keeps_the_seed(home, cli, monkeypatch, where):
    _store, held = _store_hold(home.db, session_id="one")
    command = printed(previewed(cli, held.pending_id).out)
    stop_confirm(cli, monkeypatch, command, where)
    # The cleanup of another confirm leaves a committed file.
    _store, other = _store_hold(home.db, session_id="two")
    assert cli(*printed(previewed(cli, other.pending_id).out)).code == 0
    assert cli(*command).code == 1
    assert TASK in ask(held.pending_id)
    assert PendingStore(str(home.db)).consume(held.pending_id) is None
    files = reader_files(home.root, "one", "new-session")
    data = json.loads(cli("--hold-id", held.pending_id, "--retrieve", "--json", *files).out)
    assert data["delivery_status"] == "pending_delivery"


# ---------------------------------------------------------------------------
# The companion of the new session
# ---------------------------------------------------------------------------


def test_load_pak_returns_the_confirmed_seed_only(home, cli, monkeypatch):
    def never(*_args, **_kwargs):
        raise AssertionError("asked the proxy")

    monkeypatch.setattr(tools, "_proxy_get", never)
    unknown = "tpg_0123456789abcdef"
    assert "transfer_not_found" in ask(unknown) and not home.db.exists()
    _store, held = _store_hold(home.db)
    before = _hold_row(home.db, held.pending_id)
    for hold_id in (unknown, held.pending_id):
        assert json.loads(ask(hold_id))["error"] == "transfer_not_found"
    assert _hold_row(home.db, held.pending_id) == before
    command = printed(previewed(cli, held.pending_id).out)
    assert cli(*command).code == 0
    seed = ask(held.pending_id)
    assert seed == cli("--hold-id", held.pending_id, "--retrieve").out[:-1]
    assert TASK in seed and "pak_type" not in seed

    _store, stopped = _store_hold(home.db, session_id="two")
    assert cli("--hold-id", stopped.pending_id, "--cancel").code == 0
    assert "transfer_not_found" in ask(stopped.pending_id)


def test_load_pak_asks_the_proxy_for_other_ids(home, monkeypatch):
    monkeypatch.setattr(tools, "_proxy_get", lambda path, *_a, **_k: (200, {"content": path}))
    state = tools.CompanionState(session_id="new", config=CompanionConfig())
    for name in ("tpg_notes", "tpg_0123456789abcdef0", "session-1"):
        answer = tools._handle_load_capsule(state, {"session_id": name})
        assert answer == f"/tpk/v1/capsules/{name}"


# ---------------------------------------------------------------------------
# With a real proxy
# ---------------------------------------------------------------------------


def _say(proxy, text, session_id):
    body = {**_large_request(), "messages": [{"role": "user", "content": text}]}
    return proxy.send_messages(body, session_id=session_id)


def _held(proxy, body, session_id):
    answer = proxy.send_messages(body, session_id=session_id)
    assert answer.status == 402, answer.body
    return json.loads(answer.body)["error"]["pending_id"]


def test_proxy_transfer_sends_nothing_and_the_same_request_is_a_new_question(
    guarded_loopback_proxy,  # noqa: F811
    cli,
):
    proxy = guarded_loopback_proxy
    files = ("--db", str(proxy.audit_db), "--transfer-dir", str(proxy.transfer_dir))
    first = _held(proxy, _large_request(), "source")
    shown = previewed(cli, first, *files)
    assert cli(*printed(shown.out)).code == 0
    assert proxy.received == [] and _approval_count(proxy.audit_db) == 0

    second = _held(proxy, _large_request(), "source")
    assert second != first and proxy.received == []
    assert _hold_row(proxy.audit_db, first)["status"] == "transferred"
    # The new session has no approval of the old one.
    _held(proxy, _large_request(), "new-session")
    assert proxy.received == []
    # A yes answers the new question only, and once.
    assert _say(proxy, "yes", "source").status == 200
    assert len(proxy.received) == 1
    assert _hold_row(proxy.audit_db, first)["status"] == "transferred"
    assert _hold_row(proxy.audit_db, second)["status"] == "consumed"


@pytest.mark.parametrize("refusal", ["no task", "held session", "declined", "not stored"])
def test_proxy_a_refused_transfer_leaves_one_answer(
    guarded_loopback_proxy,  # noqa: F811
    cli,
    monkeypatch,
    refusal,
):
    proxy = guarded_loopback_proxy
    files = ("--db", str(proxy.audit_db), "--transfer-dir", str(proxy.transfer_dir))
    hold_id = _held(proxy, NO_TASK if refusal == "no task" else _large_request(), "source")
    base = ("--hold-id", hold_id, *files)
    digest = "0" * 64
    if refusal == "no task":
        data = json.loads(previewed(cli, hold_id, *files, "--json").out)
        digest = data["binding"]["confirmation_digest"]
    name = "source" if refusal == "held session" else "new-session"
    if refusal == "declined":
        assert cli(*base, "--decline").code == 0
    elif refusal == "not stored":
        command = printed(previewed(cli, hold_id, *files).out)
        with monkeypatch.context() as patch:
            patch.setattr(
                transfer, "_write_immutable_seed", lambda *_a: (_ for _ in ()).throw(OSError)
            )
            assert "stage_storage_error" in cli(*command).err
    else:
        confirm = ("--destination", name, "--confirm", "--confirmation-digest", digest)
        assert cli(*base, *confirm).code == 1
    assert proxy.received == []
    assert _say(proxy, "yes", "source").status == 200
    assert len(proxy.received) == 1
    assert json.loads(proxy.received[0].content)["messages"][1]["content"].count("ledger") > 1000
    assert _hold_row(proxy.audit_db, hold_id)["status"] == "consumed"


def test_proxy_an_expired_hold_is_not_transferred_and_not_sent(
    guarded_loopback_proxy,  # noqa: F811
    cli,
):
    proxy = guarded_loopback_proxy
    files = ("--db", str(proxy.audit_db), "--transfer-dir", str(proxy.transfer_dir))
    hold_id = _held(proxy, _large_request(), "source")
    command = printed(previewed(cli, hold_id, *files).out)
    with sqlite3.connect(proxy.audit_db) as conn:
        conn.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 5,))
    assert "hold_expired" in cli(*command).err
    _say(proxy, "yes", "source")
    assert all(TASK.encode() not in request.content for request in proxy.received)
