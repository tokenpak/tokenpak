# SPDX-License-Identifier: Apache-2.0
"""tokenpak.cli.commands.uninstall — ``tokenpak uninstall --soft / --hard``.

Unifies the fragmented teardown primitives into one truthful,
reversible-by-default command.

  --soft  un-route only: removes Claude Code routing, tears down the
          Codex and Gemini companion installs, stops a running proxy. Leaves
          config/state/dbs and the package intact. Reversible — ``tokenpak
          setup`` re-routes Claude Code; ``tokenpak codex --install-only``
          restores the Codex companion.
  --hard  soft + purge the resolved TokenPak home (EXCEPT user data: the
          session journal and the budget history with all files of their
          databases, journal lines that still wait, and the capsules) +
          offer ``pip uninstall tokenpak`` as the final step. Links and
          databases that TokenPak did not make stay too, with the reason.

Design contract (so dry-run output exactly mirrors the real run): every
side-effect is expressed as an ``Op`` in a single ordered plan. ``--dry-run``
prints the plan and touches nothing; a real run executes the same plan in the
same order and records the actual outcome of each step. The receipt reports
only operations that actually occurred — no fabricated "removed" lines.

Uses the standard library only (no new third-party dependencies).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Container
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, Callable, NamedTuple, Optional, Sequence

from tokenpak._python_spawn import python_module_command
from tokenpak.core.runtime import _storage_safety as _storage

from ._loopback_url import matches_any, same_endpoint
from .install import _DEFAULT_CLAUDE_PROXY_URL

# ANSI markers, gated on a TTY so piped/JSON output stays clean.
_GREEN = "\033[92m"
_YELLOW = "\033[93m"
_RED = "\033[91m"
# Muted text uses a gray FOREGROUND, not the faint/dim SGR (\033[2m), which is a
# barred text-effect (CLI styling standard: foreground + bold only).
_DIM = "\033[90m"
_RESET = "\033[0m"


def _use_color() -> bool:
    return sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(text: str, code: str) -> str:
    return f"{code}{text}{_RESET}" if _use_color() else text


# ---------------------------------------------------------------------------
# Plan model
# ---------------------------------------------------------------------------

# Outcome tags used in the receipt. "done" = the operation changed state,
# "noop" = nothing to do (already clean), "fail" = attempted and errored,
# "skip" = deliberately not run (e.g. user data retained).
_OUTCOME_DONE = "done"
_OUTCOME_NOOP = "noop"
_OUTCOME_FAIL = "fail"
_OUTCOME_SKIP = "skip"


@dataclass
class Op:
    """A single teardown operation.

    ``describe`` is the line shown in --dry-run (and the plan header of a real
    run). ``run`` performs the side-effect and returns (outcome, detail). It is
    never called in dry-run mode, so dry-run is structurally side-effect-free.
    """

    describe: str
    run: Callable[[], "tuple[str, str]"]
    # Grouping label for the receipt: "soft", "check", "hard" (deletes), "keep" or
    # "package".
    phase: str = "soft"
    # Shown under the op line in --dry-run when the plan already knows why the
    # step cannot do its job (e.g. the parse error of an unreadable file).
    plan_detail: str = ""
    # The step prints a report of its own, which must not get into --json.
    prints: bool = False


class Companion(NamedTuple):
    """A companion that this module must not import, with its own commands."""

    name: str
    installed: Callable[[], bool]
    #: Returns 0, or another number if something of the companion stays.
    remove: Callable[[], int]


@dataclass
class Receipt:
    soft: bool
    hard: bool
    dry_run: bool
    keep_data: bool
    home: str
    lines: list[dict[str, Any]] = field(default_factory=list)
    retained: list[str] = field(default_factory=list)
    errors: int = 0

    def record(self, op: Op, outcome: str, detail: str) -> None:
        self.lines.append(
            {"phase": op.phase, "op": op.describe, "outcome": outcome, "detail": detail}
        )
        if outcome == _OUTCOME_FAIL:
            self.errors += 1

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": "hard" if self.hard else "soft",
            "dry_run": self.dry_run,
            "keep_data": self.keep_data,
            "home": self.home,
            "operations": self.lines,
            "retained": self.retained,
            "errors": self.errors,
        }


# ---------------------------------------------------------------------------
# Low-level guarded primitives — each returns (outcome, detail)
# ---------------------------------------------------------------------------


def _is_default_claude_endpoint(value: Any) -> bool:
    """Recognize supported spellings of the default Claude route."""
    from . import setup

    return setup._is_http_url(value) and same_endpoint(value, _DEFAULT_CLAUDE_PROXY_URL)


def _owns_base_url(env: "dict[str, Any]") -> bool:
    """Whether TokenPak set ``ANTHROPIC_BASE_URL`` in this one settings entry.

    Only the entry's own evidence counts, never another snapshot's record or
    the uninstalling process's ``TOKENPAK_PROXY_URL``. An HTTP(S) URL record
    from setup, install or integrate decides on its own. Custom URLs require
    an exact match. A malformed string record cannot establish ownership and
    prevents falling back to the default loopback endpoint. With an absent or
    non-string record, only a well-formed default loopback endpoint counts.
    A retained loopback edit keeps its record for later uninstall runs.
    """
    from . import install, setup

    url = env.get("ANTHROPIC_BASE_URL")
    if not isinstance(url, str):
        return False
    recorded = env.get(install._INSTALLED_BASE_URL_KEY)
    if isinstance(recorded, str):
        if not setup._is_http_url(recorded):
            return False
        if not same_endpoint(recorded, _DEFAULT_CLAUDE_PROXY_URL):
            return url == recorded
    return _is_default_claude_endpoint(url)


def _routing_keys(env: Any) -> list[str]:
    """Identify settings written by TokenPak's Claude routing entry points.

    The profile alone does not make ``ANTHROPIC_BASE_URL`` TokenPak's: the user
    may have pointed Claude Code at their own gateway since. See
    ``_owns_base_url``.
    """
    from . import install, setup

    if not isinstance(env, dict):
        return []
    keys = []
    if env.get("TOKENPAK_PROFILE") in install.MODE_PROFILE_MAP.values():
        keys.append("TOKENPAK_PROFILE")
    if install._INSTALLED_BASE_URL_KEY in env:
        keys.append(install._INSTALLED_BASE_URL_KEY)
    if _owns_base_url(env):
        keys.append("ANTHROPIC_BASE_URL")
    openai_url = env.get("OPENAI_BASE_URL")
    if openai_url == setup.OPENAI_PROXY_URL or matches_any(
        openai_url,
        ("http://127.0.0.1:8767", _DEFAULT_CLAUDE_PROXY_URL, f"{_DEFAULT_CLAUDE_PROXY_URL}/v1"),
    ):
        keys.append("OPENAI_BASE_URL")
    return keys


def _backup_envs(settings_path: Path) -> "list[dict[str, Any]]":
    """Return the ``env`` of each readable settings snapshot, newest first.

    Timestamped backups come first by numeric suffix, then the legacy fixed
    name. Unreadable backups and backups whose ``env`` is not an object are
    skipped.
    """
    from . import install

    legacy = settings_path.with_suffix(".json.bak")
    backups = sorted(
        (
            path
            for path in legacy.parent.glob(f"{legacy.name}.*")
            if path.suffix[1:].isascii() and path.suffix[1:].isdigit() and path.is_file()
        ),
        key=lambda path: int(path.suffix[1:]),
        reverse=True,
    )
    envs = []
    for path in [*backups, legacy]:
        if not path.is_file():
            continue
        try:
            env = install._load_settings_for_update(path).get("env", {})
        except install.ClaudeSettingsError:
            continue
        if isinstance(env, dict):
            envs.append(env)
    return envs


def _unrouted_backup_values(
    backups: "list[dict[str, Any]]", keys: list[str]
) -> "dict[str, tuple[Any, dict[str, Any]]]":
    """Find each key's value in the newest snapshot that does not route it.

    Returns each found value with the snapshot it comes from. A snapshot can
    hold a user's own value for one key and a TokenPak route for another, so
    each key is looked up on its own. A snapshot without the key ends that
    key's search: the key was not set before routing. Each snapshot is judged
    by its own contents only.
    """
    pending = list(keys)
    values: dict[str, tuple[Any, dict[str, Any]]] = {}
    for env in backups:
        if not pending:
            break
        routed = _routing_keys(env)
        for key in [key for key in pending if key not in routed]:
            pending.remove(key)
            if key in env:
                values[key] = (env[key], env)
    return values


# Marks a routed key that has no prior value to restore.
_DELETE = object()
_KEPT_ENDPOINT = "ANTHROPIC_BASE_URL stays: TokenPak has no record of setting its current value"
_SAME_ENDPOINT = "ANTHROPIC_BASE_URL stays: an earlier settings backup has the same value"
_KEPT_RECORD = (
    "TOKENPAK_INSTALLED_BASE_URL is kept so that a later uninstall also keeps ANTHROPIC_BASE_URL"
)


def _unroute_changes(env: Any, settings_path: Path) -> "tuple[dict[str, Any], str]":
    """Compute the un-route once, for both the plan and the run.

    Returns each TokenPak key with its prior value, or ``_DELETE``, and a note
    when the Anthropic endpoint or its record stays. A key whose prior value
    equals its current one is left out, so a repeat run reports nothing it does
    not change.

    The record usually goes with the profile. It stays when the endpoint left
    behind is a loopback default that its own settings entry shows TokenPak did
    not set: without that record, a later uninstall would take the value for a
    route from before the record and remove it.
    """
    from . import install, setup

    keys = _routing_keys(env)
    if not keys:
        endpoint = env.get("ANTHROPIC_BASE_URL") if isinstance(env, dict) else None
        return {}, _KEPT_ENDPOINT if setup._is_http_url(endpoint) else ""
    previous = _unrouted_backup_values(_backup_envs(settings_path), keys)
    targets = {key: previous[key][0] if key in previous else _DELETE for key in keys}
    # The endpoint left after un-routing, and the entry that decided it stays.
    if "ANTHROPIC_BASE_URL" in keys:
        endpoint, source = previous.get("ANTHROPIC_BASE_URL", (_DELETE, env))
    else:
        endpoint, source = env.get("ANTHROPIC_BASE_URL", _DELETE), env
    # A retained default endpoint always has a string record in its own entry.
    # The record is malformed or names a different endpoint (see _owns_base_url).
    keep_record = _is_default_claude_endpoint(endpoint)
    if keep_record:
        targets[install._INSTALLED_BASE_URL_KEY] = source[install._INSTALLED_BASE_URL_KEY]
    changes = {key: value for key, value in targets.items() if key not in env or value != env[key]}
    notes = []
    if "ANTHROPIC_BASE_URL" in env and "ANTHROPIC_BASE_URL" not in changes:
        notes.append(_KEPT_ENDPOINT if "ANTHROPIC_BASE_URL" not in keys else _SAME_ENDPOINT)
    if keep_record:
        notes.append(_KEPT_RECORD)
    return changes, "; ".join(notes) if changes else ""


def _unroute_settings() -> "tuple[str, str]":
    """Update only live routing values, using backups for prior values."""
    from . import install

    settings_path = install._settings_path()
    if not settings_path.exists():
        return _OUTCOME_NOOP, f"no Claude Code settings to un-route ({settings_path})"
    try:
        data = install._load_settings_for_update()
    except install.ClaudeSettingsError as exc:
        return _OUTCOME_FAIL, str(exc)

    env = data.get("env")
    changes, note = _unroute_changes(env, settings_path)
    if not changes:
        detail = f"already un-routed ({settings_path})"
        return _OUTCOME_NOOP, f"{detail}; {note}" if note else detail

    for key, value in changes.items():
        if value is _DELETE:
            del env[key]
        else:
            env[key] = value
    try:
        install._atomic_write_settings(data)
    except OSError as exc:
        return _OUTCOME_FAIL, f"could not write {settings_path}: {exc}"
    detail = f"removed TokenPak routing ({settings_path})"
    return _OUTCOME_DONE, f"{detail}; {note}" if note else detail


def _routing_status() -> "tuple[str, str]":
    """Describe the planned un-route honestly: (note for the plan line, detail).

    Reads settings the same way ``_unroute_settings`` does. A file it cannot
    read is named as unreadable, with the same error the real run reports, so
    the plan never calls settings "not routed" that the run will fail on.
    """
    from . import install as _install

    try:
        env = _install._load_settings_for_update().get("env")
    except _install.ClaudeSettingsError as exc:
        return "unreadable → left unchanged", str(exc)
    changes, note = _unroute_changes(env, _install._settings_path())
    if changes:
        return "active → un-route", note
    return "not routed (idempotent)", note


def _teardown_codex() -> "tuple[str, str]":
    """Reverse the Codex companion install via its own orchestrator.

    The orchestrator already retains user data (journal.db/budget.db) and is
    idempotent. It prints its own report; we capture the return code.
    """
    try:
        from ...companion.codex.uninstall import _run_global as codex_uninstall
    except Exception as exc:
        return _OUTCOME_NOOP, f"codex companion not present ({exc.__class__.__name__})"
    try:
        rc = codex_uninstall()
    except Exception as exc:
        return _OUTCOME_FAIL, f"codex teardown error: {exc}"
    if rc == 0:
        return _OUTCOME_DONE, "codex companion install reversed (user data retained)"
    return _OUTCOME_FAIL, f"codex teardown reported {rc} error(s)"


def _teardown(companion: Companion) -> "tuple[str, str]":
    """Remove a companion with its own command, which keeps user data."""
    name = companion.name
    try:
        if not companion.installed():
            return _OUTCOME_NOOP, f"{name} companion not present"
        code = companion.remove()
    except Exception as exc:
        return _OUTCOME_FAIL, f"{name} teardown error: {exc}"
    if code == 0:
        return _OUTCOME_DONE, f"{name} companion install reversed (user data retained)"
    return _OUTCOME_FAIL, f"{name} teardown reported an error"


def _proxy_pid_paths() -> list[Path]:
    """Candidate proxy pid files: resolved home first, then legacy."""
    from ... import _paths

    homes = [_paths.home()]
    if not os.environ.get(_paths.ENV_VAR, "").strip():  # A chosen home stands alone.
        homes.append(_paths.legacy_home())
    return [home / "proxy.pid" for home in dict.fromkeys(homes)]


def _stop_proxy() -> "tuple[str, str]":
    """Stop a running proxy via its pid file, and wait until it has ended: its
    databases can be removed next. Idempotent: no pid / dead pid is a clean
    no-op, mirroring cmd_stop's termination logic."""
    from tokenpak.core.runtime import lifecycle

    done: list[str] = []
    for pid_path in _proxy_pid_paths():
        if not pid_path.exists():
            continue
        try:
            pid = int(pid_path.read_text().strip())
        except (OSError, ValueError):
            # It names no proxy. `_check_no_proxy` looks for one before a delete.
            try:
                pid_path.unlink(missing_ok=True)
            except OSError as exc:
                return _OUTCOME_FAIL, f"could not remove {pid_path}: {exc}"
            done.append(f"removed unreadable pid file ({pid_path})")
            continue
        try:
            outcome = lifecycle.stop_proxy(pid, pid_path)
        except Exception as exc:
            return _OUTCOME_FAIL, f"could not stop proxy PID {pid}: {exc}"
        if outcome == "still_running":
            return _OUTCOME_FAIL, f"proxy PID {pid} has not ended; try `tokenpak stop --force`"
        pid_path.unlink(missing_ok=True)
        if outcome == "stopped":
            done.append(f"stopped proxy PID {pid} ({pid_path})")
        else:
            done.append(f"removed stale pid file, proxy not running ({pid_path})")
    return (_OUTCOME_DONE, "; ".join(done)) if done else (_OUTCOME_NOOP, "no running proxy")


