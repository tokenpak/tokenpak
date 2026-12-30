# SPDX-License-Identifier: Apache-2.0
"""Durable, scoped admission against the existing rolling-cap policy.

The request ledger remains the recorded usage source. Its fresh baseline is
read *after* the reservation write lock is acquired; a caller cannot pass an
older baseline into admission. Committed usage must become visible before a
hold is settled.

Admission counts what is known: the ledger row of a request once it exists, and
before that its projection until the time limit of the hold. A request with
unknown usage must not stop all later ones. The snapshot is stricter: usage
that is not complete makes its evidence ineligible.
"""

from __future__ import annotations

import hashlib
import math
import os
import secrets
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tokenpak import _paths

from .contracts import _micros
from .rolling_caps import (
    CapBreach,
    RollingCapsConfig,
    RollingUsage,
    _add_usd,
    _query_recorded_usage,
)

_DIMENSIONS = (
    ("agent_cost_usd", "per_agent_max_cost_usd", "cost_usd"),
    ("agent_tokens_total", "per_agent_max_tokens_total", "tokens_total"),
    ("agent_cache_read_tokens", "per_agent_max_cache_read_tokens", "cache_read_tokens"),
    ("fleet_cost_usd", "per_fleet_max_cost_usd", "cost_usd"),
    ("fleet_tokens_total", "per_fleet_max_tokens_total", "tokens_total"),
    ("fleet_cache_read_tokens", "per_fleet_max_cache_read_tokens", "cache_read_tokens"),
)
_HISTORY_SECONDS = 30 * 24 * 3600
_MAX_HISTORY_ROWS = 100_000


class ReservationUnavailable(RuntimeError):
    """The native accounting state cannot support an admission decision."""


class _ExplainedRefusal(ReservationUnavailable):
    """A refusal with a cause that the user can remove. It has the text for the answer."""

    message: str
    actions: tuple[str, ...]


_STOP = "stop the proxy: tokenpak stop, or Ctrl+C if it runs in a terminal"


class _ReservationStoreFull(_ExplainedRefusal):
    """No finished record can go, and the store has its largest number of records."""

    message = (
        "TokenPakGuard blocked this request before it was sent, because its store of spending "
        "records is full. No spend limit was exceeded. TokenPak never deletes unfinished "
        "spending records by itself. To see those that are older than 30 days and to remove "
        "them after a question, stop the proxy with `tokenpak stop`, or with Ctrl+C if it runs "
        "in a terminal, and run `tokenpak cleanup --unfinished-spending --apply`. If the store "
        "is still full, set a higher spend_guard.reservation_max_records."
    )
    actions = (
        _STOP,
        "remove unfinished spending records: tokenpak cleanup --unfinished-spending --apply",
        "or set a higher spend_guard.reservation_max_records",
        "start the proxy again",
    )


class _UnresolvedReservations(_ExplainedRefusal):
    """Holds passed their time limit without a result, so the tokens they used are unknown."""

    def __init__(self, ended: list[float], now: float, days: int, removable: list[float]):
        """*ended* are the time limits. *removable* has the times of :func:`_removable_from`."""
        super().__init__("unresolved expired reservation")
        old = sum(start < now for start in removable)
        count = len(ended)
        one = count == 1
        age = max(0.0, now - min(ended))
        since = f"{age / 86_400:,.0f} days" if age >= 2 * 86_400 else f"{age / 3600:,.0f} hours"
        text = (
            "TokenPakGuard blocked this request before it was sent, because "
            f"{count:,} earlier request{' has' if one else 's have'} no known token count. "
            f"The {'' if one else 'oldest '}time limit ended {since} ago. Token accounting "
            "(accounting_basis: provider_tokens) sends nothing while such a record is open. "
            "No spend limit was exceeded. A request that still runs can close its record itself."
        )
        command = "tokenpak cleanup --unfinished-spending --apply"
        actions = []
        if old:
            which = "it" if one else "all of them" if old == count else f"{old:,} of them"
            text += (
                f" You can remove {which} now: stop the proxy with `tokenpak stop`, or with "
                f"Ctrl+C if it runs in a terminal, run `{command}` and start the proxy again."
            )
            actions = [_STOP, f"remove the old records: {command}"]
            actions.append("start the proxy again")
        if old < count:
            which = "it" if one else "the last one"
            text += f" `{command}` can remove {which} after at least {days} days"
            try:
                # The next full minute, because the cleanup takes nothing before the exact time.
                end = max(removable) // 60 * 60 + 60
                shown = time.strftime("%Y-%m-%d %H:%M", time.localtime(end))
            except (ValueError, OverflowError, OSError):  # a time that no calendar has
                text += "."
                actions.append(f"after at least {days} days, with the proxy stopped: {command}")
            else:
                text += f", from {shown} on."
                actions.append(f"from {shown} on, with the proxy stopped: {command}")
        off = "reservations_enabled: false and accounting_basis: priced_usage"
        text += (
            f" To go on without this accounting, set {off} in the spend_guard settings and "
            "restart the proxy."
        )
        actions.append(f"or switch this accounting off in the spend_guard settings: {off}")
        self.message, self.actions = text, tuple(actions)


def _longest_window() -> int:
    """The longest configured time that a limit looks back, in seconds. 0 if it is unknown."""
    from .policy import load_config

    try:
        limits = load_config()
        return max(limits.session_window_seconds, limits.rolling_caps_window_seconds)
    except Exception:
        return 0  # Only the days in a text depend on it.


def _cleanup_days(window_seconds: int) -> int:
    """After how many days a confirmed cleanup can delete an unfinished record.

    What a rolling limit can still look back on stays.
    """
    return max(30, math.ceil(window_seconds / 86_400))


def _removable_from(
    ended: float, days: int, *, used: str | None = None, known_ledger: bool = True
) -> float:
    """The time after which a confirmed cleanup deletes an unfinished record.

    *ended* is its latest time in the store. *used* is the local time at which the ledger
    has its usage, if there is any. A limit counts the usage for as long. Without its
    ledger nobody can tell this, and the record stays for twice the time.
    """
    if used:
        try:
            # One more day, because a change of the clock can bring a request back.
            ended = max(ended, datetime.fromisoformat(used).timestamp() + 86_400)
        except (ValueError, OverflowError, OSError):
            return math.inf
    return ended + days * 86_400 * (1 if known_ledger else 2)


