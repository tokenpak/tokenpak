# SPDX-License-Identifier: Apache-2.0
"""Bounded, read-only counts for offline repair. No prompt or path output."""

from __future__ import annotations

import ctypes
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from pathlib import Path

from ._paths import LEGACY_DIRNAME

__all__: list[str] = []

_CLIENTS = {
    "claude": ".claude/settings.json",
    "codex": ".codex/config.toml",
    "codex_guidance": ".codex/AGENTS.md",
    "gemini": ".gemini/settings.json",
    "cursor": ".cursor/settings.json",
    "continue_yaml": ".continue/config.yaml",
}
_PRESENCE = {
    "backups": "backups",
    "journal": "companion/journal.db",
    "monitor": "monitor.db",
    "telemetry": "telemetry.db",
    "request_log": "requests.jsonl",
    "context_store": "ctx_store.db",
}
_OVERRIDES = (
    "TOKENPAK_UPSTREAM_RECOVERY_DIR",
    "TOKENPAK_EXECUTION_LEDGER_DB",
    "TOKENPAK_SPEND_GUARD_AUDIT_DB",
    "TOKENPAK_GUARD_AUDIT_DB",
    "TOKENPAK_DB",
    "TOKENPAK_MONITOR_DB",
    "TOKENPAK_COMPANION_JOURNAL_DIR",
)
_MAX_DATABASE = 16 * 1024 * 1024
_MAX_ENTRIES = 256
_MAX_RECORD = 64 * 1024
_MAX_TOTAL = 2 * 1024 * 1024
_SKIP = (OSError, ValueError, RecursionError, sqlite3.Error, OverflowError)


def _is_remote_windows_drive(path: Path) -> bool:
    """Return True when *path* sits on a Windows network-mapped drive (DRIVE_REMOTE)."""
    if os.name != "nt":
        return False
    drive = path.drive
    if len(drive) == 2 and drive[1] == ":":
        try:
            # DRIVE_REMOTE == 4; local kernel query performs no network I/O.
            return int(ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")) == 4
        except (AttributeError, OSError, ValueError):
            return True
    return False


def _assert_local_path(path: Path) -> None:
    """Reject relative, traversal, UNC/network, and remote-drive paths before any stat."""
    raw = str(path)
    if (
        not path.is_absolute()
        or raw.startswith(("\\\\", "//"))
        or path.drive.startswith(("\\\\", "//"))
        or ".." in path.parts
        or _is_remote_windows_drive(path)
    ):
        raise ValueError("Indirect or network location")


def _checked_ancestors(path: Path) -> None:
    """Validate every existing ancestor of *path* is a real, non-reparse local directory."""
    _assert_local_path(path)
    for part in reversed(path.parents):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Indirect location")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unexpected parent")


def _checked(path: Path, *, directory: bool = False) -> os.stat_result | None:
    _assert_local_path(path)
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            return None
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Indirect location")
        if part != path or directory:
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Unexpected parent")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Indirect or non-regular record")
    return info


def cursor_settings_path() -> Path | None:
    """Canonical local Cursor User/settings.json resolver.

    Validates every candidate location (including APPDATA on Windows and
    XDG_CONFIG_HOME / ~/.config on Linux) against UNC/network paths and
    reparse/symlink ancestors BEFORE touching the filesystem. Prefers any
    candidate directory containing ``settings.json`` or an ownership receipt so
    an empty ``Cursor/User`` never shadows ``cursor/User/settings.json``.
    Raises ``ValueError`` for indirect/network locations or ambiguous multiple
    Cursor configurations.
    """
    home = Path.home()
    raw_candidates: list[Path] = []
    if sys.platform == "darwin":
        raw_candidates.append(home / "Library/Application Support/Cursor/User/settings.json")
    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA", "").strip()
        if appdata:
            raw_candidates.append(Path(appdata) / "Cursor" / "User" / "settings.json")
    else:
        xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg and os.path.isabs(xdg):
            xdg_root = Path(xdg)
            raw_candidates.append(xdg_root / "Cursor" / "User" / "settings.json")
            raw_candidates.append(xdg_root / "cursor" / "User" / "settings.json")
        raw_candidates.append(home / ".config" / "Cursor" / "User" / "settings.json")
        raw_candidates.append(home / ".config" / "cursor" / "User" / "settings.json")

    candidates: list[Path] = list(dict.fromkeys(raw_candidates))
    existing_dirs: list[tuple[os.stat_result, Path]] = []
    active_configs: list[tuple[os.stat_result, Path]] = []
    for candidate in candidates:
        parent_info = _checked(candidate.parent, directory=True)
        if parent_info is None:
            continue
        if not any(os.path.samestat(info, parent_info) for info, _ in existing_dirs):
            existing_dirs.append((parent_info, candidate))
        receipt = candidate.with_name(candidate.name + ".tpk-repair.json")
        has_cfg = _checked(candidate) is not None
        has_receipt = _checked(receipt) is not None
        if has_cfg or has_receipt:
            if not any(os.path.samestat(info, parent_info) for info, _ in active_configs):
                active_configs.append((parent_info, candidate))

    if len(active_configs) > 1:
        raise ValueError("Ambiguous multiple Cursor configurations")
    if len(active_configs) == 1:
        return active_configs[0][1]
    if existing_dirs:
        return existing_dirs[0][1]
    return None