def _check_no_proxy() -> "tuple[str, str]":
    """Look for a proxy that no pid file names, before its files are deleted."""
    from tokenpak.core.runtime import lifecycle
    from tokenpak.core.runtime._proxy_port import selected_port

    port = selected_port(strict=False)
    if not lifecycle.port_in_use(port):
        return _OUTCOME_NOOP, f"no TokenPak proxy on port {port}"
    end_it = (
        "End this program. If it is no proxy of this TokenPak home, set TOKENPAK_PORT to "
        "a port that no program uses."
    )
    try:
        health = lifecycle._ask_health(port, _HEALTH_TIMEOUT_S)
    except TimeoutError:
        return _OUTCOME_FAIL, (
            f"a program on port {port} does not answer, so it can be a busy TokenPak proxy. {end_it}"
        )
    except Exception:
        health = {}  # No TokenPak proxy answers like this.
    # ``pid`` is newer than the two other names. Many programs have a ``version`` only.
    if "version" in health and ("pid" in health or "compression_ratio_avg" in health):
        pid = health.get("pid")
        return _OUTCOME_FAIL, (
            f"a TokenPak proxy{f' (PID {pid})' if isinstance(pid, int) else ''} still runs on "
            f"port {port}, and no pid file names it. {end_it}"
        )
    return _OUTCOME_NOOP, f"no TokenPak proxy on port {port}"


