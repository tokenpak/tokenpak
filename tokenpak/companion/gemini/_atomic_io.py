# SPDX-License-Identifier: Apache-2.0
"""Locked, atomic, symlink-preserving file I/O for the Gemini/Antigravity companion.

Every TokenPak change to a client config file (``settings.json``,
``mcp_config.json``, ``hooks.json``) or to ``GEMINI.md`` runs inside
:func:`locked`, which holds one interprocess lock per real file across the
read, the merge and the write (or deletion). Two TokenPak processes that
update the same file therefore never write a stale copy over each other.

Ownership of values inside a JSON config is kept in an :class:`OwnershipRecord`
beside the file: the SHA-256 digests of the values TokenPak wrote. A value is
TokenPak's only when its digest is one TokenPak recorded, so a same-name value
the user wrote, or a TokenPak value the user edited, is never replaced or
deleted.

The lock file and the record live in a ``.tpk-companion`` folder beside
the real file (after symlinks are resolved). Lock files are kept after an
uninstall: deleting a lock file that another process may be waiting on would
let two processes hold "the" lock at once.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Callable, cast

STATE_DIR_NAME = ".tpk-companion"
_LOCK_SUFFIX = ".lock"
_RECORD_SUFFIX = ".owned.json"
_RECORD_VERSION = 1
#: How many digests of earlier TokenPak writes are kept per value. A value an
#: older install wrote stays TokenPak's after a later write was interrupted.
_DIGEST_HISTORY = 8
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
#: Wall-clock bound for waiting on another TokenPak process's lock.
LOCK_TIMEOUT_SECONDS = 10.0
_LOCK_POLL_SECONDS = 0.05


class ConfigBusyError(OSError):
    """Another TokenPak process held a config lock past the wait bound."""


def resolve_write_target(path: Path) -> Path:
    """Resolve symlinks on *path* so atomic replacement writes through links.

    Preserves symlinks (rather than replacing a symlink with a regular file)
    when the user keeps dotfiles in a synced or dotfile-managed directory.
    """
    if path.is_symlink():
        return path.resolve(strict=False)
    return path


def state_dir_for(target: Path) -> Path:
    """Folder that holds the lock and ownership record for *target*."""
    return target.parent / STATE_DIR_NAME


def _acquire(fd: int, *, deadline: float, target: Path) -> Callable[[], None] | None:
    """Take an exclusive lock on *fd* before *deadline*; return its release."""
    try:
        import fcntl
    except ImportError:
        fcntl = None  # type: ignore[assignment]
    if fcntl is not None:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return lambda: fcntl.flock(fd, fcntl.LOCK_UN)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ConfigBusyError(
                        f"{target} is being updated by another TokenPak process; try again"
                    ) from None
                time.sleep(_LOCK_POLL_SECONDS)
    try:
        import msvcrt
    except ImportError:  # pragma: no cover - platforms with neither primitive
        return None
    locking = cast(Callable[[int, int, int], None], getattr(msvcrt, "locking"))
    lock_nonblocking = cast(int, getattr(msvcrt, "LK_NBLCK"))
    unlock = cast(int, getattr(msvcrt, "LK_UNLCK"))
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            locking(fd, lock_nonblocking, 1)
        except OSError:
            if time.monotonic() >= deadline:
                raise ConfigBusyError(
                    f"{target} is being updated by another TokenPak process; try again"
                ) from None
            time.sleep(_LOCK_POLL_SECONDS)
            continue

        def release() -> None:
            os.lseek(fd, 0, os.SEEK_SET)
            locking(fd, unlock, 1)

        return release


@contextlib.contextmanager
def locked(path: Path, *, timeout: float | None = None) -> Iterator[Path]:
    """Hold the interprocess lock of *path*'s real file; yield that real file.

    Callers read, merge and write (or delete) the yielded path inside the
    ``with`` block. Raises :class:`ConfigBusyError` (an ``OSError``) when the
    lock stays taken past *timeout* seconds.
    """
    target = resolve_write_target(path)
    lock_dir = state_dir_for(target)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{target.name}{_LOCK_SUFFIX}"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        wait = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        release = _acquire(fd, deadline=time.monotonic() + wait, target=target)
        try:
            yield target
        finally:
            if release is not None:
                with contextlib.suppress(OSError):
                    release()
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def atomic_write_text(path: Path, content: str, *, mode: int | None = None) -> Path:
    """Atomically write UTF-8 text to *path*, preserving symlinks.

    Raises ``ValueError`` before touching the filesystem if *content* cannot be
    encoded as UTF-8 (for example, lone surrogates).
    """
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{path} content cannot be encoded as UTF-8; left unchanged") from None
    target = resolve_write_target(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return target


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number {text[:40]} is too large to write back unchanged")
    return value


def read_json_object(path: Path, *, allow_empty: bool = True) -> dict[str, Any]:
    """Read a JSON object from *path*, returning ``{}`` when absent or blank.

    Fails closed (raises ``ValueError``) if an existing non-empty file is not
    UTF-8, contains invalid or too deeply nested JSON, or has a non-object
    root, so callers never clobber corrupted user configuration.

    ``NaN``, ``Infinity`` and ``-Infinity`` are not JSON, and a number too
    large for a float (``1e400``) would be written back as ``Infinity``,
    which the clients' JSON readers refuse; such a file is refused too and
    left unchanged.
    """
    if not path.exists():
        return {}
    try:
        raw = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not valid UTF-8: {exc}") from exc
    if allow_empty and not raw.strip():
        return {}
    try:
        parsed = json.loads(raw, parse_constant=_refuse_constant, parse_float=_finite_float)
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path} contains invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} root must be a JSON object")
    return parsed


def _unencodable_at(data: Any) -> str | None:
    """JSON path of the first key or string in *data* that UTF-8 cannot encode."""
    stack: list[tuple[str, Any]] = [("$", data)]
    while stack:
        where, value = stack.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                return where
        elif isinstance(value, dict):
            for key, item in reversed(list(value.items())):
                shown = json.dumps(key, ensure_ascii=True)
                try:
                    str(key).encode("utf-8")
                except UnicodeEncodeError:
                    return f"{where}[{shown}]"
                stack.append((f"{where}[{shown}]", item))
        elif isinstance(value, list):
            stack.extend((f"{where}[{i}]", item) for i, item in reversed(list(enumerate(value))))
    return None


def write_json_object(path: Path, data: dict[str, Any]) -> Path:
    """Serialize *data* as deterministic indented UTF-8 JSON and write atomically.

    Raises ``ValueError`` naming the JSON path of the first text that UTF-8
    cannot encode (such as a lone surrogate), and for a number that is not
    finite (which JSON cannot hold), before touching the file.
    """
    try:
        serialized = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError:
        raise ValueError(
            f"{path} would hold a number that is not finite, which JSON cannot hold; left unchanged"
        ) from None
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError:
        where = _unencodable_at(data) or "$"
        raise ValueError(
            f"{path} would hold text that cannot be encoded as UTF-8 at {where}; left unchanged"
        ) from None
    return atomic_write_text(path, serialized)


def remove_or_empty(target: Path, original: Path) -> str:
    """Delete *target*, or empty it when *original* is a symlink to it."""
    if original.is_symlink():
        write_json_object(target, {})
        return f"cleared {original} (symlink preserved)"
    target.unlink()
    return f"deleted {original}"


def value_digest(value: Any) -> str:
    """SHA-256 of *value*'s canonical JSON (ASCII-escaped, so never unencodable)."""
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


