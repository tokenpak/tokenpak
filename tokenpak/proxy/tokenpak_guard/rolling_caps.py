"""Rolling/cumulative spend caps — supplements the per-session cap.

The per-session cap (`session_block_cost_usd`) catches a single session
that runs away. The 2026-05-15 incident proved that 64 well-bounded
sub-cap sessions can still cumulate to $566+ over 8 hours because the
session cap doesn't see cross-session totals. This module adds rolling
cumulative caps:

    per-agent  : max cost / tokens / cache_read per hour
    per-fleet  : max cost / tokens / cache_read per hour

If any cap would be exceeded by the projected cost of THIS request, the
guard returns a block with error.type=tokenpak_spend_guard_rolling_cap_blocked.

Design notes:

- Reads existing monitor.db columns only (timestamp, input_tokens,
  output_tokens, cache_read_tokens, estimated_cost, session_id, agent_id).
  No schema change.
- Agent attribution comes from the X-Tokenpak-Agent request header set
  by the calling client or worker wrapper. Sessions-without-header are bucketed to
  "unknown". Only the fleet-wide caps that the operator set restrain them
  (``SpendGuardConfig.fleet_cap``); the built-in values do not.
- A recorded request counts for the agent that its row names, so a restart
  or a request without a session ID loses nothing.
- A row that names no agent counts for the agent of its session, while the
  in-memory session→agent mapping knows that session. A restart resets the
  mapping, and then nobody can say whose row it is.
- Usage MEASUREMENT fails closed: if the usage DB exists but cannot be
  read (locked/corrupt/unreadable), caps block rather than evaluating
  against a phantom $0. A missing DB on a fresh install still allows.
- A 30-second result cache limits monitor.db query load when many
  requests arrive in burst. In-flight (pending) spend is tracked in a
  process-local counter that BYPASSES this cache, so concurrent
  admissions are visible to each other. Process-local is acceptable:
  a single proxy process per host is the normal deployment shape; a
  multi-process deployment would under-count in-flight spend across
  processes (DB-recorded usage is still shared).
- Existing per-session cap behavior is UNCHANGED.
"""

from __future__ import annotations

__all__ = (
    "CAP_DIMENSION_UNMEASURABLE",
    "CapBreach",
    "RollingCapsConfig",
    "admit_pending_spend",
    "check_rolling_caps",
    "check_rolling_caps_and_admit",
    "compute_rolling_usage",
    "record_session_agent",
    "recorded_spend_committed",
    "reset_caches_for_testing",
    "settle_pending_spend",
)


import logging
import math
import os
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, TypedDict

from tokenpak import _paths
from tokenpak.core._ledger_time import local_cutoff
from tokenpak.services.providers._registry import (
    get_input_tokens_include_cache,
    list_registered_providers,
)
from tokenpak.telemetry._sqlite_uri import readonly_uri

from .contracts import _micros, _usd

_log = logging.getLogger(__name__)


class RollingUsage(TypedDict):
    """Measured or in-flight usage for one agent and the full fleet."""

    agent_cost_usd: float
    agent_tokens_total: int
    agent_cache_read_tokens: int
    fleet_cost_usd: float
    fleet_tokens_total: int
    fleet_cache_read_tokens: int


# Historical default, kept as a sentinel: when ``_DEFAULT_MONITOR_DB`` still
# equals this literal, the shared resolver (tokenpak._paths.monitor_db) picks
# the real DB path; when a test/config has patched ``_DEFAULT_MONITOR_DB``,
# the override is honored verbatim.
_LEGACY_DEFAULT_MONITOR_DB = "<resolved by tokenpak._paths.monitor_db>"
_DEFAULT_MONITOR_DB = _LEGACY_DEFAULT_MONITOR_DB

# In-memory session→agent mapping, for recorded requests that name no agent.
# Populated as the proxy sees requests (orchestrator calls record_session_agent
# at evaluate-time). Cleared only on proxy restart. Bounded growth — sessions
# are TTL'd at the window boundary on each lookup.
_SESSION_AGENT_LOCK = threading.Lock()
_SESSION_AGENT: dict[str, tuple[str, float]] = {}  # session_id → (agent_id, last_seen_epoch)

# Result cache for rolling-usage queries — 30s TTL.
_USAGE_CACHE_LOCK = threading.Lock()
_USAGE_CACHE: dict[str, tuple[float, RollingUsage]] = {}
_USAGE_CACHE_TTL_SEC = 30.0
_USAGE_GENERATION = 0

# ---------------------------------------------------------------------------
# In-flight (pending) spend accounting — closes the check-then-spend window.
#
# monitor.db rows are written only AFTER a response lands, and the usage
# query above is cached for 30s — so N concurrent requests would all pass
# the cap against the same frozen snapshot, overshooting by roughly
# concurrency × per-request projected cost plus a cache-TTL of admissions.
#
# Each admitted request registers its PROJECTED cost/tokens here at
# admission time and is settled (removed) once its actual cost is recorded
# (or the request fails). The totals are computed FRESH on every cap check
# (never cached), so concurrent in-flight spend is visible immediately.
#
# Process-local by design: single-proxy-process deployments are the norm.
# Entries also carry a TTL so a crashed/never-settled request cannot
# permanently inflate the counter.
# ---------------------------------------------------------------------------
_INFLIGHT_LOCK = threading.Lock()
# ticket → (agent_id, cost_usd, tokens_total, cache_read_tokens, admitted_at)
_INFLIGHT: dict[str, tuple[str, float, int, int, float]] = {}
_INFLIGHT_TTL_SEC = 600.0