def _remove_path(target: Path) -> "tuple[str, str]":
    """Delete a file, a folder tree or a database. Idempotent; reports errors."""
    if target.name.casefold() == _RUN and _has_entries(target / _WAITING_LINES):
        # A companion wrote them after the plan was made.
        return _OUTCOME_SKIP, "new lines for the journal wait in it; run uninstall again"
    try:
        found = _storage.delete(target)
    except Exception as exc:
        return _OUTCOME_FAIL, f"could not remove {target}: {exc}"
    return (_OUTCOME_DONE, f"removed {target}") if found else (_OUTCOME_NOOP, f"absent ({target})")


# ---------------------------------------------------------------------------
# Purge target enumeration (--hard)
# ---------------------------------------------------------------------------

# Top-level entries deleted under --hard. Anything not listed (notably the
# companion/ subtree) is handled specially so user data survives.
_HARD_PURGE_NAMES = (
    "config.json",
    "config.yaml",
    "license.json",
    "index.json",
    "debug.log",
    "telemetry.db",
    "monitor.db",
    "requests.jsonl",
    "pinned_blocks.json",
    "update_check.json",
    "update_check.lock",
    "fleet.yaml",
    "cache",
    "dispatch",
    "pro",
    "templates",
    "paks",
    "cards",
)

