# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home migrate`` with two context stores (``ctx_store.db``)."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.cli.commands import home_migrate
from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ContextStore

NOW = 1_900_000_000.0
NAME = "ctx_store.db"


@pytest.fixture
def homes(tmp_path: Path) -> tuple[Path, Path]:
    legacy, canonical = tmp_path / ".tokenpak", tmp_path / ".tpk"
    legacy.mkdir()
    canonical.mkdir()
    return legacy, canonical


def put(home: Path, body: bytes, *recipients: str, writer: str = "A") -> str:
    store = ContextStore(home / NAME)
    return store.put(body, writer=writer, recipients=recipients, ttl_s=100, now=NOW).sha256


def readable(home: Path, digest: str, recipient: str) -> bool:
    store = ContextStore(home / NAME)
    assert store.verify_audit_chain()
    return bool(store.manifest([digest], recipient=recipient, now=NOW + 1))


def sql(home: Path, text: str, values: Sequence[str] = ()) -> list:
    with closing(sqlite3.connect(home / NAME)) as conn, conn:
        return conn.execute(text, values).fetchall()


def contents(homes: tuple[Path, Path]) -> dict[Path, bytes]:
    return {f: f.read_bytes() for home in homes for f in home.rglob("*") if f.is_file()}


def migrate(homes: tuple[Path, Path]) -> tuple[str, str]:
    """The action and its detail. A preview says the same and changes nothing."""
    legacy, canonical = homes
    files = contents(homes)
    ((preview,), _) = home_migrate.build(legacy, canonical, apply=False)
    assert contents(homes) == files
    ((item,), _) = home_migrate.build(legacy, canonical, apply=True)
    assert (item.action, item.detail, item.rows) == (preview.action, preview.detail, preview.rows)
    assert (legacy / NAME).read_bytes() == files[legacy / NAME]
    return item.action, item.detail


def test_a_store_without_a_counterpart_is_copied(homes) -> None:
    legacy, canonical = homes
    digest = put(legacy, b"one", "r")
    assert migrate(homes) == ("COPY", "2 rows")
    assert readable(canonical, digest, "r")
    assert migrate(homes)[0] == "SKIP-identical"
    # Later use of the new home changes nothing for a second migration.
    put(canonical, b"two", "r")
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert readable(canonical, digest, "r")


def test_an_empty_store_is_filled(homes) -> None:
    legacy, canonical = homes
    digest = put(legacy, b"one", "r")
    ContextStore(canonical / NAME)
    assert migrate(homes) == ("MERGE", "2 new rows")
    assert readable(canonical, digest, "r")
    assert migrate(homes)[0] == "SKIP-identical"


def test_an_empty_legacy_store_changes_nothing(homes) -> None:
    legacy, canonical = homes
    digest = put(canonical, b"one", "r")
    ContextStore(legacy / NAME)
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert readable(canonical, digest, "r")


