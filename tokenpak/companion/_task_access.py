# SPDX-License-Identifier: Apache-2.0
"""Single-owner, in-process task service for the opt-in companion pilot.

The trusted host supplies an immutable policy, verified caller and audit sink.
Neither the host interfaces nor Python callbacks are tool arguments. No journal,
Pak, filesystem or environment lookup can turn a path into a grant.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import astuple, dataclass, replace
from enum import Enum
from math import isfinite
from threading import Lock
from typing import TypeVar

__all__: list[str] = []

_T = TypeVar("_T")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")


def _ids(*values: str) -> None:
    if not all(type(value) is str and _ID.fullmatch(value) for value in values):
        raise ValueError("Expected opaque identifiers")


def _positive(value: int) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError("Expected a positive integer")


class Right(Enum):
    DISCOVER = "discover"
    READ = "read"
    SEND = "send"
    ARTIFACT = "artifact"
    FORWARD = "forward"
    REVIEW = "review"
    POLICY = "policy"
    DEPLOY = "deploy"


def _rights(values: frozenset[Right]) -> None:
    if type(values) is not frozenset or any(type(v) is not Right for v in values):
        raise ValueError("Expected a fixed set of rights")


@dataclass(frozen=True)
class Task:
    organization: str
    workspace: str
    project: str
    repository: str
    work_item: str
    task_id: str

    def __post_init__(self) -> None:
        _ids(*astuple(self))


@dataclass(frozen=True)
class Actor:
    principal: str
    client: str
    session: str
    role: str

    def __post_init__(self) -> None:
        _ids(*astuple(self))


@dataclass(frozen=True)
class Assignment:
    actor: Actor
    expires_at: int
    rights: frozenset[Right] = frozenset()

    def __post_init__(self) -> None:
        if type(self.actor) is not Actor:
            raise ValueError("Missing identity")
        _positive(self.expires_at)
        _rights(self.rights)


@dataclass(frozen=True)
class Resource:
    """Metadata of an explicitly shared item. The task pointer uses its task ID."""

    task: Task
    resource_id: str
    owner: str
    expires_at: int
    grants: frozenset[tuple[Actor, Right]] = frozenset()
    artifact: bool = False
    forwards: frozenset[tuple[Actor, str]] = frozenset()

    def __post_init__(self) -> None:
        _ids(self.resource_id, self.owner)
        _positive(self.expires_at)
        if type(self.task) is not Task or type(self.artifact) is not bool:
            raise ValueError("Missing resource scope or kind")
        if type(self.grants) is not frozenset or type(self.forwards) is not frozenset:
            raise ValueError("Mutable resource grants")
        for actor, right in self.grants:
            if type(actor) is not Actor or type(right) is not Right:
                raise ValueError("Invalid grant")
        for actor, destination in self.forwards:
            if type(actor) is not Actor:
                raise ValueError("Invalid recipient")
            _ids(destination)


@dataclass(frozen=True)
class Policy:
    """Each version replaces the complete assignment set for one work item."""

    task: Task
    version: int
    delegator: str
    organization_rights: frozenset[Right] = frozenset()
    delegated_rights: frozenset[Right] = frozenset()
    assignments: tuple[Assignment, ...] = ()
    resources: tuple[Resource, ...] = ()

    def __post_init__(self) -> None:
        _ids(self.delegator)
        _positive(self.version)
        _rights(self.organization_rights)
        _rights(self.delegated_rights)
        if type(self.task) is not Task:
            raise ValueError("Missing task")
        if type(self.assignments) is not tuple or type(self.resources) is not tuple:
            raise ValueError("Mutable policy")
        if any(type(a) is not Assignment for a in self.assignments):
            raise ValueError("Invalid assignment")
        if any(type(r) is not Resource or r.task != self.task for r in self.resources):
            raise ValueError("Unrelated resource")
        if len({(a.actor.client, a.actor.session) for a in self.assignments}) != len(
            self.assignments
        ):
            raise ValueError("Duplicate assignment")
        if len({r.resource_id for r in self.resources}) != len(self.resources):
            raise ValueError("Duplicate resource")


@dataclass(frozen=True)
class Decision:
    time: float
    task: Task
    version: int
    actor: Actor | None
    action: str
    resource_id: str | None
    allowed: bool
    recipient: Actor | None = None
    destination: str | None = None


@dataclass(frozen=True)
class TaskSession:
    _service: TaskService
    _assignment: Assignment
    _version: int
    _membership: object
    _current_session: Callable[[], str]

    def pointer(self) -> tuple[str, int]:
        """Only this operation can return information after reassignment."""
        return self._service._pointer(self)

    def run(
        self,
        right: Right,
        resource_id: str,
        operation: Callable[[], _T],
        *,
        recipient: Actor | None = None,
        destination: str | None = None,
    ) -> _T:
        """Run the host's operation while its exact resource and policy stay current."""
        service = self._service
        with service._lock:
            now = service._now()
            resource = service._resources.get(resource_id) if type(resource_id) is str else None
            allowed = (
                type(right) is Right
                and right is not Right.DISCOVER
                and self._version == service._policy.version
                and service._current(self, now)
                and resource is not None
                and service._permits(self._assignment.actor, resource, right, now)
                and service._delivery(
                    self._assignment.actor, resource, right, recipient, destination, now
                )
            )
            service._check(
                now,
                self._assignment.actor,
                right.value if type(right) is Right else "invalid",
                resource,
                allowed,
                recipient=recipient if allowed else None,
                destination=destination if allowed else None,
            )
            return operation()


