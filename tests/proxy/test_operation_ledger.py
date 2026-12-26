# SPDX-License-Identifier: Apache-2.0
"""Synthetic host exercises of the opt-in operation store. No network calls."""

import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from tokenpak.proxy import _operation_ledger as store
from tokenpak.proxy import execution_ledger
from tokenpak.proxy._operation_ledger import (
    Balance,
    Claim,
    LedgerUnavailable,
    Operation,
    OperationConflict,
    OperationLedger,
    Repeat,
)


def operation(number=0):
    return Operation(
        f"operation-{number}",
        "synthetic-caller",
        "synthetic-project",
        "synthetic-destination",
        execution_ledger.hash_request(f"private-payload-{number}".encode()),
    )


@pytest.fixture
def ledger(tmp_path):
    return OperationLedger.create(tmp_path / "dispatch.sqlite", capacity=100, clock=lambda: 50)


def race(call):
    start = threading.Barrier(8, timeout=10)

    def invoke(i):
        start.wait()
        return call(i)

    with ThreadPoolExecutor(max_workers=start.parties) as pool:
        return list(pool.map(invoke, range(start.parties)))


def test_racing_reopened_hosts_get_one_dispatch_and_settle_once(ledger):
    op = operation()
    hosts = [OperationLedger(ledger.path, ledger.ledger_id, clock=ledger.clock) for _ in range(8)]
    claims = race(lambda i: hosts[i].claim(op, reserve=75, ttl=30))
    reference = claims[0].reference
    assert reference and reference != op.operation_id
    assert claims.count(Claim(True, reference, "claimed")) == 1
    assert claims.count(Claim(False, reference, "held")) == 7
    assert ledger.balance() == Balance(100, 75, 0)
    results = race(
        lambda i: hosts[i].reconcile(op, reference=reference, evidence_id="report-1", actual=14)
    )
    assert results.count(True) == 1
    assert results.count(False) == 7
    assert ledger.balance() == Balance(100, 0, 14)
    assert ledger.claim(op, reserve=3, ttl=40) == Claim(False, reference, "settled")


def test_capacity_and_claim_are_one_transaction(ledger):
    claims = race(lambda i: ledger.claim(operation(i), reserve=51, ttl=10))
    assert sum(c.dispatch for c in claims) == 1
    assert claims.count(Claim(False, None, "capacity")) == 7
    assert ledger.balance() == Balance(100, 51, 0)
    winner = next(i for i, c in enumerate(claims) if c.dispatch)
    assert ledger.reconcile(
        operation(winner), reference=claims[winner].reference, evidence_id="unbilled", actual=0
    )
    assert ledger.claim(operation((winner + 1) % 8), reserve=100, ttl=7).dispatch


def test_ambiguous_race_never_coalesces_ids_or_auto_replays(ledger):
    claims = race(
        lambda i: ledger.claim(replace(operation(), operation_id=f"op{i}"), reserve=30, ttl=1)
    )
    assert sum(c.dispatch for c in claims) == 1
    assert claims.count(Claim(False, claims[0].reference, "ambiguous")) == 7
    assert ledger.balance() == Balance(100, 30, 0)


def test_crash_after_arrival_preserves_reference_and_spend_across_expiry(ledger, monkeypatch):
    # Exit with no cleanup, no provider result and no opportunity to mark a row as sent.
    script = """
import os, sys
from pathlib import Path
from tokenpak.proxy._operation_ledger import Operation, OperationLedger
path, ledger_id, *binding = sys.argv[1:]
claim = OperationLedger(Path(path), ledger_id, clock=lambda: 50).claim(
    Operation(*binding), reserve=90, ttl=5
)
if claim.dispatch:
    with Path(path + '.arrivals').open('a', encoding='ascii') as f:
        print(claim.reference, file=f)
os._exit(77)
"""
    op = operation()
    args = [
        sys.executable,
        "-B",
        "-c",
        script,
        str(ledger.path),
        ledger.ledger_id,
        op.operation_id,
        op.caller,
        op.project,
        op.destination,
        op.request_hash,
    ]
    for _ in range(2):
        assert subprocess.run(args, timeout=25).returncode == 77
    (reference,) = Path(str(ledger.path) + ".arrivals").read_text().splitlines()
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(ledger.path.parent / "legacy.db"))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "1")
    execution_ledger.begin_plan(op.operation_id, request_hash=op.request_hash)
    assert execution_ledger.recover_orphaned_plans(retention_seconds=0)
    later = OperationLedger(ledger.path, ledger.ledger_id, clock=lambda: 55)
    assert later.claim(op, reserve=1, ttl=10) == Claim(False, reference, "expired")
    assert later.claim(operation(1), reserve=11, ttl=5) == Claim(False, None, "capacity")
    identical = replace(op, operation_id="new")
    assert later.claim(identical, reserve=1, ttl=5) == Claim(False, reference, "ambiguous")
    assert later.balance() == Balance(100, 90, 0)
    assert later.reconcile(op, reference=reference, evidence_id="report-2", actual=2)
    assert later.claim(op, reserve=1, ttl=10) == Claim(False, reference, "settled")
    assert later.claim(identical, reserve=98, ttl=5).dispatch