def _same(before: os.stat_result, after: os.stat_result | None) -> bool:
    return (
        after is not None
        and os.path.samestat(before, after)
        and before.st_size == after.st_size
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_nlink == after.st_nlink
    )


def _read(path: Path, before: os.stat_result, limit: int) -> bytes:
    if before.st_size > limit:
        raise ValueError("Read limit")
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if not _same(before, os.fstat(stream.fileno())):
            raise ValueError("Changed before read")
        data = stream.read(before.st_size + 1)
        if len(data) != before.st_size or not _same(before, _checked(path)):
            raise ValueError("Changed during read")
    return data


def _unique(pairs: list[tuple[str, object]]) -> dict:
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Ambiguous record")
    return record


def _recovery(folder: Path, counts: dict, issues: set[str]) -> None:
    before = _checked(folder, directory=True)
    if not before:
        return
    counts.update(
        recovery_records=0, recovery_previews=0, recovery_full_bodies=0, skipped_records=0
    )
    budget = _MAX_TOTAL
    with os.scandir(folder) as entries:
        for index, entry in enumerate(entries):
            if index >= _MAX_ENTRIES or budget <= 0:
                issues.add("recovery_limit")
                break
            if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}\.json", entry.name):
                issues.add("other_recovery_files")
                continue
            try:
                path = folder / entry.name
                info = _checked(path)
                if not info or info.st_size > min(_MAX_RECORD, budget):
                    raise ValueError("Record unavailable")
                budget -= info.st_size
                record = json.loads(
                    _read(path, info, _MAX_RECORD).decode(), object_pairs_hook=_unique
                )
                if (
                    type(record) is not dict
                    or record.get("request_id") != path.stem
                    or type(record.get("body_bytes")) is not int
                    or record["body_bytes"] < 0
                    or type(record.get("body_sha256")) is not str
                    or not (
                        re.fullmatch(r"[0-9a-f]{64}", record["body_sha256"])
                        or record["body_bytes"] == 0
                        and record["body_sha256"] == ""
                    )
                    or type(record.get("body_preview_utf8", "")) is not str
                    or type(record.get("body_utf8", "")) is not str
                ):
                    raise ValueError("Unrecognized recovery record")
                counts["recovery_records"] += 1
                counts["recovery_previews"] += bool(record.get("body_preview_utf8"))
                counts["recovery_full_bodies"] += bool(record.get("body_utf8"))
            except _SKIP:
                counts["skipped_records"] += 1
                issues.add("unverified_recovery_records")
    if not _same(before, _checked(folder, directory=True)):
        issues.add("recovery_changed")


# Never return stored text, identifiers, costs, error messages, or a blob.
# Length counts compressed and uncompressed non-empty bodies without inflating them.
_GUARD = {
    "pending_requests": (
        ("holds", "live_holds", "hold_bodies", "terminal_bodies", "unknown_holds"),
        """SELECT count(*),
        count(CASE WHEN status='pending' AND typeof(expires_at) IN ('integer','real') AND expires_at > :now THEN 1 END),
        count(CASE WHEN length(raw_request_blob)>0 THEN 1 END),
        count(CASE WHEN length(raw_request_blob)>0 AND
          (status IN ('expired','discarded','consumed','retired','transferred') OR
           (status='pending' AND typeof(expires_at) IN ('integer','real') AND expires_at <= :now)) THEN 1 END),
        count(CASE WHEN status IS NULL OR status NOT IN ('pending','expired','discarded','consumed','retired','transferred')
            OR typeof(expires_at) NOT IN ('integer','real') OR typeof(raw_request_blob)!='blob' THEN 1 END)
        FROM pending_requests""",
    ),
    "context_approvals": (("approvals",), "SELECT count(*) FROM context_approvals"),
    "expired_approval_uses": (("approval_uses",), "SELECT count(*) FROM expired_approval_uses"),
    "budget_reservations": (
        ("reservations", "unsettled_reservations"),
        """SELECT count(*), count(CASE WHEN status IS NULL OR status NOT IN ('settled','released')
        THEN 1 END) FROM budget_reservations""",
    ),
}
_EXECUTION = {
    "execution_plans": (
        ("execution_plans", "in_flight", "failed_plans"),
        """SELECT count(*), count(CASE WHEN status='in_flight' THEN 1 END),
        count(CASE WHEN status='failed' THEN 1 END) FROM execution_plans""",
    )
}