def _number(value: object, name: str, *, integer: bool = False) -> int | float:
    if type(value) not in ((int,) if integer else (int, float)):
        raise ValueError(f"{name} has an invalid numeric type")
    try:
        valid = math.isfinite(value) and value >= 0
    except OverflowError:
        valid = False
    if not valid:
        raise ValueError(f"{name} must be finite and nonnegative")
    return value


def _identity(value: str, name: str, *, empty: bool = False) -> str:
    if (
        not isinstance(value, str)
        or (not value and not empty)
        or len(value) > 512
        or value.strip() != value
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError(f"invalid {name}")
    return value


@dataclass(frozen=True)
class Projection:
    cost_usd: float
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int

    def __post_init__(self) -> None:
        _number(self.cost_usd, "cost_usd")
        for name in ("input_tokens", "output_tokens", "cache_read_tokens"):
            _number(getattr(self, name), name, integer=True)

    @property
    def tokens_total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True)
class ReservationRef:
    store_path: str
    ledger_key: str
    reservation_id: str
    accounting_basis: str = "priced_usage"

    def __post_init__(self) -> None:
        if self.accounting_basis not in ("priced_usage", "provider_tokens"):
            raise ValueError("unsupported reservation accounting basis")
        if not Path(self.store_path).is_absolute():
            raise ValueError("reservation store path must be absolute")
        if len(self.ledger_key) != 64 or any(c not in "0123456789abcdef" for c in self.ledger_key):
            raise ValueError("invalid reservation ledger key")
        if (
            not self.reservation_id.startswith("tpr_")
            or len(self.reservation_id) != 36
            or any(c not in "0123456789abcdef" for c in self.reservation_id[4:])
        ):
            raise ValueError("invalid reservation identity")


@dataclass
class ReservationBreach(CapBreach):
    settled_used: float = 0.0
    reserved_active: float = 0.0


def pessimistic_output_reservation(
    max_tokens: int | None, model_context_tokens: int | None, input_tokens: int
) -> int:
    _number(input_tokens, "input_tokens", integer=True)
    if max_tokens is not None:
        _number(max_tokens, "max_tokens", integer=True)
        if max_tokens == 0:
            raise ValueError("max_tokens must be positive when declared")
        return max_tokens
    if model_context_tokens is None:
        return 32000
    _number(model_context_tokens, "model_context_tokens", integer=True)
    if model_context_tokens == 0:
        return 32000
    return min(max(0, model_context_tokens - input_tokens), 32000)