def test_a_store_that_goes_on_is_taken_as_a_whole(homes) -> None:
    """A revocation and a new recipient are changes of a row that both stores have."""
    legacy, canonical = homes
    revoked, shared = put(legacy, b"revoked", "r"), put(legacy, b"shared", "r")
    shutil.copy(legacy / NAME, canonical / NAME)
    ContextStore(legacy / NAME).revoke(revoked, writer="A", now=NOW)
    put(legacy, b"shared", "new", writer="B")
    third = put(legacy, b"third", "r")
    assert migrate(homes) == ("MERGE", "4 new rows")
    assert not readable(canonical, revoked, "r")
    assert readable(canonical, shared, "r") and readable(canonical, shared, "new")
    assert readable(canonical, third, "r")
    (backup,) = canonical.glob(f"backups/*/{NAME}")
    with closing(sqlite3.connect(backup)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM ctx_objects").fetchone() == (2,)
    put(canonical, b"fourth", "r")
    assert readable(canonical, third, "r")


@pytest.mark.parametrize("common", [False, True])
def test_two_histories_are_not_mixed(homes, common: bool) -> None:
    legacy, canonical = homes
    if common:
        put(legacy, b"common", "r")
        shutil.copy(legacy / NAME, canonical / NAME)
    one = put(legacy, b"same", "of-legacy", writer="L")
    put(canonical, b"same", "of-canonical", writer="C")
    before = (canonical / NAME).read_bytes()
    for _ in range(2):
        action, detail = migrate(homes)
        assert action == "CONFLICT"
        assert "both have entries of their own" in detail and f"{NAME}.legacy" in detail
        assert (canonical / NAME).read_bytes() == before
    assert readable(canonical, one, "of-canonical") and not readable(canonical, one, "of-legacy")
    side = ContextStore(canonical / f"{NAME}.legacy")
    assert side.verify_audit_chain()
    assert side.resolve_chunk(one, recipient="of-legacy", now=NOW + 1) == b"same"
    with pytest.raises(HandoffCodecError):
        side.resolve_chunk(one, recipient="of-canonical", now=NOW + 1)


@pytest.mark.parametrize("which", ["legacy", "canonical"])
def test_a_broken_audit_chain(homes, which: str) -> None:
    for home in homes:
        put(home, b"one", "r")
        put(home, home.name.encode(), "r")
    broken = homes[which == "canonical"]
    sql(broken, "UPDATE ctx_audit SET actor='x' WHERE seq=1")
    action, detail = migrate(homes)
    assert action == "CONFLICT" and f"the {which} audit chain is broken" in detail
    assert (homes[1] / f"{NAME}.legacy").is_file()


def test_the_same_broken_store_twice(homes) -> None:
    """Parallel writers of older versions could break the chain. The copy is complete."""
    legacy, canonical = homes
    digest = put(legacy, b"one", "r")
    sql(legacy, "UPDATE ctx_audit SET prev_sha256='x'")
    assert migrate(homes)[0] == "COPY"
    assert migrate(homes)[0] == "SKIP-identical"
    store = ContextStore(canonical / NAME)
    assert store.resolve_chunk(digest, recipient="r", now=NOW + 1) == b"one"


@pytest.mark.parametrize("which", ["legacy", "canonical"])
@pytest.mark.parametrize("other_is_empty", [False, True])
def test_objects_without_a_history(homes, which: str, other_is_empty: bool) -> None:
    without, other = homes if which == "legacy" else homes[::-1]
    put(without, b"one", "r")
    sql(without, "DELETE FROM ctx_audit")
    ContextStore(other / NAME) if other_is_empty else put(other, b"two", "r")
    action, detail = migrate(homes)
    if which == "canonical" and other_is_empty:
        assert action == "SKIP-identical"
    else:
        assert action == "CONFLICT" and f"the {which} audit chain is empty" in detail
    assert sql(without, "SELECT COUNT(*) FROM ctx_objects") == [(1,)]


def refuse(home: Path, count: int = 1) -> None:
    for number in range(count):
        with pytest.raises(HandoffCodecError):
            ContextStore(home / NAME).resolve_chunk("a" * 64, recipient=f"r{number}", now=NOW)


def test_a_store_with_only_refusals_is_empty(homes) -> None:
    legacy, canonical = homes
    digest = put(legacy, b"one", "r")
    refuse(canonical, 3)
    assert migrate(homes) == ("MERGE", "1 new row")
    assert readable(canonical, digest, "r")
    assert migrate(homes)[0] == "SKIP-identical"


def test_a_legacy_store_with_only_refusals(homes) -> None:
    legacy, canonical = homes
    digest = put(canonical, b"one", "r")
    refuse(legacy)
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert readable(canonical, digest, "r")


def test_revoked_bytes_do_not_stay_in_the_new_home(homes) -> None:
    legacy, canonical = homes
    digest = put(legacy, b"secret text " * 2_000, "r")
    shutil.copy(legacy / NAME, canonical / NAME)
    ContextStore(legacy / NAME).revoke(digest, writer="A", now=NOW)
    assert migrate(homes)[0] == "MERGE"
    files = [path for path in canonical.iterdir() if path.name.startswith(NAME)]
    assert files and not any(b"secret text" in path.read_bytes() for path in files)


def test_another_database_with_this_name(homes) -> None:
    legacy, canonical = homes
    put(canonical, b"one", "r")
    sql(legacy, "CREATE TABLE other (a)")
    assert migrate(homes) == ("CONFLICT", "table set differs; nothing copied")


# The tables of the signed handoffs: a manifest, its grants with their claims, and the bytes.

SCOPED = ("ctx_manifests", "ctx_scoped_grants", "ctx_scoped_blobs")
OLD_TABLES = ("ctx_objects", "ctx_audit")


def publish(home: Path, name: str, *bodies: bytes) -> list[str]:
    store = ContextStore(home / NAME)
    entries = store.put_batch_atomic(
        [(body, "artifact", f"summary of {name}") for body in bodies],
        writer="A",
        recipients=["r"],
        ttl_s=100,
        now=NOW,
        grant_id=name,
    )
    return [entry.sha256 for entry in entries]


def claim(home: Path, name: str, digests: list[str], who: str = "r#1") -> None:
    ContextStore(home / NAME).claim_grants_atomic(
        digests, parent_grant_id=name, recipient="r", claim_recipient=who, now=NOW + 1
    )


def revoke(home: Path, name: str, digests: list[str] | None = None) -> None:
    ContextStore(home / NAME).revoke_grant(name, writer="A", digests=digests, now=NOW + 2)


def claimed(home: Path, digest: str, who: str = "r#1") -> bytes | None:
    """What the session *who* reads through its claim."""
    store = ContextStore(home / NAME)
    assert store.verify_audit_chain()
    try:
        return store.resolve_chunk(digest, recipient=who, now=NOW + 3)
    except HandoffCodecError as error:
        assert error.code == "not_resolvable"
        return None


def claimable(home: Path, name: str, digests: list[str]) -> bool:
    try:
        claim(home, name, digests, who="r#new")
    except HandoffCodecError as error:
        assert error.code == "not_resolvable"
        return False
    return True


def table(home: Path, name: str) -> list:
    return sorted(sql(home, f"SELECT * FROM {name}"), key=repr)


def as_before_1_42(homes: tuple[Path, Path]) -> None:
    """What a migration of an older version left: the history, without the scoped tables."""
    legacy, canonical = homes
    with closing(sqlite3.connect(canonical / NAME)) as conn, conn:
        conn.execute("ATTACH DATABASE ? AS _legacy", (str(legacy / NAME),))
        conn.execute("BEGIN")
        for name in OLD_TABLES:
            conn.execute(f"DELETE FROM main.{name}")
            conn.execute(f"INSERT INTO main.{name} SELECT * FROM _legacy.{name}")
    assert table(canonical, "ctx_audit") == table(legacy, "ctx_audit")


def test_a_revoked_handoff_stays_revoked(homes) -> None:
    legacy, canonical = homes
    ended = publish(legacy, "ended", b"ended text " * 1_000, b"shared")
    claim(legacy, "ended", ended)
    assert claimed(legacy, ended[0]) == b"ended text " * 1_000
    shutil.copy(legacy / NAME, canonical / NAME)
    revoke(legacy, "ended")
    valid = publish(legacy, "valid", b"shared", b"new")
    claim(legacy, "valid", valid)
    expected = {name: table(legacy, name) for name in (*SCOPED, *OLD_TABLES)}
    assert migrate(homes)[0] == "MERGE"
    assert {name: table(canonical, name) for name in expected} == expected
    files = [path for path in canonical.iterdir() if path.name.startswith(NAME)]
    assert files and not any(b"ended text" in path.read_bytes() for path in files)
    assert claimed(canonical, ended[0]) is None and not claimable(canonical, "ended", ended)
    assert claimed(canonical, valid[0]) == b"shared" and claimed(canonical, valid[1]) == b"new"
    assert claimable(canonical, "valid", valid)
    assert migrate(homes) == ("SKIP-identical", "0 new rows")


@pytest.mark.parametrize("bodies", [(b"one", b"two"), ()], ids=["texts", "no_text"])
def test_a_store_with_only_handoffs_is_not_empty(homes, bodies: tuple[bytes, ...]) -> None:
    legacy, canonical = homes
    digests = publish(legacy, "g", *bodies)
    ContextStore(canonical / NAME)
    refuse(canonical)
    assert migrate(homes)[0] == "MERGE"
    assert claimable(canonical, "g", digests)
    assert [claimed(canonical, digest, "r#new") for digest in digests] == list(bodies)


def test_an_empty_store_beside_handoffs_changes_nothing(homes) -> None:
    legacy, canonical = homes
    digests = publish(canonical, "g", b"one")
    refuse(legacy)
    before = (canonical / NAME).read_bytes()
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert (canonical / NAME).read_bytes() == before
    assert claimable(canonical, "g", digests)


def test_an_older_store_brings_nothing_back(homes) -> None:
    """The new home knows more: what was revoked there stays revoked and has no bytes."""
    legacy, canonical = homes
    whole, part = publish(legacy, "whole", b"one"), publish(legacy, "part", b"two", b"three")
    claim(legacy, "whole", whole)
    shutil.copy(legacy / NAME, canonical / NAME)
    revoke(canonical, "whole")
    revoke(canonical, "part", part[:1])
    expected = {name: table(canonical, name) for name in (*SCOPED, *OLD_TABLES)}
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert {name: table(canonical, name) for name in expected} == expected
    assert claimed(canonical, whole[0]) is None and not claimable(canonical, "part", part[:1])
    assert claimable(canonical, "part", part[1:])


@pytest.mark.parametrize("goes_on", [False, True])
def test_a_store_that_an_older_version_migrated_is_mended(homes, goes_on: bool) -> None:
    legacy, canonical = homes
    whole, part = publish(legacy, "whole", b"one" * 3_000), publish(legacy, "part", b"two", b"3")
    publish(legacy, "empty")
    claim(legacy, "whole", whole)
    claim(legacy, "part", part)
    shutil.copy(legacy / NAME, canonical / NAME)
    revoke(legacy, "whole")
    revoke(legacy, "part", part[:1])
    revoke(legacy, "empty")
    later = publish(legacy, "later", b"later")
    claim(legacy, "later", later)
    as_before_1_42(homes)
    if goes_on:
        own = publish(canonical, "own", b"own")
        claim(canonical, "whole", whole, who="r#2")
        assert claimed(canonical, whole[0]) == b"one" * 3_000
        assert claimed(canonical, later[0]) is None
    assert migrate(homes)[0] == "MERGE"
    files = [path for path in canonical.iterdir() if path.name.startswith(NAME)]
    for text in (b"one" * 3_000, b"summary of whole"):
        assert files and not any(text in path.read_bytes() for path in files)
    rows = sql(canonical, "SELECT revoked_at, summary FROM ctx_scoped_grants WHERE digest=?", whole)
    assert set(rows) == {(NOW + 2, "")} and len(rows) == (3 if goes_on else 2)
    for who in ("r#1", "r#2"):
        assert claimed(canonical, whole[0], who) is None
    assert claimed(canonical, part[0]) is None and claimed(canonical, part[1]) == b"3"
    assert claimed(canonical, later[0]) == b"later"
    assert not claimable(canonical, "empty", [])
    assert not claimable(canonical, "whole", whole)
    if goes_on:
        assert claimable(canonical, "own", own)
    else:
        for name in SCOPED:
            assert table(canonical, name) == table(legacy, name)
    assert migrate(homes) == ("SKIP-identical", "0 new rows")


def test_bytes_that_ended_in_the_new_home_do_not_return(homes) -> None:
    legacy, canonical = homes
    (digest,) = publish(legacy, "g", b"one")
    shutil.copy(legacy / NAME, canonical / NAME)
    sql(canonical, "DELETE FROM ctx_scoped_blobs")  # As a call after the end of the grant.
    put(canonical, b"two", "r")
    assert migrate(homes) == ("SKIP-identical", "0 new rows")
    assert table(canonical, "ctx_scoped_blobs") == []


@pytest.mark.parametrize("ended", [False, True])
def test_the_bytes_of_an_ended_handoff_do_not_return(homes, monkeypatch, ended: bool) -> None:
    """A handoff of the old home has the same bytes, and only its end removes them."""
    legacy, canonical = homes
    (digest,) = publish(legacy, "g", b"one")
    shutil.copy(legacy / NAME, canonical / NAME)
    assert publish(legacy, "short", b"one") == [digest]
    as_before_1_42(homes)
    revoke(canonical, "g")
    assert table(canonical, "ctx_scoped_blobs") == []
    monkeypatch.setattr(home_migrate.time, "time", lambda: NOW + 50 + 100 * ended)
    assert migrate(homes)[0] == "MERGE"
    found = [path for path in canonical.iterdir() if path.name.startswith(NAME)]
    assert found and any(b"one" in path.read_bytes() for path in found) is not ended
    assert (table(canonical, "ctx_scoped_blobs") == []) is ended


def test_two_histories_of_handoffs_are_not_mixed(homes) -> None:
    legacy, canonical = homes
    digests = publish(legacy, "g", b"one")
    shutil.copy(legacy / NAME, canonical / NAME)
    revoke(legacy, "g")
    own = publish(canonical, "own", b"own")
    before = (canonical / NAME).read_bytes()
    for _ in range(2):
        action, detail = migrate(homes)
        assert action == "CONFLICT" and "both have entries of their own" in detail
        assert (canonical / NAME).read_bytes() == before
    assert claimable(canonical, "own", own)
    side = canonical / "side"
    side.mkdir()
    shutil.copy(canonical / f"{NAME}.legacy", side / NAME)
    for name in SCOPED:
        assert table(side, name) == table(legacy, name)
    assert not claimable(side, "g", digests)


@pytest.mark.parametrize(
    ("name", "mended"),
    [*((name, False) for name in (*OLD_TABLES, *SCOPED)), *((name, True) for name in SCOPED)],
)
def test_a_fault_in_one_table_changes_none(homes, name: str, mended: bool) -> None:
    legacy, canonical = homes
    put(legacy, b"object", "r")
    shutil.copy(legacy / NAME, canonical / NAME)
    put(legacy, b"object 2", "r")
    publish(legacy, "g", b"one")
    if mended:
        as_before_1_42(homes)
    sql(
        canonical,
        f"CREATE TRIGGER stop BEFORE INSERT ON {name} BEGIN SELECT RAISE(ABORT, 'stop'); END",
    )
    expected = {each: table(canonical, each) for each in (*SCOPED, *OLD_TABLES)}
    with closing(sqlite3.connect(canonical / NAME, isolation_level=None)) as conn:
        with pytest.raises(sqlite3.IntegrityError, match="stop"):
            home_migrate._merge_context(legacy / NAME, conn)
        assert not conn.in_transaction
    assert {each: table(canonical, each) for each in expected} == expected


def without_scoped_tables(home: Path) -> None:
    for name in SCOPED:
        sql(home, f"DROP TABLE {name}")


def test_a_store_of_an_old_version(homes) -> None:
    """One without the tables of the handoffs is not merged with a newer one, as before."""
    legacy, canonical = homes
    put(legacy, b"one", "r")
    without_scoped_tables(legacy)
    publish(canonical, "g", b"two")
    before = (canonical / NAME).read_bytes()
    assert migrate(homes) == ("CONFLICT", "table set differs; nothing copied")
    assert (canonical / NAME).read_bytes() == before


def test_two_stores_of_an_old_version(homes) -> None:
    legacy, canonical = homes
    digest = put(legacy, b"one", "r")
    shutil.copy(legacy / NAME, canonical / NAME)
    ContextStore(legacy / NAME).revoke(digest, writer="A", now=NOW)
    for home in homes:
        without_scoped_tables(home)
    assert migrate(homes) == ("MERGE", "1 new row")
    assert table(canonical, "ctx_objects") == table(legacy, "ctx_objects")
    assert not readable(canonical, digest, "r")