class TaskService:
    """One live policy authority. The host alone binds callers and replaces grants."""

    def __init__(
        self,
        policy: Policy,
        *,
        audit: Callable[[Decision], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._lock = Lock()
        self._audit = audit
        self._clock = clock
        self._members: dict[Actor, object] = {}
        self._assignments: dict[Actor, Assignment] = {}
        self._install(policy, self._now())

    def _now(self) -> float:
        now = self._clock()
        if type(now) not in (int, float) or not isfinite(now) or now < 0:
            raise PermissionError("Task clock unavailable")
        return now

    def _install(self, policy: Policy, now: float) -> None:
        members = {}
        for assignment in policy.assignments:
            actor = assignment.actor
            prior = self._assignments.get(actor)
            members[actor] = self._members[actor] if prior and prior.expires_at > now else object()
        self._policy = policy
        self._members = members
        self._assignments = {a.actor: a for a in policy.assignments}
        self._resources = {r.resource_id: r for r in policy.resources}

    def replace(self, policy: Policy) -> None:
        """Serialize a policy change against use. Revocation survives an audit failure."""
        with self._lock:
            old = self._policy
            if (
                policy.version <= old.version
                or replace(old.task, task_id=policy.task.task_id) != policy.task
            ):
                raise ValueError("Policy must advance the same work item")
            now = self._now()
            removed = self._assignments.keys() - {a.actor for a in policy.assignments}
            self._install(policy, now)
            for actor in removed:
                self._check(now, actor, "revoke", None, True)

    def bind(
        self, task: Task, actor: Actor, version: int, *, current_session: Callable[[], str]
    ) -> TaskSession:
        """Called only with identity verified by the host, never client-supplied fields."""
        with self._lock:
            now = self._now()
            assignment = self._assignments.get(actor) if type(actor) is Actor else None
            allowed = (
                type(version) is int
                and version == self._policy.version
                and type(task) is Task
                and task == self._policy.task
                and assignment is not None
                and assignment.expires_at > now
                and current_session() == actor.session
            )
            self._check(now, actor if type(actor) is Actor else None, "bind", None, allowed)
            return TaskSession(
                self, self._assignments[actor], version, self._members[actor], current_session
            )

    def _check(
        self,
        now: float,
        actor: Actor | None,
        action: str,
        resource: Resource | None,
        allowed: bool,
        *,
        recipient: Actor | None = None,
        destination: str | None = None,
    ) -> None:
        self._audit(
            Decision(
                now,
                self._policy.task,
                self._policy.version,
                actor,
                action,
                resource.resource_id if resource else None,
                allowed,
                recipient,
                destination,
            )
        )
        if not allowed:
            raise PermissionError("Task access denied")

    def _current(self, session: TaskSession, now: float) -> bool:
        return (
            session._assignment.expires_at > now
            and self._members.get(session._assignment.actor) is session._membership
            and session._current_session() == session._assignment.actor.session
        )

    def _pointer(self, session: TaskSession) -> tuple[str, int]:
        with self._lock:
            now = self._now()
            task_id = self._policy.task.task_id
            root = self._resources.get(task_id)
            actor = session._assignment.actor
            allowed = (
                self._current(session, now)
                and root is not None
                and not root.artifact
                and self._permits(actor, root, Right.DISCOVER, now)
            )
            self._check(now, actor, Right.DISCOVER.value, root, allowed)
            return task_id, self._policy.version

    def _permits(self, actor: Actor, resource: Resource, right: Right, now: float) -> bool:
        assignment = self._assignments.get(actor)
        return (
            assignment is not None
            and now < min(assignment.expires_at, resource.expires_at)
            and right in self._policy.organization_rights
            and right in self._policy.delegated_rights
            and right in assignment.rights
            and (actor, right) in resource.grants
            and (right is not Right.READ or not resource.artifact)
            and (right is not Right.ARTIFACT or resource.artifact)
        )

    def _delivery(
        self,
        sender: Actor,
        resource: Resource,
        right: Right,
        recipient: Actor | None,
        destination: str | None,
        now: float,
    ) -> bool:
        if right not in (Right.SEND, Right.FORWARD):
            return recipient is None and destination is None
        access = Right.ARTIFACT if resource.artifact else Right.READ
        if type(recipient) is not Actor or not self._permits(recipient, resource, access, now):
            return False
        if right is Right.SEND:
            return destination is None and not resource.artifact
        return (
            type(destination) is str
            and (recipient, destination) in resource.forwards
            and self._permits(sender, resource, access, now)
        )
