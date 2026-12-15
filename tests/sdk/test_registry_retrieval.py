"""Filesystem-free or disposable registry tests for the SDK retrieval path."""

import sqlite3
from unittest.mock import patch

import pytest

from tokenpak import Block, BlockRegistry
from tokenpak.core import registry


def _block(i, text):
    return Block(
        path=f"src/component-{i}.py",
        content_hash=str(i),
        version=1,
        file_type="code",
        raw_tokens=10,
        compressed_tokens=5,
        compressed_content=text,
    )


def test_search_only_materializes_the_winners_and_keeps_stable_ties():
    with BlockRegistry(":memory:") as reg:
        with reg.batch_transaction() as tx:
            for i in range(1000):
                reg.add_block_batch(_block(i, "café timeout" if i % 7 == 0 else "timeout"), tx)
        with patch.object(reg, "_block_from_row", wraps=reg._block_from_row) as build:
            matches = reg.search("TIMEOUT café", top_k=3)
            assert [m.path for m in matches] == [f"src/component-{i}.py" for i in (0, 7, 14)]
            assert build.call_count == 3
        assert reg.search("component-11.py", 1)[0].path == "src/component-11.py"
        assert reg.search("unknown") == []


def test_empty_search_does_not_change_connection_or_block_later_writes():
    with BlockRegistry(":memory:") as reg:
        conn = reg._get_connection()
        assert reg.search(" \n\t") == []
        assert conn.row_factory is None
        reg.add_block(_block(4, "hello"))
        with patch.object(reg, "_block_from_row", side_effect=AssertionError("no results needed")):
            assert reg.search("hello", 0) == []
        assert reg.get_stats()["total_files"] == 1


@pytest.mark.parametrize(
    "top_k", [True, -2, 1.5, float("inf"), float("nan"), 10**400, "x", None, [], {}]
)
def test_invalid_result_counts_fail_before_query(top_k):
    with BlockRegistry(":memory:") as reg, pytest.raises(ValueError, match="top_k"):
        reg.search("x", top_k)


def test_pre_slice_database_opens_without_losing_data(tmp_path):
    db = tmp_path / "library.db"
    with BlockRegistry(str(db)) as reg:
        reg.add_block(_block(4, "hello"))
    conn = sqlite3.connect(db)
    try:
        conn.execute("DROP INDEX idx_slice")
        conn.execute("ALTER TABLE blocks DROP COLUMN slice_id")
        conn.commit()
    finally:
        conn.close()
    for attempt in range(2):
        with BlockRegistry(str(db)) as reg:
            [block] = reg.search("hello")
            assert block.slice_id.startswith("s_")
            assert block.version == 1
            if attempt:
                assert reg.add_block(_block(4, "updated")).version == 2
            assert "idx_slice" in {
                r[1] for r in reg._get_connection().execute("PRAGMA index_list(blocks)")
            }


def test_cleanup_does_not_skip_alternating_registries(monkeypatch):
    monkeypatch.setattr(registry, "_REGISTRIES", [])
    stores = [BlockRegistry(":memory:") for _ in range(5)]
    try:
        registry._cleanup_all_registries()
        assert all(r._closed for r in stores)
        assert registry._REGISTRIES == []
    finally:
        for store in stores:
            store.close()