# Copies and the lock that the configuration commands leave beside the file.
_CONFIG_LEFTOVER = re.compile(r"config\.(?:yaml|json)\.(?:bak|migrated)\d*|\.config\.yaml\.lock")

# User data that is NEVER deleted by default (AC-S3), with each file whose name
# starts with the name of a database: committed rows can be in ``journal.db-wal``
# only, and a copy can have any ending.
_PROTECTED_DATABASES = ("journal.db", "budget.db")
_CAPSULES = "capsules"

# Lines for the journal wait in this folder of ``run`` until a companion process
# stores them.
_RUN = "run"
_WAITING_LINES = "pre-send-pending"

# A busy proxy can need some time for its answer.
_HEALTH_TIMEOUT_S = 5.0

# The other databases that TokenPak makes in companion/.
_COMPANION_DATABASES = ("recall.db",)


@dataclass
class _Purge:
    """What ``--hard`` deletes, the user data it keeps, and what else stays and why."""

    delete: list[Path] = field(default_factory=list)
    retained: list[Path] = field(default_factory=list)
    kept: list[tuple[Path, str]] = field(default_factory=list)

    def plain(self, path: Path) -> bool:
        """Whether *path* is no link. A link stays, with the reason."""
        try:
            reason = "it is a link, which uninstall does not follow"
            if not _storage.is_link(path):
                return True
        except OSError as exc:
            reason = f"it cannot be read: {exc.strerror or exc}"
        self.kept.append((path, reason))
        return False

    def add(self, path: Path) -> None:
        """Delete *path*, unless it is a link."""
        if path not in self.delete and self.plain(path):
            self.delete.append(path)

    def add_unless_records(self, path: Path) -> None:
        """Delete *path*, unless it is a folder with records in it."""
        if _holds_records(path):
            self.kept.append((path, "records of your sessions or your budget are in it"))
        else:
            self.add(path)

    def add_database(self, file: Path, owned: Container[str]) -> bool:
        """Sort one file of a database. Return whether it is one.

        The files of an *owned* database go with it. A copy such as
        ``monitor.db.bak`` stays: somebody made it on purpose.
        """
        name = os.path.normcase(file.name)
        database = _storage.database_of(name)
        if database is None:
            return False
        if database not in owned:
            self.kept.append((file, "TokenPak did not make this database"))
        elif name in (database, *(database + ending for ending in _storage.SIDECARS)):
            main = file.with_name(database)
            self.add(main if os.path.lexists(main) else file)
        else:
            self.kept.append((file, f"it is a copy of {database}"))
        return True


