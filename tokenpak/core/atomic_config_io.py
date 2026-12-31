# SPDX-License-Identifier: Apache-2.0
"""Locked, atomic, symlink-aware file I/O for harness configuration updates.

Provides shared low-level primitives for safely reading, locking, backing up,
and atomically replacing client configuration files across POSIX and Windows:

- Interprocess file locking via :func:`locked` with bounded wait timeouts.
- Explicit :class:`SymlinkPolicy` so security-sensitive callers can refuse
  symlink targets (:attr:`SymlinkPolicy.REFUSE`) while dotfile-friendly callers
  can write through symlinks without replacing them
  (:attr:`SymlinkPolicy.PRESERVE_WRITE_TARGET`).
- Non-polluting default state directory resolution (:func:`external_state_dir_for`)
  under TokenPak's canonical home so project-scoped installs never drop sidecar
  lock directories inside user repositories.
- Exclusive owner-only (``0o600``) timestamped backups via
  :func:`create_owner_backup` and strict finite UTF-8 JSON I/O via
  :func:`read_json_object` / :func:`write_json_object`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from enum import Enum
from pathlib import Path
from typing import Any, Callable, cast

from . import _parts
from ._verified_json import _unique

LOCK_TIMEOUT_SECONDS = 10.0
_LOCK_POLL_SECONDS = 0.05
_LOCK_SUFFIX = ".lock"


class SymlinkPolicy(str, Enum):
    """How write helpers handle a symlink at the destination path."""

    REFUSE = "refuse"
    PRESERVE_WRITE_TARGET = "preserve_write_target"


class ConfigBusyError(OSError):
    """Another TokenPak process held a config lock past the wait bound."""


class SymlinkRefusedError(OSError):
    """A config operation refused to follow or replace a symlink target."""


def resolve_write_target(
    path: Path,
    *,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
) -> Path:
    """Resolve *path* according to *symlink_policy*.

    Under :attr:`SymlinkPolicy.PRESERVE_WRITE_TARGET`, a symlink is resolved so
    atomic replacement updates the target file while keeping the symlink intact.
    Under :attr:`SymlinkPolicy.REFUSE`, a symlink target raises
    :class:`SymlinkRefusedError` before any filesystem mutation occurs.
    """
    if path.is_symlink():
        if symlink_policy is SymlinkPolicy.REFUSE:
            raise SymlinkRefusedError(f"Refusing to follow symlink config target: {path}")
        return path.resolve(strict=False)
    return path


def sidecar_state_dir_for(target: Path, *, dir_name: str = ".tpk-companion") -> Path:
    """Return a sidecar state folder beside *target* (legacy companion layout)."""
    return target.parent / dir_name


def external_state_dir_for(target: Path, *, base_dir: Path | None = None) -> Path:
    """Return a non-polluting per-directory state folder under TokenPak home.

    Scoping by a SHA-256 prefix of *target*'s resolved parent avoids collisions
    between identically named config files in different directories while
    keeping lock and ownership files out of user project repositories.
    """
    if base_dir is None:
        from tokenpak import _paths

        root = _paths.write_home() / "companion" / "ownership"
    else:
        root = base_dir
    parent_key = str(target.parent.resolve(strict=False))
    bucket = hashlib.sha256(parent_key.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return root / bucket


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
def locked(
    path: Path,
    *,
    timeout: float | None = None,
    state_dir: Path | None = None,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
    acquire_fn: Callable[..., Callable[[], None] | None] | None = None,
) -> Iterator[Path]:
    """Hold the interprocess lock for *path*'s resolved target; yield that target.

    Callers read, merge, and write (or delete) the yielded path inside the
    ``with`` block. Raises :class:`ConfigBusyError` (an ``OSError``) when the
    lock stays held past *timeout* seconds.
    """
    target = resolve_write_target(path, symlink_policy=symlink_policy)
    lock_dir = state_dir if state_dir is not None else external_state_dir_for(target)
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / f"{target.name}{_LOCK_SUFFIX}"
    fd = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        wait = LOCK_TIMEOUT_SECONDS if timeout is None else timeout
        acquirer = _acquire if acquire_fn is None else acquire_fn
        release = acquirer(fd, deadline=time.monotonic() + wait, target=target)
        try:
            _parts.clear(target)
            yield target
        finally:
            if release is not None:
                with contextlib.suppress(OSError):
                    release()
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def atomic_write_bytes(
    path: Path,
    data: bytes,
    *,
    mode: int | None = None,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
    before_replace: Callable[[Path], None] | None = None,
) -> Path:
    """Atomically write raw *data* to *path* with fsync and temp cleanup."""
    target = resolve_write_target(path, symlink_policy=symlink_policy)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(".tmp", _parts.prefix(target), target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            with contextlib.suppress(OSError):
                os.chmod(tmp, mode)
        if before_replace is not None:
            before_replace(target)
        os.replace(tmp, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()
    return target


def atomic_write_text(
    path: Path,
    content: str,
    *,
    mode: int | None = None,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
    before_replace: Callable[[Path], None] | None = None,
) -> Path:
    """Atomically write UTF-8 text to *path* according to *symlink_policy*.

    Raises ``ValueError`` before touching the filesystem if *content* cannot be
    encoded as UTF-8 (for example, lone surrogates).
    """
    try:
        encoded = content.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"{path} content cannot be encoded as UTF-8; left unchanged") from None
    return atomic_write_bytes(
        path,
        encoded,
        mode=mode,
        symlink_policy=symlink_policy,
        before_replace=before_replace,
    )


def latest_owner_backup(path: Path, *, backup_dir: Path | None = None) -> Path | None:
    """Return the newest ``<name>.bak.<ns>`` backup for *path*, or legacy ``<name>.bak``."""
    directory = backup_dir if backup_dir is not None else path.parent
    if not directory.exists():
        return None
    legacy = directory / f"{path.name}.bak"
    prefix = f"{legacy.name}."
    backups = (
        candidate
        for candidate in directory.glob(f"{prefix}*")
        if candidate.name[len(prefix) :].isascii()
        and candidate.name[len(prefix) :].isdigit()
        and candidate.is_file()
    )
    return max(
        backups,
        key=lambda candidate: int(candidate.name[len(prefix) :]),
        default=legacy if legacy.is_file() else None,
    )


def create_owner_backup(
    path: Path,
    *,
    backup_dir: Path | None = None,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
) -> Path | None:
    """Create an exclusive owner-only (``0o600``) timestamped backup of *path*.

    Never overwrites an existing backup snapshot. Returns ``None`` if the
    target file does not exist.
    """
    target = resolve_write_target(path, symlink_policy=symlink_policy)
    if not target.is_file():
        return None
    dest_dir = backup_dir if backup_dir is not None else target.parent
    dest_dir.mkdir(parents=True, exist_ok=True)

    latest = latest_owner_backup(target, backup_dir=dest_dir)
    timestamp = time.time_ns()
    prefix = f"{target.name}.bak."
    if latest is not None and latest.name.startswith(prefix):
        suffix = latest.name[len(prefix) :]
        if suffix.isascii() and suffix.isdigit():
            timestamp = max(timestamp, int(suffix) + 1)

    while True:
        bak = dest_dir / f"{prefix}{timestamp}"
        try:
            fd = os.open(str(bak), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            timestamp += 1
        else:
            break

    try:
        with os.fdopen(fd, "wb") as backup, target.open("rb") as source:
            shutil.copyfileobj(source, backup)
            backup.flush()
            os.fsync(backup.fileno())
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            bak.unlink()
        raise
    return bak


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"number {text[:40]} is too large to write back unchanged")
    return value


_MAX_JSON_NESTING_DEPTH = 512


def _exceeds_json_depth(data: Any, *, max_depth: int = _MAX_JSON_NESTING_DEPTH) -> bool:
    """Return True if *data* nests JSON containers deeper than *max_depth* (iterative)."""
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        value, depth = stack.pop()
        if depth > max_depth:
            return True
        if isinstance(value, dict):
            next_depth = depth + 1
            for item in value.values():
                if isinstance(item, (dict, list, tuple)):
                    stack.append((item, next_depth))
        elif isinstance(value, (list, tuple)):
            next_depth = depth + 1
            for item in value:
                if isinstance(item, (dict, list, tuple)):
                    stack.append((item, next_depth))
    return False


def parse_json_object_bytes(
    raw: bytes,
    path: Path,
    *,
    allow_empty: bool = True,
    reject_unencodable: bool = False,
    reject_duplicates: bool = False,
) -> dict[str, Any]:
    """Parse a JSON object directly from *raw* bytes with strict validation.

    Fails closed (raises ``ValueError``) if *raw* is not UTF-8, contains invalid
    or too deeply nested JSON, contains non-finite numbers (``NaN``, ``Infinity``,
    ``1e400``), or has a non-object root. When *reject_unencodable* is ``True``,
    also rejects strings/keys containing escaped lone surrogates that UTF-8
    cannot encode. With *reject_duplicates* also an object that has a key two
    times: only the last value stays when the data is written again.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path} is not valid UTF-8: {exc}") from exc
    if allow_empty and not text.strip():
        return {}
    try:
        parsed = json.loads(
            text,
            parse_constant=_refuse_constant,
            parse_float=_finite_float,
            object_pairs_hook=_unique if reject_duplicates else None,
        )
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"{path} contains invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ValueError(f"{path} root must be a JSON object")
    if _exceeds_json_depth(parsed):
        raise ValueError(f"{path} exceeds maximum JSON nesting depth; left unchanged")
    if reject_unencodable:
        bad_where = _unencodable_at(parsed)
        if bad_where is not None:
            raise ValueError(
                f"{path} contains text that cannot be encoded as UTF-8 at {bad_where}; left unchanged"
            )
    return parsed


