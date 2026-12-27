# SPDX-License-Identifier: Apache-2.0
"""Single-owner, in-process task service for the opt-in companion pilot.

The trusted host supplies an immutable policy, verified caller and audit sink.
Neither the host interfaces nor Python callbacks are tool arguments. No journal,
Pak, filesystem or environment lookup can turn a path into a grant.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import astuple, dataclass, replace
from enum import Enum
from math import isfinite
from threading import Lock, local
from typing import TypeVar

__all__: list[str] = []

_T = TypeVar("_T")
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
_FOLDER = re.compile(r"[0-9a-f]{64}")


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
    CAPTURE = "capture"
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
    folders: frozenset[tuple[str, str]] = frozenset()  # Project and ID, for all projects.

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
        if type(self.folders) is not frozenset:
            raise ValueError("Mutable folders")
        for project, folder in self.folders:
            _ids(project)
            if type(folder) is not str or not _FOLDER.fullmatch(folder):
                raise ValueError("Expected a folder ID")

    def owns(self, folder: str | None) -> bool:
        """Whether *folder* belongs to the project of the task, and to no other."""
        return {project for project, item in self.folders if item == folder} == {self.task.project}


@dataclass(frozen=True)
class Decision:
    time: float | None
    task: Task
    version: int
    actor: Actor | None
    action: str
    resource_id: str | None
    allowed: bool
    recipient: Actor | None = None
    destination: str | None = None
    binding_version: int | None = None


@dataclass(frozen=True, slots=True)
class _Binding:
    assignment: Assignment
    version: int
    membership: object
    session_matches: Callable[[float, str, Resource | None], bool]


class _ReentryError(RuntimeError):
    """A callback tried to change or use its own locked task service."""


class TaskSession:
    """Opaque handle. Only the host's audited bind supplies a current binding."""

    __slots__ = ("__service", "__binding")

    def __init__(self, service: TaskService, binding: _Binding) -> None:
        self.__service = service
        self.__binding = binding

    def pointer(self) -> tuple[str, int]:
        """Only this operation can return information after reassignment."""
        return self.__service._pointer(self.__binding)

    def discover(
        self,
        source: Callable[[], Iterator[tuple[Resource, _T]]],
        projection: Callable[[list[_T]], dict],
    ) -> dict:
        """Project shared summaries while one version of the grants is current."""
        service = self.__service
        binding = self.__binding
        actor = binding.assignment.actor
        with service._locked():
            root = service._resources.get(service._policy.task.task_id)
            now = service._access_time(
                actor, "related_sessions", root, binding_version=binding.version
            )
            allowed = (
                binding.version == service._policy.version
                and service._current(binding, now, "related_sessions", root)
                and root is not None
                and not root.artifact
                and service._permits(actor, root, Right.DISCOVER, now)
            )
            service._check(
                now, actor, "related_sessions", root, allowed, binding_version=binding.version
            )
            visible = []
            for item, summary in source():
                if (
                    type(item) is Resource
                    and not item.artifact
                    and service._resources.get(item.resource_id) == item
                    and service._permits(actor, item, Right.DISCOVER, now)
                    and service._permits(actor, item, Right.READ, now)
                ):
                    service._check(now, actor, "read", item, True, binding_version=binding.version)
                    visible.append(summary)
            return projection(visible)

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
        service = self.__service
        binding = self.__binding
        actor = binding.assignment.actor
        with service._locked():
            resource = service._resources.get(resource_id) if type(resource_id) is str else None
            action = right.value if type(right) is Right else "invalid"
            now = service._access_time(actor, action, resource, binding_version=binding.version)
            allowed = (
                type(right) is Right
                and right is not Right.DISCOVER
                and binding.version == service._policy.version
                and service._current(binding, now, action, resource)
                and resource is not None
                and service._permits(actor, resource, right, now)
                and service._delivery(actor, resource, right, recipient, destination, now)
            )
            service._check(
                now,
                actor,
                action,
                resource,
                allowed,
                recipient=recipient if allowed else None,
                destination=destination if allowed else None,
                binding_version=binding.version,
            )
            return operation()

    def _review(self, operation: Callable[[Callable[[], float]], _T]) -> _T:
        """Keep a private review transaction under one policy, including its final check."""
        return self._checked("review", None, Right.REVIEW, lambda c: operation(lambda: c()[0]))

    def _capture(
        self,
        source_id: str,
        operation: Callable[[Callable[[], tuple[float, int, int]]], _T],
        folders: tuple[str | None, ...],
    ) -> _T:
        """Keep an evidence transaction under the permission for its exact source.

        All *folders* must belong to the project of the task.
        The check returns the time, the end of the source and the end of the membership.
        """
        return self._checked("capture", source_id, Right.CAPTURE, operation, folders)

    def _checked(
        self,
        action: str,
        resource_id: str | None,
        right: Right,
        operation: Callable[[Callable[[], tuple[float, int, int]]], _T],
        folders: tuple[str | None, ...] = (),
    ) -> _T:
        service = self.__service
        binding = self.__binding
        actor = binding.assignment.actor
        active = False

        def check() -> tuple[float, int, int]:
            if not active or not getattr(service._thread, "busy", False):
                raise PermissionError("Task transaction ended")
            item = service._resources.get(resource_id or service._policy.task.task_id)
            now = service._access_time(actor, action, item, binding_version=binding.version)
            allowed = (
                binding.version == service._policy.version
                and service._current(binding, now, action, item)
                and item is not None
                and service._permits(actor, item, Right.READ, now)
                and service._permits(actor, item, right, now)
                and all(service._policy.owns(folder) for folder in folders)
            )
            service._check(now, actor, action, item, allowed, binding_version=binding.version)
            assert item is not None
            return now, item.expires_at, binding.assignment.expires_at

        with service._locked():
            active = True
            try:
                check()
                return operation(check)
            finally:
                active = False

    def _audit_review_integrity(self) -> None:
        """Record a review integrity/witness/divergence failure while inside _review."""
        service = self.__service
        binding = self.__binding
        if not getattr(service._thread, "busy", False):
            raise PermissionError("Review transaction ended")
        actor = binding.assignment.actor
        root = service._resources.get(service._policy.task.task_id)
        now, signal = service._now()
        event = Decision(
            now,
            service._policy.task,
            service._policy.version,
            actor,
            "review_integrity",
            root.resource_id if root else None,
            False,
            binding_version=binding.version,
        )
        service._audit_events((event,), signal)

    def read_evidence(
        self,
        sender: Actor,
        destination: str,
        digests: tuple[str, ...],
        operation: Callable[[], _T],
    ) -> _T:
        """Deliver one local attachment under all of its source grants together."""
        service = self.__service
        binding = self.__binding
        recipient = binding.assignment.actor

        def check() -> None:
            root = service._resources.get(service._policy.task.task_id)
            now = service._access_time(recipient, "evidence", root, binding_version=binding.version)
            allowed = (
                bool(digests)
                and binding.version == service._policy.version
                and service._current(binding, now, "evidence", root)
                and root is not None
                and service._permits(recipient, root, Right.READ, now)
                and service._permits(sender, root, Right.SEND, now)
            )
            service._check(
                now, recipient, "evidence", root, allowed, binding_version=binding.version
            )
            for digest in digests:
                item = service._resources.get(digest)
                service._check(
                    now,
                    recipient,
                    "artifact",
                    item,
                    item is not None and service._permits(recipient, item, Right.ARTIFACT, now),
                    binding_version=binding.version,
                )
                allowed = (
                    item is not None
                    and service._permits(sender, item, Right.FORWARD, now)
                    and service._delivery(sender, item, Right.FORWARD, recipient, destination, now)
                )
                service._check(
                    now,
                    sender,
                    "forward",
                    item,
                    allowed,
                    binding_version=binding.version,
                    recipient=recipient if allowed else None,
                    destination=destination if allowed else None,
                )

        with service._locked():
            check()
            try:
                result = operation()
            except Exception:
                root = service._resources.get(service._policy.task.task_id)
                now = service._access_time(
                    recipient, "evidence", root, binding_version=binding.version
                )
                service._check(
                    now, recipient, "evidence", root, False, binding_version=binding.version
                )
                raise
            # Local storage may have blocked while the session or a grant expired.
            check()
            return result