# Serializes check+admit so two concurrent requests cannot both pass the
# same cap headroom before either registers its pending spend.
_ADMISSION_LOCK = threading.RLock()


def admit_pending_spend(
    agent_id: str,
    projected_cost_usd: float,
    projected_tokens_total: int,
    projected_cache_read_tokens: int,
) -> str:
    """Register a request's projected spend as in-flight. Returns a ticket."""
    ticket = "adm_" + secrets.token_hex(8)
    now = time.time()
    with _ADMISSION_LOCK, _INFLIGHT_LOCK:
        _INFLIGHT[ticket] = (
            (agent_id or "").lower(),
            float(projected_cost_usd),
            int(projected_tokens_total),
            int(projected_cache_read_tokens),
            now,
        )
    return ticket


def settle_pending_spend(ticket: Optional[str]) -> bool:
    """Remove an in-flight entry (response landed or request failed).

    Idempotent — settling an unknown/already-settled ticket is a no-op.
    """
    if not ticket:
        return False
    with _ADMISSION_LOCK, _INFLIGHT_LOCK:
        return _INFLIGHT.pop(ticket, None) is not None


def recorded_spend_committed(ticket: Optional[str]) -> None:
    """Make a committed row visible before retiring its pending projection.

    Cap checks share this lock, so they cannot combine a pre-commit cache
    with the post-settlement pending total. In-progress standalone usage
    reads may return their historical snapshot but cannot cache it after
    this generation changes. This remains process-local accounting.
    """
    global _USAGE_GENERATION
    with _ADMISSION_LOCK:
        with _USAGE_CACHE_LOCK:
            _USAGE_GENERATION += 1
            _USAGE_CACHE.clear()
        settle_pending_spend(ticket)


def get_admitted_projection(ticket: Optional[str]) -> Optional[dict[str, object]]:
    """Read-only lookup of the projected spend already admitted for ``ticket``.

    Returns the same ``(agent_id, cost_usd, tokens_total, cache_read_tokens,
    admitted_at)`` fields recorded by :func:`admit_pending_spend`, as a dict —
    no recomputation, no estimator math. Used by the read-only in-flight
    surface to attach an already-computed projection to a request; returns
    ``None`` for an unknown/settled/expired ticket rather than raising.
    """
    if not ticket:
        return None
    now = time.time()
    with _INFLIGHT_LOCK:
        entry = _INFLIGHT.get(ticket)
    if entry is None:
        return None
    agent_id, cost_usd, tokens_total, cache_read_tokens, admitted_at = entry
    if admitted_at < now - _INFLIGHT_TTL_SEC:
        return None
    return {
        "agent_id": agent_id,
        "projected_cost_usd": cost_usd,
        "projected_tokens_total": tokens_total,
        "projected_cache_read_tokens": cache_read_tokens,
        "admitted_at": admitted_at,
    }


def _add_usd(one: float, other: float) -> float:
    """The sum of two amounts in whole micro-dollars."""
    return _usd(_micros(one) + _micros(other))


def _pending_spend_totals(agent_id: str) -> RollingUsage:
    """Sum non-expired in-flight spend for ``agent_id`` and the fleet.

    Computed fresh on every call — deliberately NOT behind the usage cache.
    """
    cutoff = time.time() - _INFLIGHT_TTL_SEC
    agent_key = (agent_id or "").lower()
    totals: RollingUsage = {
        "agent_cost_usd": 0.0,
        "agent_tokens_total": 0,
        "agent_cache_read_tokens": 0,
        "fleet_cost_usd": 0.0,
        "fleet_tokens_total": 0,
        "fleet_cache_read_tokens": 0,
    }
    with _INFLIGHT_LOCK:
        for ticket, (aid, cost, tokens, cache_read, admitted_at) in list(_INFLIGHT.items()):
            if admitted_at < cutoff:
                # Never settled (crashed request / dropped response path) —
                # expire so it cannot permanently inflate the counter.
                _INFLIGHT.pop(ticket, None)
                continue
            totals["fleet_cost_usd"] = _add_usd(totals["fleet_cost_usd"], cost)
            totals["fleet_tokens_total"] += tokens
            totals["fleet_cache_read_tokens"] += cache_read
            if agent_key and aid == agent_key:
                totals["agent_cost_usd"] = _add_usd(totals["agent_cost_usd"], cost)
                totals["agent_tokens_total"] += tokens
                totals["agent_cache_read_tokens"] += cache_read
    return totals