def test_partial_stream_with_retry_hint_never_releases_the_claim(ledger):
    arrivals = []

    def partial_stream(ref):
        arrivals.append(ref)
        yield b"prefix"
        raise TimeoutError("Retry-After: 0")

    for _ in range(3):
        decision = ledger.claim(operation(), reserve=40, ttl=1)
        if decision.dispatch:
            stream = partial_stream(decision.reference)
            assert next(stream) == b"prefix"
            with pytest.raises(TimeoutError):
                next(stream)
    assert arrivals == [decision.reference]
    assert ledger.balance() == Balance(100, 40, 0)


def test_mismatched_payload_fails_closed_and_cross_provider_same_op_dedupes(ledger):
    op = operation()
    ref = ledger.claim(op, reserve=20, ttl=1).reference

    # Mutated payload digest on same (caller, project, operation_id) -> explicit conflict
    mutated = replace(op, request_hash="f" * 64)
    with pytest.raises(OperationConflict):
        ledger.claim(mutated, reserve=5, ttl=1)
    with pytest.raises(OperationConflict):
        ledger.reconcile(mutated, reference=ref, evidence_id="evidence-id", actual=1)
    with pytest.raises(OperationConflict):
        ledger.claim(replace(mutated, operation_id="new"), reserve=5, ttl=1, repeat_of=ref)

    # Cross-provider failover (different destination, same caller/project/operation_id/body) -> deduped!
    failover = replace(op, destination="failover-provider")
    blocked = ledger.claim(failover, reserve=5, ttl=1)
    assert blocked == Claim(False, ref, "held")
    # Reconcile requires exact destination match for provider evidence
    with pytest.raises(OperationConflict):
        ledger.reconcile(failover, reference=ref, evidence_id="evidence-id", actual=1)
    # New operation_id with same body on failover provider in same (caller, project) -> ambiguous
    assert ledger.claim(replace(failover, operation_id="new-failover"), reserve=5, ttl=1) == Claim(
        False, ref, "ambiguous"
    )

    # Different caller or project gets isolated operation_id namespace, but cannot reconcile/repeat ref
    for field in ("caller", "project"):
        other_tenant = replace(op, **{field: "other-" + field})
        with pytest.raises(OperationConflict):
            ledger.reconcile(other_tenant, reference=ref, evidence_id="evidence-id", actual=1)
        with pytest.raises(OperationConflict):
            ledger.claim(
                replace(other_tenant, operation_id="new-" + field),
                reserve=5,
                ttl=1,
                repeat_of=ref,
            )
        assert ledger.claim(other_tenant, reserve=5, ttl=1).dispatch
    assert ledger.balance() == Balance(100, 30, 0)


def test_fresh_attempt_needs_specific_authority_and_separate_budget(ledger):
    first = operation()
    second = replace(first, operation_id="new-operation")
    original = ledger.claim(first, reserve=60, ttl=1).reference
    assert ledger.claim(second, reserve=8, ttl=1, repeat_of=original) == Claim(
        False, original, "approval_required"
    )
    proposals = []

    def approve(proposal):
        proposals.append(proposal)
        return "unique-grant"

    authorized = replace(ledger, clock=lambda: 99, approve_repeat=approve)
    assert authorized.claim(first, reserve=40, ttl=2, repeat_of=original) == Claim(
        False, original, "expired"
    )
    assert authorized.claim(second, reserve=41, ttl=2, repeat_of=original) == Claim(
        False, None, "capacity"
    )
    assert not proposals
    fresh = authorized.claim(second, reserve=35, ttl=2, repeat_of=original)
    assert proposals == [Repeat(second, original, 60, 35, 2)]
    assert fresh.dispatch and fresh.reference != original
    assert ledger.balance() == Balance(100, 95, 0)
    assert authorized.claim(second, reserve=35, ttl=2, repeat_of=original) == Claim(
        False, fresh.reference, "held"
    )
    assert len(proposals) == 1
    assert authorized.reconcile(
        second, reference=fresh.reference, evidence_id="receipt-1", actual=13
    )
    assert ledger.balance() == Balance(100, 60, 13)
    restored = OperationLedger(ledger.path, ledger.ledger_id, approve_repeat=approve)
    third = replace(first, operation_id="other")
    assert restored.claim(third, reserve=2, ttl=1, repeat_of=original) == Claim(
        False, original, "approval_required"
    )
    assert restored.balance() == Balance(100, 60, 13)
    assert restored.reconcile(first, reference=original, evidence_id="receipt-2", actual=62)
    with pytest.raises(OperationConflict):
        restored.claim(third, reserve=2, ttl=1, repeat_of=original)


