# SPDX-License-Identifier: Apache-2.0
"""Private review rehearsal. No public verdict writer, execution callback or release token."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import astuple, dataclass, field
from hashlib import sha256
from typing import NoReturn

from ._task_access import Actor, Task, _positive
from ._task_events import (
    _EVENT_ID,
    MailboxUnavailableError,
    TaskMailbox,
    _event_id,
    _key,
    _transaction,
)

__all__: list[str] = []
_MAX_AGE_SECONDS = 5


class ReviewIntegrityError(PermissionError):
    """Review checkpoint, store, or witness integrity check failed."""


class CheckpointDivergenceError(ReviewIntegrityError):
    """Checkpoint persistence was attempted but the review transaction did not commit."""


def _require(condition: bool) -> None:
    if not condition:
        raise PermissionError("Private review unavailable")


def _digest(value: tuple) -> str:
    return sha256(json.dumps(value, separators=(",", ":")).encode("ascii")).hexdigest()


def _scope(task: Task) -> str:
    # A PR, replacement task or source revision can change within this work item.
    return _digest(astuple(task)[:-1])


@dataclass(frozen=True)
class Candidate:
    task: Task
    version: int
    pull_request: int | None
    head: str
    artifact_sha256: str | None
    recipe_sha256: str | None
    result_sha256: str | None

    def __post_init__(self) -> None:
        _require(type(self.task) is Task)
        _positive(self.version)
        if self.pull_request is not None:
            _positive(self.pull_request)
        _require(
            type(self.head) is str
            and bool(re.fullmatch("[a-f0-9]{40}(?:[a-f0-9]{24})?", self.head))
        )
        for digest in (self.artifact_sha256, self.recipe_sha256, self.result_sha256):
            if digest is not None:
                _event_id(digest)


@dataclass(frozen=True)
class Approval:
    """One effective GitHub approval from the host's current authoritative view."""

    account: int
    organization: str
    repository: str
    pull_request: int
    head: str


@dataclass(frozen=True)
class Reproduction:
    """Trusted synthetic observation of a run. The pilot never executes a recipe."""

    candidate: Candidate
    account: int
    finding: str | None
    passed: bool
    completed_at: int
    expires_at: int
    artifact: bytes = field(repr=False)
    recipe: bytes = field(repr=False)
    result: bytes = field(repr=False)


@dataclass(frozen=True)
class Authority:
    """A fresh host observation. Account numbers are authenticated identities."""

    challenge: str
    observed_at: int
    current: Candidate
    reviewer: Actor
    account: int
    authors: frozenset[int]
    eligible: frozenset[int]
    required: int
    approvals: tuple[Approval, ...]
    github_clear: bool
    required_checks_passed: bool
    human_release_approved: bool
    reproduction: Reproduction | None
    expected_checkpoint: str | None = None

    def independent(self, account: int) -> bool:
        return type(account) is int and account in self.eligible and account not in self.authors

    def verify(self, finding: str | None) -> int:
        proof = self.reproduction
        _require(
            type(proof) is Reproduction
            and type(proof.candidate) is Candidate
            and proof.candidate == self.current
            and proof.passed is True
            and proof.finding == finding
            and self.independent(proof.account)
            and (finding is None or proof.account == self.account)
            and type(proof.completed_at) is int
            and type(proof.expires_at) is int
            and 0 < proof.completed_at <= self.observed_at < proof.expires_at
        )
        for content, digest in (
            (proof.artifact, self.current.artifact_sha256),
            (proof.recipe, self.current.recipe_sha256),
            (proof.result, self.current.result_sha256),
        ):
            _require(
                type(content) is bytes and bool(content) and sha256(content).hexdigest() == digest
            )
        return proof.expires_at

    def check_public(self) -> int:
        target = self.current
        _positive(self.required)
        _require(
            target.pull_request is not None
            and self.github_clear is True
            and self.required_checks_passed is True
            and self.human_release_approved is True
            and type(self.approvals) is tuple
        )
        accounts = set()
        for approval in self.approvals:
            _require(type(approval) is Approval)
            _positive(approval.pull_request)
            if (
                self.independent(approval.account)
                and approval.organization == target.task.organization
                and approval.repository == target.task.repository
                and approval.pull_request == target.pull_request
                and approval.head == target.head
            ):
                accounts.add(approval.account)
        _require(len(accounts) >= self.required)
        return self.verify(None)


