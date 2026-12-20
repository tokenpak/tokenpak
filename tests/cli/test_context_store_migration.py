# SPDX-License-Identifier: Apache-2.0
"""``tokenpak home migrate`` with two context stores (``ctx_store.db``)."""

from __future__ import annotations

import shutil
import sqlite3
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


def sql(home: Path, text: str) -> list:
    with closing(sqlite3.connect(home / NAME)) as conn, conn:
        return conn.execute(text).fetchall()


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
