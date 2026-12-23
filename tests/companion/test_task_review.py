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
