"""Atomic-write race tests (AC-6 from P1-VAULT-INDEX-ATOMIC-WRITE-HARDENING-2026-05-22).

Covers the three acceptance tests from the packet, with names that match
the packet text exactly:

  T6.1 → test_atomic_index_json_write
  T6.2 → test_atomic_block_file_write
  T6.3 → test_atomic_write_negative_control

T6.3 is a teeth-check: it runs the same race against a deliberately
non-atomic writer with an injected mid-write sleep, and asserts the
harness observes at least one partial. If T6.3 ever passed silently
against the real ``_atomic_write``, T6.1/T6.2 could be passing vacuously.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Callable, List, Tuple

import pytest

from tokenpak.vault._atomic import _atomic_write, _read_published_text

pytestmark = [pytest.mark.slow, pytest.mark.timeout(90)]

WriterFn = Callable[[Path, str], None]
Observation = Tuple[str, str]
MAX_UNIQUE_OBSERVATIONS = 256


def _run_race(
    writer_func: WriterFn,
    target: Path,
    payload_a: str,
    payload_b: str,
    iterations: int = 1000,
) -> List[Observation]:
    """Spawn a writer + reader thread; return the reader's observations.

    Writer alternates A and B for ``iterations`` rounds, then signals stop.
    Reader loops as tight as it can, recording every text read. The file is
    seeded with ``payload_a`` before the threads start, so the reader never
    needs to handle a pre-first-write window.
    """
    # The reader can run far faster than a durable writer. Keeping every full
    # 4-8 KiB payload made this stress test consume gigabytes on slower disks,
    # which starved the writer and turned the harness into its own timeout.
    # These races have only two valid payloads; retain a bounded set of unique
    # observations so every distinct torn/error state is still detected.
    observations: set[Observation] = set()
    stop = threading.Event()
    errors: list[BaseException] = []

    def record(observation: Observation) -> None:
        if observation in observations or len(observations) < MAX_UNIQUE_OBSERVATIONS:
            observations.add(observation)

    def reader() -> None:
        while not stop.is_set():
            try:
                content = _read_published_text(target, errors="replace")
                record(("ok", content))
            except OSError as exc:
                record(("oserr", str(exc)))
            except BaseException as error:
                errors.append(error)
                return
            time.sleep(0)

    def writer() -> None:
        try:
            for i in range(iterations):
                writer_func(target, payload_a if i % 2 == 0 else payload_b)
        except BaseException as error:
            errors.append(error)
        finally:
            stop.set()

    # Seed before starting reader so it doesn't see a missing file.
    writer_func(target, payload_a)

    r = threading.Thread(target=reader, name="atomic-test-reader", daemon=True)
    w = threading.Thread(target=writer, name="atomic-test-writer", daemon=True)
    r.start()
    w.start()
    w.join(timeout=60)
    writer_finished = not w.is_alive()
    stop.set()
    r.join(timeout=10)
    assert writer_finished, "writer thread did not finish within its 60-second race budget"
    assert not r.is_alive(), "reader thread did not stop within its 10-second cleanup budget"

    if errors:
        raise errors[0]
    return list(observations)


def _non_atomic_write_with_pause(target: Path, content: str) -> None:
    """Pre-S1 ``write_text`` behavior + a 1ms mid-write pause.

    Open-truncates the target, writes the first half, sleeps to widen the
    partial-write window, then writes the rest. Used only by T6.3 to prove
    the test harness would catch a regression to the non-atomic path.
    """
    target = Path(target)
    half = len(content) // 2
    with open(target, "w", encoding="utf-8") as f:
        f.write(content[:half])
        f.flush()
        time.sleep(0.001)
        f.write(content[half:])


# ---------------- T6.1 ----------------


def test_atomic_index_json_write(tmp_path: Path) -> None:
    index_path = tmp_path / "index.json"
    payload_a = json.dumps({"v": "A", "blocks": {"k": "x" * 4096}})
    payload_b = json.dumps({"v": "B", "blocks": {"k": "y" * 4096}})

    observations = _run_race(
        # This is an atomic-visibility race, not a power-loss durability test.
        # Skipping fsync keeps the scheduler/disk from becoming the bottleneck;
        # the same-directory temporary file + os.replace path is unchanged.
        lambda t, c: _atomic_write(t, c, fsync=False),
        index_path,
        payload_a,
        payload_b,
    )
    assert observations, "reader recorded no observations"

    seen_values: set[str] = set()
    for kind, payload in observations:
        assert kind == "ok", f"reader hit non-ok branch: {kind}={payload!r}"
        parsed = json.loads(payload)
        assert parsed["v"] in {"A", "B"}, f"unexpected parsed value: {parsed!r}"
        seen_values.add(parsed["v"])

    # Race-quality sanity check: 1000 alternations should reach both values.
    assert seen_values == {"A", "B"}, f"expected reader to observe both A and B, got {seen_values}"


# ---------------- T6.2 ----------------


def test_atomic_block_file_write(tmp_path: Path) -> None:
    block_file = tmp_path / "block_abc.txt"
    payload_a = "A" * 8192
    payload_b = "B" * 8192

    observations = _run_race(
        lambda t, c: _atomic_write(t, c, fsync=False),
        block_file,
        payload_a,
        payload_b,
    )
    assert observations, "reader recorded no observations"

    seen_values: set[str] = set()
    for kind, payload in observations:
        assert kind == "ok", f"reader hit non-ok branch: {kind}={payload!r}"
        assert payload in {payload_a, payload_b}, (
            f"partial observed: len={len(payload)}, head={payload[:16]!r}"
        )
        seen_values.add(payload[:1])

    assert seen_values == {"A", "B"}, f"expected reader to observe both A and B, got {seen_values}"


# ---------------- T6.3 ----------------


def test_atomic_write_negative_control(tmp_path: Path) -> None:
    """Prove the T6.1/T6.2 harness would catch a regression.

    Reuses the same race against a deliberately non-atomic writer with an
    injected mid-write sleep. The reader MUST observe at least one partial
    (or non-A/non-B content); otherwise the atomic tests are vacuous.
    """
    block_file = tmp_path / "block_neg.txt"
    payload_a = "A" * 8192
    payload_b = "B" * 8192

    observations = _run_race(
        _non_atomic_write_with_pause,
        block_file,
        payload_a,
        payload_b,
    )
    assert observations, "reader recorded no observations"

    bad = [
        payload
        for kind, payload in observations
        if kind != "ok" or payload not in {payload_a, payload_b}
    ]
    assert bad, (
        "expected at least one partial observation from the non-atomic "
        "writer; the harness would not catch a regression to the old "
        "write_text path"
    )


# ---------------- converted-site coverage ----------------


def test_atomic_blockstore_flush_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Same writer/reader race, driven through a converted production site.

    ``BlockStore.flush`` used to publish its JSON store via a plain
    ``write_text`` (open-truncate-write), so a concurrent reader could
    observe a torn file. After routing it through ``_atomic_write``, every
    observation must be complete, parseable JSON containing one of the two
    alternating payloads.
    """
    import tokenpak.vault.blocks as blocks_module
    from tokenpak.vault.blocks import BlockRecord, BlockStore

    monkeypatch.setattr(
        blocks_module,
        "_atomic_write",
        lambda target, content: _atomic_write(target, content, fsync=False),
    )

    store_path = tmp_path / "blocks.json"
    store = BlockStore(str(store_path))
    payload_a = "A" * 4096
    payload_b = "B" * 4096

    def writer_func(target: Path, content: str) -> None:
        store.save(
            BlockRecord(
                block_id="race-block",
                path="src/example.py",
                content_hash="deadbeef",
                file_type="text",
                raw_tokens=1024,
                compressed_tokens=512,
                compressed_content=content,
            )
        )  # save() flushes to disk when the store is file-backed

    observations = _run_race(writer_func, store_path, payload_a, payload_b, iterations=400)
    assert observations, "reader recorded no observations"

    seen_values: set[str] = set()
    for kind, payload in observations:
        assert kind == "ok", f"reader hit non-ok branch: {kind}={payload!r}"
        parsed = json.loads(payload)  # torn write -> JSONDecodeError
        content = parsed["race-block"]["compressed_content"]
        assert content in {payload_a, payload_b}, f"partial content observed: len={len(content)}"
        seen_values.add(content[:1])

    assert seen_values == {"A", "B"}, f"expected reader to observe both A and B, got {seen_values}"


