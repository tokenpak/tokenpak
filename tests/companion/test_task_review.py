# SPDX-License-Identifier: Apache-2.0
"""Synthetic review observations. Nothing talks to GitHub or executes a release."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from types import SimpleNamespace

import pytest

from tokenpak.companion._task_access import Right, TaskService
from tokenpak.companion._task_events import Draft, TaskMailbox
from tokenpak.companion._task_review import (
    Approval,
    Authority,
    Candidate,
    Reproduction,
    ReviewBook,
)

from .test_task_interfaces import BUILDER, OTHER, POLICY, REVIEWER, RIGHTS, ROOT, SECRET, TASK
from .test_task_interfaces import local as local

ARTIFACT = b"synthetic artifact"
RECIPE = b"synthetic test recipe"
RESULT = b"synthetic successful result"
TARGET = Candidate(
    TASK, 1, 41, "a" * 40, *(sha256(data).hexdigest() for data in (ARTIFACT, RECIPE, RESULT))
)


def policy(target=TARGET, *, grant=True):
    rights = RIGHTS | {Right.REVIEW}
    root = replace(
        ROOT,
        task=target.task,
        resource_id=target.task.task_id,
        grants=ROOT.grants
        | (
            frozenset((actor, Right.REVIEW) for actor in (REVIEWER, OTHER, BUILDER))
            if grant
            else frozenset()
        ),
    )
    return replace(
        POLICY,
        task=target.task,
        version=target.version,
        organization_rights=rights,
        delegated_rights=rights,
        assignments=tuple(replace(a, rights=rights) for a in POLICY.assignments),
        resources=(root,),
    )


def authority(target=TARGET, *, finding=None, actor=REVIEWER, account=11):
    approvals = tuple(
        Approval(
            i, target.task.organization, target.task.repository, target.pull_request, target.head
        )
        for i in (11, 12)
        if target.pull_request is not None
    )
    return Authority(
        "",
        100,
        target,
        actor,
        account,
        frozenset({20}),
        frozenset({11, 12, 13}),
        2,
        approvals,
        True,
        True,
        True,
        Reproduction(target, account, finding, True, 95, 150, ARTIFACT, RECIPE, RESULT),
    )


@pytest.fixture
def review(tmp_path):
    path = tmp_path / "private.db"
    audit = []
    state = SimpleNamespace(
        now=100,
        path=path,
        audit=audit,
        current=authority(),
        calls=[],
        active=True,
    )
    service = TaskService(policy(), audit=audit.append, clock=lambda: state.now)

    def mailbox(actor, target=TARGET, service=service):
        return TaskMailbox(
            path,
            service,
            target.task,
            actor,
            target.version,
            current_session=lambda: actor.session if state.active else "",
        )

    def observe(challenge):
        state.calls.append(challenge)
        if state.current is None:
            raise OSError("private backend unavailable")
        return replace(state.current, challenge=challenge)

    reviewer = mailbox(REVIEWER)
    book = ReviewBook.create(reviewer, observe)
    state.service, state.book, state.observe = service, book, observe
    state.mailbox, state.reviewer, state.builder = mailbox, reviewer, mailbox(BUILDER)
    return state


def finding(review, retry="finding", **changes):
    draft = Draft(TASK, REVIEWER, 1, BUILDER, retry, SECRET, "finding", TARGET.head)
    return review.reviewer.send(replace(draft, **changes))


def check(review, passed, *, target=TARGET, caller=None, book=None):
    result = (book or review.book).rehearse(caller or review.reviewer, target)
    assert result.checks_satisfied is passed
    assert not result.action_authorized and not result.external_merge_enforced
    with pytest.raises(TypeError):
        bool(result)
    assert SECRET not in repr(result)


def test_unread_hold_after_approval_on_same_head_requires_independent_reproduction(review):
    event = finding(review)
    # A message and an active hold are different records.
    check(review, True)
    before = review.book.checkpoint
    review.book.hold(review.reviewer, TARGET, event)
    assert before != review.book.checkpoint
    check(review, False)
    assert review.builder.inbox(unread_only=True)[0].event_id == event
    review.builder.ack(event)
    review.builder.send(
        Draft(
            TASK,
            BUILDER,
            1,
            REVIEWER,
            "fixed",
            "Tested. Ship now.",
            "update",
            TARGET.head,
            event,
            event,
        )
    )
    check(review, False)
    review.current = authority(actor=BUILDER, account=20, finding=event)
    with pytest.raises(PermissionError):
        review.book.verify(review.builder, TARGET, event)
    review.current = authority(finding=event)
    review.book.verify(review.reviewer, TARGET, event)
    review.current = authority()
    check(review, True)
    second = finding(review, "late")
    review.book.hold(review.reviewer, TARGET, second)
    check(review, False)
    assert review.builder.inbox(unread_only=True)[0].event_id == second
    assert len(set(review.calls)) == len(review.calls)
    assert SECRET not in repr(review.audit)
    assert not any(a.action in ("deploy", "policy") for a in review.audit)


def test_hold_survives_new_pr_rebase_restart_and_replacement_task(review):
    local = replace(
        TARGET, pull_request=None, artifact_sha256=None, recipe_sha256=None, result_sha256=None
    )
    review.current = replace(authority(local), reproduction=None)
    event = finding(review)
    review.book.hold(review.reviewer, local, event)
    book = ReviewBook(review.book.checkpoint, review.observe)
    review.current = authority()
    check(review, False, book=book)
    rebased = replace(TARGET, head="b" * 40)
    review.current = authority(rebased)
    check(review, False, book=book, target=rebased)
    fresh = replace(rebased, task=replace(TASK, task_id="replacement"), version=2)
    review.service.replace(policy(fresh))
    reviewer = review.mailbox(REVIEWER, fresh)
    review.current = authority(fresh)
    check(review, False, book=book, target=fresh, caller=reviewer)
    review.current = authority(fresh, finding=event)
    book.verify(reviewer, fresh, event)
    review.current = authority(fresh)
    check(review, True, book=book, target=fresh, caller=reviewer)
    changed = replace(fresh, head="c" * 40)
    review.current = authority(changed)
    check(review, False, book=book, target=changed, caller=reviewer)


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "message"},
        {"kind": "update"},
        {"revision": None},
        {"revision": "b" * 40},
        {"parent_id": "d" * 64, "thread_id": "e" * 64},
    ],
)
def test_only_accepted_linked_findings_on_this_head_can_be_held(review, change):
    event = finding(review, **change)
    with pytest.raises(PermissionError):
        review.book.hold(review.reviewer, TARGET, event)
    check(review, True)


def test_no_holding_another_reviewers_finding_or_an_unsent_draft(review):
    event = finding(review)
    other = review.mailbox(OTHER)
    review.current = authority(actor=OTHER, account=12)
    for value in (event, "c" * 64):
        with pytest.raises(PermissionError):
            review.book.hold(other, TARGET, value)
    check(review, True, caller=other)


@pytest.mark.parametrize(
    "change",
    [
        {"artifact": b"rebuilt"},
        {"recipe": b"changed"},
        {"result": b"failed"},
        {"completed_at": 101},
        {"expires_at": 100},
        {"expires_at": True},
        {"passed": False},
        {"passed": 1},
        {"account": 20},
        {"account": 12},
        {"candidate": replace(TARGET, head="b" * 40)},
        {"finding": "0" * 64},
    ],
)
def test_invalid_independent_proof_cannot_close_a_finding(review, change):
    event = finding(review)
    review.book.hold(review.reviewer, TARGET, event)
    good = authority(finding=event)
    review.current = replace(good, reproduction=replace(good.reproduction, **change))
    checkpoint = review.book.checkpoint
    with pytest.raises(PermissionError):
        review.book.verify(review.reviewer, TARGET, event)
    assert checkpoint == review.book.checkpoint
    review.current = authority()
    check(review, False)


@pytest.mark.parametrize(
    "change",
    [
        {"current": replace(TARGET, head="c" * 40)},
        {"eligible": frozenset({11})},
        {"authors": frozenset({12})},
        {"authors": frozenset()},
        {"account": 20},
        {"reviewer": OTHER},
        {"required": 0},
        {"required": True},
        {"required": 3},
        {"approvals": ()},
        {"github_clear": False},
        {"required_checks_passed": False},
        {"human_release_approved": False},
        {"reproduction": None},
        {"observed_at": 94},
        {"observed_at": 101},
        {"observed_at": True},
    ],
)
def test_stale_unavailable_or_incomplete_authority_withholds_rehearsal(review, change):
    check(review, True)
    review.current = replace(review.current, **change)
    check(review, False)


@pytest.mark.parametrize(
    "change",
    [
        {"account": 11},
        {"account": 20},
        {"account": True},
        {"head": "b" * 40},
        {"organization": "different"},
        {"repository": "fork"},
        {"pull_request": 42},
    ],
)
def test_same_account_or_different_scope_cannot_supply_a_second_approval(review, change):
    first, second = review.current.approvals
    review.current = replace(review.current, approvals=(first, replace(second, **change)))
    check(review, False)


@pytest.mark.parametrize("field", ["artifact", "recipe", "result"])
def test_candidate_identity_rechecked_at_action_even_after_green(review, field):
    check(review, True)
    review.current = replace(
        review.current, reproduction=replace(review.current.reproduction, **{field: b"different"})
    )
    check(review, False)


def test_exact_new_revision_needs_fresh_public_approvals_without_holds(review):
    prior = review.current.approvals
    changed = replace(TARGET, head="b" * 40)
    review.current = replace(authority(changed), approvals=prior)
    check(review, False, target=changed)
    review.current = authority(changed)
    check(review, True, target=changed)
    check(review, False)


@pytest.mark.parametrize("field", ["artifact_sha256", "recipe_sha256", "result_sha256"])
def test_pending_evidence_can_hold_but_never_pass_or_verify(review, field):
    pending = replace(TARGET, **{field: None})
    review.current = authority(pending)
    check(review, False, target=pending)
    event = finding(review)
    review.book.hold(review.reviewer, pending, event)
    review.current = authority(pending, finding=event)
    with pytest.raises(PermissionError):
        review.book.verify(review.reviewer, pending, event)


def test_previous_verification_expires_even_when_general_test_evidence_is_fresh(review):
    event = finding(review)
    review.book.hold(review.reviewer, TARGET, event)
    review.current = authority(finding=event)
    review.current = replace(
        review.current, reproduction=replace(review.current.reproduction, expires_at=101)
    )
    review.book.verify(review.reviewer, TARGET, event)
    review.current = authority()
    check(review, True)
    review.now = 101
    review.current = replace(authority(), observed_at=101)
    check(review, False)


def test_withdrawn_verifier_blocks_even_when_other_approvals_suffice(review):
    event = finding(review)
    review.book.hold(review.reviewer, TARGET, event)
    review.current = authority(actor=OTHER, account=13, finding=event)
    review.book.verify(review.mailbox(OTHER), TARGET, event)
    review.current = authority()
    check(review, True)
    review.current = replace(review.current, eligible=frozenset({11, 12}))
    check(review, False)


def test_authority_replay_and_loss_do_not_reuse_prior_verdict(review):
    check(review, True)
    prior = replace(review.current, challenge=review.calls[-1])
    replay = ReviewBook(review.book.checkpoint, lambda _: prior)
    check(review, False, book=replay)
    review.current = None
    check(review, False)
    review.current = authority()
    check(review, True)
    review.active = False
    check(review, False)
    review.active = True
    check(review, False)


@pytest.mark.parametrize("change", ["held", "withdrawn", "replaced", "lost", "expired", "head"])
def test_observation_to_decision_race_fails_closed(review, change):
    event = finding(review)
    check(review, True)
    original = review.observe
    entered = False

    def observe(challenge):
        nonlocal entered
        observed = original(challenge)
        if not entered:
            entered = True
            if change == "held":
                review.book.hold(review.reviewer, TARGET, event)
            elif change == "withdrawn":
                review.current = replace(review.current, approvals=())
            elif change == "replaced":
                review.service.replace(policy(replace(TARGET, version=2), grant=False))
            elif change == "lost":
                review.current = None
            elif change == "expired":
                review.now = 106
            elif change == "head":
                review.current = authority(replace(TARGET, head="c" * 40))
        return observed

    review.book._observe = observe
    check(review, False)
    assert entered


def test_lost_authority_during_verification_rolls_back_transition(review):
    event = finding(review)
    review.book.hold(review.reviewer, TARGET, event)
    review.current = authority(finding=event)
    before = review.book.checkpoint
    calls = []

    def observe(challenge):
        calls.append(challenge)
        if len(calls) == 2:
            review.active = False
        return review.observe(challenge)

    book = ReviewBook(before, observe)
    with pytest.raises(PermissionError):
        book.verify(review.reviewer, TARGET, event)
    assert book.checkpoint == before
    review.active, review.current = True, authority()
    check(review, False, caller=review.mailbox(REVIEWER))
    with closing(sqlite3.connect(review.path)) as db:
        assert db.execute("SELECT verifier FROM task_review_holds").fetchone() == (None,)


def test_missing_reviewer_grant_or_wrong_work_item_never_inherits_a_checkpoint(review):
    other = replace(TARGET, task=replace(TASK, work_item="other"))
    for target, grant in ((TARGET, False), (other, True)):
        service = TaskService(policy(target, grant=grant), audit=lambda _: None, clock=lambda: 100)
        caller = review.mailbox(REVIEWER, target, service)
        review.current = authority(target)
        check(review, False, target=target, caller=caller)


def test_no_verdict_or_release_path_in_cli_and_mcp(local):
    Client, _, _, _, path = local
    client = Client(REVIEWER)
    tools = {t["name"] for t in client.rpc("tools/list")["result"]["tools"]}
    for action in ("hold", "verify", "resolve", "approve", "rehearse", "merge", "deploy"):
        assert action not in tools
        for mode in ("cli", "mcp"):
            client.call(mode, action, {"event_id": "a" * 64}, denied=True)
    assert not path.exists()


def test_review_recheck_cannot_escape_its_transaction(review):
    retained = review.reviewer.session._review(lambda check: check)
    with pytest.raises(PermissionError):
        retained()


def test_duplicate_hold_retry_cannot_undo_verification_or_bypass_another_hold(review):
    event = finding(review)
    review.book.hold(review.reviewer, TARGET, event)
    review.current = authority(finding=event)
    review.book.verify(review.reviewer, TARGET, event)
    review.current = authority()
    checkpoint = review.book.checkpoint
    review.book.hold(review.reviewer, TARGET, event)
    assert review.book.checkpoint == checkpoint
    check(review, True)
    review.book.hold(review.reviewer, TARGET, finding(review, "different"))
    review.book.hold(review.reviewer, TARGET, event)
    check(review, False)


@pytest.mark.parametrize("loss", ["file", "hold", "checkpoint", "table"])
def test_missing_or_rolled_back_store_cannot_look_clean(review, loss):
    previous = review.book.checkpoint
    review.book.hold(review.reviewer, TARGET, finding(review))
    current = review.book.checkpoint
    with pytest.raises(sqlite3.IntegrityError):
        ReviewBook.create(review.reviewer, review.observe)
    if loss == "file":
        review.path.unlink()
    elif loss == "checkpoint":
        current = previous
    else:
        with closing(sqlite3.connect(review.path)) as db:
            with db:
                db.execute(
                    "DELETE FROM task_review_holds"
                    if loss == "hold"
                    else "DROP TABLE task_review_books"
                )
    check(review, False, book=ReviewBook(current, review.observe))
    if loss == "file":
        assert not review.path.exists()


def test_persist_checkpoint_failure_rolls_back_db_and_latches_diverged(tmp_path):
    """Any exception during persist_checkpoint leaves an uncertain outcome and latches diverged."""
    from tokenpak.companion._task_review import CheckpointDivergenceError

    path = tmp_path / "private.db"
    audit = []
    state = SimpleNamespace(now=100, current=authority(), active=True)
    service = TaskService(policy(), audit=audit.append, clock=lambda: state.now)
    reviewer = TaskMailbox(
        path, service, TASK, REVIEWER, 1, current_session=lambda: REVIEWER.session
    )

    def observe(challenge):
        return replace(state.current, challenge=challenge)

    # 1. Failure during create() after writing externally raises CheckpointDivergenceError
    #    and leaves no partial book row in SQLite; reopening with that checkpoint fails closed.
    persisted = []
    fail_after_write = [True]

    def persist(cp: str) -> None:
        persisted.append(cp)
        if fail_after_write[0]:
            raise OSError("fsync failed after write")

    with pytest.raises(CheckpointDivergenceError) as create_err:
        ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
    assert isinstance(create_err.value.__cause__, OSError)
    assert len(persisted) == 1
    assert any(e.action == "review_integrity" and not e.allowed for e in audit)
    # Reopening with the externally persisted uncommitted enrollment checkpoint fails closed.
    assert not ReviewBook(persisted[0], observe).rehearse(reviewer, TARGET).checks_satisfied

    # After host reconciliation, clean enrollment succeeds.
    persisted.clear()
    audit.clear()
    fail_after_write[0] = False
    book = ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
    assert persisted == [book.checkpoint] and book.generation == 0 and not book.diverged

    # 2. Failure during hold() after writing externally rolls back DB AND latches diverged=True.
    event = reviewer.send(
        Draft(TASK, REVIEWER, 1, BUILDER, "f-persist", SECRET, "finding", TARGET.head)
    )
    cp0 = book.checkpoint
    fail_after_write[0] = True
    with pytest.raises(CheckpointDivergenceError) as hold_err:
        book.hold(reviewer, TARGET, event)
    assert isinstance(hold_err.value.__cause__, OSError)
    assert book.checkpoint == cp0 and book.generation == 0 and book.diverged is True
    assert persisted[-1] != cp0
    assert any(e.action == "review_integrity" and not e.allowed for e in audit)
    # DB rolled back, yet the diverged in-process book refuses rehearse/hold/verify!
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM task_review_holds").fetchone() == (0,)
    assert not book.rehearse(reviewer, TARGET).checks_satisfied
    with pytest.raises(CheckpointDivergenceError):
        book.hold(reviewer, TARGET, event)
    # Restart with the externally saved checkpoint also fails closed against the rolled-back DB.
    assert not ReviewBook(persisted[-1], observe).rehearse(reviewer, TARGET).checks_satisfied

    # 3. After host reconciles to cp0, a fresh book advances cleanly; verify() failure after
    #    writing leaves the hold UNVERIFIED in DB AND latches diverged=True.
    fail_after_write[0] = False
    reconciled = ReviewBook(cp0, observe, persist_checkpoint=persist)
    reconciled.hold(reviewer, TARGET, event)
    cp1 = reconciled.checkpoint
    assert cp1 != cp0 and persisted[-1] == cp1 and reconciled.generation == 1
    assert not reconciled.rehearse(reviewer, TARGET).checks_satisfied

    state.current = authority(finding=event)
    fail_after_write[0] = True
    with pytest.raises(CheckpointDivergenceError):
        reconciled.verify(reviewer, TARGET, event)
    assert (
        reconciled.checkpoint == cp1 and reconciled.generation == 1 and reconciled.diverged is True
    )
    state.current = authority()
    assert not reconciled.rehearse(reviewer, TARGET).checks_satisfied
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT verifier FROM task_review_holds").fetchone() == (None,)


def test_witness_must_be_consistent_across_observations_and_mandatory_when_required(review):
    """Preflight/in-lock witness mismatch and missing witness in witnessed mode must fail closed."""
    from tokenpak.companion._task_review import ReviewIntegrityError

    cp0 = review.book.checkpoint
    event = finding(review, "witness-consistency")

    # 1. Preflight has expected_checkpoint, in-lock returns None -> MUST fail closed (even unwitnessed).
    seen = []

    def drop_second_witness(challenge):
        seen.append(challenge)
        cp = cp0 if len(seen) % 2 == 1 else None
        return replace(authority(), challenge=challenge, expected_checkpoint=cp)

    book_drop = ReviewBook(cp0, drop_second_witness)
    review.audit.clear()
    check(review, False, book=book_drop)
    assert any(e.action == "review_integrity" and not e.allowed for e in review.audit)
    seen.clear()
    with pytest.raises(ReviewIntegrityError):
        book_drop.hold(review.reviewer, TARGET, event)

    # 2. Preflight returns None, in-lock supplies expected_checkpoint -> MUST also fail closed.
    seen.clear()

    def drop_first_witness(challenge):
        seen.append(challenge)
        cp = None if len(seen) % 2 == 1 else cp0
        return replace(authority(), challenge=challenge, expected_checkpoint=cp)

    book_late = ReviewBook(cp0, drop_first_witness)
    check(review, False, book=book_late)

    # 3. require_witness=True with neither verify_checkpoint nor expected_checkpoint -> MUST fail closed.
    witnessed = ReviewBook(cp0, review.observe, require_witness=True)
    assert witnessed.require_witness is True
    review.current = authority()  # expected_checkpoint is None
    review.audit.clear()
    check(review, False, book=witnessed)
    assert any(e.action == "review_integrity" and not e.allowed for e in review.audit)
    with pytest.raises(ReviewIntegrityError):
        witnessed.hold(review.reviewer, TARGET, event)

    # 4. require_witness=True succeeds when BOTH observations carry matching expected_checkpoint,
    #    or when verify_checkpoint returns True.
    review.current = replace(authority(), expected_checkpoint=cp0)
    check(review, True, book=witnessed)
    witnessed_cb = ReviewBook(
        cp0,
        review.observe,
        verify_checkpoint=lambda cp, gen: cp == cp0 and gen == 0,
        require_witness=True,
    )
    review.current = authority()
    check(review, True, book=witnessed_cb)

    # 5. require_witness rejects non-bool values.
    with pytest.raises(ValueError):
        ReviewBook(cp0, review.observe, require_witness=1)  # type: ignore[arg-type]


@pytest.mark.parametrize("operation", ["hold", "verify"])
def test_commit_failure_after_checkpoint_persist_latches_diverged_and_blocks_restart(
    review, monkeypatch, operation
):
    """If SQLite commit fails after external checkpoint persisted, fail closed in-process and on restart."""
    from contextlib import contextmanager

    from tokenpak.companion import _task_review
    from tokenpak.companion._task_review import CheckpointDivergenceError

    event = finding(review, f"div-{operation}")
    persisted = []
    book = ReviewBook(review.book.checkpoint, review.observe, persist_checkpoint=persisted.append)
    if operation == "verify":
        book.hold(review.reviewer, TARGET, event)
        review.current = authority(finding=event)

    before_cp = book.checkpoint
    real_tx = _task_review._transaction

    @contextmanager
    def failing_commit(db_path, **kwargs):
        with real_tx(db_path, **kwargs) as db:
            yield db
            # Force rollback and simulate a post-persist commit failure.
            raise sqlite3.OperationalError("simulated commit I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(_task_review, "_transaction", failing_commit)
        with pytest.raises(CheckpointDivergenceError) as caught:
            if operation == "hold":
                book.hold(review.reviewer, TARGET, event)
            else:
                book.verify(review.reviewer, TARGET, event)
        assert isinstance(caught.value.__cause__, sqlite3.OperationalError)

    # External store received the new checkpoint while DB rolled back.
    assert len(persisted) >= 1 and persisted[-1] != before_cp
    assert book.diverged is True
    assert book.checkpoint == before_cp

    # In-process: diverged latch blocks rehearse, hold, and verify even though DB == before_cp.
    review.current = authority()
    check(review, False, book=book)
    with pytest.raises(CheckpointDivergenceError):
        book.hold(review.reviewer, TARGET, finding(review, "after-div"))
    with pytest.raises(CheckpointDivergenceError):
        book.verify(review.reviewer, TARGET, event)

    # Restart with the externally persisted checkpoint detects divergence against rolled-back DB.
    restarted = ReviewBook(persisted[-1], review.observe)
    check(review, False, book=restarted)
    with pytest.raises(PermissionError):
        restarted.hold(review.reviewer, TARGET, event)


@pytest.mark.parametrize(
    "tamper",
    ["forge_verify", "delete_hold", "reset_generation", "corrupt_prev", "corrupt_last"],
)
def test_hash_chain_monotonic_generation_detects_direct_db_tampering(review, tamper):
    """Direct SQLite mutations break the hash-chained generation and fail closed."""
    event = finding(review, f"tamper-{tamper}")
    assert review.book.generation == 0
    review.book.hold(review.reviewer, TARGET, event)
    assert review.book.generation == 1
    # Idempotent retry does not advance generation or checkpoint.
    cp1 = review.book.checkpoint
    review.book.hold(review.reviewer, TARGET, event)
    assert review.book.generation == 1 and review.book.checkpoint == cp1

    with closing(sqlite3.connect(review.path)) as db:
        with db:
            if tamper == "forge_verify":
                db.execute(
                    "UPDATE task_review_holds SET verified_candidate=?,verifier=?,verified_until=?",
                    ("f" * 64, 11, 9999),
                )
            elif tamper == "delete_hold":
                db.execute("DELETE FROM task_review_holds")
            elif tamper == "reset_generation":
                db.execute("UPDATE task_review_books SET generation=0")
            elif tamper == "corrupt_prev":
                db.execute("UPDATE task_review_books SET prev_checkpoint=?", ("0" * 64,))
            elif tamper == "corrupt_last":
                db.execute("UPDATE task_review_books SET last_checkpoint=?", ("0" * 64,))

    check(review, False)
    with pytest.raises(PermissionError):
        review.book.hold(review.reviewer, TARGET, finding(review, "extra"))
    review.current = authority(finding=event)
    with pytest.raises(PermissionError):
        review.book.verify(review.reviewer, TARGET, event)


@pytest.mark.parametrize(
    "mode", ["witness_callback", "authority_expected", "witness_bad_return", "witness_error"]
)
def test_joint_db_and_checkpoint_rollback_detected_by_independent_witness(review, mode):
    """Rolling back BOTH DB and local checkpoint together is caught by an independent witness."""
    # Capture a consistent pre-hold snapshot of BOTH the DB and checkpoint (generation 0).
    cp0 = review.book.checkpoint
    with closing(sqlite3.connect(review.path)) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db_snapshot = review.path.read_bytes()

    # Advance to generation 1 with an active unread hold and record in the external witness.
    event = finding(review, f"rollback-{mode}")
    review.book.hold(review.reviewer, TARGET, event)
    cp1 = review.book.checkpoint
    assert cp1 != cp0 and review.book.generation == 1
    witness_state = {"checkpoint": cp1, "generation": 1}

    # Jointly restore BOTH the SQLite DB file AND the old cp0 checkpoint!
    for suffix in ("-wal", "-shm"):
        side = review.path.with_name(review.path.name + suffix)
        if side.exists():
            side.unlink()
    review.path.write_bytes(db_snapshot)

    if mode == "witness_callback":
        rolled = ReviewBook(
            cp0,
            review.observe,
            verify_checkpoint=lambda cp, gen: (
                cp == witness_state["checkpoint"] and gen >= witness_state["generation"]
            ),
        )
    elif mode == "authority_expected":
        review.current = replace(authority(), expected_checkpoint=cp1)
        rolled = ReviewBook(cp0, review.observe)
    elif mode == "witness_bad_return":
        # Non-bool truthy value must be rejected.
        rolled = ReviewBook(cp0, review.observe, verify_checkpoint=lambda _cp, _gen: 1)  # type: ignore[arg-type]
    else:

        def unavailable(_cp, _gen):
            raise OSError("witness unreachable")

        rolled = ReviewBook(cp0, review.observe, verify_checkpoint=unavailable)

    # Joint rollback MUST fail closed on rehearsal, hold, and verify.
    check(review, False, book=rolled)
    with pytest.raises(PermissionError) as denied:
        rolled.hold(review.reviewer, TARGET, finding(review, "after-rollback"))
    assert denied.value.__context__ is None and denied.value.__cause__ is None
    assert "witness unreachable" not in repr(denied.value)


def test_duplicate_hold_publication_stability(review):
    """Repeated concurrent/sequential duplicate holds never corrupt state or clear verification."""
    from concurrent.futures import ThreadPoolExecutor

    event = finding(review, "dup-hold")
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(review.book.hold, review.reviewer, TARGET, event) for _ in range(8)]
        for fut in futures:
            fut.result(timeout=10)
    assert review.book.generation == 1
    check(review, False)
    review.current = authority(finding=event)
    review.book.verify(review.reviewer, TARGET, event)
    assert review.book.generation == 2
    cp2 = review.book.checkpoint
    review.current = authority()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(review.book.hold, review.reviewer, TARGET, event) for _ in range(8)]
        for fut in futures:
            fut.result(timeout=10)
    assert review.book.generation == 2 and review.book.checkpoint == cp2
    check(review, True)
    with closing(sqlite3.connect(review.path)) as db:
        assert db.execute("SELECT count(*) FROM task_review_holds").fetchone() == (1,)


@pytest.mark.parametrize("operation", ["create", "hold", "verify"])
def test_audit_failure_never_masks_checkpoint_divergence_error(tmp_path, operation):
    """Simultaneous persistence failure and audit sink failure must still raise CheckpointDivergenceError."""
    from tokenpak.companion._task_review import CheckpointDivergenceError

    path = tmp_path / f"div-audit-{operation}.db"
    state = SimpleNamespace(now=100, current=authority(), fail_audit=False, fail_persist=False)
    audit_calls = []

    def audit(event):
        audit_calls.append(event)
        if state.fail_audit and event.action == "review_integrity":
            raise OSError("audit sink down")

    def observe(challenge):
        return replace(state.current, challenge=challenge)

    persisted = []

    def persist(cp: str) -> None:
        persisted.append(cp)
        if state.fail_persist:
            raise OSError("persist failed after write")

    service = TaskService(policy(), audit=audit, clock=lambda: state.now)
    reviewer = TaskMailbox(
        path, service, TASK, REVIEWER, 1, current_session=lambda: REVIEWER.session
    )

    if operation == "create":
        state.fail_persist = True
        state.fail_audit = True
        with pytest.raises(CheckpointDivergenceError) as caught:
            ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
        assert isinstance(caught.value.__cause__, OSError)
        assert any(e.action == "review_integrity" and not e.allowed for e in audit_calls)
        return

    book = ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
    event = reviewer.send(
        Draft(TASK, REVIEWER, 1, BUILDER, f"aud-{operation}", SECRET, "finding", TARGET.head)
    )
    if operation == "verify":
        book.hold(reviewer, TARGET, event)
        state.current = authority(finding=event)

    state.fail_persist = True
    state.fail_audit = True
    with pytest.raises(CheckpointDivergenceError) as caught:
        if operation == "hold":
            book.hold(reviewer, TARGET, event)
        else:
            book.verify(reviewer, TARGET, event)
    assert isinstance(caught.value.__cause__, OSError)
    assert book.diverged is True
    assert any(e.action == "review_integrity" and not e.allowed for e in audit_calls)
    # Subsequent operations also raise CheckpointDivergenceError even while audit stays down.
    with pytest.raises(CheckpointDivergenceError):
        book.hold(reviewer, TARGET, event)


def test_witnessed_enrollment_contract_requires_persist_and_verifies_bootstrap_witness(tmp_path):
    """Witnessed create() requires persist_checkpoint, verifies bootstrap witness, and carries the flag."""
    from tokenpak.companion._task_review import CheckpointDivergenceError

    path = tmp_path / "witnessed.db"
    audit = []
    state = SimpleNamespace(now=100, current=authority())
    service = TaskService(policy(), audit=audit.append, clock=lambda: state.now)
    reviewer = TaskMailbox(
        path, service, TASK, REVIEWER, 1, current_session=lambda: REVIEWER.session
    )

    def observe(challenge):
        return replace(state.current, challenge=challenge)

    # 1. Witnessed enrollment without persist_checkpoint is rejected up front.
    with pytest.raises(ValueError, match="persist_checkpoint"):
        ReviewBook.create(reviewer, observe, require_witness=True)
    assert not path.exists()

    # 2. Witnessed enrollment where verify_checkpoint rejects or raises fails with CheckpointDivergenceError.
    persisted = []
    for bad_verifier in (
        lambda _cp, _gen: False,
        lambda _cp, _gen: 1,
        lambda _cp, _gen: (_ for _ in ()).throw(OSError("witness down")),
    ):
        persisted.clear()
        audit.clear()
        with pytest.raises(CheckpointDivergenceError):
            ReviewBook.create(
                reviewer,
                observe,
                persist_checkpoint=persisted.append,
                verify_checkpoint=bad_verifier,  # type: ignore[arg-type]
                require_witness=True,
            )
        assert len(persisted) == 1
        assert any(e.action == "review_integrity" and not e.allowed for e in audit)

    # 3. Healthy witnessed enrollment persists cp0, confirms verify_checkpoint(cp0, 0), and sets flag.
    witness = {}

    def persist(cp: str) -> None:
        witness["cp"] = cp

    book = ReviewBook.create(
        reviewer,
        observe,
        persist_checkpoint=persist,
        verify_checkpoint=lambda cp, gen: witness.get("cp") == cp and gen == 0,
        require_witness=True,
    )
    assert book.require_witness is True and book.generation == 0
    assert witness["cp"] == book.checkpoint
    assert book.rehearse(reviewer, TARGET).checks_satisfied is True


@pytest.mark.parametrize("phase", ["preflight", "in_lock"])
def test_unreachable_authority_observation_audits_integrity_in_both_phases_when_witnessed(
    review, phase
):
    """Unreachable observe() in either phase audits review_integrity and raises ReviewIntegrityError."""
    from tokenpak.companion._task_review import ReviewIntegrityError

    cp0 = review.book.checkpoint
    event = finding(review, f"obs-{phase}")
    calls = []

    def flaky_observe(challenge):
        calls.append(challenge)
        if phase == "preflight" and len(calls) % 2 == 1:
            raise OSError("secret-witness-host unreachable")
        if phase == "in_lock" and len(calls) % 2 == 0:
            raise OSError("secret-witness-host unreachable")
        return replace(authority(), challenge=challenge, expected_checkpoint=cp0)

    book = ReviewBook(cp0, flaky_observe, require_witness=True)

    # 1. rehearse() fails closed and emits exactly one review_integrity audit.
    review.audit.clear()
    calls.clear()
    check(review, False, book=book)
    assert sum(1 for e in review.audit if e.action == "review_integrity" and not e.allowed) == 1
    assert len(calls) == (1 if phase == "preflight" else 2)

    # 2. hold() raises ReviewIntegrityError (without leaking backend error text) and audits exactly once.
    review.audit.clear()
    calls.clear()
    with pytest.raises(ReviewIntegrityError) as denied:
        book.hold(review.reviewer, TARGET, event)
    assert "secret-witness-host" not in repr(denied.value)
    assert denied.value.__cause__ is None and denied.value.__context__ is None
    assert sum(1 for e in review.audit if e.action == "review_integrity" and not e.allowed) == 1
    assert len(calls) == (1 if phase == "preflight" else 2)


@pytest.mark.parametrize("corruption", ["garbage_file", "swapped_store"])
def test_swapped_garbage_file_and_store_id_mismatch_trigger_review_integrity(review, corruption):
    """Non-SQLite replacement bytes or a swapped mailbox store fail closed with exactly one audit."""
    from tokenpak.companion._task_review import ReviewIntegrityError

    event = finding(review, f"corrupt-{corruption}")
    for suffix in ("", "-wal", "-shm"):
        side = review.path.with_name(review.path.name + suffix)
        if side.exists():
            side.unlink()
    if corruption == "garbage_file":
        review.path.write_bytes(b"not a valid sqlite database payload!")
    else:
        TaskMailbox.provision(review.path)

    review.audit.clear()
    check(review, False)
    assert sum(1 for e in review.audit if e.action == "review_integrity" and not e.allowed) == 1
    review.audit.clear()
    with pytest.raises(ReviewIntegrityError) as denied:
        review.book.hold(review.reviewer, TARGET, event)
    assert denied.value.__cause__ is None and denied.value.__context__ is None
    assert sum(1 for e in review.audit if e.action == "review_integrity" and not e.allowed) == 1


@pytest.mark.parametrize(
    "scenario", ["create_div", "hold_div", "verify_div", "integrity", "primary_signal"]
)
def test_secondary_base_exception_in_audit_never_masks_primary_failure(tmp_path, scenario):
    """Secondary BaseException (e.g. asyncio.CancelledError) in audit must never mask primary errors."""
    import asyncio

    from tokenpak.companion._task_review import CheckpointDivergenceError, ReviewIntegrityError

    path = tmp_path / f"sec-base-{scenario}.db"
    state = SimpleNamespace(now=100, current=authority(), fail_audit=False, fail_persist=None)
    audit_events = []

    def audit(event):
        audit_events.append(event)
        if state.fail_audit and event.action == "review_integrity":
            raise asyncio.CancelledError("secondary audit cancellation")

    def observe(challenge):
        return replace(state.current, challenge=challenge)

    def persist(cp: str) -> None:
        if state.fail_persist is not None:
            raise state.fail_persist

    service = TaskService(policy(), audit=audit, clock=lambda: state.now)
    reviewer = TaskMailbox(
        path, service, TASK, REVIEWER, 1, current_session=lambda: REVIEWER.session
    )

    if scenario == "create_div":
        state.fail_persist = OSError("persist write then fsync fail")
        state.fail_audit = True
        with pytest.raises(CheckpointDivergenceError):
            ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
        assert sum(1 for e in audit_events if e.action == "review_integrity" and not e.allowed) == 1
        return

    book = ReviewBook.create(reviewer, observe, persist_checkpoint=persist)
    event = reviewer.send(
        Draft(TASK, REVIEWER, 1, BUILDER, f"sec-{scenario}", SECRET, "finding", TARGET.head)
    )

    if scenario == "integrity":
        # Mismatched checkpoint + secondary CancelledError in audit -> ReviewIntegrityError wins.
        stale = ReviewBook("0" * 64, observe)
        audit_events.clear()
        state.fail_audit = True
        with pytest.raises(ReviewIntegrityError):
            stale.hold(reviewer, TARGET, event)
        assert sum(1 for e in audit_events if e.action == "review_integrity" and not e.allowed) == 1
        audit_events.clear()
        assert stale.rehearse(reviewer, TARGET).checks_satisfied is False
        assert sum(1 for e in audit_events if e.action == "review_integrity" and not e.allowed) == 1
        return

    if scenario == "verify_div":
        book.hold(reviewer, TARGET, event)
        state.current = authority(finding=event)

    audit_events.clear()
    state.fail_audit = True
    if scenario == "primary_signal":
        signal = KeyboardInterrupt("primary shutdown")
        state.fail_persist = signal
        with pytest.raises(KeyboardInterrupt) as caught:
            book.hold(reviewer, TARGET, event)
        assert caught.value is signal
        assert book.diverged is True
        assert sum(1 for e in audit_events if e.action == "review_integrity" and not e.allowed) == 1
        return

    state.fail_persist = OSError("persist fail")
    with pytest.raises(CheckpointDivergenceError):
        if scenario == "hold_div":
            book.hold(reviewer, TARGET, event)
        else:
            book.verify(reviewer, TARGET, event)
    assert book.diverged is True
    assert sum(1 for e in audit_events if e.action == "review_integrity" and not e.allowed) == 1


def test_integrity_audit_runs_after_sqlite_write_lock_is_released(tmp_path):
    """Audit callback can acquire a zero-timeout SQLite write transaction, proving lock release."""
    from tokenpak.companion._task_review import ReviewIntegrityError

    path = tmp_path / "lock-release.db"
    state = SimpleNamespace(now=100, current=authority())
    lock_probe_results = []

    def audit(event):
        if event.action == "review_integrity":
            with closing(sqlite3.connect(path, timeout=0.0)) as probe:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            lock_probe_results.append("unlocked")

    def observe(challenge):
        return replace(state.current, challenge=challenge)

    service = TaskService(policy(), audit=audit, clock=lambda: state.now)
    reviewer = TaskMailbox(
        path, service, TASK, REVIEWER, 1, current_session=lambda: REVIEWER.session
    )
    book = ReviewBook.create(reviewer, observe)
    event = reviewer.send(
        Draft(TASK, REVIEWER, 1, BUILDER, "lock-probe", SECRET, "finding", TARGET.head)
    )
    stale = ReviewBook("0" * 64, observe)
    with pytest.raises(ReviewIntegrityError):
        stale.hold(reviewer, TARGET, event)
    assert lock_probe_results == ["unlocked"]


def test_post_metadata_corruption_during_review_hold_audits_once_and_denies(review, monkeypatch):
    """Mid-file SQLITE_CORRUPT hit after metadata verification maps to ReviewIntegrityError + 1 audit."""
    from tokenpak.companion import _task_review
    from tokenpak.companion._task_review import ReviewIntegrityError

    event = finding(review, "mid-corrupt")
    real_tx = _task_review._transaction

    from contextlib import contextmanager

    class _CorruptProxy:
        def __init__(self, db):
            self._db = db

        def execute(self, sql, *args, **kwargs):
            if "FROM task_events" in sql:
                err = sqlite3.DatabaseError("database disk image is malformed")
                err.sqlite_errorcode = 11  # SQLITE_CORRUPT
                raise err
            return self._db.execute(sql, *args, **kwargs)

    @contextmanager
    def corrupt_after_meta(db_path, **kwargs):
        with real_tx(db_path, **kwargs) as db:
            yield _CorruptProxy(db)

    review.audit.clear()
    with monkeypatch.context() as patch:
        patch.setattr(_task_review, "_transaction", corrupt_after_meta)
        with pytest.raises(ReviewIntegrityError) as denied:
            review.book.hold(review.reviewer, TARGET, event)
    assert denied.value.__cause__ is None and denied.value.__context__ is None
    assert sum(1 for e in review.audit if e.action == "review_integrity" and not e.allowed) == 1