@dataclass(frozen=True)
class Rehearsal:
    checks_satisfied: bool
    action_authorized: bool = field(default=False, init=False)
    external_merge_enforced: bool = field(default=False, init=False)

    def __bool__(self) -> bool:
        raise TypeError("A rehearsal cannot authorize an action")


def _book_digest(
    scope: str,
    identity: str,
    generation: int,
    previous: str,
    holds: tuple[tuple, ...],
) -> str:
    return _digest((scope, identity, generation, previous, holds))


def _try_audit_integrity(mailbox: TaskMailbox) -> None:
    try:
        mailbox.session._audit_review_integrity()
    except BaseException:
        # Best-effort audit boundary: never let a secondary exception or
        # cancellation (e.g. asyncio.CancelledError) mask the primary
        # CheckpointDivergenceError, ReviewIntegrityError, or primary signal.
        pass


def _read_holds(db: sqlite3.Connection, scope: str) -> tuple[tuple, ...]:
    try:
        rows = db.execute(
            """SELECT event_id,head,holder,verified_candidate,verifier,verified_until
               FROM task_review_holds WHERE scope=? ORDER BY event_id""",
            (scope,),
        )
        return tuple(tuple(r) for r in rows)
    except sqlite3.DatabaseError:
        raise ReviewIntegrityError("Private review unavailable") from None


def _load_book(db: sqlite3.Connection, scope: str) -> tuple[str, int, str, str, tuple[tuple, ...]]:
    try:
        row = db.execute(
            """SELECT identity,generation,prev_checkpoint,last_checkpoint
               FROM task_review_books WHERE scope=?""",
            (scope,),
        ).fetchone()
    except sqlite3.DatabaseError:
        raise ReviewIntegrityError("Private review unavailable") from None
    if row is None:
        raise ReviewIntegrityError("Private review unavailable")
    identity, generation, previous, stored = row
    if not (
        type(identity) is str
        and bool(identity)
        and type(generation) is int
        and generation >= 0
        and type(previous) is str
        and (previous == "" if generation == 0 else bool(_EVENT_ID.fullmatch(previous)))
        and type(stored) is str
        and bool(_EVENT_ID.fullmatch(stored))
    ):
        raise ReviewIntegrityError("Private review unavailable")
    holds = _read_holds(db, scope)
    computed = _book_digest(scope, identity, generation, previous, holds)
    if computed != stored:
        raise ReviewIntegrityError("Private review unavailable")
    return identity, generation, previous, computed, holds