@dataclass
class RollingCapsConfig:
    """Rolling-cap settings. All fields editable via SpendGuardConfig."""

    enabled: bool = True
    window_seconds: int = 3600

    # Per-agent caps
    per_agent_max_cost_usd: float = 20.0
    per_agent_max_tokens_total: int = 5_000_000
    per_agent_max_cache_read_tokens: int = 4_000_000

    # Per-fleet (all agents combined) caps
    per_fleet_max_cost_usd: float = 60.0
    per_fleet_max_tokens_total: int = 15_000_000
    per_fleet_max_cache_read_tokens: int = 12_000_000


# Sentinel cap_dimension for "the usage DB exists but could not be read".
# Blocks carry this so operators/agents can distinguish a real cap breach
# from an unmeasurable-usage fail-closed block.
CAP_DIMENSION_UNMEASURABLE = "rolling_cap_unmeasurable"


@dataclass
class CapBreach:
    """A rolling-cap evaluation result indicating the request must block."""

    cap_dimension: str  # e.g. "per_agent_cost_usd", "per_fleet_cache_read_tokens"
    agent_id: str
    window_seconds: int
    used: float  # current usage (cost in USD or tokens as int)
    cap: float  # configured cap
    projected_add: float  # what THIS request would add
    retry_after_seconds: int  # seconds until enough usage ages out


def record_session_agent(session_id: str, agent_id: str) -> None:
    """Record the (session_id → agent_id) mapping for future per-agent lookup.

    Called once per request at proxy entry (after the existing
    session_id resolution + header parse). No-op for empty inputs.
    """
    if not session_id or not agent_id:
        return
    global _USAGE_GENERATION
    agent = agent_id.lower()
    with _ADMISSION_LOCK:  # No session moves while a cap check reads.
        with _SESSION_AGENT_LOCK:
            # Taken out first, so that the sessions stay in the order of their last request.
            moved = _SESSION_AGENT.pop(session_id, ("",))[0] != agent
            _SESSION_AGENT[session_id] = (agent, time.time())
        if moved:
            # Its recorded spend that names no agent counts for this one from now on.
            with _USAGE_CACHE_LOCK:
                _USAGE_GENERATION += 1
                _USAGE_CACHE.clear()


def _warn_unmeasurable(message: str) -> None:
    """Operator-actionable warning — logged AND printed to stderr.

    The stderr line is deliberate: when logging is routed to a file (the
    proxy's normal shape), a silent fail-closed block is the second-worst
    outcome after a silent fail-open one.
    """
    _log.warning(message)
    try:
        print(f"tokenpak: WARN {message}", file=sys.stderr)
    except Exception:
        pass


def _path(monitor_db_path: Optional[str]) -> Path:
    """Resolve the usage-DB path the caps should measure against.

    The caps read the SAME file the proxy of the request writes. Outside a
    request that is the file a proxy would write (``~/.tpk`` on fresh
    installs, legacy ``~/.tokenpak`` where that is active). A damaged file
    stays in use, so measurement fails closed. An explicit argument or a patched ``_DEFAULT_MONITOR_DB``
    (tests/config) wins over the resolver.
    """
    if monitor_db_path:
        return Path(os.path.expanduser(monitor_db_path))
    if _DEFAULT_MONITOR_DB != _LEGACY_DEFAULT_MONITOR_DB:
        return Path(os.path.expanduser(_DEFAULT_MONITOR_DB))
    try:
        from .session_state import _path as _proxy_ledger

        return _proxy_ledger()
    except Exception as e:  # resolver itself failing must not crash the guard
        _log.debug("rolling_caps: monitor-db resolver failed: %s", e)
    return _paths.write_home() / "monitor.db"


def _get_agents_for_window(window_seconds: int) -> dict[str, list[str]]:
    """Return {agent_id: [session_id, ...]} for sessions seen in the window.

    Sessions without a recorded mapping (e.g. pre-restart) are excluded.
    """
    cutoff = time.time() - float(window_seconds)
    out: dict[str, list[str]] = {}
    with _SESSION_AGENT_LOCK:
        for sid, (agent, last_seen) in list(_SESSION_AGENT.items()):
            if last_seen < cutoff:
                # Prune stale entries
                _SESSION_AGENT.pop(sid, None)
                continue
            out.setdefault(agent, []).append(sid)
    return out


def _forget_session_agents(window_seconds: int) -> None:
    """Forget the sessions whose last request is before the window.

    Runs for each request. The oldest session comes first, so the first one that stays ends it.
    """
    cutoff = time.time() - float(window_seconds)
    old = []
    with _SESSION_AGENT_LOCK:
        for sid, (_, last_seen) in _SESSION_AGENT.items():
            if last_seen >= cutoff:
                break
            old.append(sid)
        for sid in old:
            del _SESSION_AGENT[sid]


def _sessions_with(session_id: str, agent_id: str, window_seconds: int) -> list[str]:
    """The sessions of ``agent_id`` if ``session_id`` were its own. Changes no mapping."""
    cutoff = time.time() - float(window_seconds)
    with _SESSION_AGENT_LOCK:
        sessions = {
            sid
            for sid, (agent, last_seen) in _SESSION_AGENT.items()
            if agent == agent_id.lower() and last_seen >= cutoff
        }
    if session_id:
        sessions.add(session_id)
    return sorted(sessions)


