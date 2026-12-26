# SPDX-License-Identifier: Apache-2.0
"""Opt-in, host-owned admission for potentially charged operations.

One row is both the durable dispatch claim and its capacity reservation.
Only the insert winner may make one send, after the commit returns. The
default outcome is unknown, including after a crash before the actual send.
Only the host's verified provider evidence can replace an estimate with usage.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from tokenpak.core.runtime._storage_safety import is_link

from .execution_ledger import hash_request
from .tokenpak_guard.reservation import ReservationUnavailable, _private_connection

__all__: list[str] = []

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX = 2**63 - 1
_SCHEMA_VERSION = 3
_SCHEMA = (
    """CREATE TABLE operation_domain (
        singleton INTEGER PRIMARY KEY CHECK (singleton=1),
        ledger_id TEXT NOT NULL,
        capacity INTEGER NOT NULL CHECK (typeof(capacity)='integer' AND capacity>0)
    )""",
    """CREATE TABLE operations (
        reference TEXT PRIMARY KEY NOT NULL,
        operation_key TEXT NOT NULL,
        scope TEXT NOT NULL,
        destination_key TEXT NOT NULL,
        effective_http_authority TEXT NOT NULL DEFAULT '',
        request_target TEXT NOT NULL DEFAULT '',
        request_hash TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'uncertain'
            CHECK (status IN ('uncertain','settled','unsent')),
        reserved INTEGER NOT NULL CHECK (typeof(reserved)='integer' AND reserved>0),
        expires_at REAL NOT NULL,
        repeat_of TEXT REFERENCES operations(reference),
        approval_key TEXT UNIQUE,
        evidence_key TEXT UNIQUE,
        actual INTEGER CHECK (actual IS NULL OR (typeof(actual)='integer' AND actual>=0)),
        CHECK ((repeat_of IS NULL)=(approval_key IS NULL)),
        CHECK ((status='settled')=(evidence_key IS NOT NULL AND actual IS NOT NULL)),
        CHECK (status!='unsent' OR (evidence_key IS NULL AND actual IS NULL))
    )""",
    """CREATE UNIQUE INDEX active_operation_key ON operations(operation_key)
       WHERE status!='unsent'""",
    """CREATE INDEX operations_by_key ON operations(operation_key)""",
    """CREATE INDEX unresolved_requests ON operations(scope,request_hash)
       WHERE status='uncertain'""",
    """CREATE TABLE consumed_grants (
        approval_key TEXT PRIMARY KEY NOT NULL,
        reference TEXT NOT NULL REFERENCES operations(reference),
        scope TEXT NOT NULL,
        consumed_at REAL NOT NULL
    )""",
)


class LedgerUnavailable(RuntimeError):
    """The host must stop. A failed commit can have an unknown outcome."""


class OperationConflict(ValueError):
    """An operation, reference or evidence identity cannot be reused here."""


def _identifier(value: str, field: str) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise ValueError(f"Invalid {field}")
    return value


def _endpoint_part(value: str, field: str) -> str:
    if type(value) is not str or len(value) > 2048 or any(ch in value for ch in "\r\n\0"):
        raise ValueError(f"Invalid {field}")
    return value


def _units(value: int, field: str, *, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value <= _MAX:
        raise ValueError(f"Invalid {field}")
    return value


def _stored_units(value: int, *, minimum: int = 1) -> int:
    try:
        return _units(value, "stored amount", minimum=minimum)
    except ValueError as exc:
        raise LedgerUnavailable("Invalid operation ledger amount") from exc


@dataclass(frozen=True, slots=True)
class Operation:
    """All identifiers come from the trusted host. Bind the final outbound bytes.

    Deduplication is keyed by ``(caller, project, operation_id)``
    so cross-provider reroute/failover cannot double-bill the same logical operation,
    while ``request_hash`` enforces payload-digest conflict detection and
    ``effective_http_authority`` / ``request_target`` are recorded on the claim for
    verification and reconciliation.
    """

    operation_id: str
    caller: str
    project: str
    destination: str
    request_hash: str
    effective_http_authority: str = ""
    request_target: str = ""

    def __post_init__(self) -> None:
        for field in ("operation_id", "caller", "project", "destination"):
            _identifier(getattr(self, field), field)
        if type(self.request_hash) is not str or not re.fullmatch(
            "[0-9a-f]{64}", self.request_hash
        ):
            raise ValueError("Invalid request_hash")
        _endpoint_part(self.effective_http_authority, "effective_http_authority")
        _endpoint_part(self.request_target, "request_target")

    @property
    def _key(self) -> str:
        return hash_request(json.dumps([self.caller, self.project, self.operation_id]).encode())

    @property
    def _scope(self) -> str:
        return hash_request(json.dumps([self.caller, self.project]).encode())

    @property
    def _destination_key(self) -> str:
        return hash_request(self.destination.encode())


@dataclass(frozen=True, slots=True)
class Claim:
    dispatch: bool
    reference: str | None
    state: str
    effective_http_authority: str = ""
    request_target: str = ""


@dataclass(frozen=True, slots=True)
class ClaimRecord:
    """Read-only claim metadata for verification and provider reconciliation."""

    reference: str
    status: str
    reserved: int
    actual: int | None
    expires_at: float
    effective_http_authority: str
    request_target: str
    repeat_of: str | None


@dataclass(frozen=True, slots=True)
class Repeat:
    """The host must verify approval of this new operation and extra exposure."""

    operation: Operation
    reference: str
    reserved: int
    reserve: int
    ttl: int


@dataclass(frozen=True, slots=True)
class Balance:
    capacity: int
    reserved: int
    settled: int


def _safe_path(path: Path, *, provisioning: bool) -> None:
    if (
        not isinstance(path, Path)
        or not path.is_absolute()
        or not path.name
        or ".." in path.parts
        or "\0" in str(path)
        or any(is_link(p) for p in path.parents)
    ):
        raise LedgerUnavailable("Invalid operation ledger location")
    for suffix in ("", "-journal", "-shm", "-wal"):
        part = path.with_name(path.name + suffix)
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if provisioning:
            raise LedgerUnavailable("Operation ledger files already exist")
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_link(part):
            raise LedgerUnavailable("Indirect operation ledger")


def _stored_hex64(value: object, field: str) -> str:
    if type(value) is not str or not _HEX64.fullmatch(value):
        raise LedgerUnavailable(f"Corrupt operation ledger {field}")
    return value


def _stored_identifier(value: object, field: str) -> str:
    if type(value) is not str or not _ID.fullmatch(value):
        raise LedgerUnavailable(f"Corrupt operation ledger {field}")
    return value


def _stored_timestamp(value: object, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(float(value)) or not 0 <= value < 2**53:
        raise LedgerUnavailable(f"Corrupt operation ledger {field}")
    return float(value)


def _verify_and_balance(db: sqlite3.Connection, capacity: int) -> Balance:
    """Validate persisted schema, row integrity, FKs, and accounting invariants under lock.

    Fails closed with ``LedgerUnavailable`` on ANY malformed digest/key, broken
    parent reference, orphaned/missing consumed grant, duplicate active operation
    key, or invalid accounting amount — never silently authorizing dispatch on a
    corrupt store.
    """
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise LedgerUnavailable("Corrupt operation ledger foreign keys")

    rows = db.execute(
        "SELECT reference, operation_key, scope, destination_key, "
        "effective_http_authority, request_target, request_hash, "
        "status, reserved, expires_at, repeat_of, approval_key, evidence_key, actual "
        "FROM operations"
    ).fetchall()

    by_ref: dict[str, sqlite3.Row] = {}
    active_keys: set[str] = set()
    op_key_identity: dict[str, tuple[str, str]] = {}
    op_approval_keys: dict[str, tuple[str, str]] = {}
    reserved = settled = 0

    for row in rows:
        ref = _stored_identifier(row["reference"], "reference")
        op_key = _stored_hex64(row["operation_key"], "operation_key")
        scope = _stored_hex64(row["scope"], "scope")
        _stored_hex64(row["destination_key"], "destination_key")
        req_hash = _stored_hex64(row["request_hash"], "request_hash")
        prev_ident = op_key_identity.get(op_key)
        if prev_ident is None:
            op_key_identity[op_key] = (scope, req_hash)
        elif prev_ident != (scope, req_hash):
            raise LedgerUnavailable("Corrupt operation ledger inconsistent operation_key identity")
        for field in ("effective_http_authority", "request_target"):
            val = row[field]
            if type(val) is not str or len(val) > 2048 or any(ch in val for ch in "\r\n\0"):
                raise LedgerUnavailable(f"Corrupt operation ledger {field}")
        _stored_timestamp(row["expires_at"], "expires_at")
        held = _stored_units(row["reserved"])
        status = row["status"]
        actual = row["actual"]
        evidence_key = row["evidence_key"]
        repeat_of = row["repeat_of"]
        approval_key = row["approval_key"]

        if status == "uncertain":
            if actual is not None or evidence_key is not None:
                raise LedgerUnavailable("Corrupt uncertain operation row")
            reserved += held
        elif status == "settled":
            if actual is None or evidence_key is None:
                raise LedgerUnavailable("Corrupt settled operation row")
            _stored_hex64(evidence_key, "evidence_key")
            settled += _stored_units(actual, minimum=0)
        elif status == "unsent":
            if actual is not None or evidence_key is not None:
                raise LedgerUnavailable("Corrupt unsent operation row")
        else:
            raise LedgerUnavailable("Unknown operation status")

        if status != "unsent":
            if op_key in active_keys:
                raise LedgerUnavailable("Duplicate active operation key")
            active_keys.add(op_key)

        if (repeat_of is None) != (approval_key is None):
            raise LedgerUnavailable("Corrupt repeat approval link")
        if repeat_of is not None:
            _stored_identifier(repeat_of, "repeat_of")
            if repeat_of == ref:
                raise LedgerUnavailable("Self-referential repeat_of")
            ak = _stored_hex64(approval_key, "approval_key")
            op_approval_keys[ak] = (ref, scope)

        by_ref[ref] = row

    # Verify every repeat_of chain is acyclic and every ancestor exists with matching
    # scope + digest in O(N) time by memoizing validated ancestry.
    validated_refs: set[str] = set()
    for ref, row in by_ref.items():
        if ref in validated_refs:
            continue
        cur_ref = row["repeat_of"]
        if cur_ref is None:
            validated_refs.add(ref)
            continue
        chain: list[str] = [ref]
        chain_set: set[str] = {ref}
        while cur_ref is not None:
            if cur_ref in chain_set:
                raise LedgerUnavailable("Cyclic repeat_of chain in operation ledger")
            parent = by_ref.get(cur_ref)
            if parent is None:
                raise LedgerUnavailable("Missing parent operation for repeat_of")
            if parent["scope"] != row["scope"] or parent["request_hash"] != row["request_hash"]:
                raise LedgerUnavailable("Corrupt repeat_of parent mismatch")
            if cur_ref in validated_refs:
                break
            chain.append(cur_ref)
            chain_set.add(cur_ref)
            cur_ref = parent["repeat_of"]
        validated_refs.update(chain)

    # Verify strict bidirectional correspondence between consumed_grants and operations.approval_key.
    grant_rows = db.execute(
        "SELECT approval_key, reference, scope, consumed_at FROM consumed_grants"
    ).fetchall()
    grants_by_key: dict[str, tuple[str, str]] = {}
    for g in grant_rows:
        ak = _stored_hex64(g["approval_key"], "grant approval_key")
        g_ref = _stored_identifier(g["reference"], "grant reference")
        g_scope = _stored_hex64(g["scope"], "grant scope")
        _stored_timestamp(g["consumed_at"], "grant consumed_at")
        target = by_ref.get(g_ref)
        if (
            target is None
            or target["scope"] != g_scope
            or target["approval_key"] != ak
            or target["repeat_of"] is None
        ):
            raise LedgerUnavailable("Corrupt consumed_grants correspondence")
        grants_by_key[ak] = (g_ref, g_scope)

    if grants_by_key != op_approval_keys:
        raise LedgerUnavailable("Missing or mismatched consumed_grants entry")

    return Balance(capacity, reserved, settled)


def _match_payload(row: sqlite3.Row | None, operation: Operation) -> sqlite3.Row:
    """Verify caller/project scope and payload digest match (allows cross-provider dedupe)."""
    if not row:
        raise OperationConflict("Referenced operation not found")
    if row["scope"] != operation._scope or row["request_hash"] != operation.request_hash:
        raise OperationConflict("Operation payload digest mismatch")
    return row


def _match_exact(row: sqlite3.Row | None, operation: Operation) -> sqlite3.Row:
    """Verify caller/project, payload digest, and exact provider destination/endpoint match."""
    matched = _match_payload(row, operation)
    if matched["destination_key"] != operation._destination_key:
        raise OperationConflict("Operation destination mismatch")
    if (
        matched["effective_http_authority"] != operation.effective_http_authority
        or matched["request_target"] != operation.request_target
    ):
        raise OperationConflict("Operation endpoint mismatch")
    return matched


@dataclass(frozen=True, slots=True)
class OperationLedger:
    """One fixed accounting domain. Reopen with the original ledger ID."""

    path: Path
    ledger_id: str
    clock: Callable[[], float] = time.time
    approve_repeat: Callable[[Repeat], str | None] | None = None

    def __post_init__(self) -> None:
        _identifier(self.ledger_id, "ledger_id")
        if not callable(self.clock) or (
            self.approve_repeat is not None and not callable(self.approve_repeat)
        ):
            raise ValueError("Invalid operation authority")

    @classmethod
    def create(
        cls,
        path: Path,
        *,
        capacity: int,
        clock: Callable[[], float] = time.time,
        approve_repeat: Callable[[Repeat], str | None] | None = None,
    ) -> OperationLedger:
        """Provision exactly once in an existing, private host directory."""
        _units(capacity, "capacity")
        ledger = cls(path, "tpl_" + secrets.token_hex(16), clock, approve_repeat)
        with ledger._transaction(provision=capacity):
            pass
        return ledger

    @contextmanager
    def _transaction(
        self, *, provision: int | None = None
    ) -> Iterator[tuple[sqlite3.Connection, int]]:
        try:
            _safe_path(self.path, provisioning=provision is not None)
            if provision is not None:
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                os.close(os.open(self.path, flags, 0o600))
            # mode=rw refuses a missing store on restart. Never infer a fresh
            # budget from a missing, replaced or incompatible file.
            with closing(_private_connection(self.path, write=True)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("PRAGMA synchronous=FULL")
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if provision is not None:
                        for statement in _SCHEMA:
                            db.execute(statement)
                        db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
                        db.execute(
                            "INSERT INTO operation_domain VALUES (1,?,?)",
                            (self.ledger_id, provision),
                        )
                    schema = {
                        row[0]
                        for row in db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")
                    }
                    if db.execute("PRAGMA user_version").fetchone()[
                        0
                    ] != _SCHEMA_VERSION or schema != set(_SCHEMA):
                        raise LedgerUnavailable("Unsupported operation ledger")
                    domain = db.execute(
                        "SELECT ledger_id,capacity FROM operation_domain WHERE singleton=1"
                    ).fetchone()
                    if not domain or domain["ledger_id"] != self.ledger_id:
                        raise LedgerUnavailable("Operation ledger identity changed")
                    capacity = _stored_units(domain["capacity"])
                    if provision is None:
                        _verify_and_balance(db, capacity)
                    yield db, capacity
            return
        except (OSError, sqlite3.Error, ReservationUnavailable, UnicodeError):
            pass
        raise LedgerUnavailable("Operation ledger unavailable")

    def _now(self) -> float:
        try:
            now = self.clock()
            if type(now) in (float, int) and math.isfinite(now) and 0 <= now < 2**53:
                return now
        except Exception:
            pass
        raise LedgerUnavailable("Operation clock unavailable")

    def balance(self) -> Balance:
        with self._transaction() as (db, capacity):
            return _verify_and_balance(db, capacity)

    def get_claim(self, reference: str) -> ClaimRecord | None:
        """Read-only lookup of a claim by reference for verification/reconciliation."""
        _identifier(reference, "reference")
        with self._transaction() as (db, _):
            row = db.execute(
                "SELECT reference, status, reserved, actual, expires_at, "
                "effective_http_authority, request_target, repeat_of "
                "FROM operations WHERE reference=?",
                (reference,),
            ).fetchone()
            if not row:
                return None
            return ClaimRecord(
                reference=row["reference"],
                status=row["status"],
                reserved=_stored_units(row["reserved"]),
                actual=(None if row["actual"] is None else _stored_units(row["actual"], minimum=0)),
                expires_at=row["expires_at"],
                effective_http_authority=row["effective_http_authority"],
                request_target=row["request_target"],
                repeat_of=row["repeat_of"],
            )

    def claim(
        self, operation: Operation, *, reserve: int, ttl: int, repeat_of: str | None = None
    ) -> Claim:
        """Commit the entire reservation before allowing the one winning caller to send."""
        if type(operation) is not Operation:
            raise ValueError("Invalid operation")
        _units(reserve, "reserve")
        _units(ttl, "ttl")
        if repeat_of is not None:
            _identifier(repeat_of, "repeat_of")
        result = self._admit(operation, reserve, ttl, repeat_of, None)
        if isinstance(result, Claim):
            return result
        # Do not wait for a human or call host code while holding the writer.
        # Recheck the operation, authority's subject and capacity under lock.
        if self.approve_repeat is None:
            return Claim(False, result.reference, "approval_required")
        try:
            approval = self.approve_repeat(result)
            if approval is None:
                return Claim(False, result.reference, "approval_required")
            approval_key = hash_request(_identifier(approval, "approval_id").encode())
        except Exception:
            approval_key = None
        if approval_key is None:
            raise LedgerUnavailable("Repeat authority unavailable")
        decision = self._admit(operation, reserve, ttl, repeat_of, approval_key)
        if not isinstance(decision, Claim):
            raise LedgerUnavailable("Repeat authority unavailable")
        return decision

    def _admit(
        self, op: Operation, reserve: int, ttl: int, repeat_of: str | None, approval_key: str | None
    ) -> Claim | Repeat:
        now = self._now()
        expires_at = float(now + ttl)
        if not now < expires_at < 2**53:
            raise ValueError("Invalid ttl")
        with self._transaction() as (db, capacity):
            active = db.execute(
                "SELECT * FROM operations WHERE operation_key=? AND status!='unsent'",
                (op._key,),
            ).fetchone()
            if active:
                _match_payload(active, op)
                state = (
                    "settled"
                    if active["status"] == "settled"
                    else ("expired" if active["expires_at"] <= now else "held")
                )
                return Claim(
                    False,
                    active["reference"],
                    state,
                    effective_http_authority=active["effective_http_authority"],
                    request_target=active["request_target"],
                )
            prior_unsent = db.execute(
                "SELECT * FROM operations WHERE operation_key=? AND status='unsent' "
                "ORDER BY rowid DESC LIMIT 1",
                (op._key,),
            ).fetchone()
            if prior_unsent:
                # Reusing an operation_id with a different body still conflicts
                # even after a provable pre-send failure; historical unsent rows
                # remain immutable so repeat_of FKs and audit trails stay intact.
                _match_payload(prior_unsent, op)
            if repeat_of is None:
                similar = db.execute(
                    "SELECT reference, effective_http_authority, request_target "
                    "FROM operations WHERE scope=? AND request_hash=? "
                    "AND status='uncertain' ORDER BY rowid DESC LIMIT 1",
                    (op._scope, op.request_hash),
                ).fetchone()
                if similar:
                    return Claim(
                        False,
                        similar["reference"],
                        "ambiguous",
                        effective_http_authority=similar["effective_http_authority"],
                        request_target=similar["request_target"],
                    )
            else:
                previous = _match_payload(
                    db.execute(
                        "SELECT * FROM operations WHERE reference=?", (repeat_of,)
                    ).fetchone(),
                    op,
                )
                if previous["status"] == "settled":
                    raise OperationConflict("The referenced operation has settled")
                if previous["status"] == "unsent":
                    raise OperationConflict("The referenced operation was definitively unsent")
            totals = _verify_and_balance(db, capacity)
            if totals.reserved + totals.settled + reserve > capacity:
                return Claim(False, None, "capacity")
            if repeat_of is not None:
                if approval_key is None:
                    return Repeat(op, repeat_of, previous["reserved"], reserve, ttl)
                if db.execute(
                    "SELECT 1 FROM consumed_grants WHERE approval_key=?", (approval_key,)
                ).fetchone():
                    return Claim(False, repeat_of, "approval_required")
            reference = "tpo_" + secrets.token_hex(16)
            inserted = db.execute(
                "INSERT INTO operations (reference,operation_key,scope,destination_key,"
                "effective_http_authority,request_target,request_hash,"
                "status,reserved,expires_at,repeat_of,approval_key) "
                "VALUES (?,?,?,?,?,?,?,'uncertain',?,?,?,?)",
                (
                    reference,
                    op._key,
                    op._scope,
                    op._destination_key,
                    op.effective_http_authority,
                    op.request_target,
                    op.request_hash,
                    reserve,
                    expires_at,
                    repeat_of,
                    approval_key,
                ),
            )
            if inserted.rowcount != 1:
                raise LedgerUnavailable("Dispatch claim unavailable")
            if approval_key is not None:
                grant_row = db.execute(
                    "INSERT INTO consumed_grants (approval_key, reference, scope, consumed_at) "
                    "VALUES (?,?,?,?)",
                    (approval_key, reference, op._scope, now),
                )
                if grant_row.rowcount != 1:
                    raise LedgerUnavailable("Grant consumption unavailable")
            return Claim(
                True,
                reference,
                "claimed",
                effective_http_authority=op.effective_http_authority,
                request_target=op.request_target,
            )

    def mark_unsent(self, operation: Operation, *, reference: str) -> bool:
        """Transition a provable pre-send failure to definitively unsent and release its reservation.

        Only call when the transport proves zero request bytes left the proxy
        (DNS failure, TCP connect refused, or local TLS handshake failure with
        TLS 0-RTT disabled). Any post-send or ambiguous error must remain uncertain.
        """
        if type(operation) is not Operation:
            raise ValueError("Invalid operation")
        _identifier(reference, "reference")
        with self._transaction() as (db, _):
            row = _match_exact(
                db.execute("SELECT * FROM operations WHERE reference=?", (reference,)).fetchone(),
                operation,
            )
            if row["operation_key"] != operation._key:
                raise OperationConflict("Operation reference mismatch")
            if row["status"] == "unsent":
                return False
            if row["status"] == "settled":
                raise OperationConflict("Cannot mark a settled operation as unsent")
            updated = db.execute(
                "UPDATE operations SET status='unsent' WHERE reference=? AND status='uncertain'",
                (reference,),
            )
            if updated.rowcount != 1:
                raise LedgerUnavailable("Pre-send release unavailable")
            return True

    def reconcile(
        self, operation: Operation, *, reference: str, evidence_id: str, actual: int
    ) -> bool:
        """Trusted host only. Record verified usage or explicit proof of no charge."""
        if type(operation) is not Operation:
            raise ValueError("Invalid operation")
        _identifier(reference, "reference")
        evidence_key = hash_request(_identifier(evidence_id, "evidence_id").encode())
        _units(actual, "actual", minimum=0)
        with self._transaction() as (db, _):
            row = _match_exact(
                db.execute("SELECT * FROM operations WHERE reference=?", (reference,)).fetchone(),
                operation,
            )
            if row["operation_key"] != operation._key:
                raise OperationConflict("Operation reference mismatch")
            if row["status"] == "unsent":
                raise OperationConflict("Cannot reconcile a definitively unsent operation")
            if row["status"] == "settled":
                if row["actual"] == actual and row["evidence_key"] == evidence_key:
                    return False
                raise OperationConflict("Conflicting settlement")
            if db.execute(
                "SELECT 1 FROM operations WHERE evidence_key=?", (evidence_key,)
            ).fetchone():
                raise OperationConflict("Evidence already recorded")
            updated = db.execute(
                "UPDATE operations SET status='settled', actual=?, evidence_key=? "
                "WHERE reference=? AND status='uncertain' AND actual IS NULL",
                (actual, evidence_key, reference),
            )
            if updated.rowcount != 1:
                raise LedgerUnavailable("Settlement unavailable")
            return True
