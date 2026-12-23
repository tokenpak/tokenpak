# SPDX-License-Identifier: Apache-2.0
"""Synthetic local opportunities for updates. No installed hooks, clients or provider."""

import json
import sqlite3
from dataclasses import replace

import pytest

from tokenpak.companion import _task_events
from tokenpak.companion._task_messages import UpdateOptions

from .test_task_evidence import setup as setup
from .test_task_interfaces import (
    BUILDER,
    OTHER,
    POLICY,
    REVIEWER,
    SECRET,
    SEND,
)
from .test_task_interfaces import (
    local as local,
)

HOST = frozenset({"start", "resume", "handoff", "before_action"})


def hint(client, boundary):
    client.activate()
    return client.connection.task_hint(boundary)


def send(client, retry_id, **options):
    return client.call("cli", "send", {**SEND, "retry_id": retry_id, **options})["event_id"]


@pytest.mark.parametrize(
    "actor,boundary",
    [
        (REVIEWER, "UserPromptSubmit"),
        (REVIEWER, "PreToolUse"),
        (BUILDER, "PreInvocation"),
    ],
)
def test_first_supported_opportunity_after_a_long_tool_and_missed_hints(local, actor, boundary):
    Client, _, records, _, _ = local
    options = UpdateOptions("device", HOST | {boundary})
    observed = []
    receiving = Client(actor, updates=options, presentation=observed.append)
    other = Client(BUILDER if actor == REVIEWER else REVIEWER)
    assert set(receiving.connection.task_update_boundaries()) == options.boundaries
    assert hint(receiving, "start") is None
    assert hint(receiving, boundary) is None
    # While the receiver is busy, only the sender acts. No implicit display,
    # background read or response happens between host calls.
    before = len(records)
    event = send(other, "urgent", recipient="reviewer" if actor == REVIEWER else "implementer")
    assert [entry.action for entry in records[before:]] == ["send"]
    expected = {"event_ids": [event], "unread_at_least": 1}
    assert hint(receiving, boundary) == expected
    assert hint(receiving, boundary) is None
    for opportunity in ("resume", "handoff", "before_action"):
        assert hint(receiving, opportunity) == expected
    assert observed == []
    pulled = receiving.call("mcp", "pull", {"event_id": event})
    assert pulled["untrusted"] and pulled["body"] == SECRET
    assert not pulled["acknowledged"] and pulled["displayed"] is None
    assert pulled["independently_resolved"] is None and pulled["evidence"] == "restricted"
    assert observed == [event]
    receiving.call("cli", "ack", {"event_id": event, "expected_version": 1})
    assert hint(receiving, "before_action") is None


