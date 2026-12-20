# SPDX-License-Identifier: Apache-2.0
"""``context_recovery`` and ``resolve_ctx`` with the grants of the context store."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.companion.mcp.tools import _handle_resolve_ctx
from tokenpak.context.store import ContextStore
from tokenpak.proxy.context_recovery import recall, remember

SOURCE = "\n".join(f"line {number} é" for number in range(20_000))


def scope(session: str) -> dict[str, str]:
    return {"session": session, "workspace": "w", "revision": "1", "recipient": f"r-{session}"}


def test_snapshots_of_two_sessions(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "ctx.db"
    one, two = scope("one"), scope("two")
    first, second = remember(path, one, SOURCE), remember(path, two, SOURCE)
    assert first != second
    body = json.loads(recall(path, one, first, lines="5:6")["body"])
    assert body == [[5, "line 4 é"], [6, "line 5 é"]]
    assert recall(path, two, second, match="line 777 ")["scope"] == "partial"
    for reference, other in ((first, two), (second, one), ("ctx://" + "0" * 64, one)):
        with pytest.raises(ValueError):
            recall(path, other, reference, lines="1:1")
    assert ContextStore(path).verify_audit_chain()
    later = time.time() + 3601
    monkeypatch.setattr(time, "time", lambda: later)
    with pytest.raises(ValueError):
        recall(path, one, first, lines="1:1")
    with closing(sqlite3.connect(path)) as conn:  # Both snapshots are over.
        assert conn.execute("SELECT SUM(LENGTH(body)) FROM ctx_objects").fetchone() == (0,)


def test_the_tool_of_the_companion(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "ctx_store.db"
    monkeypatch.setenv("TOKENPAK_CTX_STORE", str(path))
    store = ContextStore(path)
    digest = store.put(b"body", writer="A", recipients=["session-one-0001"]).sha256
    store.put(b"body", writer="B", recipients=["session-two-0002"])
    store.revoke(digest, writer="A")

    def ask(session: str) -> dict:
        state = SimpleNamespace(session_id=session)
        return json.loads(_handle_resolve_ctx(state, {"sha256": digest}))

    assert ask("session-two-0002")["content"] == "body"
    for _ in range(2):
        assert ask("session-one-0001")["error"] == "not_resolvable"
    path.unlink()  # No connection is open.
    path.write_bytes(b"no database" * 100)
    assert ask("session-two-0002")["error"] == "store_unavailable"