def test_racing_fresh_attempts_cannot_spend_an_approval_twice(ledger):
    reference = ledger.claim(operation(), reserve=5, ttl=1).reference
    approved = replace(ledger, approve_repeat=lambda _: "one-grant")

    def claim(i):
        op = replace(operation(), operation_id=f"new{i}")
        return approved.claim(op, reserve=5, ttl=1, repeat_of=reference)

    results = race(claim)
    assert sum(c.dispatch for c in results) == 1
    assert results.count(Claim(False, reference, "approval_required")) == 7
    assert ledger.balance() == Balance(100, 10, 0)


@pytest.mark.parametrize("action", ["use_capacity", "settle"])
def test_approval_cannot_race_capacity_or_settlement(ledger, action):
    original = ledger.claim(operation(), reserve=10, ttl=2).reference
    new = replace(operation(), operation_id="next")

    def decide(_):
        if action == "use_capacity":
            assert ledger.claim(operation(1), reserve=90, ttl=2).dispatch
        else:
            assert ledger.reconcile(operation(), reference=original, evidence_id="answer", actual=2)
        return "new-grant"

    approved = replace(ledger, approve_repeat=decide)
    if action == "use_capacity":
        assert approved.claim(new, reserve=1, ttl=2, repeat_of=original) == Claim(
            False, None, "capacity"
        )
        assert ledger.balance() == Balance(100, 100, 0)
    else:
        with pytest.raises(OperationConflict):
            approved.claim(new, reserve=1, ttl=2, repeat_of=original)
        assert ledger.balance() == Balance(100, 0, 2)


def test_evidence_is_bound_unique_and_exact_even_if_charges_exceed_estimates(ledger):
    refs = [ledger.claim(operation(i), reserve=40, ttl=1).reference for i in range(2)]

    def settle(i=0, ref=refs[0], evidence="event-a", actual=2**63 - 1):
        return ledger.reconcile(operation(i), reference=ref, evidence_id=evidence, actual=actual)

    with pytest.raises(OperationConflict):
        settle(ref=refs[1])
    with pytest.raises(OperationConflict):
        settle(i=2)
    assert settle()
    assert not settle()
    with pytest.raises(OperationConflict):
        settle(evidence="other")
    with pytest.raises(OperationConflict):
        settle(actual=0)
    with pytest.raises(OperationConflict):
        settle(1, refs[1])
    assert settle(1, refs[1], "event-b")
    assert ledger.balance() == Balance(100, 0, 2**64 - 2)
    assert ledger.claim(operation(2), reserve=1, ttl=2) == Claim(False, None, "capacity")


def test_storage_omits_user_identifiers_grants_evidence_and_payloads(ledger):
    op = operation()
    first = ledger.claim(op, reserve=20, ttl=5)
    new = replace(op, operation_id="second-operation")
    approved = replace(ledger, approve_repeat=lambda _: "synthetic-approval-code")
    fresh = approved.claim(new, reserve=30, ttl=1, repeat_of=first.reference)
    assert approved.reconcile(
        new, reference=fresh.reference, evidence_id="provider-report", actual=28
    )
    markers = (
        op.operation_id,
        op.caller,
        op.project,
        op.destination,
        new.operation_id,
        "private-payload-0",
        "synthetic-approval-code",
        "provider-report",
    )
    for file in ledger.path.parent.glob(ledger.path.name + "*"):
        raw = file.read_bytes()
        assert not any(marker.encode() in raw for marker in markers)


def test_lost_replaced_damaged_and_legacy_stores_never_open_new_capacity(ledger):
    ref = ledger.claim(operation(), reserve=50, ttl=1).reference
    with pytest.raises(LedgerUnavailable):
        OperationLedger.create(ledger.path, capacity=500)
    with pytest.raises(LedgerUnavailable):
        replace(ledger, ledger_id="wrong-domain").balance()
    assert ledger.claim(operation(), reserve=1, ttl=2).reference == ref
    ledger.path.rename(ledger.path.parent / "original")
    with pytest.raises(LedgerUnavailable):
        ledger.claim(operation(), reserve=50, ttl=1)
    assert not ledger.path.exists()
    other = OperationLedger.create(ledger.path, capacity=500)
    with pytest.raises(LedgerUnavailable):
        ledger.claim(operation(), reserve=1, ttl=1)
    assert other.balance() == Balance(500, 0, 0)
    ledger.path.write_bytes(b"damaged")
    with pytest.raises(LedgerUnavailable):
        other.claim(operation(), reserve=1, ttl=1)
    assert ledger.path.read_bytes() == b"damaged"
    with pytest.raises(LedgerUnavailable):
        OperationLedger.create(ledger.path.parent / "absent" / "ledger.db", capacity=2)
    with pytest.raises(LedgerUnavailable):
        OperationLedger.create(Path("relative.db"), capacity=2)