def read_json_object(
    path: Path,
    *,
    allow_empty: bool = True,
    reject_unencodable: bool = False,
    reject_duplicates: bool = False,
) -> dict[str, Any]:
    """Read a JSON object from *path*, returning ``{}`` when absent or blank.

    Fails closed (raises ``ValueError``) if an existing non-empty file is not
    UTF-8, contains invalid or too deeply nested JSON, contains non-finite
    numbers (``NaN``, ``Infinity``, ``1e400``), or has a non-object root.
    """
    if not path.exists():
        return {}
    return parse_json_object_bytes(
        path.read_bytes(),
        path,
        allow_empty=allow_empty,
        reject_unencodable=reject_unencodable,
        reject_duplicates=reject_duplicates,
    )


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
        elif isinstance(value, (list, tuple)):
            stack.extend((f"{where}[{i}]", item) for i, item in reversed(list(enumerate(value))))
    return None


def _serialize_json_object(path: Path, data: dict[str, Any]) -> str:
    """Validate and serialize *data* as deterministic indented UTF-8 JSON text."""
    if not isinstance(data, dict):
        raise ValueError(f"{path} root must be a JSON object")
    if _exceeds_json_depth(data):
        raise ValueError(f"{path} exceeds maximum JSON nesting depth; left unchanged")
    try:
        serialized = json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    except ValueError:
        raise ValueError(
            f"{path} would hold a number that is not finite, which JSON cannot hold; left unchanged"
        ) from None
    except RecursionError:
        raise ValueError(f"{path} exceeds maximum JSON nesting depth; left unchanged") from None
    try:
        serialized.encode("utf-8")
    except UnicodeEncodeError:
        where = _unencodable_at(data) or "$"
        raise ValueError(
            f"{path} would hold text that cannot be encoded as UTF-8 at {where}; left unchanged"
        ) from None
    return serialized


def write_json_object(
    path: Path,
    data: dict[str, Any],
    *,
    mode: int | None = None,
    symlink_policy: SymlinkPolicy = SymlinkPolicy.PRESERVE_WRITE_TARGET,
    before_replace: Callable[[Path], None] | None = None,
) -> Path:
    """Serialize *data* as deterministic indented UTF-8 JSON and write atomically.

    Raises ``ValueError`` naming the JSON path of the first text that UTF-8
    cannot encode (such as a lone surrogate), and for a number that is not
    finite (which JSON cannot hold), before touching the file.
    """
    serialized = _serialize_json_object(path, data)
    return atomic_write_text(
        path,
        serialized,
        mode=mode,
        symlink_policy=symlink_policy,
        before_replace=before_replace,
    )


def remove_or_empty(target: Path, original: Path) -> str:
    """Delete *target*, or empty it when *original* is a symlink to it."""
    if original.is_symlink():
        write_json_object(target, {})
        return f"cleared {original} (symlink preserved)"
    target.unlink()
    return f"deleted {original}"


# Internal plumbing shared across companion and harness implementations;
# excluded from the frozen public API snapshot until stabilized.
__all__: list[str] = []