def _owned_databases() -> "frozenset[str]":
    """The databases that TokenPak makes directly in its home, without the budget history."""
    from ... import _paths

    owned = {name for name in _paths.product_state_names() if _storage.database_of(name) == name}
    return frozenset(owned.difference(_PROTECTED_DATABASES))


def _is_record(name: str) -> bool:
    """Whether *name* is a journal or a budget history, or a file beside one.

    Windows and macOS open ``JOURNAL.DB`` as ``journal.db``.
    """
    return name.casefold().startswith(_PROTECTED_DATABASES)


def _holds_records(folder: Path) -> bool:
    """Whether a journal, a budget history, capsules or waiting lines are in *folder*.

    ``TOKENPAK_COMPANION_JOURNAL_DIR`` can name a folder inside ``companion/``.
    """
    for place, folders, files in os.walk(folder):
        if any(_is_record(name) for name in files):
            return True
        if Path(place).name.casefold() in (_CAPSULES, _WAITING_LINES) and (folders or files):
            return True
        try:
            folders[:] = [name for name in folders if not _storage.is_link(Path(place, name))]
        except OSError:
            return True  # Nobody knows what is in it.
    return False


def _hard_targets(home: Path, keep_data: bool) -> _Purge:
    """List what ``--hard`` does with each file under *home*.

    Pure / read-only: it inspects the filesystem to list real targets but
    deletes nothing. The same enumeration drives both --dry-run and the real
    run, guaranteeing parity (AC-S2).

    --keep-data widens the retain set to the whole home (config + dbs kept);
    only the routing/companion teardown from --soft has run by then.
    """
    purge = _Purge()
    if keep_data:
        purge.retained.append(home)
        return purge

    owned = _owned_databases()
    for name in _HARD_PURGE_NAMES:
        if name not in owned and os.path.lexists(home / name):
            purge.add(home / name)

    for child in _children(home, purge):
        name = os.path.normcase(child.name)
        if _CONFIG_LEFTOVER.fullmatch(name):
            purge.add(child)
        elif _is_record(child.name):
            purge.retained.append(child)
        else:
            purge.add_database(child, owned)

    companion = home / "companion"
    if not purge.plain(companion):
        return purge
    for child in _children(companion, purge):
        name = child.name.casefold()
        if _is_record(name) or name == _CAPSULES:
            purge.retained.append(child)
        elif not purge.plain(child) or purge.add_database(child, _COMPANION_DATABASES):
            continue
        elif name == _RUN and _has_entries(child / _WAITING_LINES):
            purge.retained.append(child / _WAITING_LINES)
            for entry in _children(child, purge):
                if _is_record(entry.name):
                    purge.retained.append(entry)
                elif entry.name.casefold() != _WAITING_LINES:
                    purge.add_unless_records(entry)
        else:
            purge.add_unless_records(child)
    return purge