@pytest.mark.parametrize(
    "mutation",
    [
        "PRAGMA user_version=99",
        "DROP INDEX unresolved_requests",
        "CREATE TRIGGER ignored BEFORE INSERT ON operations BEGIN SELECT RAISE(IGNORE); END",
        "CREATE TRIGGER erased AFTER INSERT ON operations BEGIN DELETE FROM operations; END",
    ],
)
def test_changed_schema_cannot_return_a_new_permit(ledger, mutation):
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute(mutation)
    with pytest.raises(LedgerUnavailable):
        ledger.claim(operation(), reserve=20, ttl=1)


def test_no_admission_on_writer_contention(ledger):
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(LedgerUnavailable):
            ledger.claim(operation(), reserve=5, ttl=1)
    assert ledger.balance() == Balance(100, 0, 0)


@pytest.mark.parametrize("suffix", ["", "-journal", "-wal", "-shm"])
def test_hardlinked_stores_and_sidecars_are_refused(ledger, suffix):
    part = ledger.path.with_name(ledger.path.name + suffix)
    if suffix:
        part.write_bytes(b"unrelated")
    before = part.read_bytes()
    (ledger.path.parent / "elsewhere").hardlink_to(part)
    with pytest.raises(LedgerUnavailable):
        ledger.claim(operation(), reserve=5, ttl=1)
    assert part.read_bytes() == before


def test_indirect_store_and_dangling_link(ledger):
    alias = ledger.path.parent / "alias"
    try:
        alias.symlink_to(ledger.path)
    except OSError as exc:
        pytest.skip(f"symbolic links unavailable ({exc.errno})")
    with pytest.raises(LedgerUnavailable):
        replace(ledger, path=alias).claim(operation(), reserve=5, ttl=1)
    ledger.path.rename(ledger.path.parent / "original")
    with pytest.raises(LedgerUnavailable):
        OperationLedger.create(alias, capacity=10)
    assert not ledger.path.exists()


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("settlement", [False, True])
def test_storage_failure_on_either_side_of_commit_never_returns_success(
    ledger,
    monkeypatch,
    committed,
    settlement,
):
    op = operation()
    if settlement:
        ref = ledger.claim(op, reserve=30, ttl=2).reference

    class Fault(sqlite3.Connection):
        def __exit__(self, *exc):
            if committed:
                super().__exit__(*exc)
            raise sqlite3.OperationalError("synthetic full disk marker")

    def broken(path, *, write):
        db = sqlite3.connect(path, isolation_level=None, factory=Fault)
        db.row_factory = sqlite3.Row
        return db

    with monkeypatch.context() as patch:
        patch.setattr(store, "_private_connection", broken)
        with pytest.raises(LedgerUnavailable) as failure:
            if settlement:
                ledger.reconcile(op, reference=ref, evidence_id="event", actual=2)
            else:
                ledger.claim(op, reserve=30, ttl=2)
    assert failure.value.__context__ is None
    if settlement:
        assert ledger.balance() == (Balance(100, 0, 2) if committed else Balance(100, 30, 0))
        assert ledger.reconcile(op, reference=ref, evidence_id="event", actual=2) is not committed
        assert not ledger.claim(op, reserve=30, ttl=2).dispatch
    else:
        assert ledger.balance() == Balance(100, 30 if committed else 0, 0)
        assert ledger.claim(op, reserve=30, ttl=2).dispatch is not committed


_MALFORMED = (
    None,
    True,
    False,
    [],
    {},
    object(),
    float("nan"),
    float("inf"),
    10**400,
    "",
    "\ud800",
)


@pytest.mark.parametrize(
    "field", ["operation_id", "caller", "project", "destination", "request_hash"]
)
def test_opaque_binding_inputs_are_strict(field):
    fields = asdict(operation())
    with pytest.raises(TypeError, match=field):
        Operation(**{k: v for k, v in fields.items() if k != field})
    for invalid in (*_MALFORMED, 1, ".leading", "a" * 129, "trailing ", "a/b", "a\n"):
        with pytest.raises(ValueError, match=field):
            Operation(**{**fields, field: invalid})
    with pytest.raises(ValueError, match="request_hash"):
        replace(operation(), request_hash="A" * 64)


def test_reference_and_evidence_identifiers_fail_closed(ledger):
    op = operation()
    ref = ledger.claim(op, reserve=10, ttl=1).reference
    for invalid in (*_MALFORMED, 1, "../../invalid"):
        for field in ("reference", "evidence_id"):
            inputs = {"reference": ref, "evidence_id": "receipt", field: invalid}
            with pytest.raises(ValueError, match=field):
                ledger.reconcile(op, actual=0, **inputs)
        with pytest.raises(ValueError, match="ledger_id"):
            replace(ledger, ledger_id=invalid)
        if invalid is not None:
            with pytest.raises(ValueError, match="repeat_of"):
                ledger.claim(operation(1), reserve=2, ttl=1, repeat_of=invalid)
    assert ledger.balance() == Balance(100, 10, 0)


