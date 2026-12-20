# SPDX-License-Identifier: Apache-2.0
"""Several processes and threads use one ``ContextStore`` at the same time."""

from __future__ import annotations

import hashlib
import multiprocessing
import threading
from pathlib import Path

from tokenpak.context.codec import HandoffCodecError
from tokenpak.context.store import ContextStore

BODIES = [b"shared %d" % number for number in range(4)]
DIGESTS = [hashlib.sha256(body).hexdigest() for body in BODIES]


def _work(path: str, number: int) -> str:
    """Share, read, revoke and share again. Each worker has its own writer and recipient."""
    writer, recipient = f"w{number}", f"r{number}"
    try:
        store = ContextStore(Path(path))
        for turn in range(12):
            body, digest = BODIES[turn % 4], DIGESTS[turn % 4]
            store.put(body, writer=writer, recipients=[recipient])
            assert store.resolve_chunk(digest, recipient=recipient) == body
            store.revoke(digest, writer=writer)
            try:
                store.resolve_chunk(digest, recipient=recipient)
                return "a revoked grant gave access"
            except HandoffCodecError as error:
                assert error.code == "not_resolvable"
            store.put(body, writer=writer, recipients=[recipient])
    except Exception as error:  # noqa: BLE001 - the parent shows it
        return f"{type(error).__name__}: {error}"
    return "ok"


def _check(path: Path, workers: int) -> None:
    store = ContextStore(path)
    assert store.verify_audit_chain()
    for body, digest in zip(BODIES, DIGESTS):
        for number in range(workers):
            assert store.resolve_chunk(digest, recipient=f"r{number}") == body


def test_processes(tmp_path: Path) -> None:
    path = tmp_path / "new" / "ctx.db"  # The workers also race for the new file.
    with multiprocessing.get_context("spawn").Pool(4) as pool:
        results = pool.starmap_async(_work, [(str(path), number) for number in range(4)])
        assert results.get(timeout=120) == ["ok"] * 4
    _check(path, 4)


def test_threads(tmp_path: Path) -> None:
    path = tmp_path / "ctx.db"
    results: list[str] = []
    threads = [
        threading.Thread(target=lambda n=number: results.append(_work(str(path), n)), daemon=True)
        for number in range(6)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    assert results == ["ok"] * 6
    _check(path, 6)
    path.unlink()
    assert list(tmp_path.iterdir()) == []
