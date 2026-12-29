# SPDX-License-Identifier: Apache-2.0
"""Cleanup of Guard stores as real installations have them: old tables and long requests."""

import base64
import gzip
import inspect
import json
import os
import re
import secrets
import sqlite3
import time
import tracemalloc
import zlib
from contextlib import closing

import pytest

from tokenpak.cli.commands import cleanup
from tokenpak.core.runtime import _cleanup_plan
from tokenpak.proxy.tokenpak_guard import _historical, reservation
from tokenpak.proxy.tokenpak_guard.pending import PendingStore, reset_schema_cache_for_testing

MODEL = "claude-opus-5-5"
SECRET = "synthetic-private-content"
MIB = 1024 * 1024
# The two shapes that the earlier writer made.
GRANTS = """CREATE TABLE session_grants (
    session_id TEXT NOT NULL,
    fleet_id TEXT NOT NULL DEFAULT '',
    agent_id TEXT NOT NULL DEFAULT '',
    granted_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    granted_by_pending_id TEXT NOT NULL DEFAULT '',
    grant_kind TEXT NOT NULL DEFAULT 'session',
    max_cost_usd_remaining REAL,
    PRIMARY KEY (session_id, fleet_id, agent_id)
)"""
GRANTS_COUNT = GRANTS.replace("    PRIMARY", "    remaining_count INTEGER,\n    PRIMARY")
GRANT_ROW = "INSERT INTO session_grants(session_id, granted_at, expires_at) VALUES (?, 1, ?)"


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.delenv("TOKENPAK_GUARD_AUDIT_DB", raising=False)
    monkeypatch.delenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", raising=False)
    monkeypatch.setattr(cleanup, "_busy_proxy", lambda: None)
    yield home / "spend_guard.db"
    reset_schema_cache_for_testing()


def body(size=0):
    """A request with a text that packs well, so that the store stays small."""
    return json.dumps(
        {"model": MODEL, "messages": [{"role": "user", "content": SECRET + "x" * size}]}
    ).encode()


def image_body(size):
    """A request with an image of random bytes. Packed, it has about *size* bytes."""
    data = base64.b64encode(secrets.token_bytes(size)).decode()
    source = {"type": "base64", "media_type": "image/png", "data": data}
    content = [{"type": "text", "text": SECRET}, {"type": "image", "source": source}]
    return json.dumps({"model": MODEL, "messages": [{"role": "user", "content": content}]}).encode()


def old_record(path, session, *, status="consumed", size=0, question=False, text=None):
    """A settled record that kept its text, as versions up to 1.38 left it."""
    key = (
        PendingStore(str(path))
        .store(
            body=body(size) if text is None else text,
            headers={"X-Note": SECRET},
            session_id=session,
            target_url="https://example.test/",
            provider="anthropic",
            model=MODEL,
            projected_tokens=1,
            projected_cost_usd=0.1,
            ttl_seconds=-1 if status == "expired" else 60,
        )
        .pending_id
    )
    change(path, "UPDATE pending_requests SET status=? WHERE pending_id=?", status, key)
    if not question:
        change(path, "UPDATE pending_requests SET expired_question=NULL WHERE pending_id=?", key)
    reset_schema_cache_for_testing()
    return key


def change(path, sql, *values):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, values)