def test_bad_accounting_inputs_are_never_rounded_or_admitted(ledger):
    ref = ledger.claim(operation(), reserve=10, ttl=3).reference
    for invalid in (*_MALFORMED, -1, 0, 0.5, 2**63, "1"):
        with pytest.raises(ValueError, match="capacity"):
            OperationLedger.create(ledger.path, capacity=invalid)
        with pytest.raises(ValueError, match="reserve"):
            ledger.claim(operation(1), reserve=invalid, ttl=1)
        with pytest.raises(ValueError, match="ttl"):
            ledger.claim(operation(1), reserve=1, ttl=invalid)
        if type(invalid) is not int or invalid != 0:
            with pytest.raises(ValueError, match="actual"):
                ledger.reconcile(operation(), reference=ref, evidence_id="receipt", actual=invalid)
    with pytest.raises(ValueError, match="ttl"):
        ledger.claim(operation(1), reserve=1, ttl=2**53)
    assert ledger.balance() == Balance(100, 10, 0)


def test_bad_clocks_and_authorities_cannot_release_spend_or_expose_exceptions(ledger):
    ref = ledger.claim(operation(), reserve=60, ttl=3).reference
    new = replace(operation(), operation_id="again")
    for invalid in (*_MALFORMED, -1, "invalid!"):
        with pytest.raises(LedgerUnavailable, match="clock"):
            replace(ledger, clock=lambda value=invalid: value).claim(new, reserve=1, ttl=2)
        host = replace(ledger, approve_repeat=lambda _, value=invalid: value)
        if invalid is None:
            assert host.claim(new, reserve=5, ttl=2, repeat_of=ref) == Claim(
                False, ref, "approval_required"
            )
        else:
            with pytest.raises(LedgerUnavailable, match="authority"):
                host.claim(new, reserve=5, ttl=2, repeat_of=ref)

    def failed(*_):
        raise OSError("private-detail")

    for broken in (replace(ledger, clock=failed), replace(ledger, approve_repeat=failed)):
        with pytest.raises(LedgerUnavailable) as failure:
            broken.claim(new, reserve=1, ttl=1, repeat_of=ref)
        assert failure.value.__context__ is None
        assert "private-detail" not in str(failure.value)
    assert ledger.balance() == Balance(100, 60, 0)


def test_interruption_of_approval_creates_no_dispatch(ledger):
    ref = ledger.claim(operation(), reserve=25, ttl=1).reference
    new = replace(operation(), operation_id="approved-repeat")

    def stop(_):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        replace(ledger, approve_repeat=stop).claim(new, reserve=5, ttl=4, repeat_of=ref)
    assert ledger.balance() == Balance(100, 25, 0)
    assert ledger.claim(new, reserve=2, ttl=1) == Claim(False, ref, "ambiguous")


@pytest.mark.parametrize("suffix", ["-journal", "-shm", "-wal"])
def test_provisioning_does_not_open_orphaned_sqlite_state(tmp_path, suffix):
    sidecar = tmp_path / ("ledger.db" + suffix)
    sidecar.write_bytes(b"prior store")
    with pytest.raises(LedgerUnavailable):
        OperationLedger.create(tmp_path / "ledger.db", capacity=20)
    assert sidecar.read_bytes() == b"prior store"
    assert not (tmp_path / "ledger.db").exists()


def test_reservation_not_reused_by_non_operation_objects(ledger):
    for bad in _MALFORMED:
        with pytest.raises(ValueError, match="operation"):
            ledger.claim(bad, reserve=1, ttl=1)
        with pytest.raises(ValueError, match="operation"):
            ledger.reconcile(bad, reference="ref", evidence_id="report", actual=1)
    assert ledger.balance() == Balance(100, 0, 0)