def _all_input_sql(conn: sqlite3.Connection) -> str:
    """SQL for all input tokens of a row. A refused request used none."""
    columns = {col[0] for col in conn.execute("SELECT * FROM requests LIMIT 0").description}
    if "status_code" not in columns:
        return "input_tokens"
    return "CASE WHEN typeof(status_code) = 'integer' AND status_code >= 300 THEN 0 ELSE input_tokens END"


def _new_input_sql(conn: sqlite3.Connection) -> str:
    """SQL for the input tokens of a row that were not read from a cache.

    The token caps leave cache reads out. ``input_tokens`` does not: it holds
    an estimate of the whole request, or the provider's own input count, which
    OpenAI-style providers report with the cache reads included. Use the
    provider's numbers when the row has a complete set. A request that the
    provider refused used no input, and every other row counts as recorded.
    """
    # A plain SELECT: the diagnostic snapshot allows no other statement.
    columns = {col[0] for col in conn.execute("SELECT * FROM requests LIMIT 0").description}

    def counted(column: str) -> str:
        return f"typeof({column}) = 'integer' AND {column} >= 0"

    def named(inclusive: bool) -> str:
        names = [p for p in list_registered_providers() if p.replace("-", "").isalnum()]
        return ",".join(
            f"'{name}'" for name in names if get_input_tokens_include_cache(name) is inclusive
        )

    cases = []
    if columns >= {
        "provider_usage_source",
        "provider_usage_provider",
        "provider_input_tokens",
        "provider_cache_read_tokens",
        "provider_cache_creation_tokens",
    }:
        observed = (
            "provider_usage_source = 'provider_usage_object' "
            f"AND {counted('provider_input_tokens')} AND {counted('provider_cache_read_tokens')}"
        )
        cases += [
            f"WHEN {observed} AND provider_usage_provider IN ({named(True)}) "
            "AND provider_input_tokens >= provider_cache_read_tokens "
            "THEN provider_input_tokens - provider_cache_read_tokens",
            f"WHEN {observed} AND provider_usage_provider IN ({named(False)}) "
            f"AND {counted('provider_cache_creation_tokens')} "
            "THEN provider_input_tokens + provider_cache_creation_tokens",
        ]
    if "status_code" in columns:
        cases.append(f"WHEN {counted('status_code')} AND status_code >= 300 THEN 0")
    return f"CASE {' '.join(cases)} ELSE input_tokens END" if cases else "input_tokens"


def _query_recorded_usage(
    conn: sqlite3.Connection,
    cutoff_iso: str,
    sessions: list[str],
    *,
    agent_id: str | None = None,
    all_input: bool = False,
) -> RollingUsage:
    """One SQL definition for cap checks and native diagnostic snapshots.

    The agent totals are the rows that name ``agent_id`` and the rows of ``sessions``.
    With both, a row of a session counts only if it names no agent.

    Token totals leave cache reads out. The reservation store asks for
    ``all_input``, because its projections hold the whole input.
    """
    from .session_state import _MICROS_SUM

    input_sql = _all_input_sql(conn) if all_input else _new_input_sql(conn)
    columns = (
        f"{_MICROS_SUM}, "
        f"COALESCE(SUM({input_sql}), 0) + COALESCE(SUM(output_tokens), 0), "
        "COALESCE(SUM(cache_read_tokens), 0)"
    )
    fleet = conn.execute(
        f"SELECT {columns} FROM requests WHERE timestamp >= ?", (cutoff_iso,)
    ).fetchone()
    agent = (0, 0, 0)
    counted: list[str] = []
    values: list[str] = []
    if agent_id is not None:
        counted.append("lower(agent_id)=?")
        values.append(agent_id.lower())
    if sessions:
        unnamed = "COALESCE(agent_id, '')='' AND " if agent_id is not None else ""
        placeholders = ",".join("?" for _ in sessions)
        counted.append(f"({unnamed}+session_id IN ({placeholders}))")
        values += sessions
    if counted:
        agent = conn.execute(
            f"SELECT {columns} FROM requests WHERE timestamp >= ? AND ({' OR '.join(counted)})",
            (cutoff_iso, *values),
        ).fetchone()
    return {
        "agent_cost_usd": _usd(agent[0]),
        "agent_tokens_total": int(agent[1]),
        "agent_cache_read_tokens": int(agent[2]),
        "fleet_cost_usd": _usd(fleet[0]),
        "fleet_tokens_total": int(fleet[1]),
        "fleet_cache_read_tokens": int(fleet[2]),
    }


def _usage_key(agent_id: str, window_seconds: int, all_input: bool, path: Path) -> str:
    return f"{agent_id}|{window_seconds}|{all_input}|{path}"


def _cached_usage(key: str) -> Optional[RollingUsage]:
    with _USAGE_CACHE_LOCK:
        cached = _USAGE_CACHE.get(key)
    return cached[1] if cached and cached[0] > time.time() else None