def rows(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchall()


def stored(path):
    return dict(rows(path, "SELECT pending_id, length(raw_request_blob) FROM pending_requests"))


def run(capsys, **options):
    settings = {"apply": True, "yes": True, "older_than": None, "output_json": False, **options}
    code = cleanup.run_cleanup(**settings)
    return code, *capsys.readouterr()


# -- the table session_grants --------------------------------------------------


@pytest.mark.parametrize("table", [GRANTS, GRANTS_COUNT])
@pytest.mark.parametrize("ended", [False, True])
def test_a_table_of_ended_approvals_does_not_stop_the_cleanup(db_path, capsys, table, ended):
    key, other = old_record(db_path, "one"), old_record(db_path, "two")
    change(db_path, table)
    change(db_path, "CREATE INDEX idx_grants_expiry ON session_grants(expires_at)")
    if ended:
        change(db_path, GRANT_ROW, "s", time.time() - 1)
    before = rows(db_path, "SELECT * FROM session_grants")

    code, _, err = run(capsys, guard_records=[key])
    assert (code, err) == (0, "")
    assert stored(db_path)[key] == 0 and stored(db_path)[other] > 0
    assert run(capsys, scrub_guard=True)[0] == 0
    assert rows(db_path, "SELECT * FROM session_grants") == before


@pytest.mark.parametrize("end", [4e9, float("inf"), "soon", b"1", ""])
def test_an_approval_without_a_known_end_stops_each_step(db_path, capsys, end):
    key = old_record(db_path, "one")
    change(db_path, GRANTS)
    plan = _historical.preview(db_path)
    change(db_path, GRANT_ROW, SECRET, end)
    before = stored(db_path)

    for step in (
        lambda: _historical.preview(db_path),
        lambda: _historical.dispose(db_path, plan, confirmed=True),
        lambda: _historical.scrub(db_path),
        lambda: _historical.verify_store(db_path),
    ):
        with pytest.raises(OSError, match="session_grants.* has not ended") as error:
            step()
        assert SECRET not in str(error.value)
    code, out, err = run(capsys, guard_records=[key])
    assert code == 2 and "(table session_grants) has not ended" in err
    assert SECRET not in out + err
    code, out, _ = run(capsys, scrub_guard=True)
    assert code == 1 and "(table session_grants) has not ended" in out
    assert stored(db_path) == before


@pytest.mark.parametrize(
    "table",
    [
        GRANTS.replace("    grant_kind TEXT NOT NULL DEFAULT 'session',\n", ""),
        GRANTS.replace("    PRIMARY", "    note TEXT,\n    PRIMARY"),
        GRANTS.replace("(session_id, fleet_id, agent_id)", "(session_id, agent_id, fleet_id)"),
        GRANTS.replace("session_grants", "session_grants_2"),
    ],
)
def test_another_shape_of_the_table_is_still_refused(db_path, capsys, table):
    key = old_record(db_path, "one")
    change(db_path, table)
    with pytest.raises(OSError, match="a table, a column or a trigger"):
        _historical.preview(db_path)
    code, _, err = run(capsys, guard_records=[key])
    assert code == 2 and "that this version does not know" in err
    assert "session_grants_2" not in err  # The name comes from the database.
    assert stored(db_path)[key] > 0


def test_compaction_accepts_the_table_and_keeps_its_rows(db_path):
    """``tidy_database`` is the other caller of the table check. It deletes no Guard row."""
    old_record(db_path, "one", size=100)
    change(db_path, GRANTS)
    change(db_path, GRANT_ROW, "live", 4e9)
    change(
        db_path,
        "CREATE TABLE context_approvals (scope_key TEXT PRIMARY KEY, expires_at, max_tokens, remaining_cost)",
    )
    change(db_path, "INSERT INTO context_approvals VALUES ('k', 1, 2, zeroblob(?))", 3 * MIB)
    change(db_path, "DELETE FROM context_approvals")
    grants, held = rows(db_path, "SELECT * FROM session_grants"), stored(db_path)

    _, freed, problem = _cleanup_plan.tidy_database(db_path)
    assert problem == "" and freed > 2 * MIB
    assert rows(db_path, "SELECT * FROM session_grants") == grants and len(grants) == 1
    assert stored(db_path) == held


def test_the_table_alone_does_not_make_a_guard_database(tmp_path, monkeypatch):
    """A configured path to a file of another program must stay as it is."""
    path = tmp_path / "other.db"
    change(path, GRANTS)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(path))
    before = path.read_bytes()
    _, freed, problem = _cleanup_plan.tidy_database(path)
    assert freed == 0 and "no Guard tables found" in problem
    with pytest.raises(OSError, match="no table of held requests"):
        _historical.scrub(path)
    assert path.read_bytes() == before


# -- long requests -------------------------------------------------------------