def test_mark_unsent_releases_reservation_and_allows_policy_checked_retry(ledger):
    op = Operation(
        "op-presend",
        "alice",
        "proj",
        "dest-a",
        execution_ledger.hash_request(b'{"prompt":"hello"}'),
        effective_http_authority="api.anthropic.com",
        request_target="/v1/messages",
    )
    first = ledger.claim(op, reserve=60, ttl=30)
    assert first.dispatch
    assert first.effective_http_authority == "api.anthropic.com"
    assert first.request_target == "/v1/messages"
    assert ledger.balance() == Balance(100, 60, 0)

    rec = ledger.get_claim(first.reference)
    assert rec is not None
    assert rec.status == "uncertain"
    assert rec.effective_http_authority == "api.anthropic.com"
    assert rec.request_target == "/v1/messages"

    assert ledger.mark_unsent(op, reference=first.reference) is True
    assert ledger.mark_unsent(op, reference=first.reference) is False
    assert ledger.balance() == Balance(100, 0, 0)
    assert ledger.get_claim(first.reference).status == "unsent"

    # Mutated payload on same operation_id still conflicts even after unsent!
    with pytest.raises(OperationConflict):
        ledger.claim(replace(op, request_hash="a" * 64), reserve=20, ttl=30)

    # Normal policy-checked retry on same operation_id succeeds with fresh reference and new capacity check
    assert ledger.claim(op, reserve=101, ttl=30) == Claim(False, None, "capacity")
    for other in (
        {"destination": "dest-b"},
        {"effective_http_authority": "api.openai.com"},
        {"request_target": "/v1/responses"},
    ):
        with pytest.raises(OperationConflict):
            ledger.claim(replace(op, **other), reserve=40, ttl=30)
    second = ledger.claim(op, reserve=40, ttl=30)
    assert second.dispatch and second.reference != first.reference
    assert second.effective_http_authority == "api.anthropic.com"
    assert second.request_target == "/v1/messages"
    assert ledger.balance() == Balance(100, 40, 0)
    # Historical unsent reference remains intact for audit/reconciliation!
    assert ledger.get_claim(first.reference).status == "unsent"