def compute_rolling_usage(
    agent_id: str,
    window_seconds: int,
    *,
    monitor_db_path: Optional[str] = None,
    all_input: bool = False,
) -> Optional[RollingUsage]:
    """Compute rolling-window usage for ONE agent + the whole fleet.

    The token totals leave cache reads out, unless ``all_input`` asks for the
    count that the reservation store uses.

    Returns:
        {
          "agent_cost_usd": float,
          "agent_tokens_total": int,
          "agent_cache_read_tokens": int,
          "fleet_cost_usd": float,
          "fleet_tokens_total": int,
          "fleet_cache_read_tokens": int,
        }

    Cached for up to 30 seconds keyed by (agent_id, window_seconds, db_path).
    Successful monitor commits invalidate the cache before pending settlement.

    Failure semantics (fail CLOSED on unmeasurable state):
    - Usage DB missing entirely (fresh install, nothing recorded yet):
      returns all-zero usage — allowing is correct, nothing was spent.
    - Usage DB present but unreadable (locked past timeout, corrupt,
      permission error): returns ``None``. Callers must treat None as
      "usage unmeasurable" and BLOCK, because evaluating caps against a
      phantom $0 during exactly the runaway/lock-contention case defeats
      the caps entirely.
    """
    p = _path(monitor_db_path)
    cache_key = _usage_key(agent_id, window_seconds, all_input, p)

    now = time.time()
    generation = _USAGE_GENERATION
    cached = _cached_usage(cache_key)
    if cached is not None:
        return cached

    recorded = p.exists()
    mapping = _get_agents_for_window(window_seconds) if agent_id else {}
    sessions = mapping.get(agent_id.lower(), [])
    usage = _read_rolling_usage(agent_id, sessions, window_seconds, p, all_input)
    if usage is not None and recorded:
        with _USAGE_CACHE_LOCK:
            if generation == _USAGE_GENERATION:
                _USAGE_CACHE[cache_key] = (now + _USAGE_CACHE_TTL_SEC, usage)
    return usage


def _read_rolling_usage(
    agent_id: str, sessions: list[str], window_seconds: int, p: Path, all_input: bool
) -> Optional[RollingUsage]:
    """Read the recorded usage of the agent and the fleet from the usage DB ``p``.

    ``sessions`` are those of the agent, for the rows that name no agent.
    """
    blank: RollingUsage = {
        "agent_cost_usd": 0.0,
        "agent_tokens_total": 0,
        "agent_cache_read_tokens": 0,
        "fleet_cost_usd": 0.0,
        "fleet_tokens_total": 0,
        "fleet_cache_read_tokens": 0,
    }
    if not p.exists():
        _log.info(
            "rolling_caps: usage DB %s does not exist yet (fresh install) — "
            "rolling caps evaluate against zero recorded usage",
            p,
        )
        return blank

    from .session_state import LEDGER_ADVICE, _is_new_ledger

    cutoff_iso = local_cutoff(window_seconds)
    try:
        with closing(sqlite3.connect(readonly_uri(p), uri=True, timeout=2.0)) as conn:
            try:
                columns = conn.execute("SELECT * FROM requests LIMIT 0").description
                named = any(column[0] == "agent_id" for column in columns)  # Not in old ones.
                return _query_recorded_usage(
                    conn,
                    cutoff_iso,
                    sessions,
                    agent_id=agent_id if agent_id and named else None,
                    all_input=all_input,
                )
            except sqlite3.OperationalError:
                if _is_new_ledger(conn):
                    return blank
                raise
    except sqlite3.Error as e:
        _warn_unmeasurable(
            f"rolling_caps: usage DB {p} exists but could not be read "
            f"({type(e).__name__}: {e}) — rolling-cap usage is UNMEASURABLE "
            f"and requests will be blocked (fail closed). {LEDGER_ADVICE}"
        )
        return None
    except Exception as e:
        _warn_unmeasurable(
            f"rolling_caps: unexpected error reading usage DB {p} "
            f"({type(e).__name__}: {e}) — rolling-cap usage is UNMEASURABLE "
            "and requests will be blocked (fail closed)."
        )
        return None


