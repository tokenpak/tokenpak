"""TokenPak Pro 0.7.1 and earlier read the recall store through this path.

The Pro daemon's recall and preview handlers import ``_recall_db``,
``_query_paks`` and ``_pak_summary`` from ``tokenpak.cli.commands.pakplan``.
That module now only re-exports them from ``tokenpak.cli.commands.pak``; the
``tokenpak pakplan`` command itself stays removed.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tokenpak.cli.commands import pak
from tokenpak.companion.recall.store import RecallStore


def _seed(path: Path) -> None:
    store = RecallStore.open(path)
    try:
        store.upsert_pak(
            pak_id="vault://block/example",
            pak_type="vault",
            source_type="doc",
            authority="test",
            title="Example Pak",
            content_hash="deadbeef",
            summary="example summary",
        )
    finally:
        store.close()


def test_pro_imports_resolve_to_the_pak_helpers() -> None:
    # Both import forms the Pro 0.7.1 daemon uses.
    from tokenpak.cli.commands import pakplan as _pp
    from tokenpak.cli.commands.pakplan import _pak_summary, _query_paks, _recall_db

    assert _pp._recall_db is pak._recall_db
    assert _recall_db is pak._recall_db
    assert _query_paks is pak._query_paks
    assert _pak_summary is pak._pak_summary


def test_pro_preview_sequence_reads_the_recall_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    pakplan = importlib.import_module("tokenpak.cli.commands.pakplan")
    (tmp_path / "companion").mkdir()
    _seed(tmp_path / "companion" / "recall.db")

    # The Pro preview handler: resolve the store, query it, summarize each row.
    db = pakplan._recall_db()
    assert db == tmp_path / "companion" / "recall.db"
    rows = pakplan._query_paks(db, limit=10)
    summaries = [pakplan._pak_summary(r) for r in rows]

    assert [s["pak_id"] for s in summaries] == ["vault://block/example"]


def test_the_module_has_no_public_names() -> None:
    pakplan = importlib.import_module("tokenpak.cli.commands.pakplan")

    assert pakplan.__all__ == []
    assert not [n for n in vars(pakplan) if not n.startswith("_") and n != "annotations"]


def test_the_pakplan_command_stays_removed(tmp_path: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k != "TOKENPAK_PROXY_URL"}
    env.update(TOKENPAK_HOME=str(tmp_path), TOKENPAK_PORT="0", PYTHONUTF8="1")

    result = subprocess.run(
        [sys.executable, "-m", "tokenpak", "pakplan", "preview"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )

    assert result.returncode != 0