def test_burst_prioritizes_new_findings_and_never_reads_bodies(local, monkeypatch):
    Client, _, _, _, _ = local
    sender = Client(REVIEWER)
    receiver = Client(BUILDER, updates=UpdateOptions("one", HOST | {"PreInvocation"}))
    first = send(sender, "first")
    updates = [send(sender, f"item{i}", kind="update") for i in range(35)]
    hidden = send(sender, "hidden", recipient="other")
    original = _task_events._sqlite.connect
    reads = set()

    def observe(action, table, column, *args):
        if action == sqlite3.SQLITE_READ and table == "task_events":
            reads.add(column)
        return sqlite3.SQLITE_OK

    def connect(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_authorizer(observe)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(_task_events._sqlite, "connect", connect)
        payload = hint(receiver, "PreInvocation")
    assert "event_id" in reads and reads.isdisjoint({"body", "sender", "revision", "retry"})
    assert payload == {"event_ids": [first, *updates[:-8:-1]], "unread_at_least": 9}
    assert len(json.dumps(payload)) < 600 and hidden not in repr(payload)
    assert hint(receiver, "PreInvocation") is None
    send(sender, "another-hidden", recipient="other")
    assert hint(receiver, "PreInvocation") is None
    latest = send(sender, "latest")
    assert hint(receiver, "PreInvocation")["event_ids"] == [latest, first, *updates[:-7:-1]]
    assert hint(receiver, "PreInvocation") is None
    assert all(
        not m["acknowledged"] for m in receiver.call("mcp", "catch_up", {"limit": 50})["messages"]
    )


@pytest.mark.parametrize("first,second", [("cli", "mcp"), ("mcp", "cli")])
def test_no_hooks_explicit_recovery_preserves_unread_and_restarts(local, first, second):
    Client, _, _, _, _ = local
    options = UpdateOptions("laptop")
    sender, receiver = Client(REVIEWER), Client(BUILDER, updates=options)
    assert receiver.connection.task_update_boundaries() == ()
    with pytest.raises(PermissionError):
        hint(receiver, "start")
    ids = [send(sender, f"item{i}") for i in range(3)]
    page = receiver.call(first, "catch_up", {"limit": 2})
    assert [m["event_id"] for m in page["messages"]] == ids[:2]
    assert all(m["untrusted"] and m["independently_resolved"] is None for m in page["messages"])
    assert receiver.call(first, "pull", {"event_id": ids[-1]})["body"] == SECRET
    receiver.connection.close()
    receiver = Client(BUILDER, updates=options)
    assert receiver.call(second, "catch_up", {"limit": 2}) == page
    confirmation = {"expected_version": 1, "event_ids": ids[:2]}
    for change in (
        {"event_ids": ids[1:]},
        {"event_ids": []},
        {"event_ids": ids[:2][::-1]},
        {"event_ids": [ids[0]] * 51},
        {"event_ids": ids[0]},
        {"event_ids": [False]},
        {"device": "other"},
        {"expected_version": 2},
        {"expected_version": True},
    ):
        receiver.call(second, "confirm_catch_up", {**confirmation, **change}, denied=True)
    assert receiver.call(second, "catch_up", {"limit": 2}) == page
    result = receiver.call(second, "confirm_catch_up", confirmation)
    assert result == {"status": "checkpointed", "last_event": ids[1]}
    assert receiver.call(first, "confirm_catch_up", confirmation) == result
    current = Client(BUILDER, updates=options)
    (last,) = current.call(first, "catch_up", {})["messages"]
    assert last["event_id"] == ids[2]
    other = Client(BUILDER, updates=UpdateOptions("desktop"))
    assert other.call(first, "catch_up", {"limit": 2}) == page
    assert len(current.call(second, "inbox", {"unread_only": True})["messages"]) == 3


def test_hint_and_pull_cannot_change_the_current_audience(local):
    Client, service, _, _, _ = local
    settings = UpdateOptions("device", HOST)
    sender = Client(REVIEWER, updates=settings)
    receiver = Client(BUILDER, updates=settings)
    other = Client(OTHER, updates=settings)
    event = send(sender, "new")
    for client in (sender, other):
        assert hint(client, "start") is None
        client.call("mcp", "pull", {"event_id": event}, denied=True)
        assert client.call("cli", "catch_up", {})["messages"] == []
    assert hint(receiver, "start")["event_ids"] == [event]
    service.replace(replace(POLICY, version=2))
    with pytest.raises(PermissionError):
        hint(receiver, "before_action")
    for mode in ("cli", "mcp"):
        receiver.call(mode, "pull", {"event_id": event}, denied=True)
        receiver.call(mode, "catch_up", {}, denied=True)
        receiver.call(
            mode, "confirm_catch_up", {"event_ids": [event], "expected_version": 1}, denied=True
        )


@pytest.mark.parametrize("failure", ["expired", "closed", "marker"])
def test_session_loss_stops_hints_and_catch_up_even_after_a_success(local, failure):
    Client, _, _, now, _ = local
    event = send(Client(REVIEWER), "new")
    receiver = Client(BUILDER, updates=UpdateOptions("device", HOST))
    assert hint(receiver, "start")
    if failure == "closed":
        receiver.connection.close()
    elif failure == "marker":
        (receiver.launch / "current-session").unlink()
    else:
        now[0] = 200
    with pytest.raises(PermissionError):
        hint(receiver, "resume")
    receiver.call("mcp", "pull", {"event_id": event}, denied=True)
    receiver.call("cli", "catch_up", {}, denied=True)


def test_boundaries_and_device_are_host_only_and_disabled_by_default(local):
    Client, _, _, _, path = local
    unbound = Client(BUILDER)
    assert unbound.connection.task_update_boundaries() == ()
    with pytest.raises(PermissionError):
        hint(unbound, "start")
    for operation in ("pull", "catch_up", "confirm_catch_up", "task_hint"):
        unbound.call("mcp", operation, {}, denied=True)
    with pytest.raises(ValueError):
        Client(BUILDER, updates=UpdateOptions("device", frozenset({"PreToolUse"})))
    with pytest.raises(ValueError):
        Client(REVIEWER, updates=UpdateOptions("device", frozenset({"PreInvocation"})))
    receiver = Client(BUILDER, updates=UpdateOptions("device", HOST))
    receiver.call("mcp", "task_hint", {"boundary": "start"}, denied=True)
    for args in ({"device": "other"}, {"limit": 51}, {"limit": True}, {"after": "123"}):
        receiver.call("cli", "catch_up", args, denied=True)
    assert not path.exists()


def test_hints_and_catch_up_keep_artifacts_behind_the_separate_pull(setup):
    case = setup()
    receiver = case.Client(
        BUILDER, policy=case.policy, evidence=case.evidence, updates=UpdateOptions("local", HOST)
    )
    payload = hint(receiver, "resume")
    (event,) = payload["event_ids"]
    incoming = receiver.call("mcp", "pull", {"event_id": event})
    assert receiver.call("cli", "catch_up", {})["messages"] == [incoming]
    assert incoming["evidence"] == "restricted"
    assert case.pin.artifact not in repr((payload, incoming))
    assert not any(e.action == "artifact" for e in case.records)
    assert receiver.call("cli", "evidence", {"event_id": event})["sha256"] == case.pin.artifact
    assert hint(receiver, "before_action") == payload


def test_saturated_hint_coalesces_changes_outside_the_visible_window(local):
    Client, _, _, _, _ = local
    sender = Client(REVIEWER)
    receiver = Client(BUILDER, updates=UpdateOptions("device", HOST | {"PreInvocation"}))
    send(sender, "old", kind="update")
    findings = [send(sender, f"finding{i}") for i in range(8)]
    assert hint(receiver, "PreInvocation")["event_ids"] == findings[::-1]
    send(sender, "another", kind="update")
    assert hint(receiver, "PreInvocation") is None
    assert len(receiver.call("cli", "catch_up", {})["messages"]) == 10
    newest = send(sender, "urgent")
    assert hint(receiver, "PreInvocation")["event_ids"][0] == newest