def _capture_rolling_snapshot(
    session_id: str, window_seconds: int, *, monitor_db_path: str
) -> dict[str, object]:
    """Observe native accounting components, never a complete guard verdict.

    This must run in the serving process. No cache writes, map pruning,
    reservation expiry, schema initialization or usage writes occur here.
    SQL uses a fresh read-only transaction and the cap check's shared query.
    Committed rows can overlap projections awaiting settlement notification;
    the components must not be presented as exact additive billed usage.
    """
    if type(window_seconds) is not int or window_seconds <= 0:
        raise ValueError("rolling window must be a positive integer")
    from datetime import datetime, timezone

    reasons = [
        "pending_coverage_unverified",
        "cross_process_pending_unverified",
        "ledger_ownership_unverified",
    ]
    with _ADMISSION_LOCK:
        now = time.time()
        cutoff = now - window_seconds
        cutoff_iso = local_cutoff(window_seconds, now=now)
        with _SESSION_AGENT_LOCK:
            mapping = {sid: aid for sid, (aid, seen) in _SESSION_AGENT.items() if seen >= cutoff}
        with _INFLIGHT_LOCK:
            pending_entries = list(_INFLIGHT.values())
        agent_id = mapping.get(session_id, "")
        pending = {
            "agent_cost_usd": 0.0,
            "agent_tokens_total": 0,
            "agent_cache_read_tokens": 0,
            "fleet_cost_usd": 0.0,
            "fleet_tokens_total": 0,
            "fleet_cache_read_tokens": 0,
        }
        expired = 0
        invalid_pending = False
        pending_attribution_known = True
        for aid, cost, tokens, cache_read, admitted_at in pending_entries:
            if (
                type(admitted_at) not in (int, float)
                or not math.isfinite(admitted_at)
                or admitted_at > now
            ):
                invalid_pending = True
                continue
            if admitted_at < now - _INFLIGHT_TTL_SEC:
                expired += 1
                continue
            if (
                type(cost) not in (int, float)
                or not math.isfinite(cost)
                or cost < 0
                or type(tokens) is not int
                or tokens < 0
                or type(cache_read) is not int
                or cache_read < 0
            ):
                invalid_pending = True
                continue
            if not isinstance(aid, str) or not aid:
                pending_attribution_known = False
            for scope in ("fleet", "agent"):
                if scope == "agent" and (not agent_id or aid != agent_id):
                    continue
                pending[f"{scope}_cost_usd"] = _add_usd(pending[f"{scope}_cost_usd"], cost)
                pending[f"{scope}_tokens_total"] += tokens
                pending[f"{scope}_cache_read_tokens"] += cache_read
        if expired:
            reasons.append("expired_pending_reservations")
        if invalid_pending or any(not math.isfinite(v) or v < 0 for v in pending.values()):
            pending = None
            reasons.append("pending_values_invalid")

        recorded = None
        observed_session = False
        attribution_complete = False
        path = _path(monitor_db_path).absolute()
        if not path.is_file():
            reasons.append("ledger_unavailable")
        else:
            try:
                # mode=ro preserves WAL visibility; immutable=1 would ignore
                # recent commits. SQLite may manage existing WAL sidecars.
                with closing(
                    sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2.0)
                ) as conn:
                    deadline = time.monotonic() + 2.0
                    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
                    conn.execute("BEGIN")
                    observed_session = (
                        conn.execute(
                            "SELECT 1 FROM requests WHERE session_id = ? LIMIT 1", (session_id,)
                        ).fetchone()
                        is not None
                    )
                    sessions = [sid for sid, aid in mapping.items() if aid == agent_id]
                    recorded = _query_recorded_usage(conn, cutoff_iso, sessions if agent_id else [])
                    invalid = conn.execute(
                        "SELECT 1 FROM requests WHERE timestamp >= ? AND ("
                        "estimated_cost IS NULL OR estimated_cost < 0 OR "
                        "typeof(estimated_cost) NOT IN ('integer', 'real') OR "
                        "input_tokens IS NULL OR input_tokens < 0 OR "
                        "typeof(input_tokens) != 'integer' OR "
                        "output_tokens IS NULL OR output_tokens < 0 OR "
                        "typeof(output_tokens) != 'integer' OR "
                        "cache_read_tokens IS NULL OR cache_read_tokens < 0 OR "
                        "typeof(cache_read_tokens) != 'integer') LIMIT 1",
                        (cutoff_iso,),
                    ).fetchone()
                    if invalid or any(not math.isfinite(v) or v < 0 for v in recorded.values()):
                        recorded = None
                        reasons.append("recorded_values_invalid")
                    # Durable attribution must agree with the native mapping;
                    # a missing/reused session mapping cannot become zero usage.
                    attributions = conn.execute(
                        "SELECT DISTINCT session_id, agent_id FROM requests "
                        "WHERE timestamp >= ? OR session_id = ? LIMIT 10001",
                        (cutoff_iso, session_id),
                    ).fetchall()
                    attribution_complete = bool(
                        agent_id and observed_session and pending_attribution_known
                    ) and (
                        len(attributions) <= 10000
                        and all(
                            isinstance(aid, str) and aid and mapping.get(sid) == aid.lower()
                            for sid, aid in attributions
                        )
                    )
            except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
                recorded = None
                reasons.append("ledger_unmeasurable")
        if not observed_session:
            reasons.append("session_unobserved")
        if not attribution_complete:
            reasons.append("agent_attribution_unavailable")
            for values in (recorded, pending):
                if values is not None:
                    for key in values:
                        if key.startswith("agent_"):
                            values[key] = None
        return {
            "observed_at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
            "window_seconds": window_seconds,
            "session_observed": observed_session,
            "agent_attribution_available": attribution_complete,
            "recorded_usage": recorded,
            "pending_projected_usage": pending,
            "expired_pending_count": expired,
            "components_may_overlap": True,
            "guard_evidence_eligible": False,
            "reason_codes": reasons,
        }


def check_rolling_caps(
    agent_id: str,
    projected_cost_usd: float,
    projected_input_tokens: int,
    projected_output_tokens: int,
    projected_cache_read_tokens: int,
    config: RollingCapsConfig,
    *,
    monitor_db_path: Optional[str] = None,
) -> Optional[CapBreach]:
    """Check recorded and pending usage coherently with durable settlement."""
    with _ADMISSION_LOCK:
        return _check_rolling_caps(
            agent_id,
            projected_cost_usd,
            projected_input_tokens,
            projected_output_tokens,
            projected_cache_read_tokens,
            config,
            monitor_db_path=monitor_db_path,
        )


