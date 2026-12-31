# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.context.store (SQLite WAL lazy ContextStore + cache-stable prompt builder)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest

from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ContextStore, build_cache_stable_prompt


def test_context_store_put_manifest_resolve_and_acl(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "ctx.db")
    now = 1_750_000_000.0
    payload = b"diff --git a/foo.py b/foo.py\n-return 1\n+return 2\n"
    entry = store.put(
        payload,
        writer="builder_agent",
        recipients=["reviewer_agent"],
        kind="git_diff",
        summary="fix return value in foo.py",
        ttl_s=600,
        now=now,
    )
    assert entry.bytes_len == len(payload)

    # Authorized Tier-0 manifest & Tier-1 selective pull
    man = store.manifest(
        [entry.sha256, entry.sha256, "0" * 64], recipient="reviewer_agent", now=now + 5
    )
    assert len(man) == 1
    assert man[0].sha256 == entry.sha256
    assert (
        store.resolve_chunk(entry.sha256, recipient="reviewer_agent", max_bytes=16_384, now=now + 5)
        == payload
    )

    # Unauthorized recipient gets uniform not_resolvable
    assert store.manifest([entry.sha256], recipient="intruder", now=now + 5) == []
    with pytest.raises(HandoffCodecError) as exc_acl:
        store.resolve_chunk(entry.sha256, recipient="intruder", now=now + 5)
    assert exc_acl.value.code == "not_resolvable"

    # Byte cap enforcement
    with pytest.raises(HandoffCodecError) as exc_cap:
        store.resolve_chunk(entry.sha256, recipient="reviewer_agent", max_bytes=10, now=now + 5)
    assert exc_cap.value.code == "exceeds_max_bytes"

    # Expired object returns not_resolvable
    with pytest.raises(HandoffCodecError) as exc_exp:
        store.resolve_chunk(entry.sha256, recipient="reviewer_agent", now=now + 700)
    assert exc_exp.value.code == "not_resolvable"

    # Writer-only revocation tombstone
    with pytest.raises(HandoffCodecError) as exc_rev_other:
        store.revoke(entry.sha256, writer="reviewer_agent", now=now + 10)
    assert exc_rev_other.value.code == "revoke_not_writer"
    store.revoke(entry.sha256, writer="builder_agent", now=now + 10)
    with pytest.raises(HandoffCodecError) as exc_rev:
        store.resolve_chunk(entry.sha256, recipient="reviewer_agent", now=now + 11)
    assert exc_rev.value.code == "not_resolvable"
    assert store.verify_audit_chain() is True


def test_context_store_detects_corrupted_bytes(tmp_path: Path) -> None:
    db_path = tmp_path / "ctx.db"
    store = ContextStore(db_path)
    entry = store.put(b"original-bytes", writer="w1", recipients=["r1"], ttl_s=600, now=100.0)
    sql(store, "UPDATE ctx_objects SET body=? WHERE sha256=?", b"tampered-bytes", entry.sha256)
    with pytest.raises(HandoffCodecError) as exc:
        store.resolve_chunk(entry.sha256, recipient="r1", now=105.0)
    assert exc.value.code == "hash_mismatch"


NOW = 1_900_000_000.0


@pytest.fixture
def store(tmp_path: Path) -> ContextStore:
    return ContextStore(tmp_path / "ctx.db")


def sql(store: ContextStore, text: str, *values) -> list:
    with closing(sqlite3.connect(store.db_path)) as conn, conn:
        return conn.execute(text, values).fetchall()


def code(call, *args, **options) -> str:
    with pytest.raises(HandoffCodecError) as error:
        call(*args, **options)
    return error.value.code


def readers(store: ContextStore, digest: str, now: float, *names: str) -> list[str]:
    """Who of *names* can read the object. The manifest and the bytes always agree."""
    found = []
    for name in names:
        listed = bool(store.manifest([digest], recipient=name, now=now))
        try:
            store.resolve_chunk(digest, recipient=name, now=now)
        except HandoffCodecError as error:
            assert error.code == "not_resolvable" and not listed
        else:
            assert listed
            found.append(name)
    return found


