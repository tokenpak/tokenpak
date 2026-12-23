# SPDX-License-Identifier: Apache-2.0
"""A task-bound operation needs the current grant at the point of use."""

from dataclasses import replace
from threading import Event, Thread

import pytest

from tokenpak.companion._task_access import (
    Actor,
    Assignment,
    Policy,
    Resource,
    Right,
    Task,
    TaskService,
)
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.mcp import server

TASK = Task("org", "workspace", "project", "repo", "issue-7", "task-1")
BUILDER = Actor("builder", "client-a", "session-1", "implementer")
REVIEWER = Actor("reviewer", "client-b", "session-2", "reviewer")
ALL = frozenset(Right)
GRANTS = frozenset((actor, right) for actor in (BUILDER, REVIEWER) for right in ALL)
ROOT = Resource(TASK, "task-1", "owner", 200, GRANTS, forwards=frozenset({(REVIEWER, "provider")}))
FILE = Resource(TASK, "file", "owner", 150, GRANTS, artifact=True)
POLICY = Policy(
    task=TASK,
    version=1,
    delegator="owner",
    organization_rights=ALL,
    delegated_rights=ALL,
    assignments=(Assignment(BUILDER, 180, ALL), Assignment(REVIEWER, 190, ALL)),
    resources=(ROOT, FILE),
)
SECRET = "private journal text"


def _bind(service, task, actor, version):
    return service.bind(task, actor, version, current_session=lambda: actor.session)


@pytest.fixture
def local():
    records = []
    now = [100]
    service = TaskService(POLICY, audit=records.append, clock=lambda: now[0])
    return service, records, now


@pytest.mark.parametrize(
    "field", ["organization", "workspace", "project", "repository", "work_item", "task_id"]
)
def test_similar_names_and_shared_paths_do_not_bind_another_scope(
    local, field, tmp_path, monkeypatch
):
    service, records, _ = local
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PROJECT", "project")
    other = replace(TASK, **{field: "other"})
    with pytest.raises(PermissionError):
        _bind(service, other, BUILDER, 1)
    with pytest.raises(ValueError):
        replace(POLICY, resources=(replace(ROOT, task=other),))
    assert not records[-1].allowed
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("field", ["principal", "client", "session", "role"])
def test_binding_requires_the_whole_identity(local, field):
    service, _, _ = local
    with pytest.raises(PermissionError):
        _bind(service, TASK, replace(BUILDER, **{field: "other"}), 1)


@pytest.mark.parametrize("right", list(Right))
@pytest.mark.parametrize(
    "layer", ["organization_rights", "delegated_rights", "assignment", "resource"]
)
def test_every_grant_is_independent_and_intersected(right, layer):
    rights = ALL - {right}
    if layer == "assignment":
        policy = replace(
            POLICY, assignments=(Assignment(BUILDER, 180, rights), POLICY.assignments[1])
        )
    elif layer == "resource":
        policy = replace(
            POLICY,
            resources=tuple(replace(r, grants=r.grants - {(BUILDER, right)}) for r in (ROOT, FILE)),
        )
    else:
        policy = replace(POLICY, **{layer: rights})
    service = TaskService(policy, audit=lambda event: None, clock=lambda: 100)
    session = _bind(service, TASK, BUILDER, 1)
    with pytest.raises(PermissionError):
        if right is Right.DISCOVER:
            session.pointer()
        else:
            session.run(
                right,
                "file" if right is Right.ARTIFACT else "task-1",
                lambda: pytest.fail("operation ran"),
                **_address(right),
            )


def _address(right):
    if right is Right.FORWARD:
        return {"recipient": REVIEWER, "destination": "provider"}
    return {"recipient": REVIEWER} if right is Right.SEND else {}


def test_only_known_resources_and_current_grants_are_usable(local):
    service, records, now = local
    session = _bind(service, TASK, BUILDER, 1)
    assert session.pointer() == ("task-1", 1)
    assert session.run(Right.READ, "task-1", lambda: SECRET) == SECRET
    assert session.run(Right.ARTIFACT, "file", lambda: SECRET) == SECRET
    for action, resource in (
        (Right.READ, "file"),
        (Right.ARTIFACT, "task-1"),
        (Right.READ, SECRET),
        (SECRET, "task-1"),
    ):
        with pytest.raises(PermissionError):
            session.run(action, resource, lambda: pytest.fail("unavailable"))
    now[0] = 150
    with pytest.raises(PermissionError):
        session.run(Right.ARTIFACT, "file", lambda: SECRET)
    now[0] = 180
    with pytest.raises(PermissionError):
        session.pointer()
    assert SECRET not in repr(records)
    assert {e.allowed for e in records} == {True, False}
    assert records[-1].actor == BUILDER
    assert records[-1].time == 180
    assert records[-1].version == 1


