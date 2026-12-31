# SPDX-License-Identifier: Apache-2.0
"""``tokenpak cleanup``: free disk space in the TokenPak home.

Without ``--apply`` it only shows what it would do. The rules are in
:mod:`tokenpak.core.runtime._cleanup_plan`. What it cannot check, it keeps.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import signal
import sqlite3
import stat
import sys
import threading
import time
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

from tokenpak import _paths
from tokenpak.core._shell_quote import _quote_cli
from tokenpak.core.runtime import _cleanup_plan as _plan
from tokenpak.core.runtime._cleanup_plan import BUSY, RECLAIMABLE, RETAINED, UNVERIFIABLE, Target
from tokenpak.core.runtime._storage_safety import is_link

if TYPE_CHECKING:
    from tokenpak.proxy.tokenpak_guard._historical import Unfinished

__all__: list[str] = []

_PARTIAL = "partial"
_HANDOFFS = "handoffs"
_AUTOMATIC = "automatic_handoffs"
_AUTOMATIC_DAYS = 30  # From the last time that TokenPak wrote the file.
_PREVIEW = "upstream_preview"
_GUARD_HISTORY = "guard_history"
_GUARD_INELIGIBLE = "guard_history_ineligible"
_GUARD_SCRUB = "guard_scrub"
_UNFINISHED = "unfinished_spending"
_TITLES = {
    _plan.FOLDER: "Launch folders",
    _HANDOFFS: "Handoffs",
    _AUTOMATIC: f"Automatic handoffs, which can go after {_AUTOMATIC_DAYS} days",
    _PREVIEW: "Earlier failed request recordings",
    _GUARD_HISTORY: "Earlier TokenPakGuard held requests",
    _GUARD_INELIGIBLE: "Retained TokenPakGuard records with stored content",
    _GUARD_SCRUB: "TokenPakGuard physical scrub",
    _UNFINISHED: "Unfinished spending records",
    _plan.ROWS: "Old requests",
    _plan.DATABASE: "Databases",
}


def run_cleanup(
    *,
    apply: bool,
    yes: bool,
    older_than: Optional[str],
    output_json: bool,
    recovery_records: Optional[list[str]] = None,
    guard_records: Optional[list[str]] = None,
    guard_store: Optional[str] = None,
    scrub_guard: bool = False,
    show_policy: bool = False,
    unfinished_spending: bool = False,
) -> int:
    """Show or do the cleanup. Return the exit code."""
    if unfinished_spending and (
        older_than or recovery_records or guard_records or scrub_guard or show_policy
    ):
        return _refuse(
            "Use --unfinished-spending on its own (optionally with --guard-store, --apply, "
            "--yes, --json). Nothing was changed.",
            output_json,
        )
    if show_policy:
        if apply or older_than or recovery_records or guard_records or guard_store or scrub_guard:
            return _refuse(
                "Use --policy on its own (optionally with --json). Nothing was changed.",
                output_json,
            )
        from tokenpak.proxy._retention_policy import (
            InvalidDLPModeError,
            build_retention_redaction_policy,
            format_retention_redaction_policy,
        )

        try:
            policy = build_retention_redaction_policy()
        except InvalidDLPModeError as exc:
            return _refuse(str(exc), output_json)
        if output_json:
            print(json.dumps(policy, indent=2))
        else:
            print(format_retention_redaction_policy(policy))
        return 0
    if guard_store is not None and not (guard_records or scrub_guard or unfinished_spending):
        if apply or older_than or recovery_records:
            return _refuse(
                "--guard-store requires --guard-record, --scrub-guard, --unfinished-spending, or "
                "a dry-run listing without --apply. Nothing was changed.",
                output_json,
            )
    if scrub_guard and (older_than or recovery_records or guard_records):
        return _refuse(
            "Use --scrub-guard on its own (optionally with --guard-store, --apply, --yes, --json). "
            "Nothing was changed.",
            output_json,
        )
    try:
        first_day = _first_day(older_than)
    except (ValueError, OverflowError) as exc:
        return _refuse(str(exc), output_json)
    if recovery_records and guard_records:
        return _refuse("Choose either --recovery-record or --guard-record.", output_json)
    explicit_guard_store = bool(
        guard_store is not None or any("@" in raw for raw in (guard_records or ()))
    )
    if recovery_records:
        if older_than:
            return _refuse("Choose either --recovery-record or --older-than.", output_json)
        names = set(recovery_records)
        targets = [
            item
            for item in _look_at_previews(_busy_proxy())
            if isinstance(item, _Preview) and item.path.name in names
        ]
        if len(targets) != len(names):
            return _refuse(
                "A selected recovery record could not be verified. Nothing was changed.",
                output_json,
            )
    elif guard_records:
        if older_than:
            return _refuse("Choose either --guard-record or --older-than.", output_json)
        targets_or_err = _select_guard_records(guard_records, guard_store=guard_store)
        if isinstance(targets_or_err, str):
            return _refuse(targets_or_err, output_json)
        targets = targets_or_err
    elif scrub_guard:
        scrub_or_err = _look_at_guard_scrub(_busy_proxy(), guard_store=guard_store)
        if isinstance(scrub_or_err, str):
            return _refuse(scrub_or_err, output_json)
        targets = scrub_or_err
    elif unfinished_spending:
        refusal = None if guard_store is None else _check_explicit_guard_store(guard_store)
        if refusal is not None:
            return _refuse(refusal, output_json)
        targets = _look_at_unfinished(_busy_proxy(), guard_store=guard_store)
    elif guard_store is not None:
        refusal = _check_explicit_guard_store(guard_store)
        if refusal is not None:
            return _refuse(refusal, output_json)
        proxy = _busy_proxy()
        targets = _look_at_guard_history(proxy, guard_store=guard_store)
        targets += _offer_unfinished(proxy, targets, guard_store=guard_store)
        _apply_guard_listing_hints(
            targets,
            guard_store=guard_store,
            explicit_store=explicit_guard_store,
        )
    else:
        targets = _look(first_day)
        _apply_guard_listing_hints(
            targets,
            guard_store=None,
            explicit_store=False,
        )
        for item in targets:
            if isinstance(item, _Preview) and item.state == RECLAIMABLE:
                item.state = RETAINED
                item.reason = f"select with --recovery-record={item.path.name}"
    ready = [target for target in targets if target.state == RECLAIMABLE]
    stopped = False
    if apply and ready:
        if not yes:
            from tokenpak._interactive import _interactive_menu_allowed

            if output_json or not _interactive_menu_allowed():
                return _refuse(
                    "--apply needs --yes here, because nobody can answer a question. "
                    "Nothing was changed.",
                    output_json,
                )
            _show(
                targets,
                first_day,
                older_than,
                guard_store=guard_store,
                explicit_store=explicit_guard_store,
            )
            if not _ask(ready, first_day):
                print("  Cancelled. Nothing was changed.")
                return 1
        with _stop_between_steps() as stop:
            _do(targets, first_day, stop)
        stopped = stop.is_set()
        if stopped:
            print("\ncleanup: stopped. This is what is done:", file=sys.stderr)
    if output_json:
        print(json.dumps(_receipt(targets, apply, first_day), indent=2))
    else:
        _show(
            targets,
            first_day,
            older_than,
            applied=apply,
            guard_store=guard_store,
            explicit_store=explicit_guard_store,
        )
    if stopped:
        return 130
    if any(target.outcome in (_plan.FAILED, _PARTIAL) for target in targets):
        return 1
    if apply and unfinished_spending:
        if any(target.state in (BUSY, UNVERIFIABLE) for target in targets):
            return 1
    if apply and scrub_guard:
        if any(
            (target.kind == _GUARD_SCRUB and target.outcome != _plan.DONE)
            or target.state == UNVERIFIABLE
            for target in targets
        ):
            return 1
        if guard_store is not None and not targets:
            return 1
    return 0


def _first_day(older_than: Optional[str]) -> Optional[str]:
    """The first day whose requests stay, for ``30d``. Raise ``ValueError`` for another text."""
    if older_than is None:
        return None
    found = re.fullmatch(r"([0-9]{1,6})d", older_than.strip())
    if not found or not int(found[1]):
        raise ValueError(f"--older-than needs a number of days such as 30d, not {older_than!r}")
    from tokenpak.config.check import _guard_limits

    try:
        limits = _guard_limits()
    except (ValueError, OverflowError) as exc:
        text = f"{exc}".rstrip(". ")
        raise ValueError(
            f"{text}. A spend limit can count old requests, so nothing was changed. "
            "`tokenpak config validate` checks all settings."
        ) from None
    counted_s = max(limits.session_window_seconds, limits.rolling_caps_window_seconds)
    return _plan.first_day_to_keep(int(found[1]), counted_s)


# -- look --------------------------------------------------------------------


def _look(first_day: Optional[str]) -> list[Target]:
    folders = _plan.launch_folders()
    proxy = _busy_proxy()
    targets = folders + _look_at_handoffs() + _look_at_automatic_handoffs()
    targets += _look_at_previews(proxy) + _look_at_guard_history(proxy)
    targets += _offer_unfinished(proxy, targets)
    ledger, ledger_problem = _plan._probe_ledger_file()
    seen_db_paths: set[Path] = set()
    if ledger and ledger_problem is not None:
        targets.append(_plan.Target(_plan.DATABASE, ledger, UNVERIFIABLE, ledger_problem))
        seen_db_paths.add(ledger)
        if first_day:
            targets.append(_plan.Target(_plan.ROWS, ledger, UNVERIFIABLE, ledger_problem))
    elif ledger and first_day:
        targets.append(_plan.look_at_old_rows(ledger, first_day, proxy))
    for entry in _plan._planned_databases_for(None if ledger_problem is not None else ledger):
        if any(_plan._same_path(entry.path, seen) for seen in seen_db_paths):
            continue
        base = _plan.look_at_database(entry.path, _busy(entry.path, proxy, folders))
        targets.append(_DatabaseTarget(base, roles=entry.roles, guard_source=entry.guard_source))
    return targets


def _busy_proxy() -> Optional[str]:
    """Why a proxy of this home can have the databases open. ``None``: no proxy runs."""
    from tokenpak.cli.commands import uninstall
    from tokenpak.platform import process

    for pid_path in uninstall._proxy_pid_paths():
        pid = process.read_pid_file(pid_path)
        if pid is not None and process.pid_alive(pid):
            return f"the proxy runs (PID {pid}); stop it first with `tokenpak stop`"
    outcome, detail = uninstall._check_no_proxy()
    return detail if outcome == uninstall._OUTCOME_FAIL else None


def _busy_now() -> Optional[str]:
    """The same just before a deletion, which needs a lock that this process can take."""
    from tokenpak.cli.commands import uninstall

    return _busy_proxy() or uninstall._proxy_without_pid_file(create=True)


def _busy(path: Path, proxy: Optional[str], folders: list[Target]) -> Optional[str]:
    if path.name == _plan.JOURNAL and any(map(_plan.may_have_a_client, folders)):
        return "a client can still run and write to it"
    return proxy


class _DatabaseTarget(Target):
    """Database target preserving all planned roles/config source from discovery through apply."""

    def __init__(self, target: Target, *, roles: frozenset[str], guard_source: str = ""):
        super().__init__(
            target.kind,
            target.path,
            target.state,
            target.reason,
            target.bytes,
            target.count,
            target.outcome,
        )
        self.db_roles = roles
        self.guard_source = guard_source


class _AutomaticHandoff(Target):
    # What the file held at the look: a newer handoff of the session is never deleted.
    def __init__(self, path: Path, content: bytes):
        super().__init__(_AUTOMATIC, path, RECLAIMABLE, bytes=len(content))
        self.content = content


class _Preview(Target):
    # Keep the original file identity out of the public cleanup receipt.
    def __init__(self, path: Path, identity: tuple[int, int, bytes], proxy: Optional[str]):
        super().__init__(_PREVIEW, path, BUSY if proxy else RECLAIMABLE, proxy or "")
        self.identity = identity


def _look_at_previews(proxy: Optional[str]) -> list[Target]:
    """Old failure previews are eligible only while the proxy is stopped."""
    from tokenpak.proxy import _recovery_upgrade

    try:
        paths = _recovery_upgrade.previews()
    except OSError:
        return [
            Target(_PREVIEW, Path("recovery"), UNVERIFIABLE, "cannot verify the recovery directory")
        ]
    return [_Preview(path, identity, proxy) for path, identity in paths.items()]


class _GuardRecord(Target):
    # Keep opaque verification fingerprint out of the public receipt dataclass fields.
    def __init__(self, path: Path, pending_id: str, fingerprint: str, proxy: Optional[str]):
        super().__init__(_GUARD_HISTORY, path, BUSY if proxy else RECLAIMABLE, proxy or "")
        self.pending_id = pending_id
        self.fingerprint = fingerprint
        self.store_freed = 0  # Of the whole store, the same in each record of it.
        self.scrub_status = ""
        self.scrub_detail = ""


class _GuardIneligible(Target):
    # Metadata-only count of rows still holding content that are not eligible for disposal.
    def __init__(self, path: Path, ineligible_counts: dict[str, int], reasons: dict[str, str]):
        counts = dict(sorted(ineligible_counts.items()))
        total = sum(counts.values())
        breakdown = ", ".join(f"{reason}={count}" for reason, count in counts.items())
        detail = (
            f"{_count(total, 'row')} still {'holds' if total == 1 else 'hold'} content "
            f"(not eligible for historical disposal: {breakdown})"
        )
        super().__init__(_GUARD_INELIGIBLE, path, RETAINED, detail, count=total)
        self.ineligible_counts = counts
        self.reasons = reasons  # By record ID. Not in the receipt.


class _GuardScrubTarget(Target):
    # Retry target for physical WAL truncation and freelist compaction.
    def __init__(
        self,
        path: Path,
        proxy: Optional[str],
        identity: tuple[str, int, int],
    ):
        super().__init__(_GUARD_SCRUB, path, BUSY if proxy else RECLAIMABLE, proxy or "")
        self.identity = identity
        self.store_freed = 0
        self.scrub_status = ""
        self.scrub_detail = ""


_FOREIGN_STORE = (
    "the present settings do not use this store, and its limits are unknown here; run this "
    "command with TOKENPAK_HOME set to the home that uses it"
)


class _Unfinished(Target):
    # The old open spending records of one store, exactly as they were at the look.
    def __init__(
        self,
        path: Path,
        before: float,
        days: int,
        found: Unfinished,
        proxy: Optional[str],
        foreign: bool = False,
    ):
        super().__init__(
            _UNFINISHED, path, BUSY if proxy else RECLAIMABLE, proxy or "", count=found.count
        )
        if not found.count:
            self.state, self.reason = RETAINED, f"none is older than {days} days"
            if found.kept:
                self.reason = (
                    f"{_count(found.kept, 'record')} older than {days} days, but a limit can "
                    "still need the usage"
                )
        elif foreign:
            self.state, self.reason = RETAINED, _FOREIGN_STORE
        self.foreign = foreign
        self.before = before
        self.days = days
        self.found = found
        self.store_freed = 0
        self.scrub_status = ""
        self.scrub_detail = ""

    @property
    def text(self) -> str:
        """How many, how old and how much, for the list and for the question."""
        without = self.found.without_amount
        text = (
            f"{_count(self.count, 'unfinished spending record')} older than {self.days} days, "
            f"estimated ${self.found.amount_usd:,.2f} in total"
        )
        text += f" ({without:,} without an amount)" if without else ""
        return text + (f"; {self.found.kept:,} more must stay" if self.found.kept else "")


def _check_explicit_guard_store(guard_store: str) -> Optional[str]:
    """Return a refusal message if *guard_store* is missing or inaccessible, else None."""
    explicit = _to_candidate_path(guard_store)
    try:
        if not (explicit.exists() or is_link(explicit)):
            return f"Guard store {explicit} does not exist. Nothing was changed."
    except OSError:
        return f"Guard store {explicit} could not be accessed. Nothing was changed."
    return None


def _guard_needs_store_qualifier(
    store_paths: list[Path],
    *,
    guard_store: Optional[str],
    explicit_store: bool,
    has_unverifiable: bool = False,
) -> bool:
    """Shared rule for deciding when Guard CLI hints must preserve store qualification."""
    if explicit_store or guard_store is not None or has_unverifiable:
        return True
    store_keys = {_norm_path(p) for p in store_paths}
    default_keys = {_norm_path(p) for p in _guard_history_db_paths()}
    return len(store_keys) > 1 or len(default_keys) > 1 or not store_keys <= default_keys


def _apply_guard_listing_hints(
    targets: list[Target], *, guard_store: Optional[str], explicit_store: bool
) -> None:
    """Retain listed Guard records and annotate each with an unambiguous selection hint."""
    records = [item for item in targets if isinstance(item, _GuardRecord)]
    if not records:
        return
    guard_id_counts = Counter(item.pending_id for item in records)
    has_unverifiable = any(
        item.kind == _GUARD_HISTORY and item.state == UNVERIFIABLE for item in targets
    )
    qualify = _guard_needs_store_qualifier(
        [item.path for item in records],
        guard_store=guard_store,
        explicit_store=explicit_store,
        has_unverifiable=has_unverifiable,
    )
    for item in records:
        if item.state != RECLAIMABLE:
            continue
        item.state = RETAINED
        if qualify or guard_id_counts[item.pending_id] > 1:
            item.reason = (
                f"select with --guard-record={_quote_cli(f'{item.pending_id}@{item.path}')}"
            )
        else:
            item.reason = f"select with --guard-record={item.pending_id}"


def _norm_path(path: Path) -> str:
    """Normalize *path* lexically without resolving symlinks."""
    raw = str(path)
    if raw.startswith("\\\\"):
        return os.path.normcase(raw)
    return os.path.normcase(os.path.normpath(str(path.absolute())))


def _same_path(left: Path, right: Path) -> bool:
    return _norm_path(left) == _norm_path(right)


def _to_candidate_path(raw: str) -> Path:
    expanded = Path(raw).expanduser()
    if str(expanded).startswith("\\\\"):
        return expanded
    return expanded.absolute()


def _guard_history_db_paths(
    guard_store: Optional[str] = None, extra_stores: Optional[list[Path]] = None
) -> list[Path]:
    """Locate configured (env/YAML) and distinct default/legacy spend_guard.db stores safely."""
    candidates: list[Path] = []
    if guard_store is not None:
        candidates.append(_to_candidate_path(guard_store))
    else:
        from tokenpak.proxy._retention_policy import resolve_configured_guard_db_path

        configured_path, source = resolve_configured_guard_db_path()
        candidates.append(configured_path)
        if source != "env":
            default_path = _paths.write_home().absolute() / "spend_guard.db"
            candidates.append(default_path)
            if not os.environ.get(_paths.ENV_VAR, "").strip():
                legacy = _paths.legacy_home().absolute() / "spend_guard.db"
                candidates.append(legacy)
    if extra_stores:
        candidates.extend(extra_stores)
    found: list[Path] = []
    seen: set[str] = set()
    for path in candidates:
        key = _norm_path(path)
        if key in seen:
            continue
        if guard_store is not None or (
            extra_stores and any(_same_path(path, e) for e in extra_stores)
        ):
            seen.add(key)
            found.append(path)
            continue
        try:
            exists = path.exists() or is_link(path)
        except OSError:
            exists = True  # Surface unreadable candidate as UNVERIFIABLE rather than dropping it.
        if exists:
            seen.add(key)
            found.append(path)
    return found


def _wal_mentions_table(wal_path: Path, needle: bytes) -> bool:
    """Scan *wal_path* read-only in bounded chunks for *needle* without touching ``-shm``."""
    lowered = needle.lower()
    overlap = len(lowered) + 8
    tail = b""
    with wal_path.open("rb") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                return False
            buf = tail + chunk.lower()
            if lowered in buf:
                return True
            tail = buf[-overlap:]


def _unreadable(exc: Exception) -> str:
    """Name the kind of the error only. The text of an SQLite error can have stored data."""
    return f"it cannot be read ({type(exc).__name__})"


def _may_contain_pending_requests(db_path: Path) -> tuple[bool, Optional[str]]:
    return _may_contain_table(db_path, "pending_requests")


def _may_contain_table(db_path: Path, table: str) -> tuple[bool, Optional[str]]:
    """Verify basic Guard store safety and check for *table* without mutating ``-shm``.

    Returns ``(should_inspect, unverifiable_reason)``.
    """
    raw = str(db_path)
    if raw.startswith("\\\\") or "\0" in raw or ".." in db_path.parts:
        return False, "its path is not a plain local path"
    try:
        if is_link(db_path) or any(is_link(parent) for parent in db_path.parents):
            return False, "it is a link"
        info = db_path.lstat()
    except FileNotFoundError:
        return False, None
    except OSError as exc:
        return False, _unreadable(exc)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False, "it is not a normal file, or the file has a second name"
    journal = db_path.with_name(db_path.name + "-journal")
    try:
        jinfo = journal.lstat()
    except FileNotFoundError:
        jinfo = None
    except OSError as exc:
        return False, _unreadable(exc)
    if jinfo is not None and (
        is_link(journal) or not stat.S_ISREG(jinfo.st_mode) or jinfo.st_size > 0
    ):
        return False, "a change to it was interrupted (its -journal file is not empty)"
    try:
        if _plan._pages(db_path) is None:
            return False, "it is no SQLite database"
    except OSError as exc:
        return False, _unreadable(exc)

    wal = db_path.with_name(db_path.name + "-wal")
    shm = db_path.with_name(db_path.name + "-shm")
    try:
        wal_exists = wal.exists() or is_link(wal)
        shm_exists = shm.exists() or is_link(shm)
    except OSError as exc:
        return False, _unreadable(exc)
    if (wal_exists and is_link(wal)) or (shm_exists and is_link(shm)):
        return False, "it is a link"
    if wal_exists and not shm_exists:
        return False, "it has a -wal file without its -shm file"

    try:
        uri = _paths.sqlite_uri(db_path, "mode=ro&immutable=1")
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        return False, _unreadable(exc)
    if row is not None:
        return True, None
    if not wal_exists:
        return False, None
    try:
        if _wal_mentions_table(wal, table.encode()):
            return True, None
    except OSError as exc:
        return False, _unreadable(exc)
    return False, None


def _look_at_guard_history(
    proxy: Optional[str],
    *,
    guard_store: Optional[str] = None,
    extra_stores: Optional[list[Path]] = None,
) -> list[Target]:
    """Legacy TokenPakGuard terminal replay records eligible for confirmed disposal."""
    from tokenpak.proxy.tokenpak_guard import _historical

    _paths._remove_abandoned_copies()
    found: list[Target] = []
    for db_path in _guard_history_db_paths(guard_store=guard_store, extra_stores=extra_stores):
        should_inspect, problem = _may_contain_pending_requests(db_path)
        if problem is not None:
            found.append(Target(_GUARD_HISTORY, db_path, UNVERIFIABLE, problem))
            continue
        if not should_inspect:
            continue
        try:
            report = _historical.inspect(db_path)
        except _historical.GuardStoreError as exc:
            found.append(Target(_GUARD_HISTORY, db_path, UNVERIFIABLE, exc.reason))
            continue
        for pending_id in sorted(report.eligible):
            found.append(_GuardRecord(db_path, pending_id, report.eligible[pending_id], proxy))
        if report.ineligible_counts:
            found.append(
                _GuardIneligible(db_path, report.ineligible_counts, report.ineligible_reasons)
            )
    return found


def _unfinished_days() -> int:
    """After how many days unfinished records can go. ``ValueError``: a setting is wrong.

    What a limit can still look back on stays, as with ``--older-than``.
    """
    from tokenpak.config.check import _guard_limits
    from tokenpak.core import config_loader
    from tokenpak.proxy.tokenpak_guard.reservation import _cleanup_days

    config_loader._config = None  # The file can have changed while the question waited.
    limits = _guard_limits()
    return _cleanup_days(max(limits.session_window_seconds, limits.rolling_caps_window_seconds))


def _is_foreign(store: Path) -> bool:
    """Whether a proxy with the present settings would use another store than *store*."""
    from tokenpak.proxy._retention_policy import resolve_configured_guard_db_path

    return not _same_path(store, resolve_configured_guard_db_path()[0])


def _look_at_unfinished(proxy: Optional[str], *, guard_store: Optional[str] = None) -> list[Target]:
    """The unfinished spending records that only a confirmed cleanup deletes."""
    from tokenpak.proxy.tokenpak_guard import _historical

    targets: list[Target] = []
    days: Optional[int] = None
    for path in _guard_history_db_paths(guard_store=guard_store):
        should_inspect, problem = _may_contain_table(path, "budget_reservations")
        if problem is None and not should_inspect:
            if guard_store is None:
                continue
            problem = "it has no spending records"
        try:
            if problem is None and days is None:
                days = _unfinished_days()
                before = time.time() - days * 86_400
        except (ValueError, OverflowError) as exc:
            problem = f"{exc}"
        if problem is None:
            try:
                found = _historical.find_unfinished(path, before, days * 86_400)
                item = _Unfinished(path, before, days, found, proxy, _is_foreign(path))
                if item.foreign and item.count and guard_store is not None:
                    item.state = BUSY  # The user chose it, so the command did not do its work.
                targets.append(item)
            except _historical.GuardStoreError as exc:
                problem = exc.reason
        if problem is not None:
            targets.append(Target(_UNFINISHED, path, UNVERIFIABLE, problem))
    return targets


def _offer_unfinished(
    proxy: Optional[str], known: list[Target], *, guard_store: Optional[str] = None
) -> list[Target]:
    """The same records in the list of all targets, where they are never selected.

    A store with a problem that the *known* targets already show gets no second line.
    """
    named = [t.path for t in known if t.kind == _GUARD_HISTORY and t.state == UNVERIFIABLE]
    offered: list[Target] = []
    for item in _look_at_unfinished(proxy, guard_store=guard_store):
        if item.state == UNVERIFIABLE:
            if not any(_same_path(item.path, path) for path in named):
                offered.append(item)
        elif isinstance(item, _Unfinished) and item.count:
            item.state = RETAINED
            if item.foreign:
                offered.append(item)
                continue
            item.reason = "select with --unfinished-spending"
            if guard_store is not None:
                item.reason += f" --guard-store={_quote_cli(str(item.path))}"
            offered.append(item)
    return offered


def _parse_guard_selection(
    guard_records: list[str], guard_store: Optional[str]
) -> tuple[list[tuple[str, Optional[Path]]], list[Path]] | str:
    """Parse ``--guard-record`` specs (``ID`` or ``ID@STORE``) and optional ``--guard-store``."""
    global_store = _to_candidate_path(guard_store) if guard_store is not None else None
    parsed: list[tuple[str, Optional[Path]]] = []
    seen: set[tuple[str, Optional[str]]] = set()
    extra_stores: list[Path] = []
    for raw in guard_records:
        if "@" in raw:
            req_id, _, raw_store = raw.partition("@")
            req_id = req_id.strip()
            if not req_id or not raw_store:
                return (
                    f"Invalid --guard-record selection {raw!r}. "
                    "Use PENDING_ID or PENDING_ID@STORE_PATH. Nothing was changed."
                )
            req_store = _to_candidate_path(raw_store)
            if global_store is not None and not _same_path(global_store, req_store):
                return (
                    f"Conflicting store paths in --guard-store ({global_store}) "
                    f"and --guard-record ({req_store}). Nothing was changed."
                )
            extra_stores.append(req_store)
        else:
            req_id = raw.strip()
            if not req_id:
                return "Empty --guard-record selection. Nothing was changed."
            req_store = global_store
        key = (req_id, _norm_path(req_store) if req_store is not None else None)
        if key not in seen:
            seen.add(key)
            parsed.append((req_id, req_store))
    return parsed, extra_stores


def _select_guard_records(
    guard_records: list[str], *, guard_store: Optional[str] = None
) -> list[Target] | str:
    """Resolve each requested ``--guard-record`` individually with strict 1:1 matching."""
    from tokenpak.proxy.tokenpak_guard import _historical

    parsed_or_err = _parse_guard_selection(guard_records, guard_store)
    if isinstance(parsed_or_err, str):
        return parsed_or_err
    requests, extra_stores = parsed_or_err

    if guard_store is not None:
        refusal = _check_explicit_guard_store(guard_store)
        if refusal is not None:
            return refusal

    discovered = _look_at_guard_history(
        _busy_proxy(), guard_store=guard_store, extra_stores=extra_stores
    )
    records = [item for item in discovered if isinstance(item, _GuardRecord)]
    unverifiable = [
        item for item in discovered if item.kind == _GUARD_HISTORY and item.state == UNVERIFIABLE
    ]

    ineligible = [item for item in discovered if isinstance(item, _GuardIneligible)]

    selected: list[Target] = []
    refused: list[str] = []
    seen_targets: set[tuple[str, str]] = set()
    for req_id, req_store in requests:
        matches = [
            item
            for item in records
            if item.pending_id == req_id and (req_store is None or _same_path(item.path, req_store))
        ]
        if len(matches) == 0:
            relevant_unverifiable = [
                u for u in unverifiable if req_store is None or _same_path(u.path, req_store)
            ]
            if relevant_unverifiable:
                stores = ", ".join(f"{u.path}: {u.reason}" for u in relevant_unverifiable)
                refused.append(
                    f"Guard record {req_id!r} could not be verified because store(s) could not "
                    f"be verified ({stores})."
                )
            scope = f" in {req_store}" if req_store is not None else ""
            reasons = [
                _historical.INELIGIBLE_REASONS[item.reasons[req_id]]
                for item in ineligible
                if req_id in item.reasons
                and (req_store is None or _same_path(item.path, req_store))
            ]
            if relevant_unverifiable and not reasons:
                continue
            why = "; ".join(dict.fromkeys(reasons)) or (
                "no record with this ID has stored content (the ID is wrong, or the content is "
                "already removed)"
            )
            refused.append(f"Guard record {req_id!r}{scope} is not eligible for disposal: {why}.")
            continue
        if len(matches) > 1:
            stores = ", ".join(str(m.path) for m in matches)
            refused.append(
                f"Guard record {req_id!r} matches multiple stores ({stores}). "
                f"Specify --guard-store=<path> or --guard-record={req_id}@<path>."
            )
            continue
        if req_store is None and unverifiable:
            stores = ", ".join(f"{u.path}: {u.reason}" for u in unverifiable)
            chosen_path = _quote_cli(str(matches[0].path))
            chosen_spec = _quote_cli(f"{req_id}@{matches[0].path}")
            refused.append(
                f"Guard record {req_id!r} matched {matches[0].path}, but another candidate "
                f"store could not be verified ({stores}). Specify --guard-store={chosen_path} "
                f"or --guard-record={chosen_spec}."
            )
            continue
        chosen = matches[0]
        tkey = (chosen.pending_id, _norm_path(chosen.path))
        if tkey not in seen_targets:
            seen_targets.add(tkey)
            selected.append(chosen)
    by_store: dict[str, list[str]] = {}
    for item in selected:
        if isinstance(item, _GuardRecord):
            by_store.setdefault(str(item.path), []).append(item.pending_id)
    if len(by_store) > 1:  # Each store commits alone, so a stop between two leaves half.
        stores = "; ".join(f"{path}: {', '.join(ids)}" for path, ids in by_store.items())
        refused.append(
            f"The selected Guard records are in more than one store ({stores}). "
            "Select the records of one store in each run."
        )
    if refused:  # All or nothing, so name each record that stops the selection.
        return "\n".join([*refused, "Nothing was changed."])
    return selected


def _look_at_guard_scrub(
    proxy: Optional[str], *, guard_store: Optional[str] = None
) -> list[Target] | str:
    """Build retry targets for physical WAL truncation and freelist compaction."""
    from tokenpak.proxy.tokenpak_guard import _historical

    if guard_store is not None:
        refusal = _check_explicit_guard_store(guard_store)
        if refusal is not None:
            return refusal
    targets: list[Target] = []
    for db_path in _guard_history_db_paths(guard_store=guard_store):
        should_inspect, problem = _may_contain_pending_requests(db_path)
        if problem is not None:
            targets.append(Target(_GUARD_SCRUB, db_path, UNVERIFIABLE, problem))
            continue
        if not should_inspect:
            if guard_store is not None:
                targets.append(
                    Target(_GUARD_SCRUB, db_path, UNVERIFIABLE, "not a TokenPakGuard database")
                )
            continue
        try:
            identity = _historical.verify_store(db_path)
        except _historical.GuardStoreError as exc:
            targets.append(
                Target(
                    _GUARD_SCRUB,
                    db_path,
                    UNVERIFIABLE,
                    f"not a verified TokenPakGuard database: {exc.reason}",
                )
            )
            continue
        targets.append(_GuardScrubTarget(db_path, proxy, identity))
    return targets


def _look_at_handoffs() -> list[Target]:
    """Handoffs over their time. TokenPak marks them as expired, and deletes none."""
    folder = _paths.write_home() / _HANDOFFS
    if is_link(folder):
        return [Target(_HANDOFFS, folder, UNVERIFIABLE, "is a link")]
    if not folder.is_dir():
        return []
    from tokenpak.orchestration.handoff import HandoffManager, HandoffStatus

    try:
        handoffs = HandoffManager(folder).list_handoffs()
    except OSError as exc:
        return [Target(_HANDOFFS, folder, UNVERIFIABLE, f"is not readable ({exc})")]
    count = 0
    for handoff in handoffs:
        try:
            ended = handoff.status in (HandoffStatus.APPLIED, HandoffStatus.EXPIRED)
            count += not ended and handoff.is_expired()
        except TypeError:
            continue  # Its time is no number. ``expire_stale`` leaves it too.
    if not count:
        return [Target(_HANDOFFS, folder, RETAINED, "none is over its time", count=0)]
    return [Target(_HANDOFFS, folder, RECLAIMABLE, count=count)]


def _look_at_automatic_handoffs() -> list[Target]:
    """The handoffs that Session Reroute saved. Only a name that TokenPak gives counts."""
    from tokenpak.proxy._handoff_check import _AUTOMATIC_NAME, saved_bytes, written_at

    folder = _paths.write_home()
    for name in ("paks", "handoffs", "checked"):
        folder /= name
        if is_link(folder):
            return [Target(_AUTOMATIC, folder, UNVERIFIABLE, "is a link")]
    try:
        paths = sorted(path for path in folder.iterdir() if _AUTOMATIC_NAME.fullmatch(path.name))
    except FileNotFoundError:
        return []
    except OSError as exc:
        return [Target(_AUTOMATIC, folder, UNVERIFIABLE, f"is not readable ({exc})")]
    targets: list[Target] = []
    young = 0
    for path in paths:
        content = saved_bytes(path)
        written = written_at(path, content)
        if content is None or written is None:
            reason = "TokenPak did not write it, or its time is not readable"
            targets.append(Target(_AUTOMATIC, path, UNVERIFIABLE, reason))
        elif time.time() - written < _AUTOMATIC_DAYS * 86_400:
            young += 1
        else:
            targets.append(_AutomaticHandoff(path, content))
    if young:
        reason = f"{_count(young, 'handoff')} not {_AUTOMATIC_DAYS} days old"
        targets.append(Target(_AUTOMATIC, folder, RETAINED, reason, count=young))
    return targets


# -- do ----------------------------------------------------------------------


@contextlib.contextmanager
def _stop_between_steps() -> Iterator[threading.Event]:
    """Note Ctrl-C and let the present step end, so that each result is right."""
    stop = threading.Event()

    def note(*_: object) -> None:
        stop.set()
        with contextlib.suppress(OSError):  # ``print`` is not safe in a signal handler.
            os.write(2, b"\ncleanup: stopping after this step\n")

    try:
        before = signal.signal(signal.SIGINT, note)
    except ValueError:  # This is not the main thread, so Ctrl-C goes somewhere else.
        yield stop
        return
    try:
        yield stop
    finally:
        signal.signal(signal.SIGINT, before or signal.default_int_handler)


def _do(targets: list[Target], first_day: Optional[str], stop: threading.Event) -> None:
    """Change each target that is still free, and note the result in it."""
    programs = functools.lru_cache(maxsize=1)(_plan.running_programs)
    databases: dict[Path, None] = {}
    guard_batches: dict[Path, list[_GuardRecord]] = {}
    guard_scrubs: list[_GuardScrubTarget] = []
    for target in targets:
        if stop.is_set():
            return
        if target.state != RECLAIMABLE:
            continue
        if target.kind == _plan.FOLDER:
            _plan.remove_folder(target, programs)
        elif isinstance(target, _Preview):
            from tokenpak.proxy import _recovery_upgrade

            busy = _busy_now()
            if busy:
                target.state, target.outcome, target.reason = BUSY, _plan.SKIPPED, busy
                continue
            try:
                target.bytes = _recovery_upgrade.remove_preview(target.path, target.identity)
                target.outcome = _plan.DONE
            except OSError:
                target.outcome, target.reason = _plan.FAILED, "could not remove the preview safely"
        elif isinstance(target, _GuardRecord):
            guard_batches.setdefault(target.path, []).append(target)
        elif isinstance(target, _GuardScrubTarget):
            guard_scrubs.append(target)
        elif isinstance(target, _Unfinished):
            _delete_unfinished(target)
        elif isinstance(target, _AutomaticHandoff):
            from tokenpak.proxy._handoff_check import handoffs_locked, remove_unchanged

            target.outcome = _plan.DONE
            with handoffs_locked(target.path.parent) as held:
                if not held or not remove_unchanged(target.path, target.content):
                    target.outcome = _plan.FAILED
                    target.reason = "not deleted: it changed after the look, or cannot be removed"
        elif target.kind == _HANDOFFS:
            from tokenpak.orchestration.handoff import HandoffManager

            failed: list[Path] = []
            target.count = HandoffManager(target.path).expire_stale(failed)
            target.outcome = _plan.DONE
            if failed:
                target.outcome = _plan.FAILED
                target.reason = f"{_count(len(failed), 'handoff')} could not be changed"
        else:
            if not any(_plan._same_path(target.path, prev) for prev in databases):
                databases[target.path] = None
    for db_path, records in guard_batches.items():
        if stop.is_set():
            return
        busy = _busy_now()
        if busy:
            for item in records:
                item.state, item.outcome, item.reason = BUSY, _plan.SKIPPED, busy
            continue
        from tokenpak.proxy.tokenpak_guard import _historical

        selected = {item.pending_id: item.fingerprint for item in records}
        before = _store_size(db_path)
        try:
            result = _historical.dispose_with_status(db_path, selected, confirmed=True)
            for item in records:
                item.scrub_status = result.scrub_status
                item.scrub_detail = result.scrub_detail
                if result.scrub_status == _historical.SCRUB_CLEAN:
                    item.outcome = _plan.DONE
                elif result.scrub_status == _historical.SCRUB_DEFERRED_BUSY:
                    item.outcome = _PARTIAL
                    item.reason = result.scrub_detail
                else:
                    item.outcome = _plan.FAILED
                    item.reason = result.scrub_detail or "physical scrub failed"
        except (OSError, ValueError) as exc:
            # Only these two have a text that was made for the user.
            named = (_historical.GuardStoreError, _historical.SelectionChanged)
            why = f": {exc.reason}" if isinstance(exc, named) else ""
            for item in records:
                item.outcome, item.reason = (
                    _plan.FAILED,
                    f"could not dispose the historical Guard record safely{why}",
                )
        freed = _shrunk(db_path, before)
        for item in records:
            item.store_freed = freed
    for scrub_target in guard_scrubs:
        if stop.is_set():
            return
        busy = _busy_now()
        if busy:
            scrub_target.state, scrub_target.outcome, scrub_target.reason = (
                BUSY,
                _plan.SKIPPED,
                busy,
            )
            continue
        from tokenpak.proxy.tokenpak_guard import _historical

        before = _store_size(scrub_target.path)
        try:
            scrub_result = _historical.scrub(
                scrub_target.path, expected_identity=scrub_target.identity
            )
            scrub_target.scrub_status = scrub_result.status
            scrub_target.scrub_detail = scrub_result.detail
            if scrub_result.status == _historical.SCRUB_CLEAN:
                scrub_target.outcome = _plan.DONE
            elif scrub_result.status == _historical.SCRUB_DEFERRED_BUSY:
                scrub_target.outcome = _PARTIAL
                scrub_target.reason = scrub_result.detail
            else:
                scrub_target.outcome = _plan.FAILED
                scrub_target.reason = scrub_result.detail or "physical scrub failed"
        except _historical.GuardStoreError as exc:
            scrub_target.scrub_status = _historical.SCRUB_FAILED
            scrub_target.outcome = _plan.FAILED
            scrub_target.reason = exc.reason
        scrub_target.store_freed = _shrunk(scrub_target.path, before)
    if databases:
        print(
            "Working on the databases. Start TokenPak and its clients when this has ended.",
            file=sys.stderr,
        )
    for path in databases:
        group = {
            target.kind: target
            for target in targets
            if target.kind in (_plan.DATABASE, _plan.ROWS) and _plan._same_path(target.path, path)
        }
        # A proxy or a client can have started since the first look.
        busy = _busy(path, _busy_now(), _plan.launch_folders(programs))
        if stop.is_set():
            return
        _tidy(path, busy, group[_plan.DATABASE], group.get(_plan.ROWS), first_day, stop)


def _delete_unfinished(target: _Unfinished) -> None:
    from tokenpak.proxy.tokenpak_guard import _historical

    busy = _busy_now()  # A proxy can have started since the look.
    if busy:
        target.state, target.outcome, target.reason = BUSY, _plan.SKIPPED, busy
        return
    try:
        days = _unfinished_days()  # The settings can have changed since the look.
        changed = f"a limit now looks back up to {days} days, not {target.days}; run it again"
    except (ValueError, OverflowError) as exc:
        days, changed = 0, f"{exc}"
    if _is_foreign(target.path):
        days, changed = 0, _FOREIGN_STORE
    if days != target.days:
        target.outcome, target.reason = _plan.FAILED, f"nothing was deleted: {changed}"
        return
    before = _store_size(target.path)
    try:
        result = _historical.delete_unfinished(
            target.path, target.before, target.found.fingerprint, days * 86_400, confirmed=True
        )
    except (_historical.GuardStoreError, _historical.SelectionChanged) as exc:
        target.outcome = _plan.FAILED
        target.reason = f"nothing was deleted: {exc.reason}"
        return
    target.scrub_status, target.scrub_detail = result.status, result.detail
    if result.status == _historical.SCRUB_CLEAN:
        target.outcome = _plan.DONE
    else:
        busy_reader = result.status == _historical.SCRUB_DEFERRED_BUSY
        target.outcome = _PARTIAL if busy_reader else _plan.FAILED
        target.reason = f"the records are deleted, {result.detail}"
    target.store_freed = _shrunk(target.path, before)


def _store_size(path: Path) -> int:
    """The size of a Guard store with its ``-wal`` file, or 0 if it cannot be read."""
    try:
        return _plan._size(path)
    except OSError:
        return 0


def _shrunk(path: Path, before: int) -> int:
    after = _store_size(path)
    return max(0, before - after) if after else 0


def _freed(targets: list[Target]) -> int:
    """What the steps freed on the disk. A Guard store counts once for all its records."""
    stores = {
        _norm_path(target.path): target.store_freed
        for target in targets
        if isinstance(target, (_GuardRecord, _GuardScrubTarget, _Unfinished))
    }
    done = sum(target.bytes for target in targets if target.outcome == _plan.DONE)
    return done + sum(stores.values())


def _tidy(
    path: Path,
    busy: Optional[str],
    file: Target,
    rows: Optional[Target],
    first_day: Optional[str],
    stop: threading.Event,
) -> None:
    if rows and rows.state != RECLAIMABLE:
        rows = None
    group = [target for target in (file, rows) if target]
    try:
        if busy:
            raise _plan.InUse(busy)
        if isinstance(file, _DatabaseTarget):
            with _plan._with_planned_database(path, file.db_roles, file.guard_source):
                deleted, freed, problem = _plan.tidy_database(
                    path, first_day if rows else None, stop.is_set
                )
        else:
            deleted, freed, problem = _plan.tidy_database(
                path, first_day if rows else None, stop.is_set
            )
    except _plan.InUse as exc:
        for target in group:
            target.state, target.outcome, target.reason = BUSY, _plan.SKIPPED, str(exc)
        return
    except _plan.Stopped:
        for target in group:
            target.outcome, target.reason = _plan.SKIPPED, "stopped"
        return
    except (OSError, sqlite3.Error) as exc:
        for target in group:
            target.outcome, target.reason = _plan.FAILED, str(exc)
        return
    if rows:
        rows.count, rows.outcome = deleted, _plan.DONE
    file.state, file.bytes = RECLAIMABLE, freed
    file.outcome, file.reason = (_plan.FAILED if problem else _plan.DONE), problem


def _ask(ready: list[Target], first_day: Optional[str]) -> bool:
    """The end of the input is a no."""
    steps = []
    kinds = Counter(target.kind for target in ready)
    if kinds[_PREVIEW]:
        steps.append(
            f"remove recorded bodies, previews and transport details from {_count(kinds[_PREVIEW], 'failed request record')}"
        )
    if kinds[_GUARD_HISTORY]:
        guard_stores = list(
            dict.fromkeys(str(t.path) for t in ready if isinstance(t, _GuardRecord))
        )
        where = ", ".join(guard_stores)
        steps.append(
            f"dispose stored replay content from {_count(kinds[_GUARD_HISTORY], 'historical Guard record')} in {where}"
        )
    if kinds[_GUARD_SCRUB]:
        scrub_stores = list(
            dict.fromkeys(str(t.path) for t in ready if isinstance(t, _GuardScrubTarget))
        )
        steps.append(f"scrub WAL and free pages in {', '.join(scrub_stores)}")
    if kinds[_plan.FOLDER]:
        steps.append(f"delete {_count(kinds[_plan.FOLDER], 'launch folder')}")
    if kinds[_AUTOMATIC]:
        old = _count(kinds[_AUTOMATIC], "automatic handoff")
        steps.append(f"delete {old} older than {_AUTOMATIC_DAYS} days, for good")
    for target in ready:
        if target.kind == _HANDOFFS:
            steps.append(f"mark {_count(target.count, 'handoff')} as expired")
        elif isinstance(target, _Unfinished):
            steps.append(f"delete {target.text} from {target.path}, for good")
        elif target.kind == _plan.ROWS:
            steps.append(
                f"delete {_count(target.count, 'request')} from before {first_day}, "
                "with the notes about them, for good"
            )
        elif target.kind == _plan.DATABASE:
            steps.append(f"make {target.path.name} smaller")
    question = ", ".join(steps)
    sys.stdout.write(f"\n  {question[0].upper()}{question[1:]}? [y/N]: ")
    sys.stdout.flush()
    try:
        return sys.stdin.readline().strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def _refuse(message: str, output_json: bool) -> int:
    text = json.dumps({"error": message}) if output_json else f"cleanup: {message}"
    print(text, file=sys.stderr)
    return 2


# -- show --------------------------------------------------------------------


def _receipt(targets: list[Target], applied: bool, first_day: Optional[str]) -> dict[str, object]:
    entries = []
    for target in targets:
        entry: dict[str, object] = {**asdict(target), "path": str(target.path)}
        if isinstance(target, _GuardRecord):
            entry["record_id"] = target.pending_id
            if target.scrub_status:
                entry["scrub_status"] = target.scrub_status
                entry["scrub_detail"] = target.scrub_detail
        elif isinstance(target, _GuardIneligible):
            entry["ineligible_counts"] = target.ineligible_counts
        elif isinstance(target, _GuardScrubTarget):
            if target.scrub_status:
                entry["scrub_status"] = target.scrub_status
                entry["scrub_detail"] = target.scrub_detail
        elif isinstance(target, _Unfinished):
            entry["older_than_days"] = target.days
            entry["estimated_cost_usd"] = target.found.amount_usd
            entry["without_amount"] = target.found.without_amount
            if target.scrub_status:
                entry["scrub_status"] = target.scrub_status
                entry["scrub_detail"] = target.scrub_detail
        entries.append(entry)
    return {
        "applied": applied,
        "requests_kept_from": first_day,
        "reclaimable_bytes": sum(
            target.bytes for target in targets if target.state == RECLAIMABLE and not applied
        ),
        "freed_bytes": _freed(targets),
        "targets": entries,
    }


def _show(
    targets: list[Target],
    first_day: Optional[str],
    older_than: Optional[str],
    *,
    applied: bool = False,
    guard_store: Optional[str] = None,
    explicit_store: bool = False,
) -> None:
    print("TokenPak cleanup" + ("" if applied else " (a look only, nothing changes)"))
    for kind, title in _TITLES.items():
        group = [target for target in targets if target.kind == kind]
        if not group:
            continue
        if kind == _plan.FOLDER:
            print(f"\n{title} in {group[0].path.parent}")
            for line in _folder_lines(group):
                print(f"  {line}")
            continue
        print(f"\n{title}")
        for target in group:
            print(f"  {_line(target, first_day)}")
    if not targets:
        print("\nNothing is here yet.")
    if applied:
        print(f"\nFreed: {_size(_freed(targets))}")
        partial_paths = list(
            dict.fromkeys(target.path for target in targets if target.outcome == _PARTIAL)
        )
        if partial_paths:
            print(
                "\nPhysical scrub pending for one or more Guard stores: close open readers and run:"
            )
            for path in partial_paths:
                print(
                    f"  tokenpak cleanup --scrub-guard --apply --yes "
                    f"--guard-store={_quote_cli(str(path))}"
                )
        return
    if any(target.state == RECLAIMABLE for target in targets):
        selected = "".join(
            f" --recovery-record={target.path.name}"
            for target in targets
            if isinstance(target, _Preview) and target.state == RECLAIMABLE
        )
        ready_guards = [
            target
            for target in targets
            if isinstance(target, _GuardRecord) and target.state == RECLAIMABLE
        ]
        if ready_guards:
            ready_store_keys = {_norm_path(t.path) for t in ready_guards}
            needs_store = _guard_needs_store_qualifier(
                [t.path for t in ready_guards],
                guard_store=guard_store,
                explicit_store=explicit_store,
            )
            if guard_store is not None and len(ready_store_keys) == 1:
                selected += f" --guard-store={_quote_cli(str(ready_guards[0].path))}"
                selected += "".join(
                    f" --guard-record={target.pending_id}" for target in ready_guards
                )
            elif needs_store:
                selected += "".join(
                    f" --guard-record={_quote_cli(f'{target.pending_id}@{target.path}')}"
                    for target in ready_guards
                )
            else:
                selected += "".join(
                    f" --guard-record={target.pending_id}" for target in ready_guards
                )
        ready_scrubs = [
            target
            for target in targets
            if isinstance(target, _GuardScrubTarget) and target.state == RECLAIMABLE
        ]
        if ready_scrubs:
            scrub_needs_store = _guard_needs_store_qualifier(
                [t.path for t in ready_scrubs],
                guard_store=guard_store,
                explicit_store=explicit_store,
            )
            if scrub_needs_store and len(ready_scrubs) == 1:
                selected += f" --scrub-guard --guard-store={_quote_cli(str(ready_scrubs[0].path))}"
            else:
                selected += " --scrub-guard"
        if any(isinstance(t, _Unfinished) and t.state == RECLAIMABLE for t in targets):
            selected += " --unfinished-spending"
            if guard_store is not None:
                selected += f" --guard-store={_quote_cli(guard_store)}"
        print("\nTo do this: tokenpak cleanup --apply" + _older(older_than) + selected)
    elif targets:
        print("\nThere is nothing to do now.")


def _folder_lines(group: list[Target]) -> list[str]:
    """One line for all folders with the same result."""
    counts: Counter[tuple[str, str, str]] = Counter()
    sizes: Counter[tuple[str, str, str]] = Counter()
    for target in group:
        key = (target.outcome, target.state, target.reason)
        counts[key] += 1
        sizes[key] += target.bytes
    lines = []
    for key, count in counts.items():
        outcome, state, reason = key
        if outcome == _plan.DONE:
            lines.append(f"{count:,} deleted, {_size(sizes[key])}")
        elif outcome == _plan.FAILED:
            lines.append(f"{count:,} not deleted: {reason}")
        elif state == RECLAIMABLE:
            lines.append(f"{count:,} can go, {_size(sizes[key])}")
        else:
            lines.append(f"{count:,} {'stays' if count == 1 else 'stay'}: {reason}")
    return lines


def _line(target: Target, first_day: Optional[str]) -> str:
    if isinstance(target, _GuardRecord):
        label = f"{target.pending_id} ({target.path})"
    elif target.kind in (_GUARD_HISTORY, _GUARD_INELIGIBLE, _GUARD_SCRUB, _UNFINISHED):
        label = str(target.path)
        if isinstance(target, _Unfinished) and target.count:
            label += f": {target.text}"
    else:
        label = target.path.name
    if target.outcome == _plan.FAILED:
        return f"{label}: failed: {target.reason}"
    if target.outcome == _PARTIAL:
        return f"{label}: partial: {target.reason}"
    if target.reason:
        more = f" (about {_size(target.bytes)} can be freed later)" if target.bytes else ""
        return f"{label}: no change: {target.reason}{more}"
    done = target.outcome == _plan.DONE
    if target.kind == _PREVIEW:
        return f"{label}: {'removed' if done else 'remove'} recorded text and transport details"
    if target.kind == _GUARD_HISTORY:
        return f"{label}: {'disposed' if done else 'dispose'} historical replay content"
    if target.kind == _GUARD_SCRUB:
        return f"{label}: {'scrubbed' if done else 'scrub'} WAL and free pages"
    if target.kind in (_UNFINISHED, _AUTOMATIC):
        return f"{label}: {'deleted' if done else 'can be deleted'}"
    if target.kind == _HANDOFFS:
        return f"{_count(target.count, 'handoff')} {'marked' if done else 'to mark'} as expired"
    if target.kind == _plan.ROWS:
        which = f"{_count(target.count, 'request')} from before {first_day}"
        return f"{label}: {which} {'deleted' if done else 'can be deleted'}"
    return f"{label}: " + (
        f"{_size(target.bytes)} freed" if done else f"about {_size(target.bytes)} can be freed"
    )


def _older(older_than: Optional[str]) -> str:
    return f" --older-than {older_than}" if older_than else ""


def _count(number: int, word: str) -> str:
    return f"{number:,} {word}" + ("" if number == 1 else "s")


def _size(number: float) -> str:
    for unit in ("bytes", "KB", "MB"):
        if number < 1024:
            return f"{number:,.0f} bytes" if unit == "bytes" else f"{number:,.1f} {unit}"
        number /= 1024
    return f"{number:,.1f} GB"