def test_each_writer_has_a_grant_of_its_own(store: ContextStore) -> None:
    a = store.put(
        b"body", writer="A", recipients=["ra"], kind="ka", summary="A", ttl_s=100, now=NOW
    )
    b = store.put(
        b"body", writer="B", recipients=["rb"], kind="kb", summary="B", ttl_s=900, now=NOW
    )
    c = store.put(b"body", writer="C", recipients=["*"], kind="kc", summary="C", ttl_s=10, now=NOW)
    assert a.sha256 == b.sha256 == c.sha256
    digest = a.sha256
    for name, want in (("ra", a), ("rb", b), ("other", c)):
        assert store.manifest([digest], recipient=name, now=NOW + 1) == [want]
    assert readers(store, digest, NOW + 9, "ra", "rb", "x") == ["ra", "rb", "x"]
    assert readers(store, digest, NOW + 10, "ra", "rb", "x") == ["ra", "rb"]
    assert readers(store, digest, NOW + 100, "ra", "rb", "x") == ["rb"]
    store.revoke(digest, writer="B", now=NOW + 20)
    assert readers(store, digest, NOW + 21, "ra", "rb", "x") == ["ra"]
    # A second grant of B does not bring back its old recipients.
    store.put(b"body", writer="B", recipients=["new"], ttl_s=50, now=NOW + 22)
    assert readers(store, digest, NOW + 23, "ra", "rb", "new") == ["ra", "new"]
    assert code(store.revoke, digest, writer="D", now=NOW + 24) == "revoke_not_writer"
    for writer in "ABC":
        store.revoke(digest, writer=writer, now=NOW + 25)
    assert readers(store, digest, NOW + 26, "ra", "rb", "new", "x") == []
    assert store.verify_audit_chain()


def test_a_writer_adds_to_its_own_grant(store: ContextStore) -> None:
    store.put(b"body", writer="A", recipients=["r1"], kind="log", summary="old", ttl_s=100, now=NOW)
    again = store.put(b"body", writer="A", recipients=["r2"], kind="test", ttl_s=5, now=NOW + 50)
    assert readers(store, again.sha256, NOW + 99, "r1", "r2") == ["r1", "r2"]
    assert readers(store, again.sha256, NOW + 100, "r1", "r2") == []
    assert store.manifest([again.sha256], recipient="r1", now=NOW + 60) == [again]
    # After the end, the old recipients do not come back.
    store.put(b"body", writer="A", recipients=["r3"], ttl_s=100, now=NOW + 200)
    assert readers(store, again.sha256, NOW + 201, "r1", "r2", "r3") == ["r3"]


def test_the_bytes_go_with_the_last_grant(tmp_path: Path) -> None:
    store = ContextStore(tmp_path / "ctx.db")
    secret = b"SECRET-" * 9000
    now = time.time()

    def kept() -> bool:
        return any(b"SECRET-SECRET" in file.read_bytes() for file in tmp_path.iterdir())

    digest = store.put(secret, writer="A", recipients=["r"], now=now).sha256
    store.put(secret, writer="B", recipients=["r"], now=now)
    store.revoke(digest, writer="A")
    assert kept() and store.resolve_chunk(digest, recipient="r", max_bytes=10**6) == secret
    store.revoke(digest, writer="B")
    assert not kept()
    assert code(store.resolve_chunk, digest, recipient="r") == "not_resolvable"
    store.revoke(digest, writer="B")  # Again, without an error.

    # A new grant brings them back. The next change after its end removes them.
    store.put(secret, writer="C", recipients=["r"], ttl_s=0.2)
    assert kept()
    time.sleep(0.25)
    store.put(b"other", writer="D", recipients=["r"])
    assert not kept()
    assert sql(store, "SELECT COUNT(*), SUM(LENGTH(body)) FROM ctx_objects") == [(2, 5)]