@pytest.mark.parametrize("code", [5, 32, 33])
def test_windows_reader_contention_retries_only_the_swap(tmp_path, monkeypatch, code):
    import tokenpak.vault._atomic as atomic

    target = tmp_path / "state.json"
    target.write_bytes(b"previous")
    replace = os.replace
    attempts = []
    flushes = []
    delay = []

    def retry_once(staged, dest):
        attempts.append(staged)
        assert staged.read_bytes() == b"next"
        assert dest.read_bytes() == b"previous"
        if len(attempts) == 1:
            error = PermissionError("busy")
            error.winerror = code
            raise error
        replace(staged, dest)

    with monkeypatch.context() as m:
        m.setattr(atomic.os, "replace", retry_once)
        m.setattr(atomic.os, "fsync", flushes.append)
        m.setattr(atomic.time, "sleep", delay.append)
        _atomic_write(target, bytearray(b"next"))

    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert len(flushes) == len(delay) == 1
    assert target.read_bytes() == b"next"
    assert list(tmp_path.iterdir()) == [target]


@pytest.mark.parametrize("code", [None, 87, 32])
def test_failed_publish_preserves_destination_and_reports_original_error(
    tmp_path, monkeypatch, code
):
    import tokenpak.vault._atomic as atomic

    target = tmp_path / "target.txt"
    target.write_bytes(b"old")
    failure = PermissionError("cannot publish")
    if code is not None:
        failure.winerror = code
    delays = []

    def reject(staged, dest):
        assert dest.read_bytes() == b"old"
        raise failure

    with monkeypatch.context() as m:
        m.setattr(atomic.os, "replace", reject)
        m.setattr(atomic.time, "sleep", delays.append)
        with pytest.raises(PermissionError) as raised:
            _atomic_write(target, "new", fsync=False)

    assert raised.value is failure
    if code == 32:
        assert 0 < sum(delays) < 0.5
    else:
        assert not delays
    assert target.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [target]


