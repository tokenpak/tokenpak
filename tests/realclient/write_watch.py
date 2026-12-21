# SPDX-License-Identifier: Apache-2.0
"""Filesystem snapshot and write-watch helpers for P0 real-client qualification.

Captures SHA-256 manifests of client homes and arbitrary roots outside a
disposable ``TOKENPAK_HOME`` so qualification tests can prove zero unintended
writes to real or disposable client homes (requirements R1/R3/A1).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class FileEntry:
    """Digest metadata for a single filesystem entry."""

    rel_path: str
    kind: str  # "file" | "symlink"
    sha256: str
    size: int


@dataclass(frozen=True)
class TreeDiff:
    """Differences between two filesystem snapshots."""

    added: tuple[str, ...]
    modified: tuple[str, ...]
    removed: tuple[str, ...]

    @property
    def is_clean(self) -> bool:
        return not (self.added or self.modified or self.removed)

    def format_summary(self) -> str:
        parts: list[str] = []
        if self.added:
            parts.append(f"added({len(self.added)}): {', '.join(self.added[:10])}")
        if self.modified:
            parts.append(f"modified({len(self.modified)}): {', '.join(self.modified[:10])}")
        if self.removed:
            parts.append(f"removed({len(self.removed)}): {', '.join(self.removed[:10])}")
        return "; ".join(parts) if parts else "clean (0 changes)"


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _is_under_any(path: Path, excluded: tuple[Path, ...]) -> bool:
    for root in excluded:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def snapshot_tree(
    roots: Iterable[Path],
    *,
    exclude_roots: Iterable[Path] = (),
) -> dict[str, FileEntry]:
    """Snapshot every regular file and symlink under *roots*, skipping *exclude_roots*."""
    excluded = tuple(Path(p).resolve() for p in exclude_roots)
    entries: dict[str, FileEntry] = {}

    for raw_root in roots:
        root = Path(raw_root)
        if not root.exists():
            continue
        resolved_root = root.resolve()
        if _is_under_any(resolved_root, excluded):
            continue

        for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
            current = Path(dirpath)
            if _is_under_any(current, excluded):
                dirnames[:] = []
                continue
            # Prune excluded subdirectories before descending.
            dirnames[:] = [
                d for d in sorted(dirnames) if not _is_under_any((current / d).resolve(), excluded)
            ]
            for name in sorted(filenames):
                full = current / name
                key = str(full)
                if full.is_symlink():
                    try:
                        target = os.readlink(full)
                    except OSError:
                        target = "<unreadable-symlink>"
                    entries[key] = FileEntry(
                        rel_path=key,
                        kind="symlink",
                        sha256=hashlib.sha256(
                            target.encode("utf-8", "surrogateescape")
                        ).hexdigest(),
                        size=len(target),
                    )
                    continue
                if _is_under_any(full, excluded):
                    continue
                try:
                    sha, size = _hash_file(full)
                except OSError:
                    # Locked/transient file (e.g. SQLite WAL on Windows); record stat fallback.
                    try:
                        st = full.stat()
                        sha = f"unreadable:{st.st_mtime_ns}:{st.st_size}"
                        size = st.st_size
                    except OSError:
                        continue
                entries[key] = FileEntry(rel_path=key, kind="file", sha256=sha, size=size)
    return entries


def diff_snapshots(
    before: dict[str, FileEntry],
    after: dict[str, FileEntry],
    *,
    ignore_prefixes: Iterable[str] = (),
) -> TreeDiff:
    """Compute added, modified, and removed paths between two snapshots."""
    ignored = tuple(os.path.normcase(str(Path(p))) for p in ignore_prefixes)

    def _ignored(path_str: str) -> bool:
        if not ignored:
            return False
        norm = os.path.normcase(path_str)
        return any(norm.startswith(pref) for pref in ignored)

    before_keys = {k for k in before if not _ignored(k)}
    after_keys = {k for k in after if not _ignored(k)}

    added = tuple(sorted(after_keys - before_keys))
    removed = tuple(sorted(before_keys - after_keys))
    modified = tuple(
        sorted(
            k
            for k in (before_keys & after_keys)
            if before[k].sha256 != after[k].sha256 or before[k].kind != after[k].kind
        )
    )
    return TreeDiff(added=added, modified=modified, removed=removed)


def real_home_dir() -> Path:
    """Return the user's real home directory even when root tests/conftest.py redirects HOME."""
    try:
        from tests import conftest as _root_conftest

        real = getattr(_root_conftest, "_REAL_HOME", None)
        if isinstance(real, Path):
            return real
    except Exception:
        pass
    return Path.home()


