# SPDX-License-Identifier: Apache-2.0
"""Verified SQLite schema checks for TokenPakGuard databases."""

from __future__ import annotations

__all__: list[str] = []

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class _TableSpec:
    required: frozenset[str]
    allowed: frozenset[str]
    pk: tuple[str, ...]


_PENDING_BASE = frozenset(
    "pending_id session_id created_at expires_at request_hash provider model projected_tokens "
    "projected_cost_usd raw_request_blob raw_request_headers target_url status "
    "projected_input_tokens block_response held_route".split()
)

_CONTEXT_APPROVALS = frozenset({"scope_key", "expires_at", "max_tokens", "remaining_cost"})
_EXPIRED_APPROVAL_USES = frozenset({"scope_key", "reply_hash", "used_at"})
_SPEND_GUARD_AUDIT = frozenset(
    {
        "id",
        "ts",
        "session_id",
        "event_type",
        "decision",
        "reason",
        "projected_tokens",
        "projected_cost_usd",
        "pending_id",
        "request_hash",
        "tip_directive_json",
        "extra_json",
    }
)
_BUDGET_RESERVATIONS_REQUIRED = frozenset(
    {"reservation_id", "session_id", "created_at", "expires_at", "status"}
)
_BUDGET_RESERVATIONS_ALLOWED = _BUDGET_RESERVATIONS_REQUIRED | frozenset(
    {
        "fleet_id",
        "agent_id",
        "reserved_input_tokens",
        "reserved_output_tokens",
        "reserved_cost_usd",
        "actual_cost_usd",
        "actual_tokens",
        "accounting_basis",
        "ledger_key",
        "owner_instance_id",
        "request_id",
        "reserved_cache_read_tokens",
        "actual_cache_read_tokens",
        "settled_at",
    }
)
_BUDGET_GENERATION_REQUIRED = frozenset({"ledger_key", "generation"})
_BUDGET_COVERAGE_REQUIRED = frozenset(
    {
        "coverage_id",
        "ledger_key",
        "owner_instance_id",
        "session_id",
        "started_at",
        "ended_at",
        "attempts",
        "reservation_id",
        "state",
    }
)

GUARD_TABLE_SPECS: dict[str, _TableSpec] = {
    "pending_requests": _TableSpec(
        required=_PENDING_BASE,
        allowed=_PENDING_BASE | {"expired_question"},
        pk=("pending_id",),
    ),
    "context_approvals": _TableSpec(
        required=_CONTEXT_APPROVALS,
        allowed=_CONTEXT_APPROVALS,
        pk=("scope_key",),
    ),
    "expired_approval_uses": _TableSpec(
        required=_EXPIRED_APPROVAL_USES,
        allowed=_EXPIRED_APPROVAL_USES,
        pk=("scope_key", "reply_hash"),
    ),
    "spend_guard_audit": _TableSpec(
        required=_SPEND_GUARD_AUDIT,
        allowed=_SPEND_GUARD_AUDIT,
        pk=("id",),
    ),
    "budget_reservations": _TableSpec(
        required=_BUDGET_RESERVATIONS_REQUIRED,
        allowed=_BUDGET_RESERVATIONS_ALLOWED,
        pk=("reservation_id",),
    ),
    "budget_reservation_generation": _TableSpec(
        required=_BUDGET_GENERATION_REQUIRED,
        allowed=_BUDGET_GENERATION_REQUIRED | {"accounting_basis"},
        pk=("ledger_key",),
    ),
    "budget_guard_coverage": _TableSpec(
        required=_BUDGET_COVERAGE_REQUIRED,
        allowed=_BUDGET_COVERAGE_REQUIRED
        | {"workload_json", "accounting_basis", "token_observation_json"},
        pk=("coverage_id",),
    ),
}

_SESSION_GRANTS = frozenset(
    {
        "session_id",
        "fleet_id",
        "agent_id",
        "granted_at",
        "expires_at",
        "granted_by_pending_id",
        "grant_kind",
        "max_cost_usd_remaining",
    }
)

# Tables that only an earlier Guard wrote. No present code reads or writes them, so one
# is accepted beside the tables above, but alone it does not identify a Guard database.
RETIRED_GUARD_TABLE_SPECS: dict[str, _TableSpec] = {
    "session_grants": _TableSpec(
        required=_SESSION_GRANTS,
        allowed=_SESSION_GRANTS | {"remaining_count"},
        pk=("session_id", "fleet_id", "agent_id"),
    ),
}


def verify_companion_guard_tables(connection: sqlite3.Connection) -> bool:
    """Return True iff every non-internal table in *connection* matches a known Guard schema."""
    tables = [
        str(row[0])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not str(row[0]).startswith("sqlite_")
    ]
    for raw_name in tables:
        name = raw_name.lower()
        spec = GUARD_TABLE_SPECS.get(name) or RETIRED_GUARD_TABLE_SPECS.get(name)
        if spec is None:
            return False
        quoted = raw_name.replace('"', '""')
        cols = list(connection.execute(f'PRAGMA table_xinfo("{quoted}")'))
        names = {c[1] for c in cols}
        if not (spec.required <= names <= spec.allowed):
            return False
        if any(c[6] for c in cols):
            return False
        pk = tuple(c[1] for c in sorted((c for c in cols if c[5]), key=lambda c: c[5]))
        if pk != spec.pk:
            return False
    return True