def _aggregate(data: bytes, tables: dict) -> dict:
    if not data.startswith(b"SQLite format 3\x00") or len(data) < 512:
        raise ValueError("Invalid database")
    # deserialize() cannot open a WAL-mode image. Only after checking there
    # are no side files, use the rollback format in the private copy alone.
    if data[18:20] == b"\x02\x02":
        data = data[:18] + b"\x01\x01" + data[20:]
    counts = {}
    with closing(sqlite3.connect(":memory:")) as db:
        if not hasattr(db, "deserialize"):
            raise ValueError("In-memory snapshot unavailable")
        db.deserialize(data)
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, _MAX_DATABASE)
        db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
        db.execute("PRAGMA temp_store=MEMORY")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        steps = iter(range(2000))
        db.set_progress_handler(lambda: next(steps, None) is None, 1000)
        now = time.time()
        for name, (columns, sql) in tables.items():
            schema = db.execute(
                "SELECT type,sql LIKE 'CREATE TABLE%' FROM sqlite_master WHERE name=?", (name,)
            ).fetchone()
            if schema is None:
                continue
            if schema != ("table", 1):
                raise ValueError("Not an ordinary table")
            if any(column[-1] for column in db.execute(f"PRAGMA table_xinfo({name})")):
                raise ValueError("Unsupported computed columns")
            row = db.execute(sql, {"now": now}).fetchone()
            counts.update(zip(columns, row))
    if not counts:
        raise ValueError("No recognized tables")
    return counts


def _database(path: Path, key: str, tables: dict, counts: dict, issues: set[str]) -> None:
    def sidecars() -> int:
        return sum(
            _checked(path.with_name(path.name + suffix)) is not None
            for suffix in ("-wal", "-shm", "-journal")
        )

    try:
        before = _checked(path)
        side_files = sidecars()
        if side_files:
            counts[key + "_side_files"] = side_files
            issues.add(key + "_side_files")
            return
        if before is None:
            return
        image = _read(path, before, _MAX_DATABASE)
        if sidecars() or not _same(before, _checked(path)):
            raise ValueError("Unstable snapshot")
        counts.update(_aggregate(image, tables))
        if counts.get("unknown_holds"):
            issues.add("unrecognized_hold_state")
    except _SKIP:
        issues.add(key + "_not_verified")


def _location(label: str, folder: Path) -> dict | None:
    issues: set[str] = set()
    counts: dict[str, int] = {}
    present = []
    try:
        if _checked(folder, directory=True) is None:
            return None
        _database(folder / "spend_guard.db", "guard", _GUARD, counts, issues)
        _database(folder / "execution_ledger.db", "execution", _EXECUTION, counts, issues)
        for category, relative in _PRESENCE.items():
            try:
                if _checked(folder / relative, directory=category == "backups"):
                    present.append(category)
            except _SKIP:
                issues.add(category + "_not_verified")
        _recovery(folder / "recovery/upstream", counts, issues)
    except _SKIP:
        issues.add("indirect_or_unreadable_location")
    return {
        "location": label,
        "status": "partial" if issues else "observed",
        "counts": counts,
        "presence_only": present,
        "uncertainties": sorted(issues),
    }


def inventory() -> dict:
    """Only allowlisted local homes and stores. Never search arbitrary directories."""
    root = Path.home()
    checks = []
    limits = ["allowlisted_stores_only", "exports_and_external_copies_not_checked", "no_disposal"]
    if any(os.environ.get(key, "").strip() for key in _OVERRIDES):
        limits.append("store_overrides_not_checked")
    for client, relative in _CLIENTS.items():
        try:
            if _checked(root / relative):
                checks.append(client)
        except _SKIP:
            checks.append(client)
            if "indirect_client_settings" not in limits:
                limits.append("indirect_client_settings")
    try:
        cursor_cfg = cursor_settings_path()
        if cursor_cfg is not None:
            cursor_receipt = cursor_cfg.with_name(cursor_cfg.name + ".tpk-repair.json")
            if _checked(cursor_cfg) or _checked(cursor_receipt):
                if "cursor" not in checks:
                    checks.append("cursor")
    except _SKIP:
        if "cursor" not in checks:
            checks.append("cursor")
        if "indirect_client_settings" not in limits:
            limits.append("indirect_client_settings")
    locations = {"canonical": root / ".tpk", "legacy": root / LEGACY_DIRNAME}
    selected = os.environ.get("TOKENPAK_HOME", "").strip()
    if selected:
        path = Path(selected)
        if path.parts and path.parts[0] == "~":
            path = root.joinpath(*path.parts[1:])
        if path not in locations.values():
            locations["selected"] = path
    storage = [row for label, folder in locations.items() if (row := _location(label, folder))]
    return {"manual_checks": checks, "storage": storage, "inventory_limits": limits}
