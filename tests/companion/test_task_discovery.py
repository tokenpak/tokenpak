# SPDX-License-Identifier: Apache-2.0
"""Only freshly authorized summaries cross the local discovery boundary."""

import json
from dataclasses import replace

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
from tokenpak.companion._task_discovery import SharedSummary
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.mcp import server, tools
from tokenpak.status import binding

TASK = Task("org", "workspace", "project", "repo", "issue", "task")
ACTOR = Actor("operator", "client", "replacement", "reviewer")
RIGHTS = frozenset({Right.DISCOVER, Right.READ})
GRANTS = frozenset((ACTOR, r) for r in RIGHTS)
ROOT = Resource(TASK, TASK.task_id, "owner", 300, GRANTS)
SECRET = "personal title and private rationale"


def _row(i, kind="milestone", session="previous", text="shared result"):
    resource = replace(ROOT, resource_id=f"shared-{i}")
    return SharedSummary(resource, session, i, kind, text)


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv(binding.ENV, str(tmp_path / "launch"))
    binding.write_session(ACTOR.session)
    monkeypatch.setattr(tools, "_proxy_get", lambda *a, **kw: pytest.fail("personal read"))
    replies = []
    monkeypatch.setattr(server, "_send", replies.append)

    def make(rows, *, resources=None, rights=RIGHTS, source=None, **options):
        if resources is None:
            resources = tuple(row.resource for row in rows)
        policy = Policy(
            TASK, 1, "owner", RIGHTS, RIGHTS, (Assignment(ACTOR, 200, rights),), (ROOT, *resources)
        )
        records, now = [], [100]
        service = TaskService(policy, audit=records.append, clock=lambda: now[0])
        state = server.CompanionState(config=CompanionConfig(journal_dir=tmp_path))
        connection = server._Connection.for_discovery(
            state, service, TASK, ACTOR, 1, source or (lambda: tuple(rows)), **options
        )

        def request(name, args=None, *, method="tools/call"):
            params = {"name": name, "arguments": {} if args is None else args}
            connection.receive(json.dumps({"id": 1, "method": method, "params": params}))
            return replies.pop()

        return connection, request, service, policy, records, now

    return make


def _call(request, name="related_sessions", args=None):
    data = request(name, args)
    return json.loads(data["result"]["content"][0]["text"])


def test_replacement_gets_shared_work_across_worktrees_without_raw_history(
    local, tmp_path, monkeypatch
):
    rows = [
        _row(1),
        _row(2, "open_question", "other"),
        _row(3, "handoff"),
        _row(4, "verified_revision", "verifier", "revision abc123"),
    ]
    conn, request, _, _, records, _ = local(rows, independent_review=False)
    for path in ("worktree-a", "worktree-b"):
        folder = tmp_path / path
        folder.mkdir()
        monkeypatch.chdir(folder)
        result = _call(request)
        assert result == {"sessions": [rows[i].render() for i in (3, 2, 1)]}
        assert _call(request, args={"limit": 1}) == {"sessions": [rows[3].render()]}
    for boundary in ("start", "resume", "compact"):
        digest = conn.task_digest(boundary)
        assert digest["entries"] == [row.render() for row in rows]
        assert digest["verified_revision"] == rows[-1].render()
        assert _call(request, "shared_digest", {"boundary": boundary}) == digest
    assert "revision abc123" not in repr(records)
    assert conn._state._journal_store is None


def test_initial_review_excludes_author_commentary_and_has_no_client_override(local):
    rows = [
        _row(1, "handoff", text=SECRET),
        _row(2, "milestone", text=SECRET),
        _row(3, "open_question", text=SECRET),
        _row(4, "requirement"),
        _row(5, "evidence"),
        _row(6, "verified_revision"),
    ]
    conn, request, *_ = local(rows)
    assert conn.task_digest("start")["entries"] == [r.render() for r in rows[3:]]
    assert SECRET not in repr(_call(request))
    for args in ({"independent_review": False}, {"session_id": "private"}, {"task": "other"}):
        assert "error" in request("related_sessions", args)
    for kind in ("rationale", "proposed_verdict", "auto", "cost", "journal", "user"):
        with pytest.raises(ValueError):
            _row(7, kind, text=SECRET)