@pytest.mark.parametrize("status", ["consumed", "expired"])
def test_a_text_over_16_mib_can_be_removed(db_path, capsys, status):
    long = old_record(db_path, "long", status=status, size=17 * MIB)
    short, kept = old_record(db_path, "short"), old_record(db_path, "kept")
    code, _, err = run(capsys, guard_records=[long, short])
    assert (code, err) == (0, "")
    sizes = stored(db_path)
    assert sizes[long] == sizes[short] == 0 < sizes[kept]
    assert (status,) in rows(db_path, "SELECT status FROM pending_requests WHERE session_id='long'")


@pytest.mark.parametrize("status", ["consumed", "expired"])
def test_a_request_with_images_over_16_mib_packed_can_be_removed(db_path, capsys, status):
    image = old_record(db_path, "image", status=status, text=image_body(17 * MIB))
    other = old_record(db_path, "other", text=image_body(1000))
    assert stored(db_path)[image] > 17 * MIB
    code, _, err = run(capsys, guard_records=[image])
    assert (code, err) == (0, "")
    assert stored(db_path)[image] == 0 < stored(db_path)[other]


def test_a_changed_request_with_images_stays(db_path):
    """One bit at the end of a long record stops the removal of the whole selection."""
    image = old_record(db_path, "image", text=image_body(17 * MIB))
    old_record(db_path, "other")
    plan = _historical.preview(db_path)
    ((blob,),) = rows(
        db_path, "SELECT raw_request_blob FROM pending_requests WHERE session_id='image'"
    )
    changed = blob[:-1000] + bytes([blob[-1000] ^ 1]) + blob[-999:]
    change(
        db_path, "UPDATE pending_requests SET raw_request_blob=? WHERE pending_id=?", changed, image
    )
    before = stored(db_path)
    with pytest.raises(ValueError, match=image):
        _historical.dispose(db_path, plan, confirmed=True)
    assert stored(db_path) == before and image not in _historical.preview(db_path)