def test_reassignment_returns_only_a_permitted_pointer_and_blocks_replay(local):
    service, records, _ = local
    session = _bind(service, TASK, BUILDER, 1)
    replacement = replace(TASK, task_id="task-2")
    root = replace(ROOT, task=replacement, resource_id="task-2")
    updated = replace(POLICY, version=2, task=replacement, resources=(root,))
    service.replace(updated)
    assert session.pointer() == ("task-2", 2)
    with pytest.raises(PermissionError):
        session.run(Right.SEND, "task-2", lambda: pytest.fail("stale write"), recipient=REVIEWER)
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 1)
    new = _bind(service, replacement, BUILDER, 2)
    assert new.run(Right.SEND, "task-2", lambda: "sent", recipient=REVIEWER) == "sent"
    service.replace(replace(updated, version=3, resources=(replace(root, grants=frozenset()),)))
    with pytest.raises(PermissionError):
        session.pointer()
    service.replace(replace(updated, version=4, assignments=(POLICY.assignments[1],)))
    with pytest.raises(PermissionError):
        new.pointer()
    service.replace(replace(updated, version=5))
    for old in (session, new):
        with pytest.raises(PermissionError):
            old.pointer()
        with pytest.raises(PermissionError):
            old.run(Right.READ, "task-2", lambda: pytest.fail("replay"))
    assert any(r.action == "revoke" and r.actor == BUILDER for r in records)


def test_forward_needs_read_recipient_and_destination(local):
    service, records, _ = local
    forwards = frozenset({(REVIEWER, "provider")})
    file = replace(FILE, forwards=forwards)
    for i, grants in enumerate(
        (GRANTS, GRANTS - {(REVIEWER, Right.ARTIFACT)}, GRANTS - {(BUILDER, Right.ARTIFACT)}), 2
    ):
        service.replace(replace(POLICY, version=i, resources=(ROOT, replace(file, grants=grants))))
        session = _bind(service, TASK, BUILDER, i)
        for recipient, dest in [
            (BUILDER, "provider"),
            (REVIEWER, SECRET),
            (REVIEWER, "provider"),
        ]:
            if grants == GRANTS and recipient == REVIEWER and dest == "provider":
                assert (
                    session.run(
                        Right.FORWARD, "file", lambda: "ok", recipient=recipient, destination=dest
                    )
                    == "ok"
                )
            else:
                with pytest.raises(PermissionError):
                    session.run(
                        Right.FORWARD,
                        "file",
                        lambda: pytest.fail("forwarded"),
                        recipient=recipient,
                        destination=dest,
                    )

    assert SECRET not in repr(records)
    assert [
        (r.recipient, r.destination) for r in records if r.action == "forward" and r.allowed
    ] == [(REVIEWER, "provider")]


@pytest.mark.parametrize("version", [True, 1.0, "1", None, 0, -1, float("nan"), float("inf")])
def test_invalid_or_old_assignment_never_authorizes(local, version):
    service, _, _ = local
    with pytest.raises(ValueError):
        replace(POLICY, version=version)
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, version)


def test_audit_failure_stops_delivery_and_a_failed_revocation_stays_closed():
    records = []

    def audit(event):
        if event.action != "bind":
            raise OSError("audit unavailable")
        records.append(event)

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    session = _bind(service, TASK, BUILDER, 1)
    with pytest.raises(OSError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("unaudited"))
    with pytest.raises(OSError):
        service.replace(replace(POLICY, version=2, assignments=()))
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 1)


def test_policy_cannot_roll_back_or_move_the_service(local):
    service, _, _ = local
    with pytest.raises(ValueError):
        service.replace(POLICY)
    with pytest.raises(ValueError):
        service.replace(
            replace(POLICY, version=2, task=replace(TASK, project="different"), resources=())
        )