def test_consumed_grant_never_forgotten_after_unsent_reclaim_and_restart(ledger):
    """grant G1 stays permanently consumed in consumed_grants even after pre-send retry with G2."""
    digest = execution_ledger.hash_request(b'{"prompt":"repeat-grant-test"}')
    op_a = Operation("op-a", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    first = ledger.claim(op_a, reserve=20, ttl=60)
    assert first.dispatch

    # Approved repeat consumes G1, then fails pre-send (unsent)
    op_r1 = Operation("op-r1", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    rep1 = replace(ledger, approve_repeat=lambda _: "grant-G1").claim(
        op_r1, reserve=20, ttl=60, repeat_of=first.reference
    )
    assert rep1.dispatch
    assert ledger.mark_unsent(op_r1, reference=rep1.reference) is True

    # Retrying op-r1 with G2 succeeds, creating a fresh immutable attempt row
    rep2 = replace(ledger, approve_repeat=lambda _: "grant-G2").claim(
        op_r1, reserve=20, ttl=60, repeat_of=first.reference
    )
    assert rep2.dispatch and rep2.reference != rep1.reference

    # Reopen ledger (simulating restart) and attempt to reuse G1 on a new repeat -> MUST be rejected!
    reopened = OperationLedger(
        ledger.path, ledger_id=ledger.ledger_id, approve_repeat=lambda _: "grant-G1"
    )
    op_r3 = Operation("op-r3", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    denied = reopened.claim(op_r3, reserve=20, ttl=60, repeat_of=first.reference)
    assert denied == Claim(False, first.reference, "approval_required")


def test_referenced_unsent_operation_remains_retryable_without_fk_failure(ledger):
    """repeat B referencing A1 does not block retrying A after A1 is proven unsent."""
    digest = execution_ledger.hash_request(b'{"prompt":"fk-retry-test"}')
    op_a = Operation("op-fk-a", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    op_b = Operation("op-fk-b", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")

    # 1. A receives dispatch claim ref_A1
    claim_a1 = ledger.claim(op_a, reserve=30, ttl=60)
    assert claim_a1.dispatch

    # 2. Approved repeat B references ref_A1 while A1 is still uncertain
    claim_b = replace(ledger, approve_repeat=lambda _: "grant-fk-1").claim(
        op_b, reserve=30, ttl=60, repeat_of=claim_a1.reference
    )
    assert claim_b.dispatch

    # 3. A1 is subsequently proven unsent; B settles (or becomes unsent)
    assert ledger.mark_unsent(op_a, reference=claim_a1.reference) is True
    assert (
        ledger.reconcile(op_b, reference=claim_b.reference, evidence_id="ev-b-1", actual=10) is True
    )
    assert ledger.balance() == Balance(100, 0, 10)

    # 4. Retrying A succeeds cleanly without violating B's repeat_of FK!
    claim_a2 = ledger.claim(op_a, reserve=30, ttl=60)
    assert claim_a2.dispatch and claim_a2.reference != claim_a1.reference
    assert ledger.balance() == Balance(100, 30, 10)

    # Historical references and FK relationships remain intact
    rec_a1 = ledger.get_claim(claim_a1.reference)
    rec_b = ledger.get_claim(claim_b.reference)
    assert rec_a1 is not None and rec_a1.status == "unsent"
    assert rec_b is not None and rec_b.repeat_of == claim_a1.reference and rec_b.status == "settled"


def test_r4_b2_corrupt_persisted_states_fail_closed_before_dispatch(tmp_path):
    """Malformed request_hash, empty operation_key, and broken repeat_of
    parent FK must all raise LedgerUnavailable under the writer lock instead of
    returning dispatch=True."""
    digest = execution_ledger.hash_request(b'{"prompt":"integrity-check"}')

    # Case 1: Malformed unresolved request_hash -> identical payload under new ID MUST fail closed
    p1 = tmp_path / "corrupt-hash.db"
    l1 = OperationLedger.create(p1, capacity=100)
    op1 = Operation("op-1", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    c1 = l1.claim(op1, reserve=20, ttl=60)
    assert c1.dispatch
    with sqlite3.connect(p1) as conn:
        conn.execute(
            "UPDATE operations SET request_hash='not-a-hex-digest' WHERE reference=?",
            (c1.reference,),
        )
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l1.claim(replace(op1, operation_id="op-2"), reserve=20, ttl=60)

    # Case 2: Empty stored operation_key -> same operation_id with changed payload MUST fail closed
    p2 = tmp_path / "corrupt-key.db"
    l2 = OperationLedger.create(p2, capacity=100)
    op2 = Operation("op-1", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    c2 = l2.claim(op2, reserve=20, ttl=60)
    assert c2.dispatch
    with sqlite3.connect(p2) as conn:
        conn.execute("UPDATE operations SET operation_key='' WHERE reference=?", (c2.reference,))
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l2.claim(replace(op2, request_hash="b" * 64), reserve=20, ttl=60)

    # Case 3: Missing parent of an approved repeat (broken FK) -> MUST fail closed (never drop reserved exposure)
    p3 = tmp_path / "corrupt-fk.db"
    l3 = OperationLedger.create(p3, capacity=100, approve_repeat=lambda _: "grant-fk-r4")
    op3a = Operation("op-parent", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    op3b = Operation("op-child", "alice", "proj", "dest-a", digest, "a.invalid", "/v1/messages")
    parent = l3.claim(op3a, reserve=60, ttl=60)
    assert parent.dispatch
    child = l3.claim(op3b, reserve=30, ttl=60, repeat_of=parent.reference)
    assert child.dispatch
    assert l3.balance() == Balance(100, 90, 0)
    with sqlite3.connect(p3) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("DELETE FROM operations WHERE reference=?", (parent.reference,))
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l3.claim(
            Operation("op-extra", "alice", "proj", "dest-a", "c" * 64, "a.invalid", "/v1/messages"),
            reserve=70,
            ttl=60,
        )


def test_r5_b2_b3_operation_key_consistency_bidirectional_grants_and_repeat_cycle_fail_closed(
    tmp_path,
):
    """Altered history refuses the claim.

    - B2: tampering a retry row's request_hash to contradict an unsent historical row
      sharing the same operation_key MUST raise LedgerUnavailable.
    - B3a: a consumed_grants row pointing to an operation whose repeat_of/approval_key
      were cleared MUST raise LedgerUnavailable.
    - B3b: a cyclic repeat_of chain (op1 -> op2 -> op1) MUST raise LedgerUnavailable."""
    digest1 = execution_ledger.hash_request(b'{"prompt":"r5-b2-original"}')
    digest2 = execution_ledger.hash_request(b'{"prompt":"r5-b2-tampered"}')

    # B2: 4-step reproduction — claim -> mark_unsent -> retry -> tamper retry request_hash -> next claim fails closed
    p_b2 = tmp_path / "r5-b2.db"
    l_b2 = OperationLedger.create(p_b2, capacity=100)
    op = Operation("op-same", "alice", "proj", "dest-a", digest1, "a.invalid", "/v1/messages")
    c1 = l_b2.claim(op, reserve=20, ttl=60)
    assert c1.dispatch
    assert l_b2.mark_unsent(op, reference=c1.reference) is True
    c2 = l_b2.claim(op, reserve=20, ttl=60)
    assert c2.dispatch and c2.reference != c1.reference
    with sqlite3.connect(p_b2) as conn:
        conn.execute(
            "UPDATE operations SET request_hash = ? WHERE reference = ?",
            (digest2, c2.reference),
        )
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l_b2.claim(
            Operation("op-fresh", "alice", "proj", "dest-a", "d" * 64, "a.invalid", "/v1/messages"),
            reserve=10,
            ttl=60,
        )

    # B3a: orphaned consumed_grants row whose target operation lost its approval_key/repeat_of
    p_b3a = tmp_path / "r5-b3a.db"
    l_b3a = OperationLedger.create(p_b3a, capacity=100, approve_repeat=lambda _: "grant-r5-b3a")
    op_p = Operation("op-p", "alice", "proj", "dest-a", digest1, "a.invalid", "/v1/messages")
    op_r = Operation("op-r", "alice", "proj", "dest-a", digest1, "a.invalid", "/v1/messages")
    cp = l_b3a.claim(op_p, reserve=20, ttl=60)
    cr = l_b3a.claim(op_r, reserve=20, ttl=60, repeat_of=cp.reference)
    assert cp.dispatch and cr.dispatch
    with sqlite3.connect(p_b3a) as conn:
        conn.execute(
            "UPDATE operations SET repeat_of = NULL, approval_key = NULL WHERE reference = ?",
            (cr.reference,),
        )
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l_b3a.claim(
            Operation("op-next", "alice", "proj", "dest-a", "e" * 64, "a.invalid", "/v1/messages"),
            reserve=10,
            ttl=60,
        )

    # B3b: cyclic repeat_of chain (op1 -> op2 -> op1)
    p_b3b = tmp_path / "r5-b3b.db"
    l_b3b = OperationLedger.create(p_b3b, capacity=100, approve_repeat=lambda _: "grant-r5-b3b")
    op_1 = Operation("op-c1", "alice", "proj", "dest-a", digest1, "a.invalid", "/v1/messages")
    op_2 = Operation("op-c2", "alice", "proj", "dest-a", digest1, "a.invalid", "/v1/messages")
    c_1 = l_b3b.claim(op_1, reserve=20, ttl=60)
    c_2 = l_b3b.claim(op_2, reserve=20, ttl=60, repeat_of=c_1.reference)
    assert c_1.dispatch and c_2.dispatch
    extra_ak = execution_ledger.hash_request(b"grant-cycle-extra")
    with sqlite3.connect(p_b3b) as conn:
        conn.execute(
            "UPDATE operations SET repeat_of = ?, approval_key = ? WHERE reference = ?",
            (c_2.reference, extra_ak, c_1.reference),
        )
        conn.execute(
            "INSERT INTO consumed_grants (approval_key, reference, scope, consumed_at) "
            "VALUES (?, ?, ?, ?)",
            (extra_ak, c_1.reference, op_1._scope, 1000.0),
        )
        conn.commit()
    with pytest.raises(LedgerUnavailable):
        l_b3b.claim(
            Operation("op-c3", "alice", "proj", "dest-a", "f" * 64, "a.invalid", "/v1/messages"),
            reserve=10,
            ttl=60,
        )


def test_r22_m3_exact_reconciliation_rejects_contradictory_endpoint_metadata(tmp_path):
    """``mark_unsent()`` and reconcile() must verify BOTH
    `effective_http_authority` and `request_target` against the persisted claim
    (in addition to destination_digest), while preserving cross-provider
    deduplication during claim() admission."""
    digest = "a" * 64
    p = tmp_path / "r22-m3.db"
    ledger = OperationLedger.create(p, capacity=100)
    op = Operation(
        "op-r22-m3",
        "alice",
        "proj",
        "dest-a",
        digest,
        effective_http_authority="api.provider-a.invalid",
        request_target="/v1/messages",
    )
    claim = ledger.claim(op, reserve=25, ttl=60)
    assert claim.dispatch is True and claim.reference is not None

    # Cross-provider admission deduplication must still hold on claim().
    cross_op = Operation(
        "op-r22-m3",
        "alice",
        "proj",
        "dest-b",
        digest,
        effective_http_authority="api.provider-b.invalid",
        request_target="/v1/responses",
    )
    dup_claim = ledger.claim(cross_op, reserve=25, ttl=60)
    assert dup_claim.dispatch is False and dup_claim.reference == claim.reference

    # Same destination identifier, contradictory authority -> rejected on BOTH transitions.
    bad_auth = Operation(
        "op-r22-m3",
        "alice",
        "proj",
        "dest-a",
        digest,
        effective_http_authority="evil.provider.invalid",
        request_target="/v1/messages",
    )
    # Same destination identifier, contradictory request_target -> rejected on BOTH transitions.
    bad_target = Operation(
        "op-r22-m3",
        "alice",
        "proj",
        "dest-a",
        digest,
        effective_http_authority="api.provider-a.invalid",
        request_target="/v1/other",
    )
    for bad_op in (bad_auth, bad_target):
        with pytest.raises(OperationConflict, match="endpoint"):
            ledger.mark_unsent(bad_op, reference=claim.reference)
        with pytest.raises(OperationConflict, match="endpoint"):
            ledger.reconcile(bad_op, reference=claim.reference, evidence_id="ev-bad", actual=10)

    # Original matching operation still transitions cleanly.
    assert ledger.balance() == Balance(100, 25, 0)
    assert ledger.reconcile(op, reference=claim.reference, evidence_id="ev-ok", actual=10) is True
    assert ledger.balance() == Balance(100, 0, 10)

    # Also verify mark_unsent() succeeds with exact matching metadata on a fresh claim.
    op2 = Operation(
        "op-r22-m3-unsent",
        "alice",
        "proj",
        "dest-a",
        digest,
        effective_http_authority="api.provider-a.invalid",
        request_target="/v1/messages",
    )
    claim2 = ledger.claim(op2, reserve=15, ttl=60)
    assert claim2.dispatch is True and claim2.reference is not None
    assert ledger.mark_unsent(op2, reference=claim2.reference) is True
    assert ledger.balance() == Balance(100, 0, 10)
