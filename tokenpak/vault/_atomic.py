"""Atomic file-write helper for vault index artefacts.

Used to publish ``index.json``, ``blocks/*.txt`` and related read-back state
so concurrent readers (e.g. ``VaultIndex._load`` in the proxy process)
never observe a half-written file. POSIX ``os.replace`` is atomic when the
source and destination share a filesystem; placing the tmp file in the
target's parent directory guarantees that.

Callers include ``VaultHealth.repair``, ``vault/blocks.py`` (block/slice
store flush), ``vault/indexer.py`` (stats snapshot),
``vault/sources/claude_transcript.py`` (block + index publish),
``vault/retrieval/vector_local.py`` (embedding index artefacts),
``vault/retrieval/vault_index.py`` (BM25 cache), and
``compression/core.py`` (block + index publish).
"""

from __future__ import annotations

import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Union

# A Windows reader without delete sharing can briefly prevent replacement.
# Yield for short reads first. Cap the total requested delay at 351 ms
# even for permanent access-denied errors. Never remove the destination.
_REPLACE_DELAYS = (0.0,) * 12 + (0.001, 0.002, 0.004, 0.008, 0.016) + (0.020, 0.0, 0.0) * 16

_READ_DELAYS = (0.0,) * 5 + (0.001, 0.002, 0.004, 0.008, 0.016)

# On Windows, prevent a busy in-process reader starving the rename. Use
# a bounded set of locks so distinct blocks can load in parallel. External
# readers still require bounded retry. Never hold a lock during backoff.
_FILE_LOCKS = tuple(threading.Lock() for _ in range(64))


def _read_once(path: Path, *, errors: str) -> str:
    if sys.platform != "win32":
        return path.read_text(encoding="utf-8", errors=errors)
    with _FILE_LOCKS[hash(path) % len(_FILE_LOCKS)]:
        data = path.read_bytes()
    # Release the handle before decoding. Preserve read_text's universal newlines.
    return data.decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")


def _read_published_text(path: Path, *, errors: str = "strict") -> str:
    """Read a UTF-8 vault file published by _atomic_write.

    On Windows the CRT may surface the brief rename window as EACCES
    or ENOENT without a winerror. Only yield for a missing file, since
    absence is also normal for a new store. Never retry corrupt content.
    """
    if sys.platform == "win32":
        for delay in _READ_DELAYS:
            try:
                return _read_once(path, errors=errors)
            except FileNotFoundError:
                if delay:
                    raise
            except PermissionError:
                pass
            time.sleep(delay)
    return _read_once(path, errors=errors)


def _swap(tmp: Path, target: Path) -> None:
    if sys.platform == "win32":
        with _FILE_LOCKS[hash(target) % len(_FILE_LOCKS)]:
            os.replace(tmp, target)
    else:
        os.replace(tmp, target)


def _publish(tmp: Path, target: Path) -> None:
    for delay in _REPLACE_DELAYS:
        try:
            _swap(tmp, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
        time.sleep(delay)
    _swap(tmp, target)


def _atomic_write(
    target: Union[str, Path],
    content: Union[str, bytes, bytearray],
    *,
    fsync: bool = True,
    mode: int | None = None,
) -> None:
    """Write ``content`` to ``target`` atomically.

    Strategy: write to a same-directory tmp file (``<basename>.tmp.<pid>.<8-hex>``
    to avoid cross-writer collision), optionally ``fsync``, then ``os.replace``
    to swap in. Readers see EITHER the old file OR the new file — never a
    partial one.

    Args:
        target: Final destination path.
        content: ``str`` or ``bytes``/``bytearray`` payload. The line ends of a ``str``
            stay as they are on each system.
        fsync: When True (default), flush + ``os.fsync`` the tmp file before
            the swap. This flushes file data. Directory durability
            depends on the filesystem.
        mode: The rights of the new file, from its first byte. None means the
            usual rights.

    Raises:
        OSError: Propagated from open/write/fsync/replace. Caller is
            expected to wrap as needed (``VaultHealth.repair`` already does).
    """
    target_path = Path(target)
    tmp = target_path.parent / f"{target_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"

    is_binary = isinstance(content, (bytes, bytearray))
    kind = "xb" if is_binary else "x"
    encoding = None if is_binary else "utf-8"
    # The index has the hash of the text as it is. Windows would write other line ends.
    newline = None if is_binary else "\n"

    # Open exclusively before the cleanup scope. A pre-existing file
    # belongs to another writer and must survive a name collision.
    rights = 0o666 if mode is None else mode
    staged = open(
        tmp,
        kind,
        encoding=encoding,
        newline=newline,
        opener=lambda name, how: os.open(name, how, rights),
    )
    try:
        with staged:
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(staged.fileno(), mode)  # The umask took some rights away.
            staged.write(content)
            staged.flush()
            if fsync:
                os.fsync(staged.fileno())
        _publish(tmp, target_path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            # Preserve the original write or publish error.
            pass
        raise