def test_filter_before_rank_count_cursor_and_limit_even_with_colliding_ids(local):
    public = _row(1, "evidence")
    hidden = [
        replace(
            _row(i, "evidence", "personal", SECRET),
            resource=replace(ROOT, resource_id=f"shared-{i}", grants=grants, expires_at=expiry),
        )
        for i, grants, expiry in (
            (2, GRANTS - {(ACTOR, Right.READ)}, 200),
            (3, GRANTS - {(ACTOR, Right.DISCOVER)}, 200),
            (4, GRANTS, 100),
        )
    ]
    baseline, original, *_ = local([public])
    same_id = replace(
        public, resource=replace(public.resource, task=replace(TASK, workspace="x")), summary=SECRET
    )
    conn, request, *_ = local(
        [*hidden, public, same_id, _row(5000, "evidence", "private", SECRET)],
        resources=tuple(row.resource for row in (public, *hidden)),
    )
    assert _call(request, args={"limit": 1}) == _call(original)
    assert conn.task_digest("start") == baseline.task_digest("start")
    assert conn.task_digest("resume", after="shared-2") == baseline.task_digest("resume")
    assert conn.task_digest("resume", after="shared-1") == baseline.task_digest(
        "resume", after="shared-1"
    )


def test_scoped_connection_never_dispatches_personal_or_legacy_tools(local):
    _, request, *_ = local([])
    advertised = request("", method="tools/list")["result"]["tools"]
    assert {t["name"] for t in advertised} == {"related_sessions", "shared_digest"}
    assert not {t.name for t in tools.TOOLS} & {"related_sessions", "shared_digest"}
    for name in [*(t.name for t in tools.TOOLS), "bind_task", "tokenpak_statusline"]:
        assert request(name, {"session_id": SECRET})["error"]["code"] == -32601
    assert request("", method="resources/list")["error"]["code"] == -32601
    assert request("", method="initialize")["result"]["capabilities"] == {"tools": {}}


@pytest.mark.parametrize(
    "stop", ["expired", "revoked", "stale", "switched", "closed", "no-discovery"]
)
def test_unavailable_binding_never_opens_summary_source(local, stop):
    def source():
        pytest.fail("source must not be read before authorization")

    rights = RIGHTS - {Right.DISCOVER} if stop == "no-discovery" else RIGHTS
    conn, request, service, policy, _, now = local([], rights=rights, source=source)
    if stop == "expired":
        now[0] = 200
    elif stop == "revoked":
        service.replace(replace(policy, version=2, assignments=()))
    elif stop == "stale":
        service.replace(replace(policy, version=2))
    elif stop == "switched":
        binding.write_session("different")
    elif stop == "closed":
        conn.close()
    with pytest.raises(PermissionError):
        conn.task_digest("resume")
    assert "error" in request("related_sessions")


@pytest.mark.parametrize("invalid", [199, None, float("nan"), 10**400])
def test_expired_discovery_stays_closed_and_audited_during_clock_failure(local, invalid):
    def source():
        pytest.fail("expired discovery opened the summary source")

    conn, request, _, _, records, now = local([], source=source)
    now[0] = 200
    with pytest.raises(PermissionError):
        conn.task_digest("resume")
    assert records[-1].time == 200 and not records[-1].allowed
    records.clear()
    now[0] = invalid
    assert "error" in request("related_sessions")
    assert "error" in request("shared_digest", {"boundary": "compact"})
    with pytest.raises(PermissionError):
        conn.task_digest("start")
    assert len(records) == 3
    for event in records:
        assert event.action == "related_sessions" and event.actor == ACTOR
        assert event.resource_id == ROOT.resource_id and event.binding_version == 1
        assert not event.allowed and event.time is None