def test_failed_fsync_discards_only_own_staged_file(tmp_path, monkeypatch):
    target = tmp_path / "note"
    target.write_bytes(b"old")
    sibling = tmp_path / "note.tmp.another-writer"
    sibling.write_bytes(b"unpublished")

    def fail(fd):
        raise OSError("cannot flush")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="cannot flush"):
        _atomic_write(target, b"new")
    assert set(tmp_path.iterdir()) == {target, sibling}
    assert target.read_bytes() == b"old"
    assert sibling.read_bytes() == b"unpublished"


def test_staged_name_collision_does_not_modify_another_writer(tmp_path, monkeypatch):
    import tokenpak.vault._atomic as atomic

    marker = atomic.uuid.uuid4()
    existing = tmp_path / f"same.tmp.{os.getpid()}.{marker.hex[:8]}"
    existing.write_text("other writer", encoding="utf-8")
    monkeypatch.setattr(atomic.uuid, "uuid4", lambda: marker)
    with pytest.raises(FileExistsError):
        _atomic_write(tmp_path / "same", "ignored")
    assert list(tmp_path.iterdir()) == [existing]
    assert existing.read_text(encoding="utf-8") == "other writer"


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_reopen_during_windows_swap(tmp_path, monkeypatch, error):
    import tokenpak.vault._atomic as atomic

    target = tmp_path / "block.txt"
    _atomic_write(target, "café 東京 🌊")
    read_text = atomic._read_once
    attempts = 0

    def read(path, **options):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise error("rename pending")
        return read_text(path, **options)

    with monkeypatch.context() as patch:
        patch.setattr(atomic.sys, "platform", "win32")
        patch.setattr(atomic, "_read_once", read)
        assert _read_published_text(target) == "café 東京 🌊"
        assert attempts == 3