def _has_entries(folder: Path) -> bool:
    """Whether something is in *folder*, or it cannot be read."""
    try:
        return any(folder.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _children(folder: Path, purge: _Purge) -> list[Path]:
    """The entries of *folder*. One that cannot be read stays, with the reason."""
    try:
        return sorted(folder.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as exc:
        purge.kept.append((folder, f"it cannot be read: {exc.strerror or exc}"))
        return []


# ---------------------------------------------------------------------------
# Plan construction
# ---------------------------------------------------------------------------


def _build_plan(
    *,
    hard: bool,
    keep_data: bool,
    home: Path,
    teardowns: Sequence[Companion] = (),
) -> "tuple[list[Op], list[Path]]":
    """Assemble the ordered operation plan and the retained-path list."""
    ops: list[Op] = []

    routed_note, routed_detail = _routing_status()
    ops.append(
        Op(
            describe=f"Un-route Claude Code settings.json [{routed_note}]",
            run=_unroute_settings,
            phase="soft",
            plan_detail=routed_detail,
        )
    )
    ops.append(
        Op(
            describe="Reverse Codex companion install (retains journal/budget/capsules)",
            run=_teardown_codex,
            phase="soft",
            prints=True,
        )
    )
    for companion in teardowns:
        ops.append(
            Op(
                describe=(
                    f"Reverse {companion.name} companion install (retains journal/budget/capsules)"
                ),
                run=partial(_teardown, companion),
                phase="soft",
                prints=True,
            )
        )
    ops.append(Op(describe="Stop running proxy (if any)", run=_stop_proxy, phase="soft"))

    retained: list[Path] = []
    if hard:
        purge = _hard_targets(home, keep_data)
        to_delete, retained = purge.delete, purge.retained
        if keep_data:
            ops.append(
                Op(
                    describe=f"--keep-data: retain ALL user data under {home}",
                    run=lambda: (_OUTCOME_SKIP, f"retained {home}"),
                    phase="hard",
                )
            )
        else:
            ops.append(
                Op(
                    describe="Check that no other proxy runs",
                    run=_check_no_proxy,
                    phase="check",
                )
            )
            for target in to_delete:
                ops.append(
                    Op(
                        describe=f"Delete {target}",
                        run=partial(_remove_path, target),
                        phase="hard",
                    )
                )
            if not to_delete:
                ops.append(
                    Op(
                        describe=f"Purge {home} (already clean — nothing to delete)",
                        run=lambda: (_OUTCOME_NOOP, f"{home} already clean"),
                        phase="hard",
                    )
                )
            for path, reason in purge.kept:
                ops.append(
                    Op(
                        describe=f"Keep {path}",
                        run=partial(_keep, reason),
                        phase="keep",
                        plan_detail=reason,
                    )
                )

    return ops, retained


def _keep(reason: str) -> "tuple[str, str]":
    return _OUTCOME_SKIP, reason


# ---------------------------------------------------------------------------
# Confirmation
# ---------------------------------------------------------------------------


def _confirm_hard(ops: list[Op], retained: list[Path], run_pip: bool) -> bool:
    """Show every path that will be deleted + the pip step, require explicit y."""
    print(_c("⚠️  HARD uninstall — this will permanently delete:", _YELLOW))
    deletes = [op.describe for op in ops if op.phase == "hard"]
    if deletes:
        for line in deletes:
            print(f"    {line}")
    else:
        print("    (no state files found to delete)")
    if retained:
        print(_c("  Retained (user data):", _DIM))
        for r in retained:
            print(f"    {r}")
    kept = [op for op in ops if op.phase == "keep"]
    if kept:
        print(_c("  Not deleted:", _DIM))
        for op in kept:
            print(f"    {op.describe.removeprefix('Keep ')}: {op.plan_detail}")
    if run_pip:
        print(_c("  Then: pip uninstall tokenpak", _YELLOW))
    try:
        answer = input("Proceed? Type 'y' to confirm: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return False
    return answer == "y"


# ---------------------------------------------------------------------------
# Package removal (LAST — self-uninstall caveat)
# ---------------------------------------------------------------------------


def _pip_uninstall_cmd() -> list[str]:
    return [*python_module_command("pip"), "uninstall", "-y", "tokenpak"]


def _run_pip_uninstall(receipt: Receipt) -> None:
    """Run pip uninstall as the final action. We do NOT import tokenpak modules
    afterward (the package is being removed out from under us)."""
    cmd = _pip_uninstall_cmd()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except Exception as exc:
        receipt.lines.append(
            {
                "phase": "package",
                "op": "pip uninstall tokenpak",
                "outcome": _OUTCOME_FAIL,
                "detail": f"could not invoke pip: {exc}",
            }
        )
        receipt.errors += 1
        return
    if proc.returncode == 0:
        receipt.lines.append(
            {
                "phase": "package",
                "op": "pip uninstall tokenpak",
                "outcome": _OUTCOME_DONE,
                "detail": "package removed",
            }
        )
    else:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        receipt.lines.append(
            {
                "phase": "package",
                "op": "pip uninstall tokenpak",
                "outcome": _OUTCOME_FAIL,
                "detail": f"pip exited {proc.returncode}: {tail[0]}",
            }
        )
        receipt.errors += 1


# ---------------------------------------------------------------------------
# Receipt printing
# ---------------------------------------------------------------------------

_GLYPH = {
    _OUTCOME_DONE: ("✅", _GREEN),
    _OUTCOME_NOOP: ("—", _DIM),
    _OUTCOME_SKIP: ("•", _DIM),
    _OUTCOME_FAIL: ("❌", _RED),
}


def _print_receipt(receipt: Receipt) -> None:
    mode = "hard" if receipt.hard else "soft"
    header = f"tokenpak uninstall --{mode}"
    if receipt.dry_run:
        header += "  (dry-run — nothing changed)"
    print(_c(header, _YELLOW if receipt.hard else _GREEN))
    print()
    for line in receipt.lines:
        glyph, code = _GLYPH.get(line["outcome"], ("?", _DIM))
        label = "WOULD: " if receipt.dry_run else ""
        print(f"  {_c(glyph, code)}  {label}{line['op']}")
        if line.get("detail"):
            print(f"       {_c(line['detail'], _DIM)}")
    print()
    if receipt.retained:
        print(_c("Retained (user data — never deleted by default):", _DIM))
        for r in receipt.retained:
            print(f"  • {r}")
        print()
    if not receipt.hard:
        print(_c("Re-route Claude Code any time with: tokenpak setup", _GREEN))
        print(_c("Re-route Codex any time with: tokenpak codex --install-only", _GREEN))
        print(_c("Re-route Gemini any time with: tokenpak gemini --install-only", _GREEN))
    if receipt.errors:
        print(
            _c(f"{receipt.errors} operation(s) failed — see ❌ lines above.", _RED),
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _choose_mode() -> "Optional[str]":
    """Interactive chooser for a bare ``tokenpak uninstall``.

    Returns "soft", "hard", or None to cancel. EOF and Ctrl-C cancel: a
    non-answer must never select the more destructive option.

    The prompt this replaces read *"Hard (purge everything)"*, which is not
    what ``--hard`` does — it deliberately keeps the session journal, the
    budget history and the saved capsules. A destructive prompt that overstates
    its own reach teaches the user to distrust the accurate ones, and a user
    who believed it would think their history was already gone.
    """
    print("How much do you want to remove?")
    print()
    print(f"  {_c('[1] Un-route', _GREEN)} (recommended) — stop routing your clients through")
    print("      tokenpak. Configuration, history and saved data are all kept.")
    print("      Reversible: `tokenpak setup` re-routes Claude Code; Codex and")
    print("      Gemini users re-run `tokenpak codex --install-only` or")
    print("      `tokenpak gemini --install-only`.")
    print()
    print(f"  {_c('[2] Remove stored state', _YELLOW)} — un-route, then delete")
    print("      stored state including your configuration, caches, local")
    print("      databases, saved Paks, templates, cards and license, and")
    print("      offer to remove the package.")
    print("      Your session journal, budget history and capsules are KEPT.")
    print()
    print("  [q] Cancel")
    try:
        choice = input("\nChoose [1/2/q] (default 1): ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    if choice in ("", "1", "s", "soft"):
        return "soft"
    if choice in ("2", "h", "hard"):
        return "hard"
    return None


def run_uninstall(
    soft: bool = False,
    hard: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    keep_data: bool = False,
    output_json: bool = False,
    teardowns: Sequence[Companion] = (),
) -> int:
    """Run the uninstall flow. Returns a process exit code.

    *teardowns* are more companions to remove. The caller gives them, because
    this module must not import the companion.

    Exit codes:
      0  success (incl. dry-run, incl. clean no-op)
      1  one or more operations failed
      2  ambiguous/unsafe invocation refused (no destructive default; non-TTY
         --hard without --yes)
    """
    from ... import _paths

    home = _paths.home()

    # ── Mode resolution (never guess a destructive default; AC-S1) ──────────
    if hard and soft:
        _emit_error("specify only one of --soft / --hard", output_json)
        return 2
    if not soft and not hard:
        interactive = sys.stdin.isatty() and sys.stdout.isatty() and not output_json
        if not interactive:
            _emit_error(
                "specify --soft (un-route; keeps everything) or --hard (also "
                "delete stored state including config, caches, databases, saved "
                "Paks, templates, cards and license; keeps the session journal, "
                "budget history and capsules)",
                output_json,
            )
            return 2
        # Interactive bare invocation: ask, default soft (reversible).
        chosen = _choose_mode()
        if chosen is None:
            _emit_error("aborted — nothing was changed", output_json)
            return 2
        if chosen == "hard":
            hard = True
        else:
            soft = True

    # ── HARD safety gate (AC-S1) ────────────────────────────────────────────
    run_pip = hard  # offer/run package removal only under --hard
    if hard and not dry_run and not yes:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            _emit_error(
                "--hard requires --yes in non-interactive use (refusing to delete)",
                output_json,
            )
            return 2

    # ── Build the single ordered plan (drives dry-run AND real run) ─────────
    ops, retained_paths = _build_plan(
        hard=hard, keep_data=keep_data, home=home, teardowns=teardowns
    )
    retained = [str(p) for p in retained_paths]

    receipt = Receipt(
        soft=soft,
        hard=hard,
        dry_run=dry_run,
        keep_data=keep_data,
        home=str(home),
        retained=retained,
    )

    # ── Dry-run: describe the exact plan, touch nothing ─────────────────────
    if dry_run:
        for op in ops:
            # Detail is empty unless the plan knows more than the op line says:
            # the line already carries the full description, so we avoid
            # printing it twice in the receipt.
            receipt.record(op, _OUTCOME_SKIP, op.plan_detail)
        if run_pip:
            receipt.lines.append(
                {
                    "phase": "package",
                    "op": "pip uninstall tokenpak",
                    "outcome": _OUTCOME_SKIP,
                    "detail": (
                        "would run LAST; self-uninstall — no tokenpak imports "
                        "afterward (detached shell on Windows)"
                    ),
                }
            )
        return _finish(receipt, output_json, dry=True)

    # ── Confirmation for destructive --hard ─────────────────────────────────
    if hard and not yes:
        # Interactive (already verified TTY above).
        if not _confirm_hard(ops, retained_paths, run_pip):
            _emit_error("aborted — nothing was changed", output_json)
            return 2

    # ── Execute the plan in order ───────────────────────────────────────────
    # A companion prints its own report; suppress noise under --json so output
    # stays parseable.
    proxy_runs = False
    for op in ops:
        if proxy_runs and op.phase in ("check", "hard"):
            outcome, detail = _OUTCOME_SKIP, "not deleted: the proxy still runs"
            if op.phase == "check":
                detail = "the proxy still runs"
        elif output_json and op.prints:
            outcome, detail = _silenced(op.run)
        else:
            outcome, detail = op.run()
        if op.run in (_stop_proxy, _check_no_proxy) and outcome == _OUTCOME_FAIL:
            proxy_runs = True
        receipt.record(op, outcome, detail)

    # ── Package removal LAST (after all home purging) ───────────────────────
    if run_pip:
        if proxy_runs:
            receipt.lines.append(
                {
                    "phase": "package",
                    "op": "pip uninstall tokenpak",
                    "outcome": _OUTCOME_SKIP,
                    "detail": "the proxy still runs; stop it, then run uninstall again",
                }
            )
        elif yes:
            _run_pip_uninstall(receipt)
        else:
            # Interactive secondary confirm specifically for package removal.
            try:
                ans = (
                    input("Remove the tokenpak package now (pip uninstall)? [y/N] ").strip().lower()
                )
            except (EOFError, KeyboardInterrupt):
                ans = "n"
            if ans == "y":
                _run_pip_uninstall(receipt)
            else:
                receipt.lines.append(
                    {
                        "phase": "package",
                        "op": "pip uninstall tokenpak",
                        "outcome": _OUTCOME_SKIP,
                        "detail": "skipped (run `pip uninstall tokenpak` to finish)",
                    }
                )

    return _finish(receipt, output_json, dry=False)


def _silenced(fn: Callable[[], "tuple[str, str]"]) -> "tuple[str, str]":
    """Run *fn* without its output, which keeps ``--json`` clean. Errors go to stderr."""
    import contextlib
    import io

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn()
    for line in buf.getvalue().splitlines():
        if line.lstrip().startswith("[!!]"):  # The reason of an error is in no receipt.
            print(line.strip(), file=sys.stderr)
    return result


def _finish(receipt: Receipt, output_json: bool, *, dry: bool) -> int:
    if output_json:
        print(json.dumps(receipt.to_json(), indent=2))
    else:
        _print_receipt(receipt)
    return 1 if receipt.errors else 0


def _emit_error(msg: str, output_json: bool) -> None:
    if output_json:
        print(json.dumps({"error": msg}), file=sys.stderr)
    else:
        print(_c(f"uninstall: {msg}", _RED), file=sys.stderr)


__all__ = ["run_uninstall"]