def _preview_rolling_caps(session_id: str, **check: Any) -> Optional[CapBreach]:
    """The answer of :func:`check_rolling_caps` for ``session_id``, without any change.

    Counts only the recorded spend. A request whose usage row is committed keeps
    its in-flight entry until the monitor reports the commit, so both together
    can count it twice. The admission counts the requests in flight and decides.
    """
    with _ADMISSION_LOCK:
        return _check_rolling_caps(**check, preview_session=session_id)


def _check_rolling_caps(
    agent_id: str,
    projected_cost_usd: float,
    projected_input_tokens: int,
    projected_output_tokens: int,
    projected_cache_read_tokens: int,
    config: RollingCapsConfig,
    *,
    monitor_db_path: Optional[str] = None,
    preview_session: Optional[str] = None,
) -> Optional[CapBreach]:
    """Evaluate all configured rolling caps; return the FIRST breach or None.

    The check order (matches packet doc): per-agent cost → per-agent
    tokens → per-agent cache_read → per-fleet cost → per-fleet tokens
    → per-fleet cache_read. First breach wins so the error message
    pinpoints the tightest constraint.

    Returns None when:
        - Rolling caps are disabled
        - Usage is below all configured caps (with projected_add included)

    Returns a ``cap_dimension="rolling_cap_unmeasurable"`` breach (fail
    CLOSED) when the usage DB exists but cannot be read — a cap that
    silently evaluates against $0 during a lock/corruption event is no
    cap at all.

    In-flight (admitted but not yet recorded) spend is ADDED to the
    DB-derived usage, so concurrent requests see each other's projected
    spend even within the usage-cache TTL.

    With ``preview_session`` that session counts as one of the agent, and the
    check changes no session mapping, usage cache or in-flight entry. It uses a
    cached usage when the admission would.
    """
    if not config.enabled:
        return None
    if preview_session is None:
        usage = compute_rolling_usage(
            agent_id, config.window_seconds, monitor_db_path=monitor_db_path
        )
    else:
        path = _path(monitor_db_path)
        with _SESSION_AGENT_LOCK:
            known = _SESSION_AGENT.get(preview_session, ("",))[0]
        usage = None
        if known == agent_id.lower() or not (agent_id and preview_session):
            usage = _cached_usage(_usage_key(agent_id, config.window_seconds, False, path))
        if usage is None:
            sessions = (
                _sessions_with(preview_session, agent_id, config.window_seconds) if agent_id else []
            )
            usage = _read_rolling_usage(agent_id, sessions, config.window_seconds, path, False)
    if usage is None:
        # Usage DB present but unreadable — measurement failed, block.
        return CapBreach(
            cap_dimension=CAP_DIMENSION_UNMEASURABLE,
            agent_id=agent_id or "unknown",
            window_seconds=config.window_seconds,
            used=0.0,
            cap=0.0,
            projected_add=float(projected_cost_usd),
            retry_after_seconds=60,
        )
    # A preview counts only the recorded spend.
    pending = _pending_spend_totals(agent_id) if preview_session is None else None
    if pending is not None and (
        pending["fleet_cost_usd"]
        or pending["fleet_tokens_total"]
        or pending["fleet_cache_read_tokens"]
    ):
        # Never fold in-flight usage into the cached DB-only baseline.
        usage = usage.copy()
        usage["agent_cost_usd"] = _add_usd(usage["agent_cost_usd"], pending["agent_cost_usd"])
        usage["agent_tokens_total"] += pending["agent_tokens_total"]
        usage["agent_cache_read_tokens"] += pending["agent_cache_read_tokens"]
        usage["fleet_cost_usd"] = _add_usd(usage["fleet_cost_usd"], pending["fleet_cost_usd"])
        usage["fleet_tokens_total"] += pending["fleet_tokens_total"]
        usage["fleet_cache_read_tokens"] += pending["fleet_cache_read_tokens"]
    # tokens_total = input + output only (cache_read EXCLUDED
    # 2026-05-15: cache_read is ~90% cheaper and inflates the count without
    # reflecting real cost. cache_read keeps its own dedicated cap dimension.
    projected_tokens_total = int(projected_input_tokens) + int(projected_output_tokens)

    def retry_after(cost_used: float, tokens_used: float, cap: float) -> int:
        # Coarse heuristic: time until the oldest in-window request ages
        # out. We don't have per-row aging info here; return a flat 30
        # min for now, the operator can re-try after.
        return 1800

    # Per-agent — only when agent_id is known
    if agent_id:
        a_cost = usage["agent_cost_usd"]
        if config.per_agent_max_cost_usd > 0 and _micros(a_cost) + _micros(
            projected_cost_usd
        ) > _micros(config.per_agent_max_cost_usd):
            return CapBreach(
                cap_dimension="per_agent_cost_usd",
                agent_id=agent_id,
                window_seconds=config.window_seconds,
                used=a_cost,
                cap=config.per_agent_max_cost_usd,
                projected_add=projected_cost_usd,
                retry_after_seconds=retry_after(a_cost, 0, config.per_agent_max_cost_usd),
            )
        a_tok = usage["agent_tokens_total"]
        if (
            config.per_agent_max_tokens_total > 0
            and a_tok + projected_tokens_total > config.per_agent_max_tokens_total
        ):
            return CapBreach(
                cap_dimension="per_agent_tokens_total",
                agent_id=agent_id,
                window_seconds=config.window_seconds,
                used=float(a_tok),
                cap=float(config.per_agent_max_tokens_total),
                projected_add=float(projected_tokens_total),
                retry_after_seconds=retry_after(0, a_tok, config.per_agent_max_tokens_total),
            )
        a_cr = usage["agent_cache_read_tokens"]
        if (
            config.per_agent_max_cache_read_tokens > 0
            and a_cr + projected_cache_read_tokens > config.per_agent_max_cache_read_tokens
        ):
            return CapBreach(
                cap_dimension="per_agent_cache_read_tokens",
                agent_id=agent_id,
                window_seconds=config.window_seconds,
                used=float(a_cr),
                cap=float(config.per_agent_max_cache_read_tokens),
                projected_add=float(projected_cache_read_tokens),
                retry_after_seconds=retry_after(0, a_cr, config.per_agent_max_cache_read_tokens),
            )

    # Per-fleet — applies whether or not agent is known
    f_cost = usage["fleet_cost_usd"]
    if config.per_fleet_max_cost_usd > 0 and _micros(f_cost) + _micros(
        projected_cost_usd
    ) > _micros(config.per_fleet_max_cost_usd):
        return CapBreach(
            cap_dimension="per_fleet_cost_usd",
            agent_id=agent_id or "unknown",
            window_seconds=config.window_seconds,
            used=f_cost,
            cap=config.per_fleet_max_cost_usd,
            projected_add=projected_cost_usd,
            retry_after_seconds=retry_after(f_cost, 0, config.per_fleet_max_cost_usd),
        )
    f_tok = usage["fleet_tokens_total"]
    if (
        config.per_fleet_max_tokens_total > 0
        and f_tok + projected_tokens_total > config.per_fleet_max_tokens_total
    ):
        return CapBreach(
            cap_dimension="per_fleet_tokens_total",
            agent_id=agent_id or "unknown",
            window_seconds=config.window_seconds,
            used=float(f_tok),
            cap=float(config.per_fleet_max_tokens_total),
            projected_add=float(projected_tokens_total),
            retry_after_seconds=retry_after(0, f_tok, config.per_fleet_max_tokens_total),
        )
    f_cr = usage["fleet_cache_read_tokens"]
    if (
        config.per_fleet_max_cache_read_tokens > 0
        and f_cr + projected_cache_read_tokens > config.per_fleet_max_cache_read_tokens
    ):
        return CapBreach(
            cap_dimension="per_fleet_cache_read_tokens",
            agent_id=agent_id or "unknown",
            window_seconds=config.window_seconds,
            used=float(f_cr),
            cap=float(config.per_fleet_max_cache_read_tokens),
            projected_add=float(projected_cache_read_tokens),
            retry_after_seconds=retry_after(0, f_cr, config.per_fleet_max_cache_read_tokens),
        )
    return None