def test_the_longest_text_of_the_guard_is_below_the_limit():
    """Bytes that do not pack at all grow a little."""
    size = _historical.pending._MAX_RAW_REQUEST_BYTES
    noise = secrets.token_bytes(MIB)
    grown = len(gzip.compress(noise, compresslevel=3)) - MIB
    assert 0 < grown * (size // MIB) < _historical._LIMIT - size


@pytest.mark.parametrize("size", [1, MIB - 1, MIB, MIB + 1, 2 * MIB, 5 * MIB])
@pytest.mark.parametrize("make", [secrets.token_bytes, bytes])
def test_the_stepwise_hash_is_the_hash_of_the_request(size, make):
    text = make(size)
    expected = _historical.pending.hash_request(text, MODEL)
    assert _historical._checked_text(gzip.compress(text), MODEL) == (expected, text)
    packed = gzip.compress(text)
    for broken in (packed[:-1], packed + b"x", packed + b"x" * 2 * MIB, packed + packed, b""):
        try:
            assert _historical._checked_text(broken, MODEL) is None
        except zlib.error:
            pass


def test_a_long_text_is_not_kept_in_memory(db_path):
    key = old_record(db_path, "long", size=60 * MIB)
    tracemalloc.start()
    try:
        assert set(_historical.preview(db_path)) == {key}
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 48 * MIB


LONG = body(17 * MIB)


@pytest.mark.parametrize(
    "blob, reason",
    [
        (gzip.compress(LONG)[:-9], "malformed_record"),
        (gzip.compress(LONG)[:-4] + b"\0\0\0\0", "malformed_record"),
        (gzip.compress(LONG) + gzip.compress(b"more"), "malformed_record"),
        (gzip.compress(LONG) + b"more", "malformed_record"),
        (gzip.compress(LONG + b" "), "hash_mismatch"),
        (gzip.compress(b""), "malformed_record"),
    ],
    ids=["cut", "size", "two members", "more bytes", "other text", "empty"],
)
def test_a_long_text_gets_the_same_checks(db_path, blob, reason):
    key = old_record(db_path, "long", size=17 * MIB)
    change(db_path, "UPDATE pending_requests SET raw_request_blob=?", blob)
    report = _historical.inspect(db_path)
    assert report.eligible == {} and report.ineligible_reasons == {key: reason}


def test_a_long_text_with_a_question_record_stays(db_path, capsys, monkeypatch):
    """The comparison would parse the text. An endless text stops at the limit of the Guard."""
    key = old_record(db_path, "long", size=17 * MIB, question=True)
    assert _historical.inspect(db_path).ineligible_reasons == {key: "oversized_text"}
    change(db_path, "UPDATE pending_requests SET expired_question=NULL")
    assert set(_historical.preview(db_path)) == {key}
    monkeypatch.setattr(_historical.pending, "_MAX_HASHED_BODY_BYTES", 16 * MIB)
    code, _, err = run(capsys, guard_records=[key])
    assert code == 2 and f"{key!r}" in err and "its request text is over 16 MiB" in err
    assert stored(db_path)[key] > 0


# -- messages and sizes --------------------------------------------------------


def test_a_selection_names_each_record_that_stops_it(db_path, capsys):
    good, reserved, changed, big, waiting = (
        old_record(db_path, name) for name in ("good", "reserved", "changed", "big", "waiting")
    )
    with closing(sqlite3.connect(db_path)) as db, db:
        reservation._schema(db)
        db.execute(
            "INSERT INTO budget_reservations(reservation_id,session_id,created_at,expires_at,status)"
            " VALUES ('tpr_synthetic','reserved',1,2,'active')"
        )
        update = "UPDATE pending_requests SET {} WHERE pending_id=?"
        db.execute(update.format("request_hash='0'"), (changed,))
        db.execute(update.format(f"raw_request_blob=zeroblob({_historical._LIMIT + 1})"), (big,))
        db.execute(update.format("status='pending'"), (waiting,))
    before, unknown = stored(db_path), "tpg_0000000000000000"

    code, out, err = run(
        capsys, guard_records=[good, reserved, changed, big, waiting, unknown], output_json=True
    )
    assert code == 2 and out == ""
    lines = json.loads(err)["error"].splitlines()
    assert len(lines) == 6 and lines[-1] == "Nothing was changed."
    for line, key, why in zip(
        lines,
        (reserved, changed, big, waiting, unknown),
        ("not settled", "checksum", "(64 MiB)", "waits for an answer", "no record"),
    ):
        assert key in line and why in line
    assert good not in err and SECRET not in err
    assert stored(db_path) == before


def test_a_selection_from_two_stores_is_refused(db_path, tmp_path, capsys):
    """Each store commits alone. A stop between two would leave half of the selection."""
    second = tmp_path / "second.db"
    one, two = old_record(db_path, "one"), old_record(second, "two")
    before = stored(db_path), stored(second)
    specs = [f"{one}@{db_path}", f"{two}@{second}"]
    for options in ({}, {"apply": False}):
        code, out, err = run(capsys, guard_records=specs, **options)
        assert (code, out) == (2, "")
        assert "more than one store" in err and "one store in each run" in err
        assert all(text in err for text in (one, two, str(db_path), str(second)))
    assert (stored(db_path), stored(second)) == before
    for spec in specs:
        assert run(capsys, guard_records=[spec])[0] == 0
    assert stored(db_path) == {one: 0} and stored(second) == {two: 0}


def test_no_refusal_hides_another_one(db_path, tmp_path, capsys):
    """A store that cannot be checked and an ID in two stores come after a waiting record."""
    blocked, copy = tmp_path / "blocked.db", tmp_path / "copy.db"
    waiting, twice = old_record(db_path, "waiting"), old_record(db_path, "twice")
    change(db_path, "UPDATE pending_requests SET status='pending' WHERE pending_id=?", waiting)
    copy.write_bytes(db_path.read_bytes())
    good, behind = old_record(db_path, "good"), old_record(blocked, "behind")
    fine = old_record(copy, "fine")
    change(blocked, GRANTS)
    change(blocked, GRANT_ROW, SECRET, 4e9)
    before = [stored(path) for path in (db_path, copy, blocked)]

    specs = [f"{waiting}@{db_path}", f"{behind}@{blocked}", twice, good, f"{fine}@{copy}"]
    code, _, err = run(capsys, guard_records=specs, output_json=True)
    lines = json.loads(err)["error"].splitlines()
    assert code == 2 and len(lines) == 5 and lines[-1] == "Nothing was changed."
    assert waiting in lines[0] and "waits for an answer" in lines[0]
    assert behind in lines[1] and "session_grants" in lines[1]
    assert twice in lines[2] and "matches multiple stores" in lines[2]
    assert good in lines[3] and "another candidate store could not be verified" in lines[3]
    assert fine not in err and SECRET not in err
    assert [stored(path) for path in (db_path, copy, blocked)] == before


def test_an_unnamed_store_gives_both_reasons(db_path, tmp_path, capsys):
    """The ID waits in one store, and another store cannot be checked for it."""
    blocked = tmp_path / "blocked.db"
    waiting, other = old_record(db_path, "waiting"), old_record(blocked, "other")
    change(db_path, "UPDATE pending_requests SET status='pending'")
    change(blocked, GRANTS)
    change(blocked, GRANT_ROW, "s", 4e9)
    code, _, err = run(capsys, guard_records=[waiting, f"{other}@{blocked}"])
    assert code == 2 and "waits for an answer" in err and err.count("has not ended") == 2


def test_each_reason_has_a_plain_text():
    source = inspect.getsource(_historical._ineligible_reason)
    codes = set(re.findall(r'return "(\w+)"', source))
    assert codes == set(_historical.INELIGIBLE_REASONS)


def test_a_record_that_changes_before_the_removal_is_named(db_path, capsys, monkeypatch):
    first, second = old_record(db_path, "one"), old_record(db_path, "two")
    original = _historical.dispose_with_status

    def late(path, selected, **options):
        change(path, "UPDATE pending_requests SET target_url=? WHERE pending_id=?", SECRET, second)
        return original(path, selected, **options)

    monkeypatch.setattr(_historical, "dispose_with_status", late)
    code, out, _ = run(capsys, guard_records=[first, second])
    assert code == 1
    assert f"changed or not eligible any more since the list: {second}" in out
    assert SECRET not in out and all(stored(db_path).values())


@pytest.mark.parametrize("output_json", [False, True])
def test_freed_is_the_change_of_the_files(db_path, capsys, output_json):
    keys = [old_record(db_path, name) for name in ("one", "two")]
    for key in keys:
        change(
            db_path,
            "UPDATE pending_requests SET block_response=randomblob(?) WHERE pending_id=?",
            MIB,
            key,
        )
    before = _cleanup_plan._size(db_path)
    code, out, _ = run(capsys, guard_records=keys, output_json=output_json)
    freed = before - _cleanup_plan._size(db_path)
    assert code == 0 and freed > 1.9 * MIB
    if output_json:
        assert json.loads(out)["freed_bytes"] == freed
    else:
        assert f"Freed: {cleanup._size(freed)}" in out


def test_scrub_reports_the_change_of_the_files(db_path, capsys):
    old_record(db_path, "one")
    change(db_path, "UPDATE pending_requests SET block_response=randomblob(?)", 2 * MIB)
    change(db_path, "UPDATE pending_requests SET block_response=NULL")
    before = os.path.getsize(db_path)
    code, out, _ = run(capsys, scrub_guard=True, output_json=True)
    freed = before - os.path.getsize(db_path)
    assert code == 0 and json.loads(out)["freed_bytes"] == freed > MIB


def test_a_store_that_cannot_be_checked_says_why(db_path, capsys):
    key = old_record(db_path, "one")
    db_path.with_name("spend_guard.db-journal").write_bytes(SECRET.encode())
    code, _, err = run(capsys, guard_records=[key])
    assert code == 2 and "a change to it was interrupted" in err and SECRET not in err
