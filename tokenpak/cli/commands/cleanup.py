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
import sys
import threading
from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Iterator, Optional

from tokenpak import _paths
from tokenpak.core.runtime import _cleanup_plan as _plan
from tokenpak.core.runtime._cleanup_plan import BUSY, RECLAIMABLE, RETAINED, UNVERIFIABLE, Target
from tokenpak.core.runtime._storage_safety import is_link

__all__: list[str] = []

_HANDOFFS = "handoffs"
_PREVIEW = "upstream_preview"
_GUARD_HISTORY = "guard_history"
_TITLES = {
    _plan.FOLDER: "Launch folders",
    _HANDOFFS: "Handoffs",
    _PREVIEW: "Earlier failed request recordings",
    _GUARD_HISTORY: "Earlier TokenPakGuard held requests",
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
    show_policy: bool = False,
) -> int:
    """Show or do the cleanup. Return the exit code."""
    if show_policy:
        if apply or older_than or recovery_records or guard_records:
            return _refuse(
                "Use --policy on its own (optionally with --json). Nothing was changed.",
                output_json,
            )
        from tokenpak.security.dlp import InvalidDLPModeError
        from tokenpak.security.retention_policy import (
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
    try:
        first_day = _first_day(older_than)
    except (ValueError, OverflowError) as exc:
        return _refuse(str(exc), output_json)
    if recovery_records and guard_records:
        return _refuse("Choose either --recovery-record or --guard-record.", output_json)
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
        ids = set(guard_records)
        targets = [
            item
            for item in _look_at_guard_history(_busy_proxy())
            if isinstance(item, _GuardRecord) and item.pending_id in ids
        ]
        if len(targets) != len(ids):
            return _refuse(
                "A selected Guard record could not be verified. Nothing was changed.",
                output_json,
            )
    else:
        targets = _look(first_day)
        for item in targets:
            if isinstance(item, _Preview) and item.state == RECLAIMABLE:
                item.state = RETAINED
                item.reason = f"select with --recovery-record={item.path.name}"
            elif isinstance(item, _GuardRecord) and item.state == RECLAIMABLE:
                item.state = RETAINED
                item.reason = f"select with --guard-record={item.pending_id}"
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
            _show(targets, first_day, older_than)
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
        _show(targets, first_day, older_than, applied=apply)
    if stopped:
        return 130
    return int(any(target.outcome == _plan.FAILED for target in targets))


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
    targets = (
        folders + _look_at_handoffs() + _look_at_previews(proxy) + _look_at_guard_history(proxy)
    )
    ledger = _plan.ledger_file()
    if ledger and first_day:
        targets.append(_plan.look_at_old_rows(ledger, first_day, proxy))
    for path in _plan.database_files():
        targets.append(_plan.look_at_database(path, _busy(path, proxy, folders)))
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


def _busy(path: Path, proxy: Optional[str], folders: list[Target]) -> Optional[str]:
    if path.name == _plan.JOURNAL and any(map(_plan.may_have_a_client, folders)):
        return "a client can still run and write to it"
    return proxy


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


def _guard_history_db_paths() -> list[Path]:
    """Locate configured (and distinct legacy) spend_guard.db stores read-only."""
    guard_env = (
        os.environ.get("TOKENPAK_GUARD_AUDIT_DB", "").strip()
        or os.environ.get("TOKENPAK_SPEND_GUARD_AUDIT_DB", "").strip()
    )
    candidates: list[Path] = []
    if guard_env:
        candidates.append(Path(guard_env).expanduser())
    else:
        candidates.append(_paths.write_home() / "spend_guard.db")
        if not os.environ.get(_paths.ENV_VAR, "").strip():
            legacy = _paths.legacy_home() / "spend_guard.db"
            if legacy not in candidates:
                candidates.append(legacy)
    found: list[Path] = []
    for path in candidates:
        if path.exists() and not is_link(path) and path not in found:
            found.append(path)
    return found


def _has_pending_requests_table(db_path: Path) -> bool:
    """Check via immutable read whether *db_path* has a ``pending_requests`` table.

    Avoids mapping ``-shm`` during dry-run cleanup when a database (for example
    a test fixture or non-guard SQLite file with an uncheckpointed WAL) does
    not contain a ``pending_requests`` table.
    """
    try:
        uri = f"{db_path.absolute().as_uri()}?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_requests'"
            ).fetchone()
            return row is not None
    except (OSError, sqlite3.Error):
        return False