def test_host_binding_is_unavailable_to_client_calls_and_follows_live_session(
    local, tmp_path, monkeypatch
):
    service, records, _ = local
    state = server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
    connection = server._Connection(state)
    answers = []
    monkeypatch.setattr(server, "_send", answers.append)
    connection.receive(
        '{"id":1,"method":"bind_task","params":{"session":"session-1","role":"reviewer"}}'
    )
    assert answers[-1]["error"]["code"] == -32601
    assert records == []
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, BUILDER, 1)
    state.session_id = BUILDER.session
    session = connection.bind_task(service, TASK, BUILDER, 1)
    assert session.pointer() == ("task-1", 1)
    state.session_id = REVIEWER.session
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        session.run(
            Right.SEND, "task-1", lambda: pytest.fail("cross-session send"), recipient=REVIEWER
        )
    reviewer = connection.bind_task(service, TASK, REVIEWER, 1)
    assert reviewer.pointer() == ("task-1", 1)
    connection.close()
    with pytest.raises(PermissionError):
        reviewer.pointer()
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, REVIEWER, 1)
    assert state._journal_store is None
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("right", list(Right))
def test_granted_operation_works_without_an_implicit_wildcard(local, right):
    service, _, _ = local
    session = _bind(service, TASK, BUILDER, 1)
    if right is Right.DISCOVER:
        assert session.pointer() == ("task-1", 1)
        return
    name = "file" if right is Right.ARTIFACT else "task-1"
    assert session.run(right, name, lambda: "ok", **_address(right)) == "ok"


def test_defaults_are_private_and_untrusted_input_is_never_logged():
    records = []
    quiet = Policy(TASK, 1, "owner", assignments=(Assignment(BUILDER, 180),), resources=(ROOT,))
    service = TaskService(quiet, audit=records.append, clock=lambda: 100)
    session = _bind(service, TASK, BUILDER, 1)
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("private"))
    with pytest.raises(PermissionError):
        service.bind(TASK, SECRET, 1, current_session=lambda: "")
    assert SECRET not in repr(records)


def test_unknown_or_expired_recipient_blocks_delivery(local):
    service, _, _ = local
    service.replace(
        replace(
            POLICY, version=2, assignments=(POLICY.assignments[0], Assignment(REVIEWER, 100, ALL))
        )
    )
    session = _bind(service, TASK, BUILDER, 2)
    for recipient in (None, REVIEWER, replace(REVIEWER, session="new")):
        with pytest.raises(PermissionError):
            session.run(Right.SEND, "task-1", lambda: pytest.fail("expired"), recipient=recipient)


@pytest.mark.parametrize("bad", [None, False, -1, float("nan"), float("inf"), "bad"])
def test_unavailable_clock_cannot_authorize_a_cached_grant(local, bad):
    service, _, now = local
    session = _bind(service, TASK, BUILDER, 1)
    now[0] = bad
    with pytest.raises(PermissionError):
        session.pointer()


def test_reject_mutable_ambiguous_or_missing_authority():
    with pytest.raises(ValueError):
        replace(POLICY, resources=(ROOT, ROOT))
    with pytest.raises(ValueError):
        replace(POLICY, assignments=(POLICY.assignments[0], POLICY.assignments[0]))
    with pytest.raises(ValueError):
        replace(POLICY, delegated_rights=set(ALL))
    with pytest.raises(ValueError):
        replace(FILE, grants=set(GRANTS))
    with pytest.raises(ValueError):
        replace(FILE, expires_at=float("nan"))
    with pytest.raises(ValueError):
        replace(BUILDER, session="")
    with pytest.raises(ValueError):
        replace(TASK, project="C:/temp/")


def test_revocation_serializes_with_a_local_operation(local):
    service, _, _ = local
    session = _bind(service, TASK, BUILDER, 1)
    entered, finish, done = Event(), Event(), Event()

    def read():
        entered.set()
        assert finish.wait(5)

    def revoke():
        service.replace(replace(POLICY, version=2, assignments=()))
        done.set()

    first = Thread(target=session.run, args=(Right.READ, "task-1", read))
    second = Thread(target=revoke)
    first.start()
    try:
        assert entered.wait(5)
        second.start()
        assert not done.wait(0.05)
    finally:
        finish.set()
        first.join(5)
        if second.ident is not None:
            second.join(5)
    assert done.is_set()
    with pytest.raises(PermissionError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("cached grant"))