def test_a_new_grant_repairs_damaged_bytes(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"]).sha256
    for change in ("body=x'00'", "body='body'", "bytes_len=7"):
        sql(store, f"UPDATE ctx_objects SET {change}")
        store.put(b"body", writer="B", recipients=["x"])
        assert store.resolve_chunk(digest, recipient="r") == b"body", change


def test_a_question_about_a_later_time_removes_nothing(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"], ttl_s=60).sha256
    store.put(b"body", writer="B", recipients=["r"], ttl_s=60)
    later = time.time() + 3600
    assert code(store.resolve_chunk, digest, recipient="r", now=later) == "not_resolvable"
    store.revoke(digest, writer="B", now=later)
    assert store.resolve_chunk(digest, recipient="r") == b"body"


def test_a_refusal_is_in_the_audit(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"], ttl_s=100, now=NOW).sha256
    missing = "0" * 64
    for _ in range(3):
        assert code(store.resolve_chunk, missing, recipient="r", now=NOW) == "not_resolvable"
        assert code(store.resolve_chunk, digest, recipient="x", now=NOW) == "not_resolvable"
        assert code(store.resolve_chunk, digest, recipient="r", max_bytes=3, now=NOW) == (
            "exceeds_max_bytes"
        )
        assert code(store.revoke, digest, writer="x", now=NOW) == "revoke_not_writer"
        assert code(store.revoke, missing, writer="x", now=NOW) == "not_resolvable"
    sql(store, "UPDATE ctx_objects SET body=x'00'")
    assert code(store.resolve_chunk, digest, recipient="r", now=NOW) == "hash_mismatch"
    assert code(store.resolve_chunk, digest, recipient="x", now=NOW + 3600) == "not_resolvable"
    assert sql(store, "SELECT action, actor, sha256, outcome FROM ctx_audit ORDER BY seq") == [
        ("put", "A", digest, "ok"),
        ("resolve", "r", missing, "not_resolvable"),
        ("resolve", "x", digest, "not_resolvable"),
        ("resolve", "r", digest, "exceeds_max_bytes"),
        ("revoke", "x", digest, "revoke_not_writer"),
        ("revoke", "x", missing, "not_resolvable"),
        ("resolve", "r", digest, "hash_mismatch"),
        ("resolve", "x", digest, "not_resolvable"),
    ]
    assert store.verify_audit_chain()
    for change in ("outcome='ok'", "at='x'", "at=9e999", "prev_sha256=''"):
        sql(store, "CREATE TABLE IF NOT EXISTS keep AS SELECT * FROM ctx_audit")
        sql(store, f"UPDATE ctx_audit SET {change} WHERE seq=3")
        assert not store.verify_audit_chain(), change
        sql(store, "DELETE FROM ctx_audit")
        sql(store, "INSERT INTO ctx_audit SELECT * FROM keep")
        assert store.verify_audit_chain()


ODD_NUMBERS = [True, False, None, "5", float("nan"), float("inf"), -float("inf"), -1, 10**400]
ODD_NUMBERS += [-(10**400), Decimal(5), [], 1j]


@pytest.mark.parametrize("value", ODD_NUMBERS, ids=lambda value: str(value)[:9])
def test_odd_numbers_are_refused(store: ContextStore, value) -> None:
    digest = store.put(b"", writer="A", recipients=["*"]).sha256
    put = {"writer": "A", "recipients": ["r"]}
    assert code(store.put, b"new", **put, ttl_s=value) == "invalid_ttl"
    assert code(store.put, b"new", **put, max_object_bytes=value) == "invalid_limit"
    assert code(store.resolve_chunk, digest, recipient="r", max_bytes=value) == "invalid_limit"
    assert code(store.resolve_range, digest, recipient="r", offset=value) == "invalid_range"
    assert code(store.resolve_range, digest, recipient="r", length=value) == "invalid_range"
    if value is not None:  # The present time.
        assert code(store.put, b"new", **put, now=value) == "invalid_time"
        assert code(store.revoke, digest, writer="A", now=value) == "invalid_time"
        assert code(store.manifest, [digest], recipient="r", now=value) == "invalid_time"
        assert code(store.resolve_chunk, digest, recipient="r", now=value) == "invalid_time"
        assert code(store.resolve_range, digest, recipient="r", now=value) == "invalid_time"
    assert sql(store, "SELECT COUNT(*) FROM ctx_objects") == [(1,)]
    assert sql(store, "SELECT COUNT(*) FROM ctx_audit") == [(1,)]


@pytest.mark.parametrize("ttl", [0.5, 7, Fraction(1, 2), 1e300, 10**15])
def test_each_positive_lifetime_works(store: ContextStore, ttl) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"], ttl_s=ttl, now=NOW).sha256
    assert readers(store, digest, NOW + 0.4, "r") == ["r"]
    ((end,),) = sql(store, "SELECT expires_at FROM ctx_objects")
    assert readers(store, digest, end, "r") == []


def test_odd_names_are_refused(store: ContextStore) -> None:
    def put(**options) -> str:
        return code(store.put, b"x", **{"writer": "A", "recipients": ["r"], **options})

    for names in ("abc", b"abc", {"a": 1}, 5, None, ["a", " "], ["a", 5], [None], ["\ud800"]):
        assert put(recipients=names) == "invalid_recipients", names
    for names in ([], (), set(), iter(())):
        assert put(recipients=names) == "missing_recipients"
    for name in ("", " ", None, 5, "\ud800", b"a"):
        assert put(writer=name) == "invalid_writer"
        assert code(store.manifest, [], recipient=name) == "invalid_recipient"
        assert code(store.resolve_chunk, "0" * 64, recipient=name) == "invalid_recipient"
    for option in ("kind", "summary"):
        for text in ("\ud800", None, 5):
            assert put(**{option: text}) == "invalid_text"
    assert sql(store, "SELECT COUNT(*) FROM ctx_objects") == [(0,)]
    digest = store.put(b"x", writer="é", recipients=(n for n in (" r ", "*", "r")), kind="").sha256
    assert sql(store, "SELECT writer, recipients_json FROM ctx_objects") == [("é", '["*", "r"]')]
    for odd in ("", digest.upper(), digest + "\n", "\ud800", 5, None, [], digest[:-1]):
        assert store.manifest([odd], recipient="r") == []
        assert code(store.resolve_chunk, odd, recipient="r") == "not_resolvable"
        assert code(store.revoke, odd, writer="é") == "not_resolvable"
    assert sql(store, "SELECT COUNT(*) FROM ctx_audit") == [(1,)]


def legacy_row(store: ContextStore, body: bytes, recipients_json, **columns) -> str:
    import hashlib

    digest = hashlib.sha256(body).hexdigest()
    row = {"writer": "A", "kind": "k", "summary": "s", "created_at": NOW, "expires_at": NOW + 100}
    row |= {"recipients_json": recipients_json, "bytes_len": len(body), "body": body, **columns}
    names, marks = ", ".join(row), ", ".join("?" * len(row))
    sql(
        store,
        f"INSERT INTO ctx_objects (sha256, {names}) VALUES (?, {marks})",
        digest,
        *row.values(),
    )
    return digest


def test_rows_of_an_older_version(store: ContextStore) -> None:
    digest = legacy_row(store, b"old", '["r1", "r2"]')
    gone = legacy_row(store, b"gone", '["r1"]', revoked_at=NOW)
    assert readers(store, digest, NOW + 1, "r1", "r2", "x") == ["r1", "r2"]
    assert readers(store, gone, NOW + 1, "r1") == []
    store.put(b"old", writer="B", recipients=["rb"], ttl_s=10, now=NOW)
    # An older version reads the columns and the names, and it refuses the others.
    ((writer, names, end),) = sql(
        store, "SELECT writer, recipients_json, expires_at FROM ctx_objects WHERE sha256=?", digest
    )
    assert (writer, end) == ("A", NOW + 100)
    assert json.loads(names)[:2] == ["r1", "r2"] and "rb" not in json.loads(names)
    store.put(b"gone", writer="A", recipients=["r2"], ttl_s=10, now=NOW)
    assert readers(store, gone, NOW + 1, "r1", "r2") == ["r2"]


@pytest.mark.parametrize(
    "grants",
    ["", "{", "null", "5", '"r"', '{"r": 1}', "[" * 100_000, '[5, null, ["r"]]', b"\xff", 5]
    + [json.dumps([{"writer": "B", "recipients": "r", "expires_at": NOW + 9}])]
    + [
        json.dumps([{**json.loads(GRANT), key: value}])
        for GRANT in ['{"writer":"B","recipients":["r"],"kind":"","summary":"","created_at":0,']
        for GRANT in [GRANT + f'"expires_at":{NOW + 99},"revoked_at":null}}']
        for key, value in (
            ("recipients", "r"),
            ("recipients", [["r"]]),
            ("expires_at", "9"),
            ("expires_at", float("inf")),
            ("expires_at", True),
            ("revoked_at", "no"),
            ("writer", None),
            ("more", 1),
        )
    ],
    ids=lambda value: str(value)[:40].replace("\x00", ""),
)
def test_a_damaged_list_gives_nobody_access(store: ContextStore, grants) -> None:
    digest = legacy_row(store, b"old", grants)
    assert readers(store, digest, NOW + 1, "r", "5", '"', "[") == []
    store.put(b"old", writer="B", recipients=["new"], now=NOW)
    assert readers(store, digest, NOW + 1, "r", "new") == ["new"]


def test_old_grants_do_not_pile_up(store: ContextStore) -> None:
    past = 1_700_000_000.0
    for number in range(60):
        digest = store.put(
            b"body", writer=f"w{number}", recipients=["r"], ttl_s=1, now=past + number * 2
        ).sha256
    ((names,),) = sql(store, "SELECT recipients_json FROM ctx_objects")
    assert len(json.loads(names)) < 20
    assert readers(store, digest, past + 118.5, "r") == ["r"]
    store.revoke(digest, writer="w55", now=past + 119)
    assert code(store.revoke, digest, writer="w1", now=past + 119) == "revoke_not_writer"


def test_a_put_with_a_later_time_drops_no_valid_grant(store: ContextStore) -> None:
    now = time.time()
    for number in range(30):
        store.put(b"body", writer=f"w{number}", recipients=[f"r{number}"], ttl_s=600, now=now)
    digest = store.put(b"body", writer="late", recipients=["late"], now=now + 3600).sha256
    names = [f"r{number}" for number in range(30)]
    assert readers(store, digest, now + 1, *names) == names


def test_expired_bytes_and_an_older_version(store: ContextStore) -> None:
    """``put`` of an older version renews an expired object, but does not store its bytes.

    It refuses an object with ``revoked_at``, so it cannot say "ok" for lost bytes.
    """
    now = time.time()
    old = store.put(b"old", writer="A", recipients=["r"], ttl_s=1, now=now - 10).sha256
    store.put(b"other", writer="A", recipients=["r"])
    ((body, revoked),) = sql(store, "SELECT body, revoked_at FROM ctx_objects WHERE sha256=?", old)
    assert body == b"" and revoked == pytest.approx(now - 9)
    assert readers(store, old, now - 9.5, "r") == []  # Also if the clock goes back.
    assert store.manifest([old], recipient="r", now=now - 9.5) == []
    store.put(b"old", writer="A", recipients=["new"])
    assert readers(store, old, time.time(), "r", "new") == ["new"]


def test_an_older_version_revoked_an_object(store: ContextStore) -> None:
    """It kept the bytes. The next call here removes them."""
    now = time.time()
    digest = legacy_row(store, b"old", '["r"]', expires_at=now + 9e6, revoked_at=now - 1)
    shared = legacy_row(store, b"shared", '["r"]', expires_at=now + 9e6)
    store.put(b"shared", writer="B", recipients=["rb"])
    sql(store, "UPDATE ctx_objects SET revoked_at=? WHERE sha256=?", now, shared)
    store.put(b"next", writer="A", recipients=["r"])
    assert sql(store, "SELECT body FROM ctx_objects WHERE sha256=?", digest) == [(b"",)]
    assert readers(store, shared, time.time(), "r", "rb") == ["rb"]


def test_an_older_version_permitted_no_end(store: ContextStore) -> None:
    digest = legacy_row(store, b"old", '["r"]', expires_at=float("inf"))
    assert readers(store, digest, NOW + 1e9, "r") == ["r"]
    store.put(b"old", writer="B", recipients=["rb"], now=NOW)
    assert readers(store, digest, NOW + 1, "r", "rb") == ["r", "rb"]
    store.revoke(digest, writer="A", now=NOW + 2)
    assert readers(store, digest, NOW + 3, "r", "rb") == ["rb"]


def test_a_call_removes_only_a_few_expired_objects(store: ContextStore, monkeypatch) -> None:
    """The first call on an old store must not take long or fill the disk."""
    for number in range(70):
        legacy_row(store, b"old %d" % number, '["r"]', expires_at=NOW - 1e9)
    digest = store.put(b"new", writer="A", recipients=["r"]).sha256
    left = "SELECT COUNT(*) FROM ctx_objects WHERE LENGTH(body) > 0"
    assert sql(store, left) == [(39,)]
    with monkeypatch.context() as patch:  # A fault there does not stop the call.

        def full(*_):
            raise sqlite3.OperationalError("database or disk is full")

        patch.setattr(store, "_remove", full)
        assert store.resolve_chunk(digest, recipient="r") == b"new"
        assert sql(store, left) == [(39,)]
    store.resolve_chunk(digest, recipient="r")
    assert sql(store, left) == [(7,)]
    store.put(b"more", writer="A", recipients=["r"])
    store.revoke(digest, writer="A")
    assert sql(store, left) == [(1,)]


def test_a_store_of_an_older_version_that_nobody_can_change(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"]).sha256
    sql(store, "DROP INDEX ctx_objects_stored")
    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        assert ContextStore(store.db_path).manifest([digest], recipient="r")
        assert time.monotonic() - start < 10
    store.db_path.chmod(0o444)
    try:
        again = ContextStore(store.db_path)
        assert again.manifest([digest], recipient="r") and again.verify_audit_chain()
    finally:
        # On Linux, SQLite gave its own files beside the store the same mode and left them.
        for path in store.db_path.parent.glob(f"{store.db_path.name}*"):
            path.chmod(0o644)
    assert store.resolve_chunk(digest, recipient="r") == b"body"


def test_a_locked_store_with_expired_bytes_waits_only_once(store: ContextStore, monkeypatch):
    digest = store.put(b"body", writer="A", recipients=["r"]).sha256
    legacy_row(store, b"old", '["r"]', expires_at=NOW - 1e9)
    original = sqlite3.connect
    with closing(original(store.db_path, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        monkeypatch.setattr(
            "tokenpak.context.store.sqlite3.connect",
            lambda *args, **options: original(*args, **{**options, "timeout": 2}),
        )
        start = time.monotonic()
        assert code(store.resolve_chunk, digest, recipient="r") == "store_unavailable"
        assert 1.5 < time.monotonic() - start < 3.5
        conn.execute("ROLLBACK")
    assert store.resolve_chunk(digest, recipient="r") == b"body"
    assert sql(store, "SELECT COUNT(*) FROM ctx_objects WHERE LENGTH(body) > 0") == [(1,)]


def test_bytes_go_at_the_end_of_the_last_valid_grant(store: ContextStore) -> None:
    """Also after a revocation with a time that is still to come."""
    now = time.time()
    digest = store.put(b"body", writer="A", recipients=["r"], now=now).sha256
    store.put(b"body", writer="B", recipients=["rb"], ttl_s=0.5, now=now)
    store.revoke(digest, writer="A", now=now + 60)
    time.sleep(0.6)
    store.put(b"next", writer="A", recipients=["r"])
    assert sql(store, "SELECT body FROM ctx_objects WHERE sha256=?", digest) == [(b"",)]


def test_an_older_version_revoked_an_object_for_a_name_with_a_brace(store: ContextStore) -> None:
    now = time.time()
    names = json.dumps(["t{1}", '{"writer"', "x{", "writer"])
    digest = legacy_row(store, b"old", names, expires_at=now + 9e6, revoked_at=now)
    store.put(b"next", writer="A", recipients=["r"])
    assert sql(store, "SELECT body FROM ctx_objects WHERE sha256=?", digest) == [(b"",)]


def test_revoked_bytes_leave_a_file_that_is_open(store: ContextStore) -> None:
    digest = store.put(b"SECRET-" * 9000, writer="A", recipients=["r"]).sha256
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT COUNT(body) FROM ctx_objects").fetchone() == (1,)
        assert b"SECRET-SECRET" in store.db_path.read_bytes()
        store.revoke(digest, writer="A")
        for path in store.db_path.parent.iterdir():
            assert b"SECRET-SECRET" not in path.read_bytes(), path.name


def files_with(store: ContextStore, word: bytes) -> list[str]:
    return [p.name for p in store.db_path.parent.iterdir() if word in p.read_bytes()]


SUMMARY = "private words of one summary " * 6


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("end", ["withdrawn", "expired"])
def test_the_summary_goes_with_the_bytes(store: ContextStore, scoped: bool, end: str) -> None:
    now = time.time()
    options = {"grant_id": "g1"} if scoped else {}
    lifetime = {"ttl_s": 60, "now": now - 120} if end == "expired" else {}
    digest = store.put(
        b"body", writer="A", recipients=["r"], summary=SUMMARY, **options, **lifetime
    ).sha256
    if scoped and end == "withdrawn":
        store.claim_grant(digest, parent_grant_id="g1", recipient="r", claim_recipient="c")
    # The first connection stays open, so nothing but the store itself empties the log.
    with closing(sqlite3.connect(store.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ctx_audit").fetchone()[0]
        assert files_with(store, b"private words")
        if end == "expired":
            store.put(b"next", writer="B", recipients=["r"])
        elif scoped:
            assert store.revoke_grant("g1", writer="A") == 1
        else:
            store.revoke(digest, writer="A")
        assert files_with(store, b"private words") == []
    # What was withdrawn and when stays known.
    table, key = ("ctx_scoped_grants", "digest") if scoped else ("ctx_objects", "sha256")
    rows = sql(
        store, f"SELECT writer, summary, revoked_at, expires_at FROM {table} WHERE {key}=?", digest
    )
    assert len(rows) == (2 if scoped and end == "withdrawn" else 1)
    for writer, summary, revoked, expires in rows:
        assert (writer, summary) == ("A", "")
        assert (revoked or 0) >= now if end == "withdrawn" else expires < now
    assert store.verify_audit_chain()
    if not scoped:
        store.put(b"body", writer="A", recipients=["r"], summary="again")
        assert store.manifest([digest], recipient="r")[0].summary == "again"


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("call", ["read", "write", "withdraw", "open", "process"])
def test_a_reader_only_delays_the_removal(store: ContextStore, scoped: bool, call: str) -> None:
    options = {"grant_id": "g1"} if scoped else {}
    digest = store.put(b"body", writer="A", recipients=["r"], summary=SUMMARY, **options).sha256
    other = store.put(b"other", writer="A", recipients=["r"]).sha256
    table = "ctx_scoped_grants" if scoped else "ctx_objects"
    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        assert reader.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] > 0
        started = time.monotonic()
        if scoped:
            assert store.revoke_grant("g1", writer="A") == 1
        else:
            store.revoke(digest, writer="A")
        assert time.monotonic() - started < 10  # It does not wait for the reader.
        assert store.manifest([other], recipient="r")  # Nor does a call in the meantime.
        assert files_with(store, b"private words") == ["ctx.db"]
        reader.execute("COMMIT")  # The connection stays open, so only a next call can do it.
        if call == "read":
            assert store.manifest([other], recipient="r")
        elif call == "write":
            store.put(b"next", writer="B", recipients=["r"])
        elif call == "withdraw":
            store.revoke(other, writer="A")
        elif call == "open":
            ContextStore(store.db_path)
        else:
            code = (
                "import sys; from tokenpak.context.store import ContextStore as C; C(sys.argv[1])"
            )
            env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
            command = [sys.executable, "-c", code, str(store.db_path)]
            subprocess.run(command, check=True, env=env, timeout=60)
        assert files_with(store, b"private words") == []
    assert store.verify_audit_chain()


def test_the_summary_of_another_writer_stays(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["ra"], summary="private words").sha256
    store.put(b"body", writer="B", recipients=["rb"], summary="words of B")
    store.put(b"body", writer="C", recipients=["rc"], summary="words of C", ttl_s=0.2)
    store.revoke(digest, writer="A")
    assert files_with(store, b"private words") == []
    assert store.manifest([digest], recipient="rb")[0].summary == "words of B"
    time.sleep(0.25)
    store.revoke(digest, writer="B")  # Now nobody can read it: also the words of C go.
    assert files_with(store, b"words of") == []
    store.revoke(digest, writer="C")


def test_the_summaries_that_an_older_version_left_go(store: ContextStore) -> None:
    now = time.time()
    other = {"writer": "B", "recipients": ["rb"], "kind": "k", "summary": "private words B"}
    other |= {"created_at": NOW, "expires_at": now - 9, "revoked_at": None}
    names = json.dumps(["r", other])
    for body, more in (
        (b"withdrawn", {"recipients_json": '["r"]', "revoked_at": now, "expires_at": now + 9e6}),
        (b"expired", {"recipients_json": '["r"]', "expires_at": now - 9}),
        (b"expired for two", {"recipients_json": names, "expires_at": now - 9}),
    ):
        digest = legacy_row(store, body, **more, summary="private words A")
        sql(store, "UPDATE ctx_objects SET body=x'' WHERE sha256=?", digest)
    kept = legacy_row(store, b"valid", '["r"]', expires_at=now + 9e6, summary="valid words")
    store.put(b"scoped", writer="A", recipients=["r"], summary="private words C", grant_id="g")
    sql(store, "UPDATE ctx_scoped_grants SET revoked_at=?", now)
    store.put(b"next", writer="A", recipients=["r"])
    assert files_with(store, b"private words") == []
    assert store.manifest([kept], recipient="r")[0].summary == "valid words"
    assert sql(store, "SELECT COUNT(*) FROM ctx_objects") == [(5,)]


@pytest.mark.parametrize("body", [b"", b"body"], ids=["no bytes", "bytes"])
def test_the_summary_of_each_writer_goes_at_the_end(store: ContextStore, body: bytes) -> None:
    past = time.time() - 100
    digest = store.put(
        body, writer="A", recipients=["ra"], summary="private words", ttl_s=60, now=past
    ).sha256
    store.put(body, writer="B", recipients=["rb"], ttl_s=90, now=past)
    # The columns have the grant of B, which lasts longer and has no summary.
    row = "SELECT writer, summary, recipients_json FROM ctx_objects WHERE sha256=?"
    ((writer, summary, names),) = sql(store, row, digest)
    assert (writer, summary, "private words" in names) == ("B", "", True)
    store.put(b"next", writer="C", recipients=["r"])
    assert files_with(store, b"private words") == []
    ((writer, _, names),) = sql(store, row, digest)
    assert (writer, json.loads(names)[1]["writer"]) == ("B", "A")  # Who wrote stays known.


@pytest.mark.parametrize(
    "names",
    [
        '[{"summary": "private words"}, "\\\\"summary\\\\": \\\\"x"]',
        '["r", {"more": {"summary": "private words"}}]',
        '{"summary": "private words"}',
        '["r", {"summary": "private words"',
    ],
    ids=["names", "inside", "no list", "cut"],
)
def test_an_ended_row_is_cleaned_once(store: ContextStore, monkeypatch, names: str) -> None:
    """A row that is found again and again would keep the next ones from their turn."""
    for number in range(40):
        digest = legacy_row(store, b"%d" % number, names, summary="", expires_at=NOW - 1e9)
        sql(store, "UPDATE ctx_objects SET body=x'' WHERE sha256=?", digest)
    left = "SELECT COUNT(*) FROM ctx_objects WHERE recipients_json LIKE '%private words%'"
    for number in (8, 0):  # A call takes 32 of them.
        store.put(b"next", writer="A", recipients=["r"])
        assert sql(store, left) == [(number,)]
    monkeypatch.setattr(store, "_remove", lambda *_: pytest.fail("found again"))
    store.put(b"more", writer="A", recipients=["r"])


def test_the_audit_with_a_negative_zero(store: ContextStore) -> None:
    store.put(b"body", writer="A", recipients=["r"], now=-0.0)
    assert store.verify_audit_chain()


def test_a_grant_that_lost_its_manifest_ends_only_for_its_writer(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"], grant_id="g1").sha256
    sql(store, "DELETE FROM ctx_manifests")  # A damaged store. The grant still has its writer.
    ended = "SELECT revoked_at FROM ctx_scoped_grants WHERE revoked_at IS NOT NULL"
    for digests in (None, [digest]):
        with pytest.raises(HandoffCodecError, match="does not own the grant") as refused:
            store.revoke_grant("g1", writer="B", digests=digests, now=NOW)
        assert refused.value.code == "revoke_not_writer" and sql(store, ended) == []
    assert store.revoke_grant("g1", writer="A", digests=[digest], now=NOW) == 1
    assert sql(store, ended) == [(NOW,)]


def test_a_folder_that_is_a_file(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("")
    assert code(ContextStore, tmp_path / "file" / "ctx.db") == "store_unavailable"


def test_a_damaged_size(store: ContextStore) -> None:
    digest = legacy_row(store, b"old", '["r"]', bytes_len="abc")
    assert code(store.resolve_chunk, digest, recipient="r", now=NOW) == "hash_mismatch"
    assert code(store.resolve_chunk, digest, recipient="r", now=NOW, max_bytes=1) == (
        "exceeds_max_bytes"
    )
    assert [entry.bytes_len for entry in store.manifest([digest], recipient="r", now=NOW)] == [0]


def test_a_grant_that_ends_while_the_call_waits(store: ContextStore) -> None:
    digest = store.put(b"body", writer="A", recipients=["r"], ttl_s=0.6).sha256
    with closing(sqlite3.connect(store.db_path, isolation_level=None)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with ThreadPoolExecutor(1) as pool:
            answer = pool.submit(code, store.resolve_chunk, digest, recipient="r")
            time.sleep(1)
            conn.execute("ROLLBACK")
            assert answer.result(timeout=30) == "not_resolvable"


def test_a_store_that_is_locked_or_damaged(tmp_path: Path, monkeypatch) -> None:
    original = sqlite3.connect
    monkeypatch.setattr(
        "tokenpak.context.store.sqlite3.connect",
        lambda *args, **options: original(*args, **{**options, "timeout": 0.05}),
    )
    store = ContextStore(tmp_path / "ctx.db")
    digest = store.put(b"body", writer="A", recipients=["r"]).sha256
    with closing(original(store.db_path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert code(store.put, b"new", writer="A", recipients=["r"]) == "store_unavailable"
        assert code(store.resolve_chunk, digest, recipient="r") == "store_unavailable"
        assert code(store.resolve_chunk, digest, recipient="x") == "store_unavailable"
        assert code(store.revoke, digest, writer="A") == "store_unavailable"
        assert len(store.manifest([digest], recipient="r")) == 1  # A reader does not wait.
    assert store.resolve_chunk(digest, recipient="r") == b"body"
    store.close()
    with closing(original(store.db_path)) as other, other:  # The entry cannot be written.
        other.execute(
            "CREATE TRIGGER t BEFORE INSERT ON ctx_audit BEGIN SELECT RAISE(ABORT, 'no'); END"
        )
    assert code(store.put, b"new", writer="A", recipients=["r"]) == "store_unavailable"
    assert code(store.revoke, digest, writer="A") == "store_unavailable"
    assert code(store.resolve_chunk, digest, recipient="r") == "store_unavailable"
    assert sql(store, "SELECT COUNT(*), MAX(revoked_at) FROM ctx_objects") == [(1, None)]
    # No connection is open, so Windows can remove the file after each error.
    store.db_path.unlink()
    assert list(tmp_path.iterdir()) == []
    store.db_path.write_bytes(b"not a database at all" * 100)
    assert code(ContextStore, store.db_path) == "store_unavailable"
    assert code(store.resolve_chunk, digest, recipient="r") == "store_unavailable"
    store.db_path.unlink()


def test_cache_stable_prompt_preserves_identical_prefix() -> None:
    shared = "SHARED POLICY AND SCHEMA LEGEND\n" * 20
    p1 = build_cache_stable_prompt(shared, [{"label": "item_1", "content": "delta A"}])
    p2 = build_cache_stable_prompt(shared, [{"label": "item_1", "content": "delta B"}])
    assert p1["prefix_sha256"] == p2["prefix_sha256"]
    assert p1["prompt_sha256"] != p2["prompt_sha256"]
    assert p1["cacheable_share"] > 0.8