class ReviewBook:
    """One host-owned checkpoint per work item. Retain it separately across restarts."""

    def __init__(
        self,
        checkpoint: str,
        observe: Callable[[str], Authority],
        *,
        persist_checkpoint: Callable[[str], None] | None = None,
        verify_checkpoint: Callable[[str, int], bool] | None = None,
        require_witness: bool = False,
    ) -> None:
        _event_id(checkpoint)
        if not callable(observe):
            raise ValueError("Invalid authority observer")
        if persist_checkpoint is not None and not callable(persist_checkpoint):
            raise ValueError("Invalid checkpoint persistence callback")
        if verify_checkpoint is not None and not callable(verify_checkpoint):
            raise ValueError("Invalid checkpoint verifier callback")
        if type(require_witness) is not bool:
            raise ValueError("Invalid witness requirement")
        self._checkpoint = checkpoint
        self._observe = observe
        self._persist_checkpoint = persist_checkpoint
        self._verify_checkpoint = verify_checkpoint
        self._require_witness = require_witness
        self._generation: int | None = None
        self._diverged = False

    @property
    def checkpoint(self) -> str:
        return self._checkpoint

    @property
    def generation(self) -> int | None:
        return self._generation

    @property
    def diverged(self) -> bool:
        return self._diverged

    @property
    def require_witness(self) -> bool:
        return self._require_witness

    @classmethod
    def create(
        cls,
        mailbox: TaskMailbox,
        observe: Callable[[str], Authority],
        *,
        persist_checkpoint: Callable[[str], None] | None = None,
        verify_checkpoint: Callable[[str, int], bool] | None = None,
        require_witness: bool = False,
    ) -> ReviewBook:
        """Explicit first enrollment only. Reopening never creates a fresh review."""
        if not callable(observe):
            raise ValueError("Invalid authority observer")
        if persist_checkpoint is not None and not callable(persist_checkpoint):
            raise ValueError("Invalid checkpoint persistence callback")
        if verify_checkpoint is not None and not callable(verify_checkpoint):
            raise ValueError("Invalid checkpoint verifier callback")
        if type(require_witness) is not bool:
            raise ValueError("Invalid witness requirement")
        if require_witness and persist_checkpoint is None:
            raise ValueError("Witnessed enrollment requires persist_checkpoint")
        scope = _scope(mailbox._task)

        def create(check: Callable[[], float]) -> ReviewBook:
            attempted = False
            observed: list[str] = []
            allow_create = mailbox._create_if_missing and mailbox._store_id is None
            try:
                with _transaction(
                    mailbox._path,
                    create=allow_create,
                    expected_store_id=mailbox._store_id,
                    observed_store_id=observed,
                ) as db:
                    db.execute(
                        """CREATE TABLE IF NOT EXISTS task_review_books (
                           scope TEXT PRIMARY KEY, identity TEXT NOT NULL,
                           generation INTEGER NOT NULL DEFAULT 0,
                           prev_checkpoint TEXT NOT NULL DEFAULT '',
                           last_checkpoint TEXT NOT NULL DEFAULT '')"""
                    )
                    db.execute(
                        """CREATE TABLE IF NOT EXISTS task_review_holds (
                           scope TEXT NOT NULL, event_id TEXT NOT NULL, head TEXT NOT NULL,
                           holder INTEGER NOT NULL, verified_candidate TEXT, verifier INTEGER,
                           verified_until INTEGER,
                           PRIMARY KEY(scope,event_id))"""
                    )
                    identity = secrets.token_hex(32)
                    checkpoint = _book_digest(scope, identity, 0, "", ())
                    db.execute(
                        "INSERT INTO task_review_books VALUES(?,?,?,?,?)",
                        (scope, identity, 0, "", checkpoint),
                    )
                    result = cls(
                        checkpoint,
                        observe,
                        persist_checkpoint=persist_checkpoint,
                        verify_checkpoint=verify_checkpoint,
                        require_witness=require_witness,
                    )
                    result._generation = 0
                    check()
                    if persist_checkpoint is not None:
                        attempted = True
                        persist_checkpoint(checkpoint)
                    if require_witness and verify_checkpoint is not None:
                        try:
                            witness_ok = verify_checkpoint(checkpoint, 0) is True
                        except Exception:
                            witness_ok = False
                        if not witness_ok:
                            raise ReviewIntegrityError("Private review unavailable")
            except BaseException as exc:
                if attempted:
                    _try_audit_integrity(mailbox)
                    if isinstance(exc, Exception):
                        raise CheckpointDivergenceError(
                            "Enrollment checkpoint persistence outcome uncertain; reconciliation required"
                        ) from exc
                raise
            if mailbox._store_id is None and observed:
                mailbox._store_id = observed[0]
            return result

        return mailbox.session._review(create)

    def hold(self, mailbox: TaskMailbox, target: Candidate, event_id: str) -> None:
        """Promote one's own accepted finding by an explicit authorized operation."""
        _event_id(event_id)
        self._inspect(mailbox, target, "hold", event_id)

    def verify(self, mailbox: TaskMailbox, target: Candidate, event_id: str) -> None:
        """Record independent reproduction for this finding and this exact candidate."""
        _event_id(event_id)
        self._inspect(mailbox, target, "verify", event_id)

    def rehearse(self, mailbox: TaskMailbox, target: Candidate) -> Rehearsal:
        """Evaluate a private local rehearsal. No result can be consumed as a grant."""
        try:
            self._inspect(mailbox, target, "rehearse", None)
        except Exception:
            return Rehearsal(False)
        return Rehearsal(True)

    def _inspect(
        self,
        mailbox: TaskMailbox,
        target: Candidate,
        operation: str,
        event_id: str | None,
    ) -> None:
        _require(
            type(target) is Candidate
            and (target.task, target.version) == (mailbox._task, mailbox._version)
        )
        scope = _scope(target.task)
        candidate = _digest(astuple(target))

        def fail_integrity(exc_type: type[ReviewIntegrityError] = ReviewIntegrityError) -> NoReturn:
            _try_audit_integrity(mailbox)
            raise exc_type("Private review unavailable")

        def observe() -> Authority:
            challenge = secrets.token_hex(32)
            state = self._observe(challenge)
            _require(
                type(state) is Authority
                and state.challenge == challenge
                and type(state.observed_at) is int
                and type(state.current) is Candidate
                and state.current == target
                and state.reviewer == mailbox._actor
                and type(state.authors) is frozenset
                and bool(state.authors)
                and type(state.eligible) is frozenset
                and all(
                    type(i) is int and i > 0
                    for group in (state.authors, state.eligible)
                    for i in group
                )
                and state.independent(state.account)
                and (
                    state.expected_checkpoint is None
                    or (
                        type(state.expected_checkpoint) is str
                        and bool(_EVENT_ID.fullmatch(state.expected_checkpoint))
                    )
                )
            )
            return state

        def preflight(_check: Callable[[], float]) -> None:
            if self._diverged:
                fail_integrity(CheckpointDivergenceError)
            if not mailbox._path.is_file():
                fail_integrity()

        # The preflight can race a new hold. Always re-read the private record
        # and public authority inside the serialized decision below.
        mailbox.session._review(preflight)
        initial: Authority | None = None
        try:
            initial = observe()
        except Exception:
            if not self._require_witness:
                raise
        if initial is None:

            def audit_preflight(_check: Callable[[], float]) -> NoReturn:
                _try_audit_integrity(mailbox)
                raise ReviewIntegrityError("Private review unavailable")

            mailbox.session._review(audit_preflight)
            raise ReviewIntegrityError("Private review unavailable")

        def inspect(check: Callable[[], float]) -> None:
            if self._diverged:
                fail_integrity(CheckpointDivergenceError)
            if not mailbox._path.is_file():
                fail_integrity()
            attempted = False
            unavailable = False
            observed_store: list[str] = []
            try:
                with _transaction(
                    mailbox._path,
                    create=False,
                    expected_store_id=mailbox._store_id,
                    observed_store_id=observed_store,
                ) as db:
                    identity, generation, _previous, current_cp, holds = _load_book(db, scope)
                    if (
                        self._diverged
                        or current_cp != self._checkpoint
                        or (self._generation is not None and generation < self._generation)
                    ):
                        raise ReviewIntegrityError("Private review unavailable")
                    state: Authority | None = None
                    try:
                        state = observe()
                    except Exception:
                        if not self._require_witness:
                            raise
                    if state is None:
                        raise ReviewIntegrityError("Private review unavailable")
                    _require(initial.account == state.account)
                    has_initial_cp = initial.expected_checkpoint is not None
                    has_state_cp = state.expected_checkpoint is not None
                    if has_initial_cp != has_state_cp:
                        raise ReviewIntegrityError("Private review unavailable")
                    if has_initial_cp and (
                        initial.expected_checkpoint != current_cp
                        or state.expected_checkpoint != current_cp
                    ):
                        raise ReviewIntegrityError("Private review unavailable")
                    if (
                        self._require_witness
                        and self._verify_checkpoint is None
                        and not has_state_cp
                    ):
                        raise ReviewIntegrityError("Private review unavailable")
                    if self._verify_checkpoint is not None:
                        try:
                            witness_ok = self._verify_checkpoint(current_cp, generation) is True
                        except Exception:
                            witness_ok = False
                        if not witness_ok:
                            raise ReviewIntegrityError("Private review unavailable")
                    valid_until = None
                    mutated = False
                    if operation == "hold":
                        row = db.execute(
                            """SELECT 1 FROM task_events
                               WHERE scope=? AND event_id=? AND sender=? AND kind='finding'
                               AND revision=? AND version=? AND linked_at IS NOT NULL""",
                            (
                                mailbox._scope,
                                event_id,
                                _key(mailbox._actor),
                                target.head,
                                str(target.version),
                            ),
                        ).fetchone()
                        _require(row is not None)
                        existing = db.execute(
                            "SELECT head,holder FROM task_review_holds WHERE scope=? AND event_id=?",
                            (scope, event_id),
                        ).fetchone()
                        if existing is not None:
                            _require(tuple(existing) == (target.head, state.account))
                        else:
                            db.execute(
                                """INSERT INTO task_review_holds(scope,event_id,head,holder)
                                   VALUES(?,?,?,?)""",
                                (scope, event_id, target.head, state.account),
                            )
                            mutated = True
                    elif operation == "verify":
                        valid_until = state.verify(event_id)
                        updated = db.execute(
                            """UPDATE task_review_holds SET verified_candidate=?,verifier=?,verified_until=?
                               WHERE scope=? AND event_id=?""",
                            (candidate, state.account, valid_until, scope, event_id),
                        )
                        _require(updated.rowcount == 1)
                        mutated = True
                    else:
                        valid_until = state.check_public()
                        for _eid, _head, _holder, verified, verifier, expiry in holds:
                            _require(
                                verified == candidate
                                and state.independent(verifier)
                                and type(expiry) is int
                                and expiry > 0
                            )
                            valid_until = min(valid_until, expiry)
                    if mutated:
                        next_generation = generation + 1
                        next_holds = _read_holds(db, scope)
                        checkpoint = _book_digest(
                            scope, identity, next_generation, current_cp, next_holds
                        )
                        db.execute(
                            """UPDATE task_review_books
                               SET generation=?,prev_checkpoint=?,last_checkpoint=?
                               WHERE scope=?""",
                            (next_generation, current_cp, checkpoint, scope),
                        )
                    else:
                        next_generation = generation
                        checkpoint = current_cp
                    now = check()
                    _require(
                        now - _MAX_AGE_SECONDS <= initial.observed_at <= state.observed_at <= now
                    )
                    _require(valid_until is None or now < valid_until)
                    if mutated and self._persist_checkpoint is not None:
                        attempted = True
                        self._persist_checkpoint(checkpoint)
            except BaseException as exc:
                if attempted:
                    self._diverged = True
                    _try_audit_integrity(mailbox)
                    if isinstance(exc, Exception):
                        raise CheckpointDivergenceError(
                            "Checkpoint persistence outcome uncertain; reconciliation required"
                        ) from exc
                    raise
                if isinstance(exc, MailboxUnavailableError):
                    _try_audit_integrity(mailbox)
                    unavailable = True
                else:
                    if isinstance(exc, ReviewIntegrityError):
                        _try_audit_integrity(mailbox)
                    raise
            if unavailable:
                raise ReviewIntegrityError("Private review unavailable")
            if mailbox._store_id is None and observed_store:
                mailbox._store_id = observed_store[0]
            self._checkpoint = checkpoint
            self._generation = next_generation

        mailbox.session._review(inspect)