def _look_at_guard_history(proxy: Optional[str]) -> list[Target]:
    """Legacy TokenPakGuard terminal replay records eligible for confirmed disposal."""
    from tokenpak.proxy.tokenpak_guard import _historical

    found: list[Target] = []
    for db_path in _guard_history_db_paths():
        if not _has_pending_requests_table(db_path):
            continue
        try:
            eligible = _historical.preview(db_path.resolve())
        except OSError:
            continue
        for pending_id in sorted(eligible):
            found.append(_GuardRecord(db_path, pending_id, eligible[pending_id], proxy))
    return found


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
    for target in targets:
        if stop.is_set():
            return
        if target.state != RECLAIMABLE:
            continue
        if target.kind == _plan.FOLDER:
            _plan.remove_folder(target, programs)
        elif isinstance(target, _Preview):
            from tokenpak.proxy import _recovery_upgrade

            busy = _busy_proxy()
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
        elif target.kind == _HANDOFFS:
            from tokenpak.orchestration.handoff import HandoffManager

            failed: list[Path] = []
            target.count = HandoffManager(target.path).expire_stale(failed)
            target.outcome = _plan.DONE
            if failed:
                target.outcome = _plan.FAILED
                target.reason = f"{_count(len(failed), 'handoff')} could not be changed"
        else:
            databases[target.path] = None
    for db_path, records in guard_batches.items():
        if stop.is_set():
            return
        busy = _busy_proxy()
        if busy:
            for item in records:
                item.state, item.outcome, item.reason = BUSY, _plan.SKIPPED, busy
            continue
        from tokenpak.proxy.tokenpak_guard import _historical

        selected = {item.pending_id: item.fingerprint for item in records}
        try:
            _historical.dispose(db_path.resolve(), selected, confirmed=True)
            for item in records:
                item.outcome = _plan.DONE
        except (OSError, ValueError):
            for item in records:
                item.outcome, item.reason = (
                    _plan.FAILED,
                    "could not dispose the historical Guard record safely",
                )
    if databases:
        print(
            "Working on the databases. Start TokenPak and its clients when this has ended.",
            file=sys.stderr,
        )
    for path in databases:
        group = {target.kind: target for target in targets if target.path == path}
        # A proxy or a client can have started since the first look.
        busy = _busy(path, _busy_proxy(), _plan.launch_folders(programs))
        if stop.is_set():
            return
        _tidy(path, busy, group[_plan.DATABASE], group.get(_plan.ROWS), first_day, stop)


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
        steps.append(
            f"dispose stored replay content from {_count(kinds[_GUARD_HISTORY], 'historical Guard record')}"
        )
    if kinds[_plan.FOLDER]:
        steps.append(f"delete {_count(kinds[_plan.FOLDER], 'launch folder')}")
    for target in ready:
        if target.kind == _HANDOFFS:
            steps.append(f"mark {_count(target.count, 'handoff')} as expired")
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
        entries.append(entry)
    return {
        "applied": applied,
        "requests_kept_from": first_day,
        "reclaimable_bytes": sum(
            target.bytes for target in targets if target.state == RECLAIMABLE and not applied
        ),
        "freed_bytes": sum(target.bytes for target in targets if target.outcome == _plan.DONE),
        "targets": entries,
    }


def _show(
    targets: list[Target],
    first_day: Optional[str],
    older_than: Optional[str],
    *,
    applied: bool = False,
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
        freed = sum(target.bytes for target in targets if target.outcome == _plan.DONE)
        print(f"\nFreed: {_size(freed)}")
        return
    if any(target.state == RECLAIMABLE for target in targets):
        selected = "".join(
            f" --recovery-record={target.path.name}"
            for target in targets
            if isinstance(target, _Preview) and target.state == RECLAIMABLE
        )
        selected += "".join(
            f" --guard-record={target.pending_id}"
            for target in targets
            if isinstance(target, _GuardRecord) and target.state == RECLAIMABLE
        )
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
    label = (
        f"{target.pending_id} ({target.path.name})"
        if isinstance(target, _GuardRecord)
        else target.path.name
    )
    if target.outcome == _plan.FAILED:
        return f"{label}: failed: {target.reason}"
    if target.reason:
        more = f" (about {_size(target.bytes)} can be freed later)" if target.bytes else ""
        return f"{label}: no change: {target.reason}{more}"
    done = target.outcome == _plan.DONE
    if target.kind == _PREVIEW:
        return f"{label}: {'removed' if done else 'remove'} recorded text and transport details"
    if target.kind == _GUARD_HISTORY:
        return f"{label}: {'disposed' if done else 'dispose'} historical replay content"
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