def check_rolling_caps_and_admit(
    agent_id: str,
    projected_cost_usd: float,
    projected_input_tokens: int,
    projected_output_tokens: int,
    projected_cache_read_tokens: int,
    config: RollingCapsConfig,
    *,
    monitor_db_path: Optional[str] = None,
    session_id: str = "",
) -> tuple[Optional[CapBreach], Optional[str]]:
    """Atomically check the caps and, on pass, register in-flight spend.

    Serialized under a module lock so two concurrent requests cannot both
    pass against the same headroom before either registers. Returns
    ``(breach, None)`` on block, ``(None, ticket)`` on admission. The
    caller MUST eventually :func:`settle_pending_spend` the ticket (a TTL
    backstop reclaims dropped tickets). ``session_id`` is recorded for the
    agent under the same lock, so its spend counts in this check.
    """
    with _ADMISSION_LOCK:
        record_session_agent(session_id, agent_id)
        breach = check_rolling_caps(
            agent_id,
            projected_cost_usd,
            projected_input_tokens,
            projected_output_tokens,
            projected_cache_read_tokens,
            config,
            monitor_db_path=monitor_db_path,
        )
        if breach is not None:
            return breach, None
        ticket = admit_pending_spend(
            agent_id,
            projected_cost_usd,
            int(projected_input_tokens) + int(projected_output_tokens),
            projected_cache_read_tokens,
        )
        return None, ticket


def reset_caches_for_testing() -> None:
    """Test-only — clear in-memory caches between test runs."""
    with _SESSION_AGENT_LOCK:
        _SESSION_AGENT.clear()
    with _USAGE_CACHE_LOCK:
        _USAGE_CACHE.clear()
    with _INFLIGHT_LOCK:
        _INFLIGHT.clear()