def test_clock_recovery_cannot_restore_expired_summary(local):
    row = replace(
        _row(1, "evidence"), resource=replace(ROOT, resource_id="shared-1", expires_at=150)
    )
    conn, request, _, _, records, now = local([row])
    assert _call(request)["sessions"] == [row.render()]
    now[0] = 150
    assert conn.task_digest("resume")["entries"] == []
    now[0] = 149
    assert "error" in request("related_sessions")
    assert records[-1].time is None and not records[-1].allowed
    now[0] = 150
    assert _call(request)["sessions"] == []


def test_bounded_digest_refreshes_and_pages_without_disclosing_private_sequences(local):
    rows = [_row(1, "verified_revision")]
    all_rows = [_row(i, "evidence", f"source-{i}", "x" * 766) for i in range(2, 21)]
    conn, request, *_ = local(rows, resources=tuple(r.resource for r in rows + all_rows))
    cursor = conn.task_digest("start")["cursor"]
    rows.extend(all_rows)
    received = []
    for _ in range(3):
        digest = conn.task_digest("compact", after=cursor)
        assert len(digest["entries"]) <= 8
        assert len(json.dumps(digest)) < 10240
        assert "sequence" not in repr(digest)
        received.extend(digest["entries"])
        cursor = digest["cursor"]
    assert not digest["more"]
    assert received == [r.render() for r in all_rows]
    assert conn.task_digest("resume", after=cursor)["entries"] == []
    assert len(_call(request)["sessions"]) == 8
    assert conn.task_digest("start")["verified_revision"] == rows[0].render()


@pytest.mark.parametrize(
    "bad", [None, False, 0, -1, 9, 10**400, 1.5, float("nan"), float("inf"), "", [], {}]
)
def test_invalid_local_tool_arguments_never_fall_back_to_broader_context(local, bad):
    _, request, *_ = local([_row(1, "evidence")])
    assert "error" in request("related_sessions", {"limit": bad})
    assert "error" in request("shared_digest", {"boundary": bad})
    assert "error" in request("shared_digest", {"boundary": "resume", "after": bad})


@pytest.mark.parametrize("bad", [None, {}, [], "", "\ud800", "x" * 769, False, 1])
def test_summary_validation_rejects_bad_content_before_serialization(bad):
    with pytest.raises(ValueError, match="summary"):
        _row(1, text=bad)


def test_unavailable_source_and_ambiguous_records_do_not_leak_details(local):
    def fail():
        raise OSError(SECRET)

    row = _row(1, "evidence")
    for source in (fail, lambda: (row, row), lambda: [row], lambda: (None,)):
        _, request, *_ = local([row], source=source)
        response = request("related_sessions")
        assert "error" in response
        assert SECRET not in repr(response)


@pytest.mark.parametrize("name", [[], {}, None, "unknown", "bad\ud800"])
def test_unknown_tool_names_are_not_reflected(local, name):
    _, request, *_ = local([])
    assert request(name)["error"] == {"code": -32601, "message": "Unknown task tool"}


@pytest.mark.parametrize("bad", [None, False, 1.5, [], {}, "", "\ud800"])
def test_ill_formed_summary_metadata_is_rejected(bad):
    for field in ("kind", "session_id", "sequence", "resource"):
        with pytest.raises(ValueError):
            replace(_row(1), **{field: bad})
    with pytest.raises(ValueError):
        replace(_row(1), resource=replace(ROOT, artifact=True))


def test_personal_connection_rejects_task_tools_even_with_active_session(tmp_path, monkeypatch):
    monkeypatch.setenv(binding.ENV, str(tmp_path))
    binding.write_session(ACTOR.session)
    answers = []
    monkeypatch.setattr(server, "_send", answers.append)
    conn = server._Connection(server.CompanionState(config=CompanionConfig(journal_dir=tmp_path)))
    with pytest.raises(PermissionError):
        conn.task_digest("start")
    try:
        conn.receive('{"id":1,"method":"tools/call","params":{"name":"related_sessions"}}')
        conn.receive('{"id":2,"method":"tools/call","params":{"name":"shared_digest"}}')
    finally:
        conn.close()
    assert [response["error"]["code"] for response in answers] == [-32601, -32601]
