# SPDX-License-Identifier: Apache-2.0
"""Canonical on-disk path resolver for TokenPak.

Single source of truth for where TokenPak stores user state, system
state, and Pro daemon coordination files. New code MUST route through
this module rather than building ``Path.home() / ".tokenpak"`` ad hoc.

Resolution order:
    1. ``TOKENPAK_HOME`` env var (operator override, e.g. for sandboxes)
    2. whichever home already **holds state**, canonical preferred — so an
       existing install is never moved out from under its own readers by a
       directory that happened to get created
    3. ``~/.tpk/`` if it exists (canonical default)
    4. ``~/.tokenpak/`` if it exists (legacy fallback — zero-touch upgrade)
    5. ``~/.tpk/``

A *new* install always starts canonical: :func:`write_home` will not begin one
in the legacy directory. An *existing* legacy install keeps reading and writing
where it already lives until ``tokenpak config migrate`` moves it explicitly.

The license file is the one exception to "one home per install": it is found
per file, in whichever default home holds it. See :func:`license_file`.

Layout:
    <home>/
        config.{json,yaml}      user config (config commands)
        license.json            license store (licensing module)
        debug.log               doctor/diagnostics log
        index.json              vault index
        templates/              user templates
        fleet.yaml              fleet manifest
        pinned_blocks.json      retain pins
        requests.jsonl          request log
        telemetry.db            telemetry store
        monitor.db              request ledger
        tunnels/                dashboard SSH tunnel state (control sockets, pids)
        companion/              companion subsystem state
        pro/                    Pro daemon coordination (sock-info, state)

The resolver is deliberately read-only — it does not create directories.
Callsites that need a directory must call ``ensure_home()`` (creates
``<home>/`` with mode 0700) or build their own ensure-step.
"""

from __future__ import annotations

import atexit
import errno
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import IO, Any, Optional
from urllib.parse import quote

CANONICAL_DIRNAME = ".tpk"
LEGACY_DIRNAME = ".tokenpak"
ENV_VAR = "TOKENPAK_HOME"

# Canonical TokenPak home layout subdirectories. ``under()`` fail-loud rejects
# any extension-less first segment that is not in this set (or _ADOPTED_SUBDIRS),
# per the always-dynamic fail-loud principle: do not silently accept unknown
# subdirs (a typo'd subdir would otherwise create junk state). New subdirs are
# added here when the canonical layout is amended.
_STD_33_SUBDIRS: frozenset[str] = frozenset(
    {
        "templates",
        "companion",
        "pro",
        # dispatch/ — TokenPak Dispatch runtime state (runs.db, artifacts/,
        # tmp/, overlays/). Added per the canonical layout amendment of
        # 2026-05-20.
        "dispatch",
        "tunnels",
    }
)

# Subdirs in active use that are not (yet) enumerated in the canonical layout.
# Tracked separately so the drift is visible and can be reconciled into the
# canonical layout rather than silently blessed. ``paks/`` is written by
# tokenpak/cli/commands/pak.py and predates the resolver's fail-loud contract.
_ADOPTED_SUBDIRS: frozenset[str] = frozenset(
    {
        "paks",
    }
)


def _known_subdirs() -> frozenset[str]:
    """All subdir names ``under()`` will accept (canonical layout + adopted)."""
    return _STD_33_SUBDIRS | _ADOPTED_SUBDIRS


def _is_top_level_file(name: str) -> bool:
    """True when the first segment names a top-level file (e.g. ``config.json``).

    The resolver contract explicitly sanctions ``under("file")`` for top-level
    files ("always ... call ``_paths.under(\"file\")``"). Every top-level file
    carries an extension (``config.json``, ``license.json``, ``telemetry.db``
    ...), so the presence of a ``.`` distinguishes a file target from a
    (typo'd) subdir target.
    """
    return "." in name


_MONITOR_DB_ENV = "TOKENPAK_DB"
_MONITOR_DB_ENV_COMPAT = "TOKENPAK_MONITOR_DB"
_MONITOR_TABLE = "requests"


#: Top-level files that only TokenPak writes. Presence of any one of them is
#: what makes a directory *this install's* home rather than a directory that
#: merely shares the name.
_STATE_FILES: frozenset[str] = frozenset(
    {
        "config.json",
        "config.yaml",
        "license.json",
        "index.json",
        "fleet.yaml",
        "pinned_blocks.json",
        "requests.jsonl",
        "telemetry.db",
        "monitor.db",
        "budget.db",
        "debug.log",
        "watchdog.log",
        "proxy.pid",
        "cooldowns.json",
        "auth-profiles.json",
        "alert_state.json",
        ".seen_intro",
    }
)


#: Product-owned files that migration carries but that must NOT count as
#: "this home holds state" in :func:`_holds_state`.
#:
#: They are kept apart from ``_STATE_FILES`` on purpose. ``_STATE_FILES`` decides
#: which home an install lives in, so widening it moves reads and writes for
#: installs that happen to hold only one of these files. Migration needs the
#: wider question ("did TokenPak write this?") without changing that answer.
#: Each name below is written by a product module through this resolver or a
#: ``get_db_path`` lookup; operator material that merely sits in the same
#: directory is deliberately absent.
_MIGRATION_STATE_FILES: frozenset[str] = frozenset(
    {
        # ledgers and databases
        "artifacts.db",
        "cost.db",
        "ctx_store.db",
        "estimate_pairs.db",
        "execution_ledger.db",
        "memory.db",
        "metrics.db",
        "registry.db",
        "replay.db",
        "routing_ledger.db",
        "spend_guard.db",
        "usage.db",
        # configuration and credentials
        "budget_config.yaml",
        "credentials.toml",
        "footer.json",
        "goals.yaml",
        "routes.toml",
        "routes.yaml",
        "triggers.json",
        "triggers.yaml",
        "vault.yaml",
        # learned and recorded state
        "agents.json",
        "attribution_history.json",
        "baselines.json",
        "cache_store.json",
        "calibration.json",
        "case_memory.json",
        "compression_dict.json",
        "compression_events.jsonl",
        "dashboard_token",
        "debug.json",
        "demo_events.jsonl",
        "error_patterns.json",
        "failure_signatures.json",
        "goal_state.json",
        "history.jsonl",
        "install_id",
        "instruction_table.json",
        "learning.json",
        "memory_promoter.json",
        "metrics_buffer.jsonl",
        "openclaw_sessions.json",
        "precondition_failures.jsonl",
        "preconditions.json",
        "pricing.json",
        "retrieval_watchdog_history.json",
        "retry_events.jsonl",
        "scheduled.json",
        "shadow_observations.jsonl",
        "stability_scores.json",
        "trigger_log.json",
        "update_check.json",
        "vault_index.json",
        "workflow_stats.json",
    }
)