class TaskService:
    """One live policy authority. The host alone binds callers and replaces grants."""

    def __init__(
        self,
        policy: Policy,
        *,
        audit: Callable[[Decision], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        if type(policy) is not Policy:
            raise ValueError("Missing policy")
        self._lock = Lock()
        self._thread = local()
        self._audit = audit
        self._clock = clock
        self._policy = policy
        self._audited_assignments: tuple[Assignment, ...] = ()
        self._last_now: float = 0
        self._members: dict[Actor, object] = {}
        self._assignments: dict[Actor, Assignment] = {}
        self._resources: dict[str, Resource] = {}
        with self._locked():
            now, signal = self._now()
            if now is None:
                self._audit_policy(None, False, (), signal)
                raise PermissionError("Task clock unavailable")
            self._install(policy, now)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        # Invoking an operation recursively under an RLock would let the handler
        # change its grants before the original operation returns.
        if getattr(self._thread, "busy", False):
            raise _ReentryError("A task callback cannot re-enter its service")
        with self._lock:
            self._thread.busy = True
            try:
                yield
            finally:
                self._thread.busy = False

    def _now(self) -> tuple[float | None, BaseException | None]:
        try:
            now = self._clock()
            # All callers hold the service lock. A backwards jump is an outage
            # until this clock reaches the last time we used for a decision.
            if type(now) in (int, float) and isfinite(now) and now >= self._last_now:
                self._last_now = now
                return now, None
        except Exception:
            # Keep exception details out of both the denial and its context.
            return None, None
        except BaseException as signal:
            # Delay shutdown only long enough to suspend a valid replacement
            # and attempt its audit, or to record the unsuccessful operation.
            return None, signal
        return None, None

    def _access_time(
        self,
        actor: Actor | None,
        action: str,
        resource: Resource | None,
        *,
        binding_version: int | None,
    ) -> float:
        now, signal = self._now()
        if now is None:
            self._check(
                None,
                actor,
                action,
                resource,
                False,
                binding_version=binding_version,
                failure=signal,
            )
            raise PermissionError("Task clock unavailable")
        return now

    def _install(self, policy: Policy, now: float) -> None:
        assignments = {a.actor: a for a in policy.assignments}
        resources = {r.resource_id: r for r in policy.resources}
        # The latest attempted version prevents replay but may never have
        # granted access. Compare with the last completely audited install.
        removed = tuple(a.actor for a in self._audited_assignments if a.actor not in assignments)
        members = {}
        for assignment in policy.assignments:
            actor = assignment.actor
            prior = self._assignments.get(actor)
            members[actor] = self._members[actor] if prior and prior.expires_at > now else object()
        # Keep the version once audit begins, but publish no grants until
        # every audit callback succeeds. An interrupted sink leaves access
        # suspended even if the host catches the interruption and continues.
        self._suspend()
        self._policy = policy
        self._audit_policy(now, True, removed)
        self._audited_assignments = policy.assignments
        self._members = members
        self._resources = resources
        self._assignments = assignments

    def _audit_policy(
        self,
        now: float | None,
        installed: bool,
        removed: tuple[Actor, ...],
        failure: BaseException | None = None,
    ) -> None:
        task, version = self._policy.task, self._policy.version
        events = [Decision(now, task, version, None, "install", None, installed)]
        events.extend(
            Decision(now, task, version, actor, "revoke", None, True) for actor in removed
        )
        self._audit_events(events, failure)

    def _audit_events(
        self, events: Iterable[Decision], failure: BaseException | None = None
    ) -> None:
        for event in events:
            try:
                self._audit(event)
            except BaseException as error:
                # Attempt every removal before propagating the first interruption.
                # An earlier ordinary sink error must not mask a shutdown signal.
                if failure is None or (
                    isinstance(failure, Exception) and not isinstance(error, Exception)
                ):
                    failure = error
        if failure is not None:
            raise failure

    def _suspend(self) -> None:
        self._assignments.clear()
        self._members.clear()
        self._resources.clear()

    def replace(self, policy: Policy) -> None:
        """Serialize a policy change against use. Revocation survives an audit failure."""
        with self._locked():
            old = self._policy
            now, signal = self._now()
            if (
                type(policy) is not Policy
                or policy.version <= old.version
                or replace(old.task, task_id=policy.task.task_id) != policy.task
            ):
                self._audit_policy(now, False, (), signal)
                raise ValueError("Policy must advance the same work item")
            if now is None:
                # A failed revocation must not resurrect old grants once time
                # recovers. Keep the previous version so the host can retry.
                removed = tuple(self._assignments)
                self._suspend()
                self._audit_policy(None, False, removed, signal)
                raise PermissionError("Task clock unavailable")
            self._install(policy, now)

    def bind(
        self, task: Task, actor: Actor, version: int, *, current_session: Callable[[], str]
    ) -> TaskSession:
        """Called only with identity verified by the host, never client-supplied fields."""
        live = True

        def session_matches(now: float, action: str, resource: Resource | None) -> bool:
            # Losing proof of identity permanently invalidates this binding.
            # Report lookup failures through the ordinary audited denial path.
            nonlocal live
            if not live:
                return False
            live = False
            try:
                observed = current_session()
            except BaseException as failure:
                if isinstance(failure, Exception) and not isinstance(failure, _ReentryError):
                    return False
                # Interruptions and re-entry must propagate, but the failed
                # attempt still needs its ordinary denial record.
                denial = Decision(
                    now,
                    self._policy.task,
                    self._policy.version,
                    actor,
                    action,
                    resource.resource_id if resource else None,
                    False,
                    binding_version=version,
                )
                self._audit_events((denial,), failure)
                raise
            live = type(observed) is str and observed == actor.session
            return live

        with self._locked():
            identity = actor if type(actor) is Actor else None
            requested = version if type(version) is int and version > 0 else None
            now = self._access_time(identity, "bind", None, binding_version=requested)
            assignment = self._assignments.get(actor) if identity is not None else None
            allowed = (
                type(version) is int
                and version == self._policy.version
                and type(task) is Task
                and task == self._policy.task
                and assignment is not None
                and assignment.expires_at > now
                and session_matches(now, "bind", None)
            )
            self._check(now, identity, "bind", None, allowed, binding_version=requested)
            binding = _Binding(
                self._assignments[actor], version, self._members[actor], session_matches
            )
            return TaskSession(self, binding)

    def _check(
        self,
        now: float | None,
        actor: Actor | None,
        action: str,
        resource: Resource | None,
        allowed: bool,
        *,
        binding_version: int | None,
        recipient: Actor | None = None,
        destination: str | None = None,
        failure: BaseException | None = None,
    ) -> None:
        event = Decision(
            now,
            self._policy.task,
            self._policy.version,
            actor,
            action,
            resource.resource_id if resource else None,
            allowed,
            recipient,
            destination,
            binding_version,
        )
        self._audit_events((event,), failure)
        if not allowed:
            raise PermissionError("Task access denied")

    def _current(
        self, binding: _Binding, now: float, action: str, resource: Resource | None
    ) -> bool:
        return (
            binding.assignment.expires_at > now
            and self._members.get(binding.assignment.actor) is binding.membership
            and binding.session_matches(now, action, resource)
        )

    def _pointer(self, binding: _Binding) -> tuple[str, int]:
        with self._locked():
            task_id = self._policy.task.task_id
            root = self._resources.get(task_id)
            actor = binding.assignment.actor
            now = self._access_time(
                actor, Right.DISCOVER.value, root, binding_version=binding.version
            )
            allowed = (
                self._current(binding, now, Right.DISCOVER.value, root)
                and root is not None
                and not root.artifact
                and self._permits(actor, root, Right.DISCOVER, now)
            )
            self._check(
                now, actor, Right.DISCOVER.value, root, allowed, binding_version=binding.version
            )
            return task_id, self._policy.version

    def _permits(self, actor: Actor, resource: Resource, right: Right, now: float) -> bool:
        assignment = self._assignments.get(actor)
        return (
            assignment is not None
            and right not in (Right.POLICY, Right.DEPLOY)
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