@pytest.mark.parametrize(
    ("platform", "error", "retries"),
    [
        ("linux", PermissionError, False),
        ("linux", FileNotFoundError, False),
        ("win32", PermissionError, True),
        ("win32", FileNotFoundError, True),
        ("win32", IsADirectoryError, False),
    ],
)
def test_read_failures_surface_after_bounded_retries(
    tmp_path, monkeypatch, platform, error, retries
):
    import tokenpak.vault._atomic as atomic

    failure = error("persistent read error")
    waits = []

    def fail(path, **options):
        raise failure

    with monkeypatch.context() as patch:
        patch.setattr(atomic.sys, "platform", platform)
        patch.setattr(atomic, "_read_once", fail)
        patch.setattr(atomic.time, "sleep", waits.append)
        with pytest.raises(error) as raised:
            _read_published_text(tmp_path / "block.txt")
    assert raised.value is failure
    assert bool(waits) == retries
    assert len(waits) <= 12
    assert sum(waits) < 0.04
    if error is FileNotFoundError:
        assert not any(waits)


def test_published_text_honors_utf8_error_policy(tmp_path):
    target = tmp_path / "block.txt"
    _atomic_write(target, b"abc\xff")
    with pytest.raises(UnicodeDecodeError):
        _read_published_text(target)
    assert _read_published_text(target, errors="replace") == "abc\ufffd"


@pytest.mark.skipif(os.name != "nt", reason="Windows file sharing")
def test_open_reader_survives_failed_swap_and_then_releases_path(tmp_path, monkeypatch):
    path = tmp_path / "été 資料.json"
    _atomic_write(path, "old 🌊")
    replace = os.replace
    blocked = []

    with path.open(encoding="utf-8") as held:

        def swap(staged, target):
            try:
                replace(staged, target)
            except PermissionError:
                blocked.append(held.read())
                held.close()
                raise

        monkeypatch.setattr(os, "replace", swap)
        _atomic_write(path, "new 🎵")

    assert blocked == ["old 🌊"]
    assert _read_published_text(path) == "new 🎵"
    assert list(tmp_path.iterdir()) == [path]


def test_vault_newlines_match_text_io(tmp_path):
    path = tmp_path / "block.txt"
    _atomic_write(path, b"one\r\ntwo\rthree\n")
    assert _read_published_text(path) == "one\ntwo\nthree\n"


def test_index_round_trip_uses_utf8_on_cached_and_cold_reads(tmp_path, monkeypatch):
    from tokenpak.compression.core import index_directory
    from tokenpak.vault.retrieval.vault_index import VaultIndex

    doc = "queue record ✓ 世界 🎵 café\n"
    (tmp_path / "文.md").write_text(doc, encoding="utf-8")
    root = tmp_path / ".tokenpak"
    read = Path.read_text

    def legacy_locale(path, encoding=None, errors=None, **kwargs):
        return read(path, encoding=encoding or "cp1252", errors=errors, **kwargs)

    monkeypatch.setattr(Path, "read_text", legacy_locale)
    index_directory(tmp_path)
    index_directory(tmp_path)
    for _ in range(2):
        vault = VaultIndex(str(root))
        vault.maybe_reload()
        assert len(vault.blocks) == 1
        bid = next(iter(vault.blocks))
        assert vault._get_content(bid) == doc
        assert vault._bm25_cache_path(root / "index.json").is_file()