#: Product-owned subdirectories that migration carries beyond the layout set.
_MIGRATION_STATE_DIRS: frozenset[str] = frozenset(
    {
        "artifacts",
        "cache",
        "data",
        "entries",
        "examples",
        "fingerprint_cache",
        "handoffs",
        "hooks",
        "macros",
        "prove",
        "recipes",
        "recovery",
        "retry_state",
        "runbooks",
        "skills",
        "telemetry",
        "usage_spool",
        "vault",
        "workflows",
    }
)

#: Entries that are live process state (sockets, locks, pid files, tunnel
#: control sockets). They describe a running process, so they are never carried
#: to another home.
_RUNTIME_SUFFIXES: tuple[str, ...] = (
    ".pid",
    ".sock",
    ".lock",
    ".sock-info",
    ".tmp",
    "-wal",
    "-shm",
    "-journal",
)
_RUNTIME_ENTRIES: frozenset[str] = frozenset({"tunnels", "run", "tmp", "locks", "proxy.pid"})


def product_state_names() -> frozenset[str]:
    """Names directly under a home that TokenPak itself writes.

    Derived from the resolver's own registries so migration never keeps a
    second list: the layout files, the known subdirectories, and the product
    files and directories only migration needs to know about.
    """
    return _STATE_FILES | _MIGRATION_STATE_FILES | _known_subdirs() | _MIGRATION_STATE_DIRS


def is_runtime_entry(name: str) -> bool:
    """True for live-process files (locks, sockets, pid files, sidecars)."""
    return name in _RUNTIME_ENTRIES or name.endswith(_RUNTIME_SUFFIXES)


def is_split_home() -> bool:
    """True when both default homes hold product state (a split install).

    Always False under ``TOKENPAK_HOME``: a scoped home is a closed world.
    """
    if os.environ.get(ENV_VAR, "").strip():
        return False
    return _holds_state(canonical_home()) and _holds_state(legacy_home())


#: Receipt ``tokenpak home migrate --apply`` leaves in the canonical home. It
#: records that a migration finished so ``doctor`` can tell a deliberately kept
#: legacy home from a split one. It is not product state: it is never carried
#: between homes and does not count towards :func:`_holds_state`.
MIGRATION_RECEIPT = "home-migrated.json"


def migration_receipt_path() -> Path:
    """Where the migration receipt lives (always the canonical home)."""
    return canonical_home() / MIGRATION_RECEIPT


def read_migration_receipt(*, preserve_decimal_text: bool = False) -> Optional[dict[str, Any]]:
    """Read the receipt, optionally retaining JSON decimal numbers as source text."""
    import json

    try:
        data = json.loads(
            migration_receipt_path().read_text(encoding="utf-8"),
            parse_float=str if preserve_decimal_text else None,
        )
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


#: Summary key a receipt uses for items that need review (``home_migrate.CONFLICT``).
_RECEIPT_CONFLICT = "CONFLICT"


def migration_unresolved(receipt: Optional[dict[str, Any]]) -> int:
    """How many unresolved items a receipt can account for."""
    return _migration_unresolved_count(receipt) or 0


def _migration_unresolved_count(receipt: Optional[dict[str, Any]]) -> Optional[int]:
    """Return the unresolved count, or None when completion cannot be verified.

    Receipts written before the ``unresolved`` list existed carry only the
    per-action ``summary``; their conflict count is the best record there is.
    """
    if not isinstance(receipt, dict):
        return None
    listed = receipt.get("unresolved")
    summary = receipt.get("summary")
    listed_count = len(listed) if isinstance(listed, list) else None
    if not isinstance(summary, dict):
        return listed_count

    # The writer only records actions that occurred, so a missing CONFLICT key
    # in a summary means zero. Preserve whole floats and integer text.
    count = summary.get(_RECEIPT_CONFLICT, 0)
    if isinstance(count, bool) or not isinstance(count, (int, float, str)):
        return listed_count
    if isinstance(count, float) and not count.is_integer():
        return listed_count
    try:
        conflicts = int(count)
    except ValueError:
        return listed_count
    if conflicts < 0:
        return listed_count
    if conflicts == 0 and listed_count is None and "unresolved" in receipt:
        return None
    return max(listed_count or 0, conflicts)


def migration_receipt_complete(receipt: Optional[dict[str, Any]]) -> bool:
    """True when *receipt* records a migration that finished with nothing unresolved.

    A receipt without a ``status`` predates it and counts as finished only when
    its summary shows no conflicts. Any status other than ``complete`` does not.
    """
    if not isinstance(receipt, dict):
        return False
    status = receipt.get("status")
    if status is not None and status != "complete":
        return False
    return _migration_unresolved_count(receipt) == 0


def is_migrated_home() -> bool:
    """True for a split install that ``tokenpak home migrate --apply`` has finished.

    Both homes still hold state (the legacy one is kept as a backup), and a
    receipt says the merge ran with nothing left unresolved. This does not say
    the legacy home is quiet: see :func:`legacy_written_since_migration`. A
    migration that left items unresolved is :func:`is_migration_incomplete`.
    """
    return is_split_home() and migration_receipt_complete(read_migration_receipt())


def is_migration_incomplete() -> bool:
    """True when the receipt records unresolved items and the legacy home is still there.

    Deliberately not gated on :func:`is_split_home`. That asks which home reads
    resolve to and counts only the resolver's own state files, while migration
    also carries ledgers and other product state that do not decide it. A home
    holding only those still has unresolved data left in the legacy tree. An
    explicit ``TOKENPAK_HOME`` is a separate install and never has one.
    """
    if os.environ.get(ENV_VAR, "").strip():
        return False
    receipt = read_migration_receipt()
    return receipt is not None and has_legacy() and not migration_receipt_complete(receipt)


