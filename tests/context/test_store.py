# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.context.store (SQLite WAL lazy ContextStore + cache-stable prompt builder)."""

from __future__ import annotations

import sqlite3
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
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "UPDATE ctx_objects SET body=? WHERE sha256=?", (b"tampered-bytes", entry.sha256)
        )
    with pytest.raises(HandoffCodecError) as exc:
        store.resolve_chunk(entry.sha256, recipient="r1", now=105.0)
    assert exc.value.code == "hash_mismatch"


def test_cache_stable_prompt_preserves_identical_prefix() -> None:
    shared = "SHARED POLICY AND SCHEMA LEGEND\n" * 20
    p1 = build_cache_stable_prompt(shared, [{"label": "item_1", "content": "delta A"}])
    p2 = build_cache_stable_prompt(shared, [{"label": "item_1", "content": "delta B"}])
    assert p1["prefix_sha256"] == p2["prefix_sha256"]
    assert p1["prompt_sha256"] != p2["prompt_sha256"]
    assert p1["cacheable_share"] > 0.8
