# SPDX-License-Identifier: Apache-2.0
"""``ContextStore.resolve_range``: parts of an object that is too large for one answer."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ContextStore

NOW = 1_900_000_000.0
BODY = bytes(range(256)) * 200 + b"\r\nlast line\r\n"


@pytest.fixture
def shared(tmp_path: Path) -> tuple[ContextStore, str]:
    store = ContextStore(tmp_path / "ctx.db")
    entry = store.put(BODY, writer="A", recipients=["r"], ttl_s=100, now=NOW)
    return store, entry.sha256


def refused(store: ContextStore, *args, **options) -> str:
    with pytest.raises(HandoffCodecError) as error:
        store.resolve_range(*args, **{"now": NOW, **options})
    return error.value.code


def test_the_parts_give_the_whole_object(shared) -> None:
    store, digest = shared
    parts, offset = [], 0
    while True:
        part, total = store.resolve_range(digest, recipient="r", offset=offset, now=NOW)
        assert total == len(BODY) and len(part) <= 16_384
        if not part:
            break
        parts.append(part)
        offset += len(part)
    assert b"".join(parts) == BODY and len(parts) == 4


def test_the_limits_of_a_range(shared) -> None:
    store, digest = shared
    size = len(BODY)

    def part(offset: int, length: int) -> bytes:
        return store.resolve_range(digest, recipient="r", offset=offset, length=length, now=NOW)[0]

    assert part(3, 5) == BODY[3:8]
    assert part(0, 10**6) == BODY[:16_384]
    assert part(size - 2, 100) == b"\r\n"
    assert part(size, 100) == part(0, 0) == b""
    assert refused(store, digest, recipient="r", offset=size + 1) == "invalid_range"
    assert refused(store, digest, recipient="r", offset=2**62) == "invalid_range"
    empty = store.put(b"", writer="A", recipients=["r"], now=NOW).sha256
    assert store.resolve_range(empty, recipient="r", now=NOW) == (b"", 0)
    assert store.verify_audit_chain()


def test_the_same_checks_as_for_the_whole_object(shared) -> None:
    store, digest = shared
    # Without access, an offset after the end tells nothing about the size.
    for offset in (0, len(BODY), len(BODY) + 1):
        assert refused(store, digest, recipient="x", offset=offset) == "not_resolvable"
        assert refused(store, "0" * 64, recipient="r", offset=offset) == "not_resolvable"
        assert refused(store, digest, recipient="r", offset=offset, now=NOW + 100) == (
            "not_resolvable"
        )
    for change in (
        "body=zeroblob(LENGTH(body))",
        "bytes_len=bytes_len+1",
        "body=SUBSTR(body, 2)",
        "body='text'",
        "body=5",
    ):
        with closing(sqlite3.connect(store.db_path)) as conn, conn:
            conn.execute(f"UPDATE ctx_objects SET {change}")
        assert refused(store, digest, recipient="r") == "hash_mismatch", change
        store.put(BODY, writer="A", recipients=["r"], ttl_s=100, now=NOW)
        assert store.resolve_range(digest, recipient="r", length=1, now=NOW) == (
            BODY[:1],
            len(BODY),
        )
