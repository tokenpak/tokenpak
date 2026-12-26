# SPDX-License-Identifier: Apache-2.0
"""A task-bound operation needs the current grant at the point of use."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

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
from tokenpak.companion.mcp.tools import ToolDef
from tokenpak.status import binding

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
    assert (records[-1].version, records[-1].binding_version) == (2, 1)
    with pytest.raises(TypeError):
        replace(session, _version=2)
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
        if event.action not in ("bind", "install"):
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
    service, records, _ = local
    with pytest.raises(ValueError):
        service.replace(POLICY)
    with pytest.raises(ValueError):
        service.replace(
            replace(POLICY, version=2, task=replace(TASK, project="different"), resources=())
        )
    assert [(r.action, r.allowed) for r in records] == [
        ("install", True),
        ("install", False),
        ("install", False),
    ]


def test_host_binding_is_unavailable_to_client_calls_and_follows_live_session(
    local, tmp_path, monkeypatch
):
    service, records, _ = local
    monkeypatch.setenv(binding.ENV, str(tmp_path / "launch"))
    state = server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
    connection = server._Connection(state)
    answers = []
    monkeypatch.setattr(server, "_send", answers.append)
    connection.receive(
        '{"id":1,"method":"bind_task","params":{"session":"session-1","role":"reviewer"}}'
    )
    assert answers[-1]["error"]["code"] == -32601
    assert [r.action for r in records] == ["install"]
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, BUILDER, 1)
    binding.write_session(BUILDER.session)
    session = connection.bind_task(service, TASK, BUILDER, 1)
    assert session.pointer() == ("task-1", 1)
    binding.write_session(REVIEWER.session)
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        session.run(
            Right.SEND, "task-1", lambda: pytest.fail("cross-session send"), recipient=REVIEWER
        )
    reviewer = connection.bind_task(service, TASK, REVIEWER, 1)
    assert reviewer.pointer() == ("task-1", 1)
    binding.write_session(BUILDER.session)
    with pytest.raises(PermissionError):
        session.pointer()
    binding.write_session(REVIEWER.session)
    connection.close()
    with pytest.raises(PermissionError):
        reviewer.pointer()
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, REVIEWER, 1)
    assert state._journal_store is None
    assert list(tmp_path.iterdir()) == [tmp_path / "launch"]


@pytest.mark.parametrize("right", list(Right))
def test_granted_operation_works_without_an_implicit_wildcard(local, right):
    service, _, _ = local
    session = _bind(service, TASK, BUILDER, 1)
    if right is Right.DISCOVER:
        assert session.pointer() == ("task-1", 1)
        return
    if right in (Right.POLICY, Right.DEPLOY):
        with pytest.raises(PermissionError):
            session.run(right, "task-1", lambda: pytest.fail("not a task operation"))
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


@pytest.mark.parametrize(
    "bad", [None, False, -1, float("nan"), float("inf"), "bad", 10**400, [], {}]
)
def test_unavailable_clock_cannot_authorize_a_cached_grant(local, bad):
    service, _, now = local
    session = _bind(service, TASK, BUILDER, 1)
    now[0] = bad
    with pytest.raises(PermissionError):
        session.pointer()


def test_clock_rollback_never_reopens_expired_resource(local):
    service, records, now = local
    session = _bind(service, TASK, BUILDER, 1)
    now[0] = 150
    with pytest.raises(PermissionError):
        session.run(Right.ARTIFACT, "file", lambda: pytest.fail("artifact expired"))
    now[0] = 149
    with pytest.raises(PermissionError):
        session.run(Right.ARTIFACT, "file", lambda: pytest.fail("artifact revived"))
    assert records[-1].time is None and not records[-1].allowed
    now[0] = 150
    assert session.pointer() == ("task-1", 1)


def test_clock_rollback_never_reopens_expired_assignment(local):
    service, records, now = local
    session = _bind(service, TASK, BUILDER, 1)
    now[0] = 180
    with pytest.raises(PermissionError):
        session.pointer()
    now[0] = 150
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("assignment revived"))
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 1)
    assert [(event.action, event.allowed, event.time) for event in records[-3:]] == [
        ("discover", False, None),
        ("read", False, None),
        ("bind", False, None),
    ]


def test_rollback_during_replacement_suspends_expired_membership(local):
    service, records, now = local
    session = _bind(service, TASK, BUILDER, 1)
    now[0] = 180
    with pytest.raises(PermissionError):
        session.pointer()
    updated = replace(POLICY, version=2, assignments=(Assignment(BUILDER, 199, ALL),))
    now[0] = 150
    with pytest.raises(PermissionError):
        service.replace(updated)
    assert records[-3].action == "install" and not records[-3].allowed
    assert {r.actor for r in records[-2:] if r.action == "revoke"} == {BUILDER, REVIEWER}
    now[0] = 180
    with pytest.raises(PermissionError):
        _bind(service, TASK, REVIEWER, 1)
    service.replace(updated)
    with pytest.raises(PermissionError):
        session.pointer()
    assert _bind(service, TASK, BUILDER, 2).pointer() == ("task-1", 2)


@pytest.mark.parametrize("bad", [None, 10**400, OSError(SECRET), float("nan"), False, -1, [], {}])
def test_clock_failure_audits_each_denial_without_disclosing_data(bad):
    records = []
    reading = [100]

    def clock():
        if isinstance(reading[0], Exception):
            raise reading[0]
        return reading[0]

    service = TaskService(POLICY, audit=records.append, clock=clock)
    session = _bind(service, TASK, BUILDER, 1)
    reading[0] = bad
    records.clear()
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 1)
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        session.run(Right.READ, SECRET, lambda: pytest.fail("no clock"))
    with pytest.raises(PermissionError):
        session.run(Right.SEND, "task-1", lambda: pytest.fail("no clock"), recipient=REVIEWER)
    assert [(r.action, r.resource_id) for r in records] == [
        ("bind", None),
        ("discover", "task-1"),
        ("read", None),
        ("send", "task-1"),
    ]
    assert all(r.actor == BUILDER and r.binding_version == 1 for r in records)
    assert all(r.recipient is None and r.destination is None for r in records)
    with pytest.raises(ValueError, match="Policy must advance"):
        service.replace(POLICY)
    assert records[-1].action == "install" and len(records) == 5
    assert all(not r.allowed and r.time is None and r.version == 1 for r in records)
    assert SECRET not in repr(records)
    reading[0] = 100
    assert session.pointer() == ("task-1", 1)


def test_clock_outage_does_not_mask_invalid_policy_or_leave_install_unaudited(local):
    service, records, now = local
    now[0] = None
    with pytest.raises(ValueError, match="Policy must advance"):
        service.replace(POLICY)
    assert not records[-1].allowed and records[-1].time is None
    with pytest.raises(PermissionError):
        TaskService(POLICY, audit=records.append, clock=lambda: None)
    assert len(records) == 3
    assert records[-1].action == "install" and not records[-1].allowed and records[-1].time is None


@pytest.mark.parametrize("action", ["install", "replace", "bind", "read", "discover"])
def test_clock_callback_error_never_reaches_denial_exception(action):
    records = []
    unavailable = action == "install"

    def clock():
        if unavailable:
            raise OSError(SECRET)
        return 100

    if not unavailable:
        service = TaskService(POLICY, audit=records.append, clock=clock)
        session = _bind(service, TASK, BUILDER, 1)
        records.clear()
        unavailable = True
    with pytest.raises(PermissionError) as denied:
        if action == "install":
            TaskService(POLICY, audit=records.append, clock=clock)
        elif action == "replace":
            service.replace(replace(POLICY, version=2))
        elif action == "bind":
            _bind(service, TASK, BUILDER, 1)
        elif action == "read":
            session.run(Right.READ, ROOT.resource_id, lambda: pytest.fail("no clock"))
        else:
            session.pointer()
    assert denied.value.__context__ is denied.value.__cause__ is None
    assert SECRET not in repr(denied.value) + repr(records)
    assert not records[0].allowed and records[0].time is None
    assert records[0].action == ("install" if action == "replace" else action)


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
    entered, finish, attempted = Event(), Event(), Event()
    order = []

    def read():
        entered.set()
        assert finish.wait(5)
        order.append("read")

    def revoke():
        assert service._lock.locked()
        attempted.set()
        service.replace(replace(POLICY, version=2, assignments=()))
        order.append("revoke")

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(session.run, Right.READ, "task-1", read)
        try:
            assert entered.wait(5)
            second = pool.submit(revoke)
            assert attempted.wait(5)
        finally:
            finish.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert order == ["read", "revoke"]
    with pytest.raises(PermissionError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("cached grant"))


def test_new_actor_can_bind_and_expired_membership_does_not_revive(local):
    service, records, now = local
    old = _bind(service, TASK, BUILDER, 1)
    actor = replace(BUILDER, session="new-session")
    with pytest.raises(PermissionError):
        _bind(service, TASK, actor, 1)
    now[0] = 180
    root = replace(ROOT, grants=GRANTS | {(actor, Right.DISCOVER)})
    service.replace(
        replace(
            POLICY,
            version=2,
            assignments=(Assignment(BUILDER, 199, ALL), Assignment(actor, 199, ALL)),
            resources=(root,),
        )
    )
    with pytest.raises(PermissionError):
        old.pointer()
    for member in (BUILDER, actor):
        assert _bind(service, TASK, member, 2).pointer() == ("task-1", 2)
    assert any(r.action == "install" and r.allowed and r.version == 2 for r in records)


@pytest.mark.parametrize("bad", [None, 10**400, OSError("unavailable")])
def test_replacement_disables_old_policy_when_clock_fails(bad):
    now = [100]
    records = []

    def clock():
        if isinstance(now[0], Exception):
            raise now[0]
        return now[0]

    service = TaskService(POLICY, audit=records.append, clock=clock)
    old = _bind(service, TASK, BUILDER, 1)
    replacement = replace(POLICY, version=2, assignments=(POLICY.assignments[1],))
    now[0] = bad
    with pytest.raises(PermissionError):
        service.replace(replacement)
    now[0] = 100
    with pytest.raises(PermissionError):
        old.run(Right.READ, "task-1", lambda: pytest.fail("old grant survived"))
    with pytest.raises(PermissionError):
        _bind(service, TASK, REVIEWER, 1)
    with pytest.raises(PermissionError):
        _bind(service, TASK, REVIEWER, 2)
    service.replace(replacement)
    assert _bind(service, TASK, REVIEWER, 2).pointer() == ("task-1", 2)
    assert any(e.action == "install" and e.time is None and not e.allowed for e in records)


def test_removal_audits_every_actor_even_after_the_first_failure():
    attempted = []

    def audit(event):
        if event.action == "revoke":
            attempted.append(event.actor)
            raise OSError(f"failure {len(attempted)}")

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    sessions = [_bind(service, TASK, actor, 1) for actor in (BUILDER, REVIEWER)]
    with pytest.raises(OSError, match="failure 1"):
        service.replace(replace(POLICY, version=2, assignments=()))
    assert set(attempted) == {BUILDER, REVIEWER}
    for session in sessions:
        with pytest.raises(PermissionError):
            session.pointer()


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt, SystemExit])
def test_replacement_audit_failure_suspends_new_grants_until_another_install(error):
    def audit(event):
        if event.version == 2 and event.action == "install" and event.allowed:
            raise error("audit unavailable")

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    old = _bind(service, TASK, BUILDER, 1)
    with pytest.raises(error):
        service.replace(replace(POLICY, version=2))
    with pytest.raises(PermissionError):
        old.pointer()
    with pytest.raises(ValueError):
        service.replace(replace(POLICY, version=2))
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 2)
    service.replace(replace(POLICY, version=3))
    with pytest.raises(PermissionError):
        old.pointer()
    assert _bind(service, TASK, BUILDER, 3).pointer() == ("task-1", 3)


@pytest.mark.parametrize("failure", ["install", "revoke", "clock"])
def test_removal_after_suspension_uses_previous_policy_without_reviving_bindings(failure):
    records = []
    now = 100

    def audit(event):
        records.append(event)
        if event.version == 2 and event.action == failure:
            raise OSError("offline")

    service = TaskService(POLICY, audit=audit, clock=lambda: now)
    old = [_bind(service, TASK, actor, 1) for actor in (BUILDER, REVIEWER)]
    second = replace(POLICY, version=2)
    if failure == "revoke":
        second = replace(second, assignments=(POLICY.assignments[0],))
    if failure == "clock":
        now = None
    with pytest.raises(PermissionError if failure == "clock" else OSError):
        service.replace(second)
    now = 100
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 2)
    records.clear()
    service.replace(replace(POLICY, version=3, assignments=(POLICY.assignments[1],)))
    assert [(e.action, e.actor, e.version, e.time, e.allowed) for e in records] == [
        ("install", None, 3, 100, True),
        ("revoke", BUILDER, 3, 100, True),
    ]
    for session in old:
        with pytest.raises(PermissionError):
            session.pointer()
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 3)
    assert _bind(service, TASK, REVIEWER, 3).pointer() == (ROOT.resource_id, 3)


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("stage", ["install", "revoke", "revoke_after_error"])
def test_interrupted_audit_suspends_grants_and_attempts_every_removal(error, stage):
    attempts = []
    interruption = error("original interrupt")

    def audit(event):
        if event.version != 2 or event.action not in ("install", "revoke"):
            return
        attempts.append((event.action, event.actor))
        if event.action == "install":
            if stage == "install":
                raise interruption
            if stage == "revoke_after_error":
                raise OSError("ordinary failure")
        elif event.actor == BUILDER and stage != "install":
            raise interruption
        else:
            raise SystemExit("later interrupt")

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    old = [_bind(service, TASK, actor, 1) for actor in (BUILDER, REVIEWER)]
    added = replace(BUILDER, session="new-session")
    root = replace(ROOT, grants=frozenset({(added, Right.DISCOVER), (added, Right.READ)}))
    policy = replace(
        POLICY, version=2, assignments=(Assignment(added, 180, ALL),), resources=(root,)
    )
    with pytest.raises((KeyboardInterrupt, SystemExit)) as caught:
        service.replace(policy)
    assert caught.value is interruption
    assert attempts == [("install", None), ("revoke", BUILDER), ("revoke", REVIEWER)]
    with pytest.raises(PermissionError):
        _bind(service, TASK, added, 2)
    for session in old:
        with pytest.raises(PermissionError):
            session.pointer()
    service.replace(replace(policy, version=3))
    assert _bind(service, TASK, added, 3).pointer() == (ROOT.resource_id, 3)


@pytest.mark.parametrize("through_mcp", [False, True])
@pytest.mark.parametrize("action", ["bind", "read", "discover"])
def test_session_lookup_failure_is_an_audited_private_denial(
    local, tmp_path, monkeypatch, capsys, through_mcp, action
):
    service, records, _ = local
    broken = False

    def current():
        if broken:
            raise OSError(SECRET)
        return BUILDER.session

    if through_mcp:
        monkeypatch.setenv(binding.ENV, str(tmp_path / "launch"))
        monkeypatch.setattr(server, "current_session_id", current)
        state = server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
        connection = server._Connection(state)

    def bind():
        if through_mcp:
            return connection.bind_task(service, TASK, BUILDER, 1)
        return service.bind(TASK, BUILDER, 1, current_session=current)

    handle = None if action == "bind" else bind()
    records.clear()
    broken = True
    with pytest.raises(PermissionError, match="^Task access denied$") as denied:
        if action == "bind":
            bind()
        elif action == "read":
            handle.run(Right.READ, ROOT.resource_id, lambda: pytest.fail("unverified session"))
        else:
            handle.pointer()
    assert denied.value.__context__ is denied.value.__cause__ is None
    assert len(records) == 1
    event = records[0]
    assert (event.actor, event.action, event.allowed) == (BUILDER, action, False)
    assert (event.time, event.version, event.binding_version) == (100, 1, 1)
    assert event.resource_id == (None if action == "bind" else ROOT.resource_id)
    assert SECRET not in repr(records) + repr(capsys.readouterr())
    broken = False
    if handle is not None:
        with pytest.raises(PermissionError):
            handle.pointer()
    assert bind().pointer() == (ROOT.resource_id, 1)


@pytest.mark.timeout(5)
@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit, RuntimeError])
@pytest.mark.parametrize("action", ["bind", "read", "discover"])
def test_session_interrupt_or_reentry_audits_denial_then_propagates(local, error, action):
    service, records, _ = local
    interrupted = False
    signal = error("interrupted")

    def current():
        if interrupted:
            if error is RuntimeError:
                _bind(service, TASK, BUILDER, 1)
            raise signal
        return BUILDER.session

    if action != "bind":
        session = service.bind(TASK, BUILDER, 1, current_session=current)
    records.clear()
    interrupted = True
    with pytest.raises(error) as caught:
        if action == "bind":
            service.bind(TASK, BUILDER, 1, current_session=current)
        elif action == "read":
            session.run(Right.READ, ROOT.resource_id, lambda: pytest.fail("unverified"))
        else:
            session.pointer()
    if error is RuntimeError:
        assert "re-enter" in str(caught.value)
    else:
        assert caught.value is signal
    assert len(records) == 1
    event = records[0]
    assert (event.actor, event.action, event.allowed) == (BUILDER, action, False)
    assert (event.time, event.version, event.binding_version) == (100, 1, 1)
    assert event.resource_id == (None if action == "bind" else ROOT.resource_id)
    interrupted = False
    if action != "bind":
        with pytest.raises(PermissionError):
            session.pointer()
    assert _bind(service, TASK, BUILDER, 1).pointer() == (ROOT.resource_id, 1)


def test_lookup_interruption_survives_a_second_failure_in_the_denial_audit():
    signal = KeyboardInterrupt()
    records = []

    def current():
        raise signal

    def audit(event):
        records.append(event)
        if not event.allowed:
            raise SystemExit("secondary failure")

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    with pytest.raises(KeyboardInterrupt) as caught:
        service.bind(TASK, BUILDER, 1, current_session=current)
    assert caught.value is signal
    assert [(e.action, e.allowed) for e in records] == [("install", True), ("bind", False)]


@pytest.mark.parametrize(
    "marker", [None, False, [], {}, 10**400, float("inf"), float("nan"), SECRET, "\ud800"]
)
def test_malformed_live_session_cannot_bind_or_restore_a_grant(local, marker):
    service, records, _ = local
    seen = BUILDER.session
    session = service.bind(TASK, BUILDER, 1, current_session=lambda: seen)
    seen = marker
    with pytest.raises(PermissionError):
        service.bind(TASK, BUILDER, 1, current_session=lambda: seen)
    with pytest.raises(PermissionError):
        session.pointer()
    seen = BUILDER.session
    with pytest.raises(PermissionError):
        session.run(Right.READ, ROOT.resource_id, lambda: pytest.fail("reactivated"))
    assert [e.allowed for e in records[-3:]] == [False, False, False]
    assert SECRET not in repr(records)


@pytest.mark.timeout(5)
def test_reentry_from_handler_and_audit_fails_instead_of_waiting():
    def audit(event):
        if event.action == "read":
            service.replace(replace(POLICY, version=2))

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    session = _bind(service, TASK, BUILDER, 1)
    with pytest.raises(RuntimeError, match="re-enter"):
        session.run(Right.READ, "task-1", lambda: pytest.fail("audit failed"))
    with pytest.raises(RuntimeError, match="re-enter"):
        session.run(Right.ARTIFACT, "file", session.pointer)
    assert session.pointer() == ("task-1", 1)


def test_connection_loses_access_before_slow_worker_finishes(local, tmp_path, monkeypatch):
    service, _, _ = local
    monkeypatch.setenv(binding.ENV, str(tmp_path / "launch"))
    binding.write_session(BUILDER.session)
    state = server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
    connection = server._Connection(state)
    entered, finish, stopping = Event(), Event(), Event()
    answers = []

    def handler(state, args):
        entered.set()
        if not finish.wait(5):
            raise RuntimeError("worker did not finish")
        return "done"

    enqueue = connection._calls.put

    def queue_call(call):
        enqueue(call)
        if call is None:
            stopping.set()

    monkeypatch.setattr(connection._calls, "put", queue_call)
    monkeypatch.setattr(server, "TOOLS", [ToolDef("slow", "", {}, handler)])
    monkeypatch.setattr(server, "_send", answers.append)
    with ThreadPoolExecutor(1) as pool:
        connection.receive('{"id":1,"method":"tools/call","params":{"name":"slow"}}')
        try:
            assert entered.wait(5)
            assert state.session_id == BUILDER.session
            session = connection.bind_task(service, TASK, BUILDER, 1)
            assert session.pointer() == ("task-1", 1)
            closed = pool.submit(connection.close)
            assert stopping.wait(5)
            with pytest.raises(PermissionError):
                session.pointer()
            with pytest.raises(PermissionError):
                session.run(Right.READ, "task-1", lambda: pytest.fail("closed"))
            with pytest.raises(PermissionError):
                connection.bind_task(service, TASK, BUILDER, 1)
        finally:
            finish.set()
            if not stopping.is_set():
                connection.close()
        closed.result(timeout=5)
    assert answers[0]["result"]["content"][0]["text"] == "done"
    assert not connection._worker.is_alive()


def test_cached_id_and_shared_home_are_insufficient_for_task_binding(local, tmp_path, monkeypatch):
    service, _, _ = local
    monkeypatch.delenv(binding.ENV, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    binding.write_session(BUILDER.session)
    state = server.CompanionState(
        config=CompanionConfig(journal_dir=tmp_path), session_id=BUILDER.session
    )
    connection = server._Connection(state)
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, BUILDER, 1)
    monkeypatch.setenv(binding.ENV, str(tmp_path / "launch"))
    binding.write_session(BUILDER.session)
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, BUILDER, 1)
    scoped = server._Connection(state)
    session = scoped.bind_task(service, TASK, BUILDER, 1)
    assert session.pointer() == ("task-1", 1)
    monkeypatch.delenv(binding.ENV)
    with pytest.raises(PermissionError):
        session.pointer()


def test_lost_launch_marker_invalidates_binding_despite_shared_and_cached_ids(
    local, tmp_path, monkeypatch
):
    service, _, _ = local
    monkeypatch.delenv(binding.ENV, raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    binding.write_session(BUILDER.session)
    shared = binding.run_dir() / "current-session"
    launch = tmp_path / "launch"
    monkeypatch.setenv(binding.ENV, str(launch))
    binding.write_session(BUILDER.session)
    state = server.CompanionState(
        config=CompanionConfig(journal_dir=tmp_path), session_id=BUILDER.session
    )
    connection = server._Connection(state)
    session = connection.bind_task(service, TASK, BUILDER, 1)
    assert session.pointer() == ("task-1", 1)
    (launch / "current-session").unlink()
    assert shared.read_text() == state.session_id == BUILDER.session
    with pytest.raises(PermissionError):
        session.pointer()
    with pytest.raises(PermissionError):
        connection.bind_task(service, TASK, BUILDER, 1)
    binding.write_session(BUILDER.session)
    with pytest.raises(PermissionError):
        session.run(Right.READ, "task-1", lambda: pytest.fail("marker returned"))
    assert connection.bind_task(service, TASK, BUILDER, 1).pointer() == ("task-1", 1)


@pytest.mark.parametrize("error", [KeyboardInterrupt, OSError])
@pytest.mark.parametrize("queued", [False, True])
def test_interrupted_input_revokes_without_draining_calls(
    local, tmp_path, monkeypatch, error, queued
):
    service, _, _ = local
    monkeypatch.setenv(binding.ENV, str(tmp_path))
    binding.write_session(BUILDER.session)
    monkeypatch.setattr(server, "_MAX_WAITING_CALLS", 1)
    connection = server._Connection(
        server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
    )
    session = connection.bind_task(service, TASK, BUILDER, 1)
    entered, finish, interrupted = Event(), Event(), Event()
    calls = []

    def handler(req_id, params, state):
        calls.append(req_id)
        entered.set()
        finish.wait(5)

    def stdin():
        yield b'{"id":1,"method":"tools/call","params":{"name":"slow"}}'
        assert entered.wait(5)
        assert connection._worker.daemon
        if queued:
            yield b'{"id":2,"method":"tools/call","params":{"name":"slow"}}'
            assert connection._calls.full()
        interrupted.set()
        raise error()

    monkeypatch.setattr(server, "_Connection", lambda state: connection)
    monkeypatch.setattr(server, "_handle_tools_call", handler)
    monkeypatch.setattr(server.sys, "stdin", stdin())
    with ThreadPoolExecutor(1) as pool:
        finished = pool.submit(server.main)
        try:
            assert interrupted.wait(5)
            with pytest.raises(error):
                finished.result(timeout=1)
            assert finished.done() and not finish.is_set()
            with pytest.raises(PermissionError):
                session.pointer()
        finally:
            finish.set()
            if connection._worker is not None:
                connection._worker.join(timeout=5)
    assert not connection._worker.is_alive()
    assert calls == [1]


def test_stdio_read_error_closes_task_bindings(local, tmp_path, monkeypatch):
    service, _, _ = local
    monkeypatch.setenv(binding.ENV, str(tmp_path))
    binding.write_session(BUILDER.session)
    state = server.CompanionState(
        config=CompanionConfig(journal_dir=tmp_path), session_id=BUILDER.session
    )
    connection = server._Connection(state)
    session = connection.bind_task(service, TASK, BUILDER, 1)
    monkeypatch.setattr(server, "_Connection", lambda state: connection)

    def stdin():
        yield b"\n"
        raise OSError("broken pipe")

    monkeypatch.setattr(server.sys, "stdin", stdin())
    with pytest.raises(OSError, match="broken pipe"):
        server.main()
    with pytest.raises(PermissionError):
        session.pointer()


@pytest.mark.parametrize("signal_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("action", ["install", "bind", "read", "discover", "replace", "invalid"])
@pytest.mark.parametrize("sink_fails", [False, True])
def test_clock_interruption_audits_denials_preserves_signal_and_suspends_valid_replacements(
    signal_type, action, sink_fails
):
    signal = signal_type()
    interrupted = False
    attempts = []

    def clock():
        if interrupted:
            raise signal
        return 100

    def audit(event):
        attempts.append(event)
        if interrupted and sink_fails:
            raise SystemExit("later interruption")

    service = TaskService(POLICY, audit=audit, clock=clock)
    old = _bind(service, TASK, BUILDER, 1)
    attempts.clear()
    replacement = replace(POLICY, version=2, assignments=())
    interrupted = True
    with pytest.raises(signal_type) as error:
        if action == "install":
            TaskService(POLICY, audit=audit, clock=clock)
        elif action == "bind":
            _bind(service, TASK, BUILDER, 1)
        elif action == "read":
            old.run(Right.READ, "task-1", lambda: pytest.fail("unavailable clock"))
        elif action == "discover":
            old.pointer()
        else:
            service.replace(POLICY if action == "invalid" else replacement)
    assert error.value is signal
    interrupted = False
    expected = "install" if action in {"replace", "invalid"} else action
    assert attempts and attempts[0].action == expected and not attempts[0].allowed
    assert all(e.time is None for e in attempts)
    if action == "replace":
        assert [e.actor for e in attempts if e.action == "revoke"] == [BUILDER, REVIEWER]
        with pytest.raises(PermissionError):
            old.run(Right.READ, "task-1", lambda: pytest.fail("old grant survived"))
        with pytest.raises(PermissionError):
            _bind(service, TASK, BUILDER, 1)
        service.replace(replacement)
    else:
        assert len(attempts) == 1
        assert old.pointer() == ("task-1", 1)


@pytest.mark.parametrize("fail_at", ["install", "revoke"])
@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_failed_policy_never_becomes_the_removal_audit_snapshot(fail_at, failure):
    records = []

    def audit(event):
        if event.version == 2 and event.action == fail_at and event.allowed:
            raise failure()
        records.append(event)

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    never_live = replace(REVIEWER, session="unbound")
    second = replace(
        POLICY, version=2, assignments=(POLICY.assignments[0], Assignment(never_live, 190, ALL))
    )
    with pytest.raises(failure):
        service.replace(second)
    with pytest.raises(ValueError):
        service.replace(second)
    with pytest.raises(PermissionError):
        _bind(service, TASK, never_live, 2)
    records.clear()
    service.replace(replace(POLICY, version=3, assignments=()))
    assert [(e.action, e.actor, e.version) for e in records] == [
        ("install", None, 3),
        ("revoke", BUILDER, 3),
        ("revoke", REVIEWER, 3),
    ]
    records.clear()
    service.replace(replace(POLICY, version=4, assignments=()))
    assert [e.action for e in records] == ["install"]


def test_provisional_install_event_stays_suspended_when_revoke_audit_fails():
    """An install event is provisional until replace() returns cleanly."""
    recorded = []

    def audit(event):
        recorded.append(event)
        if event.version == 2 and event.action == "revoke":
            raise OSError("revoke audit failed after provisional install")

    service = TaskService(POLICY, audit=audit, clock=lambda: 100)
    old_builder = _bind(service, TASK, BUILDER, 1)
    added = replace(BUILDER, session="provisional-session")
    root_v2 = replace(ROOT, grants=GRANTS | {(added, Right.DISCOVER), (added, Right.READ)})
    v2 = replace(
        POLICY,
        version=2,
        assignments=(Assignment(BUILDER, 180, ALL), Assignment(added, 180, ALL)),
        resources=(root_v2,),
    )
    recorded.clear()
    with pytest.raises(OSError, match="revoke audit failed"):
        service.replace(v2)

    # Sink observed the provisional install(allowed=True) AND the failed revoke.
    assert [(e.action, e.actor, e.version, e.allowed) for e in recorded] == [
        ("install", None, 2, True),
        ("revoke", REVIEWER, 2, True),
    ]
    # Despite the provisional install record, v2 never activated and v1 stays suspended.
    with pytest.raises(PermissionError):
        old_builder.pointer()
    with pytest.raises(PermissionError):
        _bind(service, TASK, BUILDER, 2)
    with pytest.raises(PermissionError):
        _bind(service, TASK, added, 2)
    with pytest.raises(ValueError):
        service.replace(v2)

    # Next version computes removals from v1 (last completely audited policy) and activates cleanly.
    recorded.clear()
    v3 = replace(v2, version=3)
    service.replace(v3)
    assert [(e.action, e.actor, e.version, e.allowed) for e in recorded] == [
        ("install", None, 3, True),
        ("revoke", REVIEWER, 3, True),
    ]
    assert _bind(service, TASK, added, 3).pointer() == (ROOT.resource_id, 3)