def _private_connection(path: Path, *, write: bool, create: bool = False) -> sqlite3.Connection:
    if create:
        # Windows can follow a dangling file symlink during exclusive creation.
        # Inspect the directory entry before attempting to create the store.
        if os.name == "nt" and path.is_symlink():
            raise ReservationUnavailable("reservation store must be an owned regular file")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            _paths._create_private_file(path)
        except FileExistsError:
            pass
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (hasattr(os, "getuid") and info.st_uid != os.getuid()):
        raise ReservationUnavailable("reservation store must be an owned regular file")
    # Windows reports synthetic mode bits; access is governed by directory ACLs.
    if os.name != "nt" and info.st_mode & 0o077:
        if not create:
            raise ReservationUnavailable("reservation store is not private")
        os.chmod(path, 0o600, follow_symlinks=False)
    conn = sqlite3.connect(
        path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
        uri=True,
        timeout=2.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    return conn


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    """Check additive objects using fresh reads, without a migration lock."""
    required = {
        "budget_reservations": {
            "reservation_id",
            "session_id",
            "fleet_id",
            "agent_id",
            "created_at",
            "expires_at",
            "reserved_input_tokens",
            "reserved_output_tokens",
            "reserved_cost_usd",
            "status",
            "actual_cost_usd",
            "actual_tokens",
            "ledger_key",
            "owner_instance_id",
            "request_id",
            "reserved_cache_read_tokens",
            "actual_cache_read_tokens",
            "settled_at",
        },
        "budget_guard_coverage": {
            "coverage_id",
            "ledger_key",
            "owner_instance_id",
            "session_id",
            "started_at",
            "ended_at",
            "attempts",
            "reservation_id",
            "state",
            "workload_json",
        },
        "budget_reservation_generation": {"ledger_key", "generation"},
    }
    for table, columns in required.items():
        present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns <= present:
            return False
    for table, additions in (
        ("budget_reservations", {"accounting_basis"}),
        ("budget_guard_coverage", {"accounting_basis", "token_observation_json"}),
        ("budget_reservation_generation", {"accounting_basis"}),
    ):
        if not additions <= {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
            return False
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    return {
        "idx_reservation_scope",
        "idx_guard_coverage_scope",
        "idx_guard_coverage_reservation",
    } <= indexes


def _schema(conn: sqlite3.Connection) -> None:
    """Add columns without discarding rows from an older reservation store."""
    if _schema_is_current(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS budget_reservations (
            reservation_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL DEFAULT '', fleet_id TEXT NOT NULL DEFAULT '',
            agent_id TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL,
            expires_at REAL NOT NULL, reserved_input_tokens INTEGER NOT NULL DEFAULT 0,
            reserved_output_tokens INTEGER NOT NULL DEFAULT 0,
            reserved_cost_usd REAL NOT NULL DEFAULT 0.0,
            status TEXT NOT NULL DEFAULT 'active', actual_cost_usd REAL, actual_tokens INTEGER
        )""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(budget_reservations)")}
        for name, definition in (
            ("accounting_basis", "TEXT"),
            ("ledger_key", "TEXT NOT NULL DEFAULT ''"),
            ("owner_instance_id", "TEXT NOT NULL DEFAULT ''"),
            ("request_id", "TEXT NOT NULL DEFAULT ''"),
            ("reserved_cache_read_tokens", "INTEGER NOT NULL DEFAULT 0"),
            ("actual_cache_read_tokens", "INTEGER"),
            ("settled_at", "REAL"),
        ):
            if name not in columns:
                conn.execute(f"ALTER TABLE budget_reservations ADD COLUMN {name} {definition}")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_reservation_scope "
            "ON budget_reservations(ledger_key, status, expires_at)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS budget_reservation_generation "
            "(ledger_key TEXT PRIMARY KEY, generation INTEGER NOT NULL)"
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS budget_guard_coverage (
            coverage_id TEXT PRIMARY KEY, ledger_key TEXT NOT NULL,
            owner_instance_id TEXT NOT NULL, session_id TEXT NOT NULL,
            started_at REAL NOT NULL, ended_at REAL, attempts INTEGER NOT NULL DEFAULT 0,
            reservation_id TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'preflight',
            workload_json TEXT
        )""")
        generation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(budget_reservation_generation)")
        }
        if "accounting_basis" not in generation_columns:
            conn.execute(
                "ALTER TABLE budget_reservation_generation ADD COLUMN accounting_basis TEXT"
            )
        coverage_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(budget_guard_coverage)")
        }
        for name in ("accounting_basis", "token_observation_json"):
            if name not in coverage_columns:
                conn.execute(f"ALTER TABLE budget_guard_coverage ADD COLUMN {name} TEXT")
        if "workload_json" not in coverage_columns:
            conn.execute("ALTER TABLE budget_guard_coverage ADD COLUMN workload_json TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_guard_coverage_scope "
            "ON budget_guard_coverage(ledger_key, state, ended_at)"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_guard_coverage_reservation "
            "ON budget_guard_coverage(ledger_key, reservation_id) WHERE reservation_id != ''"
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _generation_changed(conn: sqlite3.Connection, ledger_key: str) -> None:
    conn.execute(
        "INSERT INTO budget_reservation_generation (ledger_key, generation) VALUES (?, 1) "
        "ON CONFLICT(ledger_key) DO UPDATE SET generation=generation+1",
        (ledger_key,),
    )


def _maintain_history(
    conn, ledger_key: str, window_seconds: int, history_seconds: int, max_records: int
) -> None:
    """Bound the metadata during writes. Only finished records are deleted.

    A reservation is finished when it is settled or released. The coverage of a request
    is finished when the request has ended and its reservation is not open. Any other
    record is unfinished and stays at any age, until the user confirms its removal with
    ``tokenpak cleanup --unfinished-spending``.

    A full store first gives up the finished history that no cap can need any more, and
    only then refuses. The caller changes the generation with its own write.
    """
    now = time.time()
    cutoffs = (now - max(history_seconds, window_seconds), now - window_seconds)
    # The conditions fit the scope indexes, so that open records are not read here.
    for prune_sql, count_sql in (
        (
            "DELETE FROM budget_reservations WHERE reservation_id IN "
            "(SELECT reservation_id FROM budget_reservations WHERE ledger_key=? "
            "AND status IN ('settled', 'released') AND settled_at < ? LIMIT 1000)",
            "SELECT COUNT(*) FROM (SELECT 1 FROM budget_reservations WHERE ledger_key=? LIMIT ?)",
        ),
        (
            "DELETE FROM budget_guard_coverage WHERE coverage_id IN "
            "(SELECT coverage_id FROM budget_guard_coverage c WHERE ledger_key=? "
            "AND state IN ('unsent', 'recorded', 'awaiting_usage') AND ended_at < ? "
            "AND NOT EXISTS (SELECT 1 FROM budget_reservations r "
            "WHERE r.reservation_id=c.reservation_id AND r.ledger_key=c.ledger_key "
            "AND r.status NOT IN ('settled', 'released')) LIMIT 1000)",
            "SELECT COUNT(*) FROM (SELECT 1 FROM budget_guard_coverage WHERE ledger_key=? LIMIT ?)",
        ),
    ):
        for cutoff in cutoffs:
            pruned = full = True
            while full and pruned:  # a limit that was lowered can need many steps
                pruned = conn.execute(prune_sql, (ledger_key, cutoff)).rowcount
                size = conn.execute(count_sql, (ledger_key, max_records)).fetchone()[0]
                full = size >= max_records
            if not full:
                break
        else:
            raise _ReservationStoreFull("reservation metadata capacity exhausted")


def _validate_recorded_rows(conn, cutoff):
    """Refuse counts that no sum may contain, whoever wrote them."""
    invalid = conn.execute(
        "SELECT 1 FROM requests WHERE timestamp >= ? AND ("
        "estimated_cost IS NULL OR estimated_cost < 0 OR "
        "typeof(estimated_cost) NOT IN ('integer', 'real') OR "
        "input_tokens IS NULL OR input_tokens < 0 OR typeof(input_tokens) != 'integer' OR "
        "output_tokens IS NULL OR output_tokens < 0 OR typeof(output_tokens) != 'integer' OR "
        "cache_read_tokens IS NULL OR cache_read_tokens < 0 OR "
        "typeof(cache_read_tokens) != 'integer') LIMIT 1",
        (cutoff,),
    ).fetchone()
    if invalid:
        raise ReservationUnavailable("recorded usage contains unmeasurable values")


def _validate_complete_rows(conn, cutoff):
    if conn.execute(
        "SELECT 1 FROM requests WHERE timestamp >= ? AND guard_reservation_id != '' "
        "AND guard_usage_complete != 1 LIMIT 1",
        (cutoff,),
    ).fetchone():
        raise ReservationUnavailable("recorded reservation usage is incomplete")


def _validate_recorded_prices(conn, cutoff, *, deadline, missing: bool = False):
    """Check the price receipts. With ``missing``, a row may also have none.

    Only some requests get a receipt. A receipt that does not fit its row means
    that the row was changed.
    """
    from .request_pricing import RequestPrice

    # Use the same read transaction and cutoff as the committed money sum.
    # Never backfill legacy prices or load an unbounded historical JSON value.
    if conn.execute(
        "SELECT 1 FROM requests WHERE timestamp >= ? AND (guard_price_json IS NOT NULL OR ?) "
        "AND (guard_price_json IS NULL OR typeof(guard_price_json) != 'text' OR "
        "length(CAST(guard_price_json AS BLOB)) > 16384) LIMIT 1",
        (cutoff, not missing),
    ).fetchone():
        raise ReservationUnavailable("recorded monetary pricing is incomplete")
    rows = conn.execute(
        "SELECT guard_price_json, model, input_tokens, output_tokens, cache_read_tokens, "
        "cache_creation_tokens, estimated_cost FROM requests WHERE timestamp >= ? "
        "AND guard_price_json IS NOT NULL LIMIT 100001",
        (cutoff,),
    )
    for index, row in enumerate(rows):
        # SQLite's progress hook does not cover Python receipt parsing.
        if time.monotonic() >= deadline:
            raise ReservationUnavailable("recorded monetary pricing deadline exceeded")
        if index >= 100000:
            raise ReservationUnavailable("recorded monetary pricing row limit exceeded")
        try:
            RequestPrice.from_json(row[0]).require_row(
                **dict(
                    zip(
                        (
                            "model",
                            "input_tokens",
                            "output_tokens",
                            "cache_read_tokens",
                            "cache_creation_tokens",
                            "cost",
                        ),
                        row[1:],
                    )
                )
            )
        except (ValueError, TypeError, OverflowError, RecursionError) as exc:
            raise ReservationUnavailable("recorded monetary pricing is invalid") from exc


class ReservationStore:
    """One configured guard store bound to one canonical monitor path.

    Construction and read methods never provision or migrate a store. The
    logical path binding is not exclusive ownership proof; the production
    snapshot must also validate its serving domain and request coverage.
    """

    def __init__(
        self,
        audit_db_path: str | Path,
        monitor_db_path: str | Path,
        *,
        history_seconds: int | None = None,
        max_records: int | None = None,
        accounting_basis: str = "priced_usage",
    ):
        if accounting_basis not in ("priced_usage", "provider_tokens"):
            raise ValueError("unsupported reservation accounting basis")
        self.accounting_basis = accounting_basis
        self.history_seconds = _HISTORY_SECONDS if history_seconds is None else history_seconds
        self.max_records = _MAX_HISTORY_ROWS if max_records is None else max_records
        for name in ("history_seconds", "max_records"):
            if not _number(getattr(self, name), name, integer=True):
                raise ValueError(f"{name} must be positive")
        self.path = Path(audit_db_path).expanduser().absolute()
        self.monitor_path = Path(monitor_db_path).expanduser().resolve()
        with closing(sqlite3.connect(self.monitor_path.as_uri() + "?mode=ro", uri=True)) as ledger:
            row = ledger.execute(
                "SELECT ledger_id FROM guard_accounting_domain WHERE id=1"
            ).fetchone()
        if row is None or not isinstance(row[0], str) or len(row[0]) != 32:
            raise ReservationUnavailable("monitor accounting identity is unavailable")
        self.ledger_id = row[0]
        self.ledger_key = hashlib.sha256(
            (str(self.monitor_path) + ":" + self.ledger_id).encode()
        ).hexdigest()
        self.audit_store_sha256 = hashlib.sha256(str(self.path.resolve()).encode()).hexdigest()

    def _bind_domain(self) -> None:
        # One monitor must not split its budget over independent guard files.
        with closing(
            sqlite3.connect(self.monitor_path.as_uri() + "?mode=rw", uri=True, timeout=2)
        ) as ledger:
            row = ledger.execute(
                "SELECT ledger_id, audit_store_sha256 FROM guard_accounting_domain WHERE id=1"
            ).fetchone()
            if row is not None and tuple(row) == (self.ledger_id, self.audit_store_sha256):
                return
            # Initial binding remains serialized and checked under the writer
            # lock. Reservation reads independently revalidate this domain.
            ledger.execute("BEGIN IMMEDIATE")
            try:
                ledger.execute(
                    "UPDATE guard_accounting_domain SET audit_store_sha256=? "
                    "WHERE id=1 AND ledger_id=? AND audit_store_sha256 IS NULL",
                    (self.audit_store_sha256, self.ledger_id),
                )
                self._check_domain(ledger)
                ledger.commit()
            except BaseException:
                ledger.rollback()
                raise

    def _check_domain(self, ledger) -> None:
        row = ledger.execute(
            "SELECT ledger_id, audit_store_sha256 FROM guard_accounting_domain WHERE id=1"
        ).fetchone()
        if row is None or tuple(row) != (self.ledger_id, self.audit_store_sha256):
            raise ReservationUnavailable(
                "monitor belongs to another reservation store or generation"
            )

    def _recorded(
        self,
        agent_id: str,
        window_seconds: int,
        now: float,
        *,
        require_prices: bool = False,
        guard_conn=None,
    ) -> tuple[RollingUsage, dict[str, tuple[str, str]]]:
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - window_seconds))
        # Missing DB/schema and unreadable state are unavailable, never zero.
        with closing(
            sqlite3.connect(self.monitor_path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
        ) as conn:
            conn.execute("BEGIN")
            deadline = time.monotonic() + 2.0
            self._check_domain(conn)
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            if self.accounting_basis == "provider_tokens":
                from .token_accounting import recorded_tokens

                if guard_conn is None or require_prices:
                    raise ReservationUnavailable(
                        "token accounting requires its unpriced guard transaction"
                    )
                return recorded_tokens(self, conn, guard_conn, cutoff, agent_id)
            _validate_recorded_rows(conn, cutoff)
            if require_prices:
                _validate_recorded_prices(conn, cutoff, deadline=deadline, missing=True)
            usage = _query_recorded_usage(conn, cutoff, [], agent_id=agent_id, all_input=True)
            for key, value in usage.items():
                _number(value, key)
            committed = {
                row[0]: (row[1], row[2])
                for row in conn.execute(
                    "SELECT guard_reservation_id, session_id, lower(agent_id) FROM requests "
                    "WHERE guard_ledger_key=? AND guard_reservation_id != ''",
                    (self.ledger_key,),
                )
            }
            return usage, committed

    def _active(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        now: float,
        committed: dict[str, tuple[str, str]] | None = None,
        *,
        admission: bool = False,
        window_seconds: int = 0,
    ) -> dict[str, float]:
        """Sum the projections of the holds that have no committed usage yet.

        For an ``admission``, a hold ends at its time limit. Every other reader
        reports on the store, and an unresolved hold makes that report unknown.
        An admission does not read the unfinished holds that are older than the
        history: they have no effect on it, and nothing limits their number except
        the size of the store.
        """
        oldest = now - max(self.history_seconds, window_seconds) if admission else -math.inf
        committed = committed or {}
        unscoped = conn.execute(
            "SELECT 1 FROM budget_reservations WHERE ledger_key='' "
            "AND status IN ('active', 'expired') LIMIT 1",
        ).fetchone()
        if unscoped:
            raise ReservationUnavailable("active legacy reservations have unknown ledger scope")
        self._check_basis(conn)
        result = {
            key: 0
            for key, _, _ in _DIMENSIONS
            if self.accounting_basis == "priced_usage" or not key.endswith("usd")
        }
        rows = conn.execute(
            "SELECT * FROM budget_reservations WHERE ledger_key=? "
            "AND status IN ('active', 'expired') AND expires_at >= ?",
            (self.ledger_key, oldest),
        )
        unresolved = {}
        for row in rows:
            if row["reservation_id"] in committed:
                if committed[row["reservation_id"]] != (row["session_id"], row["agent_id"]):
                    raise ReservationUnavailable("committed reservation attribution changed")
                continue  # monitor commit is visible even if notification was lost
            expiry = _number(row["expires_at"], "expires_at")
            if expiry <= now or row["status"] == "expired":
                if not admission:
                    unresolved[row["reservation_id"]] = expiry
                continue
            projection = Projection(
                row["reserved_cost_usd"],
                row["reserved_input_tokens"],
                row["reserved_output_tokens"],
                row["reserved_cache_read_tokens"],
            )
            for key, _, field in _DIMENSIONS:
                if key in result and (key.startswith("fleet_") or row["agent_id"] == agent_id):
                    add = getattr(projection, field)
                    usd = field == "cost_usd"
                    result[key] = _add_usd(result[key], add) if usd else result[key] + add
                    _number(result[key], key)
        if unresolved:
            days = _cleanup_days(max(window_seconds, _longest_window()))
            raise _UnresolvedReservations(
                list(unresolved.values()), now, days, self._removable(conn, unresolved, days)
            )
        return result

    def _removable(self, conn, unresolved: dict[str, float], days: int) -> list[float]:
        """From when the cleanup deletes each of these holds. Only for a message."""
        times = []
        try:
            with closing(
                sqlite3.connect(self.monitor_path.as_uri() + "?mode=ro", uri=True)
            ) as ledger:
                for name, ended in unresolved.items():
                    key = (self.ledger_key, name)
                    (end,) = conn.execute(
                        "SELECT MAX(ended_at) FROM budget_guard_coverage WHERE ledger_key=? "
                        "AND reservation_id=? AND typeof(ended_at) IN ('integer', 'real')",
                        key,
                    ).fetchone()
                    (used,) = ledger.execute(
                        "SELECT MAX(timestamp) FROM requests WHERE guard_ledger_key=? "
                        "AND guard_reservation_id=?",
                        key,
                    ).fetchone()
                    last = ended if end is None else max(ended, end)
                    times.append(_removable_from(last, days, used=used))
        except sqlite3.Error:
            return [math.inf] * len(unresolved)  # Then the message names no time.
        return times

    def reserve(
        self,
        *,
        session_id: str,
        agent_id: str,
        owner_instance_id: str,
        request_id: str,
        projection: Projection,
        caps: RollingCapsConfig,
        ttl_seconds: int = 600,
        preview: bool = False,
    ) -> tuple[ReservationRef | None, ReservationBreach | None]:
        """Resolve, check and reserve under the same cross-process write lock.

        A ``preview`` does the same and rolls the transaction back, so it reserves
        nothing. The first use of a store still creates its tables and binds it
        to the ledger, as an admission does.
        """
        _identity(session_id, "session_id", empty=True)
        agent_id = _identity(agent_id, "agent_id", empty=True).lower()
        _identity(owner_instance_id, "owner_instance_id")
        _identity(request_id, "request_id")
        if not isinstance(projection, Projection) or type(caps.enabled) is not bool:
            raise ValueError("invalid reservation projection or policy")
        _number(ttl_seconds, "ttl_seconds", integer=True)
        _number(caps.window_seconds, "window_seconds", integer=True)
        if not ttl_seconds or not caps.window_seconds:
            raise ValueError("reservation TTL and rolling window must be positive")
        for _, field, _ in _DIMENSIONS:
            _number(getattr(caps, field), field)
        if self.accounting_basis == "provider_tokens" and (
            not caps.enabled
            or caps.per_agent_max_cost_usd != 0
            or caps.per_fleet_max_cost_usd != 0
            or caps.per_fleet_max_tokens_total <= 0
        ):
            raise ReservationUnavailable(
                "provider-token admission requires token caps and no monetary caps"
            )
        self._bind_domain()
        reservation_id = "tpr_" + secrets.token_hex(16)
        with closing(_private_connection(self.path, write=True, create=True)) as conn:
            _schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._bind_basis(conn)
                now = time.time()
                _maintain_history(
                    conn,
                    self.ledger_key,
                    caps.window_seconds,
                    self.history_seconds,
                    self.max_records,
                )
                if caps.enabled:
                    recorded, committed = self._recorded(
                        agent_id,
                        caps.window_seconds,
                        now,
                        guard_conn=conn,
                        require_prices=(
                            caps.per_fleet_max_cost_usd > 0
                            or bool(agent_id)
                            and caps.per_agent_max_cost_usd > 0
                        ),
                    )
                    active = self._active(
                        conn,
                        agent_id,
                        now,
                        committed,
                        admission=self.accounting_basis == "priced_usage",
                        window_seconds=caps.window_seconds,
                    )
                    for key, field, add_field in _DIMENSIONS:
                        cap = getattr(caps, field)
                        if cap <= 0 or (key.startswith("agent_") and not agent_id):
                            continue
                        add = getattr(projection, add_field)
                        if add_field == "cost_usd":
                            used = _add_usd(recorded[key], active[key])
                            over = _micros(used) + _micros(add) > _micros(cap)
                        else:
                            used = recorded[key] + active[key]
                            over = used + add > cap
                        if over:
                            conn.rollback()
                            return None, ReservationBreach(
                                cap_dimension=field.replace("_max", ""),
                                agent_id=agent_id or "unknown",
                                window_seconds=caps.window_seconds,
                                used=used,
                                cap=cap,
                                projected_add=add,
                                retry_after_seconds=min(ttl_seconds, 60),
                                settled_used=recorded[key],
                                reserved_active=active[key],
                            )
                conn.execute(
                    "INSERT INTO budget_reservations (reservation_id, session_id, agent_id, "
                    "created_at, expires_at, reserved_input_tokens, reserved_output_tokens, "
                    "reserved_cost_usd, ledger_key, owner_instance_id, request_id, "
                    "reserved_cache_read_tokens, accounting_basis) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        reservation_id,
                        session_id,
                        agent_id,
                        now,
                        now + ttl_seconds,
                        projection.input_tokens,
                        projection.output_tokens,
                        projection.cost_usd,
                        self.ledger_key,
                        owner_instance_id,
                        request_id,
                        projection.cache_read_tokens,
                        self.accounting_basis,
                    ),
                )
                _generation_changed(conn, self.ledger_key)
                if preview:
                    conn.rollback()
                    return None, None
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return ReservationRef(
            str(self.path), self.ledger_key, reservation_id, self.accounting_basis
        ), None

    def settle_after_commit(self, ref: ReservationRef, actual: Projection) -> bool:
        """Called only after the actual monitor row has committed.

        A late successful commit may resolve an expired hold. A row without
        complete usage ends the hold too, because admission now counts the row.
        Its coverage stays open, so it never becomes complete evidence.
        """
        if self.accounting_basis != "priced_usage" or ref.accounting_basis != "priced_usage":
            raise ReservationUnavailable("token-only rows cannot settle priced usage")
        if ref.store_path != str(self.path) or ref.ledger_key != self.ledger_key:
            raise ValueError("reservation reference belongs to another accounting scope")
        # Verify the durable row, not a caller's promise that enqueue succeeded.
        with closing(sqlite3.connect(self.monitor_path.as_uri() + "?mode=ro", uri=True)) as ledger:
            self._check_domain(ledger)
            rows = ledger.execute(
                "SELECT estimated_cost, input_tokens, output_tokens, cache_read_tokens, session_id, "
                "lower(agent_id), guard_usage_complete FROM requests "
                "WHERE guard_reservation_id=? AND guard_ledger_key=?",
                (ref.reservation_id, ref.ledger_key),
            ).fetchall()
        if len(rows) != 1 or Projection(*rows[0][:4]) != actual:
            raise ReservationUnavailable("reservation settlement lacks matching committed usage")
        with closing(_private_connection(self.path, write=True)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                attribution = conn.execute(
                    "SELECT session_id, agent_id FROM budget_reservations WHERE reservation_id=? AND ledger_key=?",
                    (ref.reservation_id, self.ledger_key),
                ).fetchone()
                if attribution is None or tuple(attribution) != tuple(rows[0][4:6]):
                    raise ReservationUnavailable("committed reservation attribution changed")
                cursor = conn.execute(
                    "UPDATE budget_reservations SET status='settled', actual_cost_usd=?, "
                    "actual_tokens=?, actual_cache_read_tokens=?, settled_at=? "
                    "WHERE reservation_id=? AND ledger_key=? AND status IN ('active', 'expired')",
                    (
                        actual.cost_usd,
                        actual.tokens_total,
                        actual.cache_read_tokens,
                        time.time(),
                        ref.reservation_id,
                        self.ledger_key,
                    ),
                )
                if cursor.rowcount:
                    _generation_changed(conn, self.ledger_key)
                    if rows[0][6] == 1:
                        conn.execute(
                            "UPDATE budget_guard_coverage SET state='recorded' "
                            "WHERE ledger_key=? AND reservation_id=? AND attempts=1",
                            (self.ledger_key, ref.reservation_id),
                        )
                conn.commit()
                return bool(cursor.rowcount)
            except BaseException:
                conn.rollback()
                raise

    def read_active(self, agent_id: str) -> dict[str, float]:
        """Read existing holds without schema creation, pruning or chmod."""
        with closing(_private_connection(self.path, write=False)) as conn:
            conn.execute("BEGIN")
            return self._active(
                conn, _identity(agent_id, "agent_id", empty=True).lower(), time.time()
            )

    def release_unsent(self, ref: ReservationRef) -> bool:
        """Release only when the provider did not get the owning request."""
        if ref.store_path != str(self.path) or ref.ledger_key != self.ledger_key:
            raise ValueError("reservation reference belongs to another accounting scope")
        with closing(_private_connection(self.path, write=True)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._check_basis(conn)
                if ref.accounting_basis != self.accounting_basis:
                    raise ReservationUnavailable("reservation release accounting basis differs")
                if (
                    self.accounting_basis == "provider_tokens"
                    and conn.execute(
                        "SELECT 1 FROM budget_guard_coverage WHERE ledger_key=? AND reservation_id=? AND attempts>0 LIMIT 1",
                        (self.ledger_key, ref.reservation_id),
                    ).fetchone()
                ):
                    raise ReservationUnavailable(
                        "sent token reservation cannot be released as unsent"
                    )
                cursor = conn.execute(
                    "UPDATE budget_reservations SET status='released', settled_at=? "
                    "WHERE reservation_id=? AND ledger_key=? AND status='active'",
                    (time.time(), ref.reservation_id, self.ledger_key),
                )
                if cursor.rowcount:
                    _generation_changed(conn, self.ledger_key)
                conn.commit()
                return bool(cursor.rowcount)
            except BaseException:
                conn.rollback()
                raise

    def begin_request(
        self, session_id: str, owner_instance_id: str, window_seconds: int = 3600
    ) -> str:
        _identity(session_id, "session_id", empty=True)
        _identity(owner_instance_id, "owner_instance_id")
        _number(window_seconds, "window_seconds", integer=True)
        self._bind_domain()
        coverage_id = "tpc_" + secrets.token_hex(16)
        with closing(_private_connection(self.path, write=True, create=True)) as conn:
            _schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._bind_basis(conn)
                _maintain_history(
                    conn, self.ledger_key, window_seconds, self.history_seconds, self.max_records
                )
                conn.execute(
                    "INSERT INTO budget_guard_coverage "
                    "(coverage_id, ledger_key, owner_instance_id, session_id, started_at, accounting_basis) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        coverage_id,
                        self.ledger_key,
                        owner_instance_id,
                        session_id,
                        time.time(),
                        self.accounting_basis,
                    ),
                )
                _generation_changed(conn, self.ledger_key)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return coverage_id

    def attempted_send(
        self, coverage_id: str, ref: ReservationRef | None, *, workload=None
    ) -> None:
        if ref is not None and (
            ref.ledger_key != self.ledger_key or ref.store_path != str(self.path)
        ):
            raise ValueError("reservation reference belongs to another accounting scope")
        from .request_workload import RequestWorkload

        raw = None if workload is None else RequestWorkload.from_json(workload.to_json()).to_json()
        self._update_coverage(
            "UPDATE budget_guard_coverage SET attempts=attempts+1, reservation_id=?, state='sending', workload_json=? "
            "WHERE coverage_id=? AND ledger_key=?",
            coverage_id,
            (ref.reservation_id if ref else "", raw),
        )

    def record_workload(self, coverage_id: str, workload) -> None:
        from .request_workload import RequestWorkload

        raw = RequestWorkload.from_json(workload.to_json()).to_json()
        self._update_coverage(
            "UPDATE budget_guard_coverage SET workload_json=? WHERE coverage_id=? AND ledger_key=?",
            coverage_id,
            (raw,),
        )

    def finish_request(self, coverage_id: str) -> None:
        # A response finishing before the async commit must not appear idle
        # and completely accounted. The monitor's correlated commit resolves it.
        self._update_coverage(
            "UPDATE budget_guard_coverage SET ended_at=?, state=CASE WHEN attempts=0 THEN 'unsent' "
            "WHEN state='recorded' THEN state ELSE 'awaiting_usage' END "
            "WHERE coverage_id=? AND ledger_key=?",
            coverage_id,
            (time.time(),),
        )

    def _update_coverage(self, statement: str, coverage_id: str, values: tuple) -> None:
        with closing(_private_connection(self.path, write=True)) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = conn.execute(
                    statement,
                    (*values, coverage_id, self.ledger_key),
                )
                if cursor.rowcount != 1:
                    raise ReservationUnavailable("request coverage record is unavailable")
                _generation_changed(conn, self.ledger_key)
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def snapshot(
        self, session_id: str, window_seconds: int, *, include_workload: bool = False
    ) -> dict:
        """Read a generation-fenced, correlated view without writes or pruning."""
        if self.accounting_basis != "priced_usage":
            raise ReservationUnavailable("token-only accounting is not priced guard evidence")
        _identity(session_id, "session_id")
        _number(window_seconds, "window_seconds", integer=True)
        if not window_seconds:
            raise ValueError("window must be positive")
        now = time.time()
        cutoff = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - window_seconds))
        with closing(_private_connection(self.path, write=False)) as conn:
            conn.execute("BEGIN")
            generation = self._read_generation(conn)
            deadline = time.monotonic() + 2.0
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            coverage = conn.execute(
                "SELECT coverage_id, ledger_key, owner_instance_id, session_id, started_at, "
                "ended_at, attempts, reservation_id, state FROM budget_guard_coverage WHERE ledger_key=? "
                "AND (ended_at IS NULL OR ended_at >= ?) LIMIT 100001",
                (self.ledger_key, now - window_seconds),
            ).fetchall()
            if len(coverage) > 100000:
                raise ReservationUnavailable("snapshot coverage limit exceeded")
            # Scope and attribution are persisted facts, never an external
            # process's empty session map. Keep all monitor queries in one view.
            with closing(
                sqlite3.connect(self.monitor_path.as_uri() + "?mode=ro", uri=True)
            ) as ledger:
                ledger.execute("BEGIN")
                ledger.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                self._check_domain(ledger)
                agents = {
                    row[0]
                    for row in ledger.execute(
                        "SELECT DISTINCT lower(agent_id) FROM requests WHERE +session_id=? "
                        "AND timestamp >= ?",
                        (session_id, cutoff),
                    )
                }
                agent = next(iter(agents)) if len(agents) == 1 else None
                rows = ledger.execute(
                    "SELECT guard_reservation_id, guard_ledger_key, guard_usage_complete, "
                    "session_id, lower(agent_id) FROM requests WHERE timestamp >= ? LIMIT 100001",
                    (cutoff,),
                ).fetchall()
                if len(rows) > 100000:
                    raise ReservationUnavailable("snapshot row limit exceeded")
                _validate_recorded_rows(ledger, cutoff)
                _validate_complete_rows(ledger, cutoff)
                recorded = _query_recorded_usage(
                    ledger, cutoff, [], agent_id=agent or "", all_input=True
                )
                for key, value in recorded.items():
                    _number(value, key)
                committed = {
                    row[0]: (row[3], row[4])
                    for row in rows
                    if row[1] == self.ledger_key and row[2] == 1
                }
                known = {}
                identifiers = list({row[0] for row in rows if row[0]})
                for identifier in identifiers:
                    known.update(
                        {
                            row[0]: (row[1], row[2])
                            for row in conn.execute(
                                "SELECT reservation_id, session_id, agent_id FROM budget_reservations "
                                "WHERE ledger_key=? AND reservation_id=?",
                                (self.ledger_key, identifier),
                            )
                        }
                    )
                covered = {row["reservation_id"] for row in coverage if row["attempts"] == 1}
                reasons = []
                try:
                    _validate_recorded_prices(ledger, cutoff, deadline=deadline)
                except ReservationUnavailable:
                    reasons.append("ledger_pricing_incomplete")
                if any(
                    not row[0]
                    or row[0] not in covered
                    or known.get(row[0]) != (row[3], row[4])
                    or row[1] != self.ledger_key
                    or row[2] != 1
                    for row in rows
                ):
                    reasons.append("ledger_coverage_incomplete")
                if conn.execute(
                    "SELECT 1 FROM budget_reservations r WHERE r.ledger_key=? "
                    "AND r.status IN ('active', 'expired') AND NOT EXISTS "
                    "(SELECT 1 FROM budget_guard_coverage c WHERE c.ledger_key=r.ledger_key "
                    "AND c.reservation_id=r.reservation_id) LIMIT 1",
                    (self.ledger_key,),
                ).fetchone():
                    reasons.append("reservation_coverage_incomplete")
                pending = self._active(conn, agent or "", now, committed)
                workload = (
                    self._workload_observation(conn, ledger, coverage, session_id, now)
                    if include_workload
                    else None
                )
            for request in coverage:
                if request["ended_at"] is None:
                    reasons.append("request_in_progress")
                elif request["attempts"] and not (
                    request["attempts"] == 1 and request["reservation_id"] in committed
                ):
                    reasons.append("forward_usage_unresolved")
            observed = bool(agents)
            if not observed:
                reasons.append("session_unobserved")
            if len(agents) > 1:
                reasons.append("session_agent_contradiction")
        # This is a second fresh connection, not a reread of the first SQLite
        # transaction's frozen snapshot. Any intervening lifecycle write refuses.
        with closing(_private_connection(self.path, write=False)) as fence:
            if self._read_generation(fence) != generation:
                raise ReservationUnavailable("accounting changed during observation")
        if not agent:
            for values in (recorded, pending):
                for key in values:
                    if key.startswith("agent_"):
                        values[key] = None
        result = {
            "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "window_seconds": window_seconds,
            "ledger_scope_sha256": self.ledger_key,
            "accounting_generation": generation,
            "session_observed": observed,
            "agent_caps_applicable": bool(agent),
            "agent_attribution_available": bool(agent),
            "recorded_usage": recorded,
            "pending_projected_usage": pending,
            "expired_pending_count": 0,
            "components_may_overlap": False,
            "guard_evidence_eligible": not reasons,
            "reason_codes": sorted(set(reasons)),
        }
        if include_workload:
            if reasons:
                workload["available"] = False
                workload["reason_codes"] = sorted(
                    set(workload["reason_codes"]) | {"accounting_ineligible"}
                )
            result["workload_observation"] = workload
        return result

    @staticmethod
    def _workload_observation(conn, ledger, coverage, session_id, now):
        from .request_workload import RequestWorkload

        result = {
            "available": False,
            "reason_codes": ["workload_unobserved"],
            "request_id_sha256": None,
            "started_at": None,
            "completed_at": None,
            "workload": None,
        }
        candidates = [r for r in coverage if r["session_id"] == session_id and r["attempts"]]
        if not candidates:
            return result
        latest = max(candidates, key=lambda r: (r["started_at"], r["coverage_id"]))
        if latest["attempts"] != 1 or latest["ended_at"] is None or latest["state"] != "recorded":
            result["reason_codes"] = ["latest_request_unresolved"]
            return result
        if any(
            row["coverage_id"] != latest["coverage_id"]
            and (row["ended_at"] is None or row["ended_at"] > latest["started_at"])
            for row in candidates
        ):
            # Overlapping sends within one session do not establish a single
            # current context, even after both usage rows have committed.
            result["reason_codes"] = ["session_request_order_ambiguous"]
            return result
        columns = {r[1] for r in conn.execute("PRAGMA table_info(budget_guard_coverage)")}
        if "workload_json" not in columns:
            return result
        # Read only the selected row, bounded even when the store is corrupt.
        raw = conn.execute(
            "SELECT substr(workload_json, 1, 4097) FROM budget_guard_coverage WHERE coverage_id=? AND ledger_key=?",
            (latest["coverage_id"], latest["ledger_key"]),
        ).fetchone()[0]
        if raw is None:
            return result
        observed = RequestWorkload.from_json(raw)
        rows = ledger.execute(
            "SELECT input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, model, "
            "guard_usage_complete, session_id FROM requests WHERE guard_reservation_id=? AND guard_ledger_key=?",
            (latest["reservation_id"], latest["ledger_key"]),
        ).fetchall()
        identity = conn.execute(
            "SELECT request_id FROM budget_reservations WHERE reservation_id=? AND ledger_key=? AND session_id=?",
            (latest["reservation_id"], latest["ledger_key"], session_id),
        ).fetchone()
        expected = (
            observed.input_tokens,
            observed.output_tokens,
            observed.cache_read_tokens,
            observed.cache_write_tokens,
            observed.model,
            1,
            session_id,
        )
        reasons = list(observed.reason_codes)
        if len(rows) != 1 or tuple(rows[0]) != expected or identity is None:
            reasons.append("workload_ledger_mismatch")
        for field in ("started_at", "ended_at"):
            _number(latest[field], field)
        if latest["ended_at"] < latest["started_at"] or latest["ended_at"] > now:
            raise ReservationUnavailable("contradictory workload timestamps")
        if identity is not None:
            _identity(identity[0], "request_id")
        result.update(
            available=not reasons,
            reason_codes=sorted(set(reasons)),
            request_id_sha256=hashlib.sha256(identity[0].encode()).hexdigest()
            if identity is not None
            else None,
            started_at=datetime.fromtimestamp(latest["started_at"], timezone.utc).isoformat(),
            completed_at=datetime.fromtimestamp(latest["ended_at"], timezone.utc).isoformat(),
            workload=observed.to_dict(),
        )
        return result

    def _read_generation(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT generation FROM budget_reservation_generation WHERE ledger_key=?",
            (self.ledger_key,),
        ).fetchone()
        if row is None:
            raise ReservationUnavailable("accounting generation is unavailable")
        return _number(row[0], "generation", integer=True)

    def _bind_basis(self, conn: sqlite3.Connection) -> None:
        row = conn.execute(
            "SELECT accounting_basis FROM budget_reservation_generation WHERE ledger_key=?",
            (self.ledger_key,),
        ).fetchone()
        if row is not None and row[0] is not None:
            self._check_basis(conn)
            return
        if self.accounting_basis == "provider_tokens" and (
            conn.execute(
                "SELECT 1 FROM budget_reservations WHERE ledger_key=? LIMIT 1",
                (self.ledger_key,),
            ).fetchone()
            or conn.execute(
                "SELECT 1 FROM budget_guard_coverage WHERE ledger_key=? LIMIT 1",
                (self.ledger_key,),
            ).fetchone()
        ):
            raise ReservationUnavailable("existing accounting domain cannot change basis")
        conn.execute(
            "INSERT INTO budget_reservation_generation (ledger_key, generation, accounting_basis) VALUES (?, 0, ?) ON CONFLICT(ledger_key) DO UPDATE SET accounting_basis=excluded.accounting_basis WHERE accounting_basis IS NULL",
            (self.ledger_key, self.accounting_basis),
        )
        self._check_basis(conn)

    def _check_basis(self, conn: sqlite3.Connection) -> None:
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(budget_reservation_generation)")
        }
        if "accounting_basis" not in columns:
            if self.accounting_basis == "priced_usage":
                return
            raise ReservationUnavailable("token accounting schema is unavailable")
        row = conn.execute(
            "SELECT accounting_basis FROM budget_reservation_generation WHERE ledger_key=?",
            (self.ledger_key,),
        ).fetchone()
        basis = row[0] if row is not None and row[0] is not None else "priced_usage"
        if basis != self.accounting_basis:
            raise ReservationUnavailable("accounting domain basis differs")

    def record_tokens(self, coverage_id: str, observation) -> None:
        from .request_tokens import RequestTokenObservation

        raw = RequestTokenObservation.from_json(observation.to_json()).to_json()
        self._update_coverage(
            "UPDATE budget_guard_coverage SET token_observation_json=? WHERE coverage_id=? AND ledger_key=?",
            coverage_id,
            (raw,),
        )

    def settle_token_after_commit(self, ref: ReservationRef) -> bool:
        from .token_accounting import settle_tokens

        return settle_tokens(self, ref)

    def token_snapshot(
        self, session_id: str, window_seconds: int, *, owner_instance_id: str
    ) -> dict:
        from .token_accounting import token_snapshot

        return token_snapshot(self, session_id, window_seconds, owner_instance_id=owner_instance_id)