_MISSING = object()


def _created_value(content: Any, name: str) -> Any:
    """The value a ``created`` name stands for in *content*, or ``_MISSING``.

    ``file`` and ``eol`` stand for the whole content; other names are paths of
    object keys such as ``hooks/SessionStart``.
    """
    if name in ("file", "eol"):
        return content
    current = content
    for part in name.split("/"):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


class OwnershipRecord:
    """Digests of the values TokenPak wrote into one config file.

    ``owned`` maps a value key (such as ``mcpServers/tokenpak-companion``) to
    the digests of the values TokenPak wrote there, newest last. ``created``
    names the containers (``mcpServers``, ``hooks``, ``hooks/<event>``, and
    ``"file"`` for the whole file) that TokenPak created, which uninstall may
    remove once TokenPak's values leave them empty. ``shapes`` holds the
    digest of each of them as TokenPak last wrote it: a container counts as
    created only while it is still exactly that (see :meth:`trust_created`).
    An unreadable or malformed record proves nothing: it is read as empty, so
    no existing value counts as TokenPak's.
    """

    def __init__(self, target: Path) -> None:
        self.path = state_dir_for(target) / f"{target.name}{_RECORD_SUFFIX}"
        self.owned: dict[str, list[str]] = {}
        self.created: set[str] = set()
        self.shapes: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError, RecursionError):
            return
        if not isinstance(parsed, dict):
            return
        version = parsed.get("version")
        # Only the integer 1: ``true`` and ``1.0`` compare equal to it in Python.
        if type(version) is not int or version != _RECORD_VERSION:
            return
        owned = parsed.get("owned")
        if isinstance(owned, dict):
            for key, digests in owned.items():
                if isinstance(digests, list):
                    kept = [d for d in digests if isinstance(d, str)]
                    if kept:
                        self.owned[key] = kept[-_DIGEST_HISTORY:]
        created = parsed.get("created")
        if isinstance(created, list):
            self.created = {c for c in created if isinstance(c, str)}
        shapes = parsed.get("shapes")
        if isinstance(shapes, dict):
            self.shapes = {
                name: digest
                for name, digest in shapes.items()
                if isinstance(digest, str) and _DIGEST_RE.fullmatch(digest)
            }

    def trust_created(self, exists: bool, content: Any) -> None:
        """Keep a ``created`` name only while its value is as TokenPak last wrote it.

        A container the user wrote again after deleting TokenPak's, changed,
        or that a failed write never reached may look like one TokenPak once
        created; it is the user's, so uninstall keeps it. *content* is the
        file's parsed JSON (or ``GEMINI.md`` text). Call this right after
        reading the file, before changing it.
        """
        for name in list(self.created):
            current = _created_value(content, name) if exists else _MISSING
            expected = self.shapes.get(name)
            if current is _MISSING or expected is None or value_digest(current) != expected:
                self.created.discard(name)

    def wrote(self, content: Any | None) -> None:
        """Note what TokenPak is about to write (``None``: the file is deleted)."""
        self.shapes = {}
        if content is None:
            return
        for name in self.created:
            current = _created_value(content, name)
            if current is not _MISSING:
                self.shapes[name] = value_digest(current)

    def owns(self, key: str, value: Any) -> bool:
        """Whether *value* at *key* is exactly a value TokenPak wrote there."""
        digests = self.owned.get(key)
        return bool(digests) and value_digest(value) in cast(list[str], digests)

    def remember(self, key: str, value: Any) -> None:
        digest = value_digest(value)
        history = [d for d in self.owned.get(key, []) if d != digest]
        history.append(digest)
        self.owned[key] = history[-_DIGEST_HISTORY:]

    def forget(self, key: str) -> None:
        self.owned.pop(key, None)

    def save(self) -> None:
        """Write the record, or delete it once it records nothing."""
        if not self.owned and not self.created:
            with contextlib.suppress(FileNotFoundError):
                self.path.unlink()
            return
        payload: dict[str, Any] = {
            "version": _RECORD_VERSION,
            "owned": self.owned,
            "created": sorted(self.created),
        }
        if self.shapes:
            payload["shapes"] = self.shapes
        atomic_write_text(self.path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