def legacy_written_since_migration(
    limit: int = 5, *, config_only: bool = False
) -> Optional[list[str]]:
    """Return newer legacy files, or None when the receipt epoch is unavailable.

    With config_only, inspect config.yaml independently of the general scan.
    """
    receipt = read_migration_receipt(preserve_decimal_text=True)
    if receipt is None:
        return None
    epoch = receipt.get("epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, (int, str)):
        return None
    try:
        since = Decimal(epoch)
        # UTC dates represented by receipts end just before the start of year 10000.
        if not since.is_finite() or not 0 <= since < 253402300800:
            return None
        if isinstance(epoch, str):
            # Enforce the existing numeric text syntax, including underscore placement.
            float(epoch)
    except (InvalidOperation, ValueError):
        return None
    legacy = legacy_home()
    newer: list[str] = []

    def visit(path: Path, rel: str) -> None:
        if len(newer) >= limit or is_runtime_entry(path.name) or path.is_symlink():
            return
        try:
            if path.is_dir():
                for child in sorted(path.iterdir()):
                    visit(child, f"{rel}/{child.name}")
            elif not path.name.endswith(".log"):
                # Construct exact seconds without arithmetic in the active decimal context.
                if Decimal(f"{path.stat().st_mtime_ns}e-9") > since:
                    newer.append(rel)
        except OSError:
            return

    names = (CONFIG_CANONICAL,) if config_only else sorted(product_state_names())
    for name in names:
        entry = legacy / name
        if entry.exists() or entry.is_symlink():
            visit(entry, name)
    return newer


def _holds_state(path: Path) -> bool:
    """True when *path* holds state this install wrote.

    Deliberately an allowlist, and deliberately strict. "Contains anything at
    all" is too weak a test: a Finder visit leaves ``.DS_Store``, an editor
    leaves a lockfile, and either would be enough to hand a populated home to
    an empty one. It is checked against the known layout instead.

    Being wrong in the two directions is not symmetric, which is why this errs
    strict. A false negative resolves to the canonical home and behaves like a
    fresh install — recoverable, and the direction the product wants anyway. A
    false positive captures an installation permanently. Unrecognised contents
    therefore do not count.
    """
    try:
        if not path.is_dir():
            return False
        for name in (*_STATE_FILES, *_known_subdirs()):
            try:
                (path / name).lstat()
                return True
            except FileNotFoundError:
                continue
        return False
    except OSError:
        # Unreadable is not empty. Treating it as state keeps a home whose
        # permissions are broken from being silently abandoned in favour of a
        # fresh one, which would look like total data loss to its owner.
        return path.exists()


def _active_home() -> Optional[Path]:
    """The home this installation's state actually lives in, or ``None``.

    ``None`` means neither location holds anything — there is no install to
    preserve, so the caller is free to apply the documented presence order.
    """
    canonical = Path.home() / CANONICAL_DIRNAME
    if _holds_state(canonical):
        return canonical
    legacy = Path.home() / LEGACY_DIRNAME
    if _holds_state(legacy):
        return legacy
    return None


def home() -> Path:
    """Return the resolved TokenPak home directory for **reads**.

    Read resolution is compatibility-first so existing installs keep working:
    ``TOKENPAK_HOME`` → whichever home *holds state*, canonical preferred →
    then the documented presence order, ``~/.tpk`` if present → ``~/.tokenpak``
    if present → ``~/.tpk``.

    The content check is the layer above the presence order, and it is there
    because existence stopped being evidence. An empty ``~/.tpk`` must not
    outrank a populated ``~/.tokenpak``: an empty ``~/.tpk`` is exactly what
    ``ensure_home()`` leaves behind on a legacy install, and letting it win
    moved every subsequent read to a directory holding nothing — which read
    back as "no license", "no config", "no data" on an install that had all
    three. Where neither home holds state there is nothing to get wrong, and
    the documented presence order applies unchanged.

    Reads and writes resolve to the same directory for every installation that
    has one. :func:`write_home` differs only in refusing to *start* a new
    install in the legacy location.
    """
    override = os.environ.get(ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    active = _active_home()
    if active is not None:
        return active
    canonical = Path.home() / CANONICAL_DIRNAME
    if canonical.exists():
        return canonical
    legacy = Path.home() / LEGACY_DIRNAME
    if legacy.exists():
        return legacy
    return canonical


def write_home() -> Path:
    """Return the directory that new state MUST be written to.

    ``TOKENPAK_HOME`` → the home that already holds state → ``~/.tpk``.

    A *new* install never starts in the legacy directory; that is the defect
    this split exists to fix, where a first-run flag written to ``~/.tokenpak``
    pinned resolution to the legacy path so no fresh install ever used the
    canonical home.

    An *existing* legacy install keeps writing where it already lives. Writing
    new state to ``~/.tpk`` while its config, license and telemetry sat in
    ``~/.tokenpak`` did not migrate the install — it split it in half, and the
    half each caller saw depended on which resolver it happened to use.
    Consolidation is what ``tokenpak config migrate`` is for, and it stays
    explicit.
    """
    override = os.environ.get(ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    return _active_home() or (Path.home() / CANONICAL_DIRNAME)


def read_candidates() -> list[Path]:
    """Homes to search when reading existing state, most-preferred first.

    Lets a caller find state written by an older version without ever
    implying that the legacy location is a valid write target.
    """
    seen: list[Path] = []
    override = os.environ.get(ENV_VAR, "").strip()
    if override:
        seen.append(Path(override).expanduser())
    for candidate in (Path.home() / CANONICAL_DIRNAME, Path.home() / LEGACY_DIRNAME):
        if candidate not in seen:
            seen.append(candidate)
    return seen


def resolve_existing(*parts: str) -> Optional[Path]:
    """First existing path for *parts* across :func:`read_candidates`.

    Returns ``None`` when the file exists in no home — the caller decides
    whether that is ``no_data`` or ``unavailable``; this function does not
    invent a default.
    """
    for base in read_candidates():
        candidate = base.joinpath(*parts)
        if candidate.exists():
            return candidate
    return None


#: Env override for companion state. Read here rather than in the companion
#: package because the proxy and the CLI both need to resolve this path, and
#: the architecture forbids either of them importing ``tokenpak.companion``.
COMPANION_DIR_ENV = "TOKENPAK_COMPANION_JOURNAL_DIR"
_COMPANION_SUBDIR = "companion"


def companion_write_dir() -> Path:
    """Directory new companion state is written to.

    Canonical-only: the env override if set, else ``<write_home>/companion``.
    Never the legacy tree — an install that predates the canonical home keeps
    its journals readable (see :func:`companion_read_dirs`) without
    accumulating new ones there.

    Every companion process — hooks, MCP server, launcher, proxy endpoints —
    must agree on this path or they silently write to different databases.
    """
    override = os.environ.get(COMPANION_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return write_home() / _COMPANION_SUBDIR


def companion_read_dirs() -> list[Path]:
    """Existing companion directories to read, most-preferred first.

    Readers must search across homes: a user who installed before the
    canonical home existed has real journal data in the legacy tree, and
    reporting $0.00 because we only looked in the new location would be the
    absent-rendered-as-zero defect in a different costume.
    """
    override = os.environ.get(COMPANION_DIR_ENV, "").strip()
    if override:
        path = Path(override).expanduser()
        return [path] if path.exists() else []
    dirs: list[Path] = []
    for base in read_candidates():
        candidate = base / _COMPANION_SUBDIR
        if candidate.exists() and candidate not in dirs:
            dirs.append(candidate)
    return dirs


def companion_file(name: str) -> Optional[Path]:
    """First existing companion file called *name*, or ``None``.

    ``None`` means "no data anywhere", which is a different answer from
    "zero"; callers must not substitute one for the other.
    """
    for base in companion_read_dirs():
        candidate = base / name
        if candidate.exists():
            return candidate
    return None


def companion_run_dir() -> Path:
    """Runtime coordination directory (session markers, generated config)."""
    return companion_write_dir() / "run"


def legacy_home() -> Path:
    """Return the legacy ``~/.tokenpak/`` path (always — for migration probes)."""
    return Path.home() / LEGACY_DIRNAME


def canonical_home() -> Path:
    """Return the canonical ``~/.tpk/`` path (always — for migration targets)."""
    return Path.home() / CANONICAL_DIRNAME


def has_legacy() -> bool:
    """True if ``~/.tokenpak/`` exists on disk (migration trigger)."""
    return legacy_home().exists()


def has_canonical() -> bool:
    """True if ``~/.tpk/`` exists on disk."""
    return canonical_home().exists()


def needs_migration() -> bool:
    """True when this install is living in the legacy directory.

    This is the migration trigger condition. ``tokenpak config migrate``
    backs up the legacy tree, copies it to the canonical location, and
    leaves the legacy tree in place (rename-after-soak, not delete) so
    no user state is destroyed.

    Keyed on where reads actually resolve, not on which directories exist.
    Asking "does ``~/.tpk`` exist" answered no for the population that most
    needs telling — an install whose state is in the legacy home beside an
    empty canonical directory, which is precisely the shape the resolver now
    rescues. It would have been rescued and never told.

    This is deliberately the same question as :func:`is_legacy_active`. An
    empty legacy directory that reads still resolve to is worth migrating
    too: it is the one shape where reads and writes disagree, and moving or
    removing it is what settles them.
    """
    return is_legacy_active()


def ensure_home(*, mode: int = 0o700) -> Path:
    """Create the write home if absent, with secure permissions. Returns it.

    Mode 0700 is enforced because the directory holds license keys, API
    credentials and Pro daemon coordination state.

    Two behaviours differ from the original implementation, both because the
    original guarantee did not hold in practice:

    * The target is :func:`write_home`, not :func:`home`. Otherwise the first
      call on a machine with a legacy tree would keep provisioning the legacy
      directory forever.
    * A group/world-accessible mode **is** repaired. The previous version
      documented "existing directories are not re-chmoded", which meant that
      whichever code path created the directory first decided its permissions
      — and the first-run flag created it at 0775 under the default umask, so
      the 0700 guarantee was defeated on every fresh install. Bits *beyond*
      the requested mode are cleared; nothing is loosened.
    """
    h = write_home()
    h.mkdir(mode=mode, parents=True, exist_ok=True)
    _harden_dir(h, mode=mode)
    return h


def _harden_dir(path: Path, *, mode: int = 0o700) -> None:
    """Clear group/other bits on *path* when present. Never loosens."""
    try:
        current = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if current & 0o077:
        try:
            path.chmod(current & mode)
        except OSError:
            pass


#: Canonical user-config filename. YAML is what ``tokenpak setup`` writes and
#: what the proxy reads, so it is the format of record.
CONFIG_CANONICAL = "config.yaml"

#: Read-compatibility config filenames, in preference order after the
#: canonical one. ``config.json`` is accepted for existing installs but is
#: never written by new code.
CONFIG_COMPAT = ("config.yml", "config.json")


#: Env override naming the configuration file itself. It wins over every home.
CONFIG_FILE_ENV = "TOKENPAK_CONFIG"


def _config_override() -> Optional[Path]:
    raw = os.environ.get(CONFIG_FILE_ENV, "").strip()
    return Path(raw).expanduser() if raw else None


def config_write_path() -> Path:
    """Where a new user config MUST be written: ``<write_home>/config.yaml``."""
    return _config_override() or write_home() / CONFIG_CANONICAL


#: What older versions wrote to a ``config.json`` that is no configuration.
_SWITCHES = frozenset({"debug", "stats_footer", "metrics.enabled", "capsule_builder.enabled"})


def _is_content(line: str) -> bool:
    """Whether a line of a YAML file can hold settings."""
    line = re.sub(r"(^|\s)#.*", "", line).strip()
    line = "".join(line.removeprefix("---").split())
    return line not in ("", "...", "{}", "~", "null", "Null", "NULL") and line[0] != "%"


def _holds_configuration(path: Path) -> Optional[bool]:
    """Whether the file can hide the configuration of a later home. ``None``: it does not,
    and nobody knows what is in it.

    A file that is empty or has only comments would otherwise shadow a populated
    one, and the user would silently run on defaults, without the limits in the
    real configuration on disk. The same holds for a ``config.json`` that is
    damaged, or that has only the switches of an older ``tokenpak debug on``.
    A YAML file that cannot be read is not empty.
    """
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if path.suffix != ".json":
            return any(map(_is_content, text.splitlines()))
        data = json.loads(text) if text.strip() else None
    except OSError:
        return None if path.suffix == ".json" else True
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return False if data is None else None
    names = {
        name
        for key, value in data.items()
        for name in ([f"{key}.{inner}" for inner in value] if isinstance(value, dict) else [key])
    }
    return not names <= _SWITCHES


def _config_files() -> tuple[Optional[Path], list[tuple[Path, bool]]]:
    """The user config in effect, if there is one, and the files that it was preferred to,
    each with whether it is damaged or cannot be read."""
    override = _config_override()
    if override is not None:
        return (override if override.exists() else None), []
    present = [
        path
        for base in read_candidates()
        for name in (CONFIG_CANONICAL, *CONFIG_COMPAT)
        if (path := base / name).exists()
    ]
    passed_over = []
    for path in present:
        holds = _holds_configuration(path)
        if holds:
            return path, passed_over
        passed_over.append((path, holds is None))
    return (present[0], passed_over[1:]) if present else (None, [])


def config_read_path() -> Optional[Path]:
    """The user config in effect, or ``None`` if there is none.

    ``TOKENPAK_CONFIG`` wins. Otherwise the first read home with a
    configuration, and in it the canonical name before the names of older
    versions. This is the single resolver: ``doctor`` previously looked for
    ``config.json`` alone while ``setup`` wrote ``config.yaml``, so completing
    setup left doctor reporting "no config → Run: tokenpak setup".
    """
    return _config_files()[0]


def is_configured() -> bool:
    """True when a user config exists in any supported location or format."""
    return config_read_path() is not None


#: Env override naming the license file itself. It wins over every home.
LICENSE_FILE_ENV = "TOKENPAK_LICENSE_FILE"
_LICENSE_FILENAME = "license.json"


def _license_present(path: Path) -> bool:
    """True when *path* is an existing license file (or a link to one).

    A file that exists but cannot be inspected counts as present. Skipping it
    would quietly hand the install to a different license, which is the
    "unreadable is not empty" rule :func:`_holds_state` applies to a home.
    """
    try:
        return path.is_file()
    except OSError:
        return True


def license_file(for_write: bool = False) -> Path:
    """The license file to read, or with ``for_write=True`` the one to write.

    The license is found per file, not per home. :func:`home` picks one
    directory for the whole install by what that directory holds, so a license
    that sat in the older home while newer state (companion data, logs, a Pro
    daemon directory) had been created in the canonical one was invisible: the
    install read as unlicensed although the file was on disk.

    Order, first match wins:

    1. ``TOKENPAK_LICENSE_FILE`` — that file, for reads and writes.
    2. ``TOKENPAK_HOME`` — ``<TOKENPAK_HOME>/license.json``, for reads and
       writes. A scoped home is a closed world: the default homes are never
       consulted, so a sandbox cannot see or replace a real license.
    3. ``~/.tpk/license.json`` if it exists, else ``~/.tokenpak/license.json``
       if it exists — for reads *and* writes, so activation, refresh and
       removal act on the file that is actually in effect. Where both exist
       the canonical one wins.
    4. No license in either home. Reads use ``home()/license.json`` and writes
       use ``write_home()/license.json``, so a first license goes where the
       rest of a new install's state goes (never into the legacy home by
       itself).

    This checks that a file is present, not that it is valid. It moves,
    copies and creates nothing, and it leaves :func:`home` and
    :func:`write_home` exactly as they are for all other state.
    """
    override = os.environ.get(LICENSE_FILE_ENV)
    if override:
        return Path(override)
    scoped = os.environ.get(ENV_VAR, "").strip() != ""
    if not scoped:
        for base in (canonical_home(), legacy_home()):
            candidate = base / _LICENSE_FILENAME
            if _license_present(candidate):
                return candidate
    return (write_home() if for_write else home()) / _LICENSE_FILENAME


def secure_file(path: Path, *, mode: int = 0o600) -> None:
    """Restrict a state file to the owner. Best effort; never raises.

    Applied to files that carry secrets or user configuration (``config.yaml``,
    ``license.json``, credential stores). Windows ignores POSIX bits, so this
    is a no-op there rather than an error.
    """
    try:
        current = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return
    if current & 0o077:
        try:
            path.chmod(current & mode)
        except OSError:
            pass


def under(*parts: str) -> Path:
    """Build a path under the resolved home: ``under("companion", "journal.db")``.

    Pure-path helper — does not create parents. Equivalent to
    ``home().joinpath(*parts)`` but spelled to encourage callsites to
    say what they want at the import site, not assemble strings.

    Fail-loud per the resolver contract: the first segment must be either a
    known layout subdir (``_STD_33_SUBDIRS`` / ``_ADOPTED_SUBDIRS``) or a
    top-level file (a name containing an extension). An unknown
    extension-less first segment raises ``ValueError`` rather than
    silently resolving — this catches typo'd subdirs (``under("compaion")``)
    and not-yet-enumerated subdirs before they create junk state.
    """
    if not parts:
        raise ValueError("under() requires at least one path segment")
    first = parts[0]
    if first in _known_subdirs() or _is_top_level_file(first):
        return home().joinpath(*parts)
    raise ValueError(
        f"unknown TokenPak home subdir {first!r}: allowed subdirs are "
        f"{sorted(_known_subdirs())}, or a top-level file (name with an "
        f"extension, e.g. 'config.json'). Add new subdirs to "
        f"_STD_33_SUBDIRS per a canonical layout amendment."
    )


def _validate_segments(parts: tuple[str, ...]) -> str:
    """Shared fail-loud check for :func:`under` and :func:`write_under`."""
    if not parts:
        raise ValueError("path builders require at least one path segment")
    first = parts[0]
    if first in _known_subdirs() or _is_top_level_file(first):
        return first
    raise ValueError(
        f"unknown TokenPak home subdir {first!r}: allowed subdirs are "
        f"{sorted(_known_subdirs())}, or a top-level file (name with an "
        f"extension, e.g. 'config.json'). Add new subdirs to "
        f"_STD_33_SUBDIRS per a canonical layout amendment."
    )


def write_under(*parts: str) -> Path:
    """Build a path under the **write** home: the destination for new state.

    The write-side counterpart to :func:`under`. Use it wherever the next
    statement creates something — a ``mkdir``, an open for write, a log
    handler.

    Using :func:`under` for that is what let a directory get created under the
    *read* home: on a machine with an empty leftover legacy directory the read
    resolver answers ``~/.tokenpak``, so writing through it put state in the
    legacy home — and because resolution keys on state, that one write captured
    the installation permanently. Reading decides where to look; it must not
    decide where to write.
    """
    _validate_segments(parts)
    return write_home().joinpath(*parts)


def is_legacy_active() -> bool:
    """True when the *resolved* home is the legacy directory.

    Used by doctor/setup to surface a "you're on legacy paths — run
    ``tokenpak config migrate`` to move to ``~/.tpk/``" advisory.

    An empty canonical directory does not make the advisory false; the
    question is which home the install is actually using.
    """
    return home() == legacy_home()


# Resolver-contract API names: ``resolved_home`` / ``is_legacy`` are the names
# the public path API uses. They alias the module's existing ``home`` /
# ``is_legacy_active`` so both spellings resolve identically and no existing
# callsite breaks.
def resolved_home() -> Path:
    """Alias for :func:`home`."""
    return home()


def is_legacy() -> bool:
    """Alias for :func:`is_legacy_active`."""
    return is_legacy_active()


# ---------------------------------------------------------------------------
# Monitor DB resolver
# ---------------------------------------------------------------------------


_MAX_STAGED_PROBE_BYTES = 128 * 1024 * 1024  # Bounded staged copy limit for WAL/journal probes
_STAGED_DIRS_LOCK = threading.Lock()
_ACTIVE_STAGED_DIRS: set[Path] = set()


# On POSIX, closing any descriptor of a file drops every lock that the process holds on
# it, also those of SQLite ("How To Corrupt An SQLite Database File", 2.2). Another
# program that closes the database then takes itself for the last user and deletes the
# ``-wal`` file, and the connections here go on writing into the deleted file. So a
# database that this process can have open is read through SQLite only, which keeps its
# descriptors until the locks are gone. The ``-wal`` and ``-journal`` files have no locks.
# ``tests/lint/test_sqlite_file_access.py`` holds the list of the exceptions.


def _open_here() -> set[tuple[int, int]]:
    """Device and inode of each file this process has open (POSIX)."""
    for listing in ("/proc/self/fd", "/dev/fd"):
        try:
            names = os.listdir(listing)
        except OSError:
            continue
        found: set[tuple[int, int]] = set()
        for name in names:
            try:
                info = os.fstat(int(name))
            except ValueError:
                continue
            except OSError as error:
                if error.errno == errno.EBADF:  # Closed meanwhile, as that of the listing.
                    continue
                raise
            found.add((info.st_dev, info.st_ino))
        return found
    raise OSError("cannot list the files this process has open (no /proc/self/fd or /dev/fd)")


def sqlite_uri(path: str | os.PathLike[str], options: str) -> str:
    """Return a SQLite URI, with *options*, for the file ``sqlite3.connect(path)`` opens.

    ``Path.as_uri()`` turns Windows extended-length (``\\\\?\\C:\\...``) and UNC
    (``\\\\server\\share\\...``) paths into URI authorities that SQLite rejects or
    reads as a local path, and an unencoded ``file:`` string ends the path at
    ``?`` or ``#``. Percent-encoding every byte of the absolute native path
    leaves nothing for SQLite to parse: it decodes the bytes back to that path.

    ``os.path.abspath()`` removes ``..`` from the text. That is how Windows reads a path.
    Elsewhere the system follows a linked folder first, so ``link/..`` is another folder.
    """
    native = os.fsencode(path)
    if os.name == "nt":
        native = os.path.abspath(native)
    elif not os.path.isabs(native):  # The current folder can be gone; a full path needs none.
        native = os.path.join(os.getcwdb(), native)
    return f"file:{quote(native, safe='')}?{options}"


def _create_private_file(path: Path) -> None:
    """Create an empty database that only the owner can read, or raise ``FileExistsError``.

    On POSIX the file gets its name after its descriptor is closed. Another thread can
    open and lock the database as soon as the name is there.
    """
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    if os.name != "nt":
        if os.path.lexists(path):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(path))
        staged = path.with_name(f".{secrets.token_hex(8)}.new")
        os.close(os.open(staged, flags, 0o600))
        try:
            os.link(staged, path)
            return
        except FileExistsError:
            raise
        except OSError:
            pass  # A file system without hard links.
        finally:
            staged.unlink()
    os.close(os.open(path, flags, 0o600))


def _copy_database_file(source: Path, copy: Path) -> None:
    """Copy the database file *source* without its ``-wal``, and keep the locks on it.

    A checkpoint that did not end can leave the file shorter than its header says. The
    ``-wal`` has the missing pages. SQLite copies such a file only with ``writable_schema``;
    it cannot write to *source*. A file with missing pages that are not in the ``-wal``
    stays corrupt in the copy.
    """
    if os.name == "nt":  # Locks belong to the handle there.
        shutil.copyfile(source, copy)
        return
    uri = sqlite_uri(source, "mode=ro&immutable=1")
    with closing(sqlite3.connect(uri, uri=True)) as original, closing(sqlite3.connect(copy)) as new:
        original.execute("PRAGMA writable_schema=ON")
        new.execute("PRAGMA journal_mode=OFF")
        new.execute("PRAGMA synchronous=OFF")
        original.backup(new)


def _wipe_open_handle(handle: IO[bytes], *, min_size: int = 0) -> None:
    """Zero-overwrite an open binary file handle across its full byte length and fsync."""
    try:
        current = os.fstat(handle.fileno()).st_size
        total = max(min_size, current)
        if total > 0:
            zeros = b"\x00" * min(total, 65_536)
            handle.seek(0)
            remaining = total
            while remaining > 0:
                chunk = zeros if remaining >= len(zeros) else b"\x00" * remaining
                handle.write(chunk)
                remaining -= len(chunk)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
    except OSError:
        pass


def _wipe_staged_dir_files(tmp_dir: Path, *, remove_dir: bool = False) -> None:
    """Zero-overwrite and unlink any remaining regular files inside *tmp_dir*."""
    try:
        if tmp_dir.is_dir():
            for entry in list(tmp_dir.iterdir()):
                if entry.is_file() and not entry.is_symlink():
                    try:
                        with open(entry, "r+b") as handle:
                            _wipe_open_handle(handle)
                    except OSError:
                        pass
                    try:
                        entry.unlink()
                    except OSError:
                        pass
    except OSError:
        pass
    if remove_dir:
        with _STAGED_DIRS_LOCK:
            _ACTIVE_STAGED_DIRS.discard(tmp_dir)
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _cleanup_all_staged_dirs() -> None:
    with _STAGED_DIRS_LOCK:
        pending_dirs = list(_ACTIVE_STAGED_DIRS)
    for tmp_dir in pending_dirs:
        _wipe_staged_dir_files(tmp_dir, remove_dir=True)


atexit.register(_cleanup_all_staged_dirs)

# The process that staged a copy is in its name: ``tpk-ro-<pid>-x7k2``.
_STAGED_DIR_RE = re.compile(r"tpk-(?:guard-)?ro-([0-9]{1,10})-.+")


def _remove_abandoned_copies() -> None:
    """Wipe the staged copies of processes that ended before they could do it."""
    from tokenpak.platform.process import pid_alive

    try:
        with os.scandir(tempfile.gettempdir()) as entries:
            found = [(Path(e.path), _STAGED_DIR_RE.fullmatch(e.name)) for e in entries]
    except OSError:
        return
    for path, name in found:
        if name is None or int(name[1]) == os.getpid() or pid_alive(int(name[1])):
            continue
        try:
            info = path.lstat()
        except OSError:
            continue
        # A shared temporary folder can hold a link or a folder of another user.
        if stat.S_ISDIR(info.st_mode) and info.st_uid == getattr(os, "getuid", lambda: 0)():
            _wipe_staged_dir_files(path, remove_dir=True)


@contextmanager
def _staged_sqlite_readonly(
    resolved: Path,
    sidecar: Path,
    sidecar_suffix: str,
    *,
    prefix: str = "tpk-ro-",
    after_copy: Optional[Callable[[], None]] = None,
) -> Iterator[sqlite3.Connection]:
    """Stage *resolved* + ``-wal`` in a 0o700 temp dir and zero-wipe all staged files on close.

    Only supports ``-wal`` staging: hot rollback ``-journal`` files can be recovered and
    unlinked by SQLite during the first ``SELECT`` before cleanup runs, so callers must
    fail closed on hot rollback journals rather than staging them.

    Overwrites the staged ``-wal`` sidecar with zero bytes + ``fsync`` BEFORE
    ``conn.close()`` so SQLite cannot unlink an unwiped WAL on close (and avoids Windows
    ``DeleteFileW`` sharing-violation stalls), then overwrites the staged ``.db`` and any
    remaining files after ``conn.close()`` before removing the directory.
    """
    if sidecar_suffix != "-wal":
        raise OSError(f"refusing to stage unsupported SQLite sidecar {sidecar_suffix!r}")
    _remove_abandoned_copies()
    with tempfile.TemporaryDirectory(prefix=f"{prefix}{os.getpid()}-") as raw_dir:
        tmp_dir = Path(raw_dir)
        try:
            os.chmod(tmp_dir, 0o700)
        except OSError:
            pass
        with _STAGED_DIRS_LOCK:
            _ACTIVE_STAGED_DIRS.add(tmp_dir)
        staged = tmp_dir / "probe.db"
        staged_sidecar = tmp_dir / f"probe.db{sidecar_suffix}"
        sidecar_size = 0
        try:
            _copy_database_file(resolved, staged)
            shutil.copyfile(sidecar, staged_sidecar)
            sidecar_size = staged_sidecar.stat().st_size
            for part in (staged, staged_sidecar):
                try:
                    os.chmod(part, 0o600)
                except OSError:
                    pass
            if after_copy is not None:
                after_copy()
            conn = sqlite3.connect(str(staged), timeout=2)
            try:
                yield conn
            finally:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                # Wipe staged -wal BEFORE conn.close() while SQLite still keeps it
                # on disk; closing the wipe handle before conn.close() lets SQLite unlink the
                # already-zeroed sidecar immediately on both POSIX and Windows.
                if staged_sidecar.exists() and not staged_sidecar.is_symlink():
                    try:
                        with open(staged_sidecar, "r+b") as handle:
                            _wipe_open_handle(handle, min_size=sidecar_size)
                    except OSError:
                        pass
                conn.close()
        finally:
            _wipe_staged_dir_files(tmp_dir, remove_dir=False)
            with _STAGED_DIRS_LOCK:
                _ACTIVE_STAGED_DIRS.discard(tmp_dir)


_ROLLBACK_JOURNAL_HEADER_LEN = 28


def _is_cold_persist_journal(journal: Path) -> bool:
    """True when *journal* is a cleanly committed SQLite PERSIST journal (28-byte zero header).

    SQLite's documented ``PERSIST`` journal mode zeroes the first 28 header bytes on
    commit/rollback instead of unlinking the journal file. Any shorter file or any
    non-zero byte in the 28-byte header (including the 8-byte hot-journal magic) is
    treated as hot/unverifiable and rejected fail-closed.
    """
    with open(journal, "rb") as handle:
        head = handle.read(_ROLLBACK_JOURNAL_HEADER_LEN)
    return len(head) == _ROLLBACK_JOURNAL_HEADER_LEN and head == (
        b"\x00" * _ROLLBACK_JOURNAL_HEADER_LEN
    )


def _is_rollback_mode_header(db_path: Path) -> bool:
    """True when *db_path*'s SQLite header indicates rollback-journal format (bytes 18-19 == 1, 1)."""
    if os.name != "nt":
        # An exclusive connection to a WAL database must first lock the whole file. A
        # read-only descriptor cannot do that, so it fails before it makes a ``-wal``.
        uri = sqlite_uri(db_path, "mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as conn:
            conn.execute("PRAGMA locking_mode=EXCLUSIVE")
            try:
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.OperationalError as exc:
                return "locked" in str(exc)  # The caller then waits for the lock.
            except sqlite3.Error:
                return False
        return True
    with open(db_path, "rb") as handle:
        head = handle.read(20)
    return len(head) == 20 and head[:16] == b"SQLite format 3\0" and head[18:20] == b"\x01\x01"


class _NotLookedAt(OSError):
    """Without a change of its files, nobody can say if the database is a good one."""


@contextmanager
def _open_monitor_readonly(
    resolved: Path, *, immutable: bool = False
) -> Iterator[sqlite3.Connection]:
    """Open *resolved* through real SQLite for schema and integrity inspection.

    - Without a non-empty ``-wal`` or hot ``-journal``, opens ``?mode=ro&immutable=1`` directly
      with zero temporary disk copies.
    - When a non-empty ``-journal`` is a demonstrably cold SQLite ``PERSIST`` journal
      (28-byte all-zero header), opens directly read-only (``?mode=ro&immutable=1`` when
      ``immutable=True``, or ``?mode=ro`` when ``immutable=False`` and no ``-wal`` exists on
      a rollback-mode DB header) with zero staging.
    - When a hot or corrupt rollback ``-journal`` (non-zero header or < 28 bytes) exists,
      fails closed with ``OSError`` without staging or mutating source files.
    - Under ``immutable=False`` with a ``-wal`` and a ``-shm``, on POSIX: another connection
      can be using the database, also one of this process, so SQLite reads it in place
      (``?mode=ro``) with the normal locks. The first read is done here: from then on no
      other connection can delete the two files. If the last writer closes just before that
      read, SQLite creates them again, as for each ordinary reader. So this is never used
      under ``immutable=True``.
    - When a non-empty ``-wal`` exists within ``_MAX_STAGED_PROBE_BYTES``, stages a 0o700
      private copy with pre-close zero-overwrite cleanup so real SQLite replays committed
      frames without creating or mutating ``-shm`` next to *resolved*.
    - When a WAL DB exceeds ``_MAX_STAGED_PROBE_BYTES``:
      - Under ``immutable=True`` (policy / read-only preview inspection), fails
        closed with ``OSError`` so source ``.db``/``-wal``/``-shm`` stay untouched.
      - Under ``immutable=False`` (operational proxy read/write selection) when an
        existing non-symlink ``-shm`` file is already present, validates via direct
        SQLite ``?mode=ro`` so healthy large ledgers are not redirected to fallback.
    """
    wal = resolved.with_name(resolved.name + "-wal")
    shm = resolved.with_name(resolved.name + "-shm")
    journal = resolved.with_name(resolved.name + "-journal")
    wal_present = wal.exists() or wal.is_symlink()
    if wal_present and (wal.is_symlink() or not wal.is_file()):
        raise OSError("unverifiable WAL sidecar")
    wal_size = wal.stat().st_size if wal_present else 0
    has_wal = wal_size > 0
    journal_present = journal.exists() or journal.is_symlink()
    if journal_present and (journal.is_symlink() or not journal.is_file()):
        raise OSError("unverifiable rollback journal sidecar")
    journal_size = journal.stat().st_size if journal_present else 0
    has_cold_persist_journal = False
    if journal_size > 0:
        if not _is_cold_persist_journal(journal):
            raise OSError("cannot safely verify SQLite DB with hot rollback journal")
        has_cold_persist_journal = True
    has_shm = shm.exists() and not shm.is_symlink() and shm.is_file()
    if os.name != "nt" and not immutable and wal_present and has_shm:
        uri = sqlite_uri(resolved, "mode=ro")
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            yield conn
        return
    if not has_wal:
        use_plain_ro = (
            not immutable
            and has_cold_persist_journal
            and not wal_present
            and _is_rollback_mode_header(resolved)
        )
        uri = sqlite_uri(resolved, "mode=ro" if use_plain_ro else "mode=ro&immutable=1")
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
            yield conn
        return
    total_bytes = resolved.stat().st_size + wal_size
    if total_bytes > _MAX_STAGED_PROBE_BYTES:
        if not immutable and has_shm:
            uri = sqlite_uri(resolved, "mode=ro")
            with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
                yield conn
            return
        reason = "WAL-mode monitor DB exceeds safe staged-probe size limit"
        raise _NotLookedAt(reason) if has_shm else OSError(reason)
    is_open = False
    try:
        with _staged_sqlite_readonly(resolved, wal, "-wal", prefix="tpk-ro-") as conn:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            is_open = True
            yield conn
    except (OSError, sqlite3.OperationalError) as exc:
        if isinstance(exc, sqlite3.Error) and (is_open or "locked" in str(exc)):
            raise
        raise _NotLookedAt(str(exc)) from exc  # For example no space for the copy.


def _probe_monitor_candidate(p: Path, *, immutable: bool = False) -> str:
    """Classify *p* in ONE probe as ``valid``, ``absent``, ``empty``, or ``unreadable``.

    Missing-file handling applies strictly to the original database lookup; any
    staging or integrity failure is classified ``unreadable``.
    """
    state = _look_at_monitor_candidate(p, immutable=immutable)
    return "unreadable" if state == "not looked at" else state


def _look_at_monitor_candidate(p: Path, *, immutable: bool = False) -> str:
    """The state of *p*, or ``not looked at`` if the proxy can still find a good database there."""
    try:
        info = p.stat()
        if info.st_size < 100 and stat.S_ISREG(info.st_mode):
            return "empty"
        resolved = p.resolve() if p.is_symlink() else p
        if not resolved.is_file():
            return "unreadable"
    except (FileNotFoundError, NotADirectoryError):
        return "absent"
    except OSError:
        return "unreadable"
    try:
        with _open_monitor_readonly(resolved, immutable=immutable) as conn:
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            check = conn.execute("PRAGMA quick_check(1)").fetchone()
            if check is None or check[0] != "ok":
                return "unreadable"
            cur = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (_MONITOR_TABLE,),
            )
            return "valid" if cur.fetchone() is not None else "empty"
    except sqlite3.OperationalError as exc:
        # It is a database that another program uses. Another file must not take its place.
        if "locked" in str(exc):
            return "valid"
        return "unreadable"
    except _NotLookedAt:
        return "not looked at"
    except (OSError, sqlite3.Error):
        return "unreadable"


def _is_valid_monitor_db(p: Path, *, immutable: bool = False) -> bool:
    """Check whether *p* is a usable, intact monitor DB strictly read-only."""
    return _probe_monitor_candidate(p, immutable=immutable) == "valid"


def _is_unreadable_monitor_db(p: Path, *, immutable: bool = False) -> bool:
    """Whether *p* has content that SQLite cannot read, or that nobody may look at."""
    return _probe_monitor_candidate(p, immutable=immutable) == "unreadable"


def _monitor_db_candidates() -> list[Path]:
    """Ordered candidate paths for the monitor DB (read resolution order).

    When ``TOKENPAK_HOME`` is set, the scoped home is the sole home-derived
    candidate so every consumer of this list (the proxy writer, the
    spend-guard readers, doctor) converges on the same scoped file and a
    scoped run can never read or write the default home's DB. Explicit DB
    overrides (``TOKENPAK_DB`` / compat) still win first in both shapes.
    When unset, the historical read-migration order is unchanged.
    """
    candidates: list[Path] = []
    env_val = os.environ.get(_MONITOR_DB_ENV, "").strip()
    if env_val:
        candidates.append(Path(env_val).expanduser())
    else:
        env_compat = os.environ.get(_MONITOR_DB_ENV_COMPAT, "").strip()
        if env_compat:
            candidates.append(Path(env_compat).expanduser())
    if os.environ.get(ENV_VAR, "").strip():
        scoped = home() / "monitor.db"
        if scoped not in candidates:
            candidates.append(scoped)
        return candidates
    candidates.append(Path.home() / CANONICAL_DIRNAME / "monitor.db")
    candidates.append(Path.home() / LEGACY_DIRNAME / "monitor.db")
    candidates.append(Path.home() / "tokenpak" / "monitor.db")
    return candidates


def _resolve_monitor_db_for_write(*, immutable: bool = False) -> tuple[Path, Optional[Path]]:
    """Resolve the write target and any earlier unreadable candidate in ONE single pass.

    Probes each candidate at most once so a transient staging error cannot select
    a fallback database while independently reporting no ledger uncertainty.
    """
    first_doubt: Optional[Path] = None
    for candidate in _monitor_db_candidates():
        state = _probe_monitor_candidate(candidate, immutable=immutable)
        if state == "valid":
            return candidate, first_doubt
        if state == "unreadable" and first_doubt is None:
            first_doubt = candidate
    if os.environ.get(ENV_VAR, "").strip():
        target = home() / "monitor.db"
    else:
        target = Path.home() / CANONICAL_DIRNAME / "monitor.db"
    return target, first_doubt


def monitor_db(mode: str = "read", *, immutable: bool = False) -> Optional[Path]:
    """Resolve the monitor DB path.

    mode="read":  Return the first valid active DB, or None if no
                  valid DB exists. Does not create anything.
    mode="write": Return the existing active DB if found, otherwise the
                  fresh-install path: the scoped home when
                  ``TOKENPAK_HOME`` is set, else the canonical
                  ``~/.tpk/monitor.db`` (never the legacy dir, even when
                  the legacy dir is the resolved home). Creates the
                  parent directory if needed, but does NOT create the DB
                  file itself. See :func:`_doubtful_monitor_db`.

    When ``immutable=True`` (for read-only policy inspection / previews), source
    ``.db``/``-wal``/``-shm`` files are never opened directly when a WAL exists.
    """
    if mode == "write":
        target = _monitor_db_target(immutable=immutable)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return target
    for candidate in _monitor_db_candidates():
        if _is_valid_monitor_db(candidate, immutable=immutable):
            return candidate
    return None


def _monitor_db_target(*, immutable: bool = False) -> Path:
    """The DB that a proxy writes, without creating anything."""
    target, _doubt = _resolve_monitor_db_for_write(immutable=immutable)
    return target


def _doubtful_monitor_db(*, immutable: bool = False) -> Optional[Path]:
    """A DB that nobody can read and that comes before the first valid one.

    It can hold the current spend, so a limit of the user is not measured in
    another file while it is there.
    """
    _target, doubt = _resolve_monitor_db_for_write(immutable=immutable)
    return doubt


def monitor_db_candidates() -> list[dict[str, Any]]:
    """Return diagnostic info for each candidate path (for doctor/split-brain).

    Each entry: {path, exists, valid, rows, selected}.
    """
    results: list[dict[str, Any]] = []
    selected_path = monitor_db(mode="read")
    for candidate in _monitor_db_candidates():
        entry: dict[str, Any] = {
            "path": str(candidate),
            "exists": candidate.exists(),
            "valid": False,
            "rows": 0,
            "selected": False,
        }
        if _is_valid_monitor_db(candidate):
            entry["valid"] = True
            entry["selected"] = (
                selected_path is not None and candidate.resolve() == selected_path.resolve()
            )
            try:
                # An ordinary connection could move the -wal into the database at its close.
                uri = sqlite_uri(candidate.resolve(), "mode=ro")
                conn = sqlite3.connect(uri, uri=True, timeout=2)
                cur = conn.execute(f"SELECT COUNT(*) FROM {_MONITOR_TABLE}")
                entry["rows"] = cur.fetchone()[0]
                conn.close()
            except Exception:
                pass
        results.append(entry)
    return results


__all__ = [
    "CANONICAL_DIRNAME",
    "LEGACY_DIRNAME",
    "ENV_VAR",
    "home",
    "resolved_home",
    "is_legacy",
    "legacy_home",
    "canonical_home",
    "has_legacy",
    "has_canonical",
    "needs_migration",
    "is_split_home",
    "is_migrated_home",
    "is_migration_incomplete",
    "migration_receipt_complete",
    "migration_unresolved",
    "legacy_written_since_migration",
    "migration_receipt_path",
    "read_migration_receipt",
    "product_state_names",
    "is_runtime_entry",
    "companion_file",
    "companion_read_dirs",
    "companion_run_dir",
    "companion_write_dir",
    "ensure_home",
    "under",
    "license_file",
    "LICENSE_FILE_ENV",
    "is_legacy_active",
    "monitor_db",
    "monitor_db_candidates",
]