_REAL_HOME_SKIP_DIRS = frozenset(
    {
        ".sandbox",
        ".sandbox-bin",
        ".tmp",
        "antigravity",
        "antigravity-backup",
        "antigravity-cli",
        "antigravity-ide",
        "backups",
        "bin",
        "brain",
        "cache",
        "chrome",
        "debug",
        "downloads",
        "file-history",
        "history",
        "logs",
        "node_modules",
        "paste-cache",
        "sandbox",
        "shell-snapshots",
        "sqlite",
        "statsig",
        "telemetry",
        "tmp",
        "todos",
        "__pycache__",
    }
)

# Real credential and OAuth files are NEVER read or hashed by P0 tests — only
# their existence is recorded (per P0 safety spec).
_CREDENTIAL_FILENAMES = frozenset(
    {
        "auth.json",
        ".credentials.json",
        "credentials.json",
        "oauth_creds.json",
        "mcp-oauth-tokens.json",
        "google_accounts.json",
        "tokens.json",
    }
)
_CREDENTIAL_SUFFIXES = frozenset({".key", ".pem", ".p12", ".pfx"})


def _record_real_file(full: Path, entries: dict[str, FileEntry]) -> None:
    if full.suffix.lower() in (
        ".sqlite",
        ".sqlite-wal",
        ".sqlite-shm",
        ".db",
        ".db-wal",
        ".db-shm",
        ".log",
        ".jsonl",
        ".exe",
        ".dll",
    ):
        return
    key = str(full)
    if full.name.lower() in _CREDENTIAL_FILENAMES or full.suffix.lower() in _CREDENTIAL_SUFFIXES:
        entries[key] = FileEntry(
            rel_path=key,
            kind="credential_present",
            sha256="redacted",
            size=0,
        )
        return
    try:
        if full.is_symlink():
            target = os.readlink(full)
            entries[key] = FileEntry(
                rel_path=key,
                kind="symlink",
                sha256=hashlib.sha256(target.encode("utf-8", "surrogateescape")).hexdigest(),
                size=len(target),
            )
        else:
            st = full.stat()
            if st.st_size > 2 * 1024 * 1024:
                entries[key] = FileEntry(
                    rel_path=key,
                    kind="file",
                    sha256=f"stat:{st.st_mtime_ns}:{st.st_size}",
                    size=st.st_size,
                )
            else:
                sha, size = _hash_file(full)
                entries[key] = FileEntry(rel_path=key, kind="file", sha256=sha, size=size)
    except OSError:
        return


# Large history/plugin directories where hashing thousands of historical files
# would exceed test timeouts: record a fast directory-listing digest (entry
# names + mtime_ns + size) instead of opening every historical file.
_FAST_DIR_SUMMARY_NAMES = frozenset({"plugins", "projects", "sessions"})


def _record_dir_listing_digest(directory: Path, entries: dict[str, FileEntry]) -> None:
    """Record a fast non-reading listing digest for *directory* so any new/changed file is caught."""
    try:
        items = sorted(os.scandir(directory), key=lambda e: e.name)
    except OSError:
        return
    parts: list[str] = []
    for item in items:
        try:
            st = item.stat(follow_symlinks=False)
            parts.append(f"{item.name}:{st.st_size}:{st.st_mtime_ns}")
        except OSError:
            parts.append(item.name)
    key = f"dir:{directory}"
    digest = hashlib.sha256("\n".join(parts).encode("utf-8", "surrogateescape")).hexdigest()
    entries[key] = FileEntry(rel_path=key, kind="dir_listing", sha256=digest, size=len(items))


def snapshot_real_client_configs(roots: Iterable[Path]) -> dict[str, FileEntry]:
    """Fast SHA-256 manifest of real client config/hook/MCP/rules/skill files (never reads creds).

    Note: active concurrent Claude Code sessions write ``~/.claude.json`` and
    ``~/.claude/sessions/``; run P0 qualification while no unrelated interactive
    Claude Code session is actively mutating those paths to avoid false diffs.
    """
    entries: dict[str, FileEntry] = {}
    for raw_root in roots:
        root = Path(raw_root)
        if not root.exists():
            continue
        resolved = root.resolve()
        if resolved.is_file() or resolved.is_symlink():
            _record_real_file(resolved, entries)
            continue
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            current = Path(dirpath)
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                dl = d.lower()
                if dl in _REAL_HOME_SKIP_DIRS:
                    continue
                if dl in _FAST_DIR_SUMMARY_NAMES:
                    _record_dir_listing_digest(current / d, entries)
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs
            for name in sorted(filenames):
                _record_real_file(current / name, entries)
    return entries


def real_user_client_homes() -> list[Path]:
    """Return existing real client-home folders and config files for read-only verification."""
    home = real_home_dir()
    candidates = [
        home / ".codex",
        home / ".claude",
        home / ".claude.json",
        home / ".gemini",
        home / ".agents",
    ]
    for path in sorted(home.glob(".antigravity*")):
        if path.is_dir():
            candidates.append(path)
    return [p for p in candidates if p.exists()]
