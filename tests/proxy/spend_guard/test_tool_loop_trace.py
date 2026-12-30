# SPDX-License-Identifier: Apache-2.0
"""The tool loop of a coding agent in the Responses format, through a real proxy.

The client sends its complete history each time, as Codex does. The provider is a server on
loopback. ``test_hold_trace.py`` has the same sequence for questions in the Chat format.
"""

from __future__ import annotations

import http.client
import json
import selectors
import sqlite3
import threading
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import _CHUNK, _isolated  # noqa: F401
from tests.proxy.test_upstream_attempt_records import (
    ROUTES,
    _reset,
    loopback_only,  # noqa: F401
    proxy,  # noqa: F401
)
from tokenpak.proxy import server, tokenpak_guard
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

pytestmark = pytest.mark.needs_proxy

PATH = "/v1/responses"
SESSION = "synthetic-session"
SOFT = "tokenpak_spend_guard_blocked"
PAUSE = "tokenpak_reroute_recommended"
TASK = "Audit the ledger module."
REPLIES = ["yes", "[TPK: allow=once] continue", "[TIP: allow=once] continue"]
USAGE = {
    "input_tokens": 26_000,
    "output_tokens": 5,
    "total_tokens": 26_005,
    "input_tokens_details": {"cached_tokens": 0},
}


class _Provider:
    """Records the complete requests. An answer is a call of a tool, or what ``mode`` says."""

    def __init__(self, listens: bool = True) -> None:
        self.got: list[tuple[dict[str, str], bytes]] = []
        self.calls = "custom_tool_call"
        self.mode = "success"
        self.asked, self.proceed, self.cut_off = (threading.Event() for _ in range(3))
        provider = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                provider.got.append(({k.lower(): v for k, v in self.headers.items()}, raw))
                provider.asked.set()
                try:
                    provider.answer(self, bool(json.loads(raw).get("stream")))
                except OSError:
                    provider.cut_off.set()

            def log_message(self, *_args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler, bind_and_activate=False)
        self.server.server_bind()  # Without ``listen`` the port refuses each connection.
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.listens = listens
        if listens:
            self.server.server_activate()
            threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def call(self) -> dict[str, str]:
        given = "input" if self.calls == "custom_tool_call" else "arguments"
        name = f"call_{len(self.got)}"
        return {"type": self.calls, "call_id": name, "name": "check", given: "{}"}

    def answer(self, handler: BaseHTTPRequestHandler, stream: bool) -> None:
        whole: dict[str, Any] = {"id": "resp_1", "status": "completed", "output": [self.call()]}
        if "no usage" not in self.mode:
            whole["usage"] = USAGE
        status, kind, raw = 200, "application/json", json.dumps(whole).encode()
        first = len(raw) // 2
        if self.mode == "provider error":
            status, raw = 400, b'{"error":{"type":"invalid_request_error","message":"no"}}'
        elif stream:
            kind = "text/event-stream"
            events = [
                {"type": "response.created", "response": {"id": "resp_1"}},
                {"type": "response.completed", "response": whole},
            ]
            frames = [f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events]
            first, raw = len(frames[0]), b"".join(frames)
        if self.mode.startswith("client leaves before"):
            self.proceed.wait(20)
        handler.send_response(status)
        handler.send_header("Content-Type", kind)
        if self.mode != "client leaves the stream":
            handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        if self.mode == "client leaves the stream":
            while not self.proceed.wait(0.02):
                handler.wfile.write(raw[:first])
        handler.wfile.write(raw[:first] if self.mode == "interrupted" else raw)

    def close(self) -> None:
        self.proceed.set()
        if self.listens:
            self.listens = False
            self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def provider(request):
    made = _Provider(listens=getattr(request, "param", True))
    yield made
    made.close()


class _Step(NamedTuple):
    status: int
    error: dict[str, Any]
    request_id: str


class _Agent:
    """A client that keeps its history, and leaves out each refusal of the proxy."""

    def __init__(self, running: Any, provider: _Provider, folder: Path, stream: bool) -> None:
        self.proxy, self.provider, self.folder, self.stream = running, provider, folder, stream
        self.history: list[dict[str, Any]] = [
            self._message("user", "input_text", "Look at billing_ledger.py."),
            self._message("assistant", "output_text", _CHUNK * 600),
        ]
        self.posted: list[bytes] = []
        self.trace: list[tuple[int, int, list[str]]] = []  # Status, sends and holds.

    @staticmethod
    def _message(role: str, kind: str, text: str) -> dict[str, Any]:
        return {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}

    def _start(self) -> http.client.HTTPConnection:
        request = {"model": "gpt-4o", "max_output_tokens": 128, "input": self.history}
        self.posted.append(json.dumps({**request, "stream": self.stream}).encode())
        connection = http.client.HTTPConnection("127.0.0.1", self.proxy.port, timeout=20)
        names = {"Content-Type": "application/json", "session-id": SESSION, "thread-id": SESSION}
        connection.request("POST", PATH, self.posted[-1], {**names, **ROUTES[PATH]})
        return connection

    def send(self) -> _Step:
        with closing(self._start()) as connection:
            answer = connection.getresponse()
            raw = answer.read()
        error = json.loads(raw)["error"] if answer.status != 200 else {}
        if answer.status == 200 and self.provider.mode == "success":
            self.history.append(self.provider.call())
        self.trace.append((answer.status, len(self.provider.got), self.holds))
        return _Step(answer.status, error, answer.headers["X-TokenPak-Request-ID"])

    def say(self, text: str) -> _Step:
        self.history.append(self._message("user", "input_text", text))
        return self.send()

    def run_tool(self) -> _Step:
        call = self.history[-1]
        output = {"type": f"{call['type']}_output", "call_id": call["call_id"], "output": "ok"}
        self.history.append(output)
        return self.send()

    def leave(self) -> None:
        """Send the request, and end the connection before the answer is complete."""
        connection = self._start()
        assert self.provider.asked.wait(10)
        client = connection.sock
        if self.provider.mode == "client leaves the stream":
            while b"response.created" not in client.recv(65536):
                pass
            _reset(client)
            assert self.provider.cut_off.wait(10)
            return
        _reset(client)
        with selectors.DefaultSelector() as selector:
            selector.register(self.proxy.clients[-1], selectors.EVENT_READ)
            assert selector.select(10), "the proxy did not learn of the reset"
        self.provider.proceed.set()

    def rows(self, file: str, sql: str, *values: Any) -> list[dict[str, Any]]:
        if not (self.folder / file).exists():
            return []
        with closing(sqlite3.connect(self.folder / file)) as conn:
            conn.row_factory = sqlite3.Row
            table = sql.split(" FROM ")[1].split()[0]
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                return []
            return [dict(row) for row in conn.execute(sql, values)]

    @property
    def holds(self) -> list[str]:
        rows = self.rows("guard.db", "SELECT status FROM pending_requests ORDER BY rowid")
        return [row["status"] for row in rows]

    @property
    def audits(self) -> list[dict[str, Any]]:
        return self.rows("guard.db", "SELECT * FROM spend_guard_audit ORDER BY id")

    @property
    def sends(self) -> list[bytes]:
        """The bodies that reached the provider, after a check of their headers."""
        for headers, body in self.provider.got:
            assert headers["authorization"] == ROUTES[PATH]["Authorization"]
            assert (headers["session-id"], headers["thread-id"]) == (SESSION, SESSION)
            assert headers["content-type"] == "application/json"
            assert headers["content-length"] == str(len(body))
            assert not [name for name in headers if "tokenpak" in name]
        return [body for _, body in self.provider.got]

    def expire_hold(self) -> None:
        with closing(sqlite3.connect(self.folder / "guard.db")) as conn, conn:
            sql = "UPDATE pending_requests SET expires_at=? WHERE status='pending'"
            assert conn.execute(sql, (time.time() - 1,)).rowcount == 1

    def make_holds_older(self, seconds: float) -> None:
        with closing(sqlite3.connect(self.folder / "guard.db")) as conn, conn:
            conn.execute("UPDATE pending_requests SET created_at=created_at-?", (seconds,))

    def settle(self) -> None:
        assert self.proxy.shutdown.wait_for_drain(timeout=10)
        assert self.proxy.monitor.flush(timeout=5)


@pytest.fixture
def agent(proxy, provider, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "5")
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    # The provider is known by its host, and this one stands for OpenAI.
    monkeypatch.setattr(proxy.router, "_detect_provider_from_host", lambda _host: "openai")
    return lambda stream=False: _Agent(proxy, provider, tmp_path, stream)


def _to_tool_hold(client: _Agent) -> _Step:
    """The task is held and approved, and the result of its first tool is held."""
    assert client.say(TASK).error["type"] == SOFT
    assert client.say("yes").status == 200
    return client.run_tool()


# SGR-01


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("calls", ["custom_tool_call", "function_call"])
@pytest.mark.parametrize("word", ["TPK", "TIP"])
def test_each_tool_result_is_held_and_each_approval_sends_the_held_request_once(
    agent, provider, word, calls, stream
):
    provider.calls = calls
    client = agent(stream)
    steps = [client.say(TASK), client.say("yes"), client.run_tool()]
    steps += [client.say(f"[{word}: allow=once] continue"), client.run_tool()]
    assert client.trace == [
        (402, 0, ["pending"]),
        (200, 1, ["consumed"]),
        (402, 1, ["consumed", "pending"]),
        (200, 2, ["consumed", "consumed"]),
        # The approval is in the history now. It does not approve this request.
        (402, 2, ["consumed", "consumed", "pending"]),
    ]
    held = [step.error for step in steps[::2]]
    assert [error["type"] for error in held] == [SOFT] * 3
    assert len({error["pending_id"] for error in held}) == 3
    # The held requests, byte for byte: without the approval, and with the tool result.
    assert client.sends == [client.posted[0], client.posted[2]]
    assert json.loads(client.sends[1])["input"][-1]["type"] == f"{calls}_output"
    client.settle()
    settled = client.rows("guard.db", "SELECT status FROM budget_reservations")
    usage = client.rows("monitor.db", "SELECT status_code FROM requests")
    assert ([r["status"] for r in settled], len(usage)) == (["settled"] * 2, 2)


@pytest.mark.parametrize("reply", REPLIES)
def test_a_late_approval_of_an_expired_tool_hold_sends_the_new_request_once(agent, reply):
    """The held body is not used. The request with the reply in it is sent, once."""
    client = agent()
    _to_tool_hold(client)
    client.expire_hold()
    assert client.say(reply).status == 200
    assert client.trace[-1] == (200, 2, ["consumed", "consumed"])
    sent = json.loads(client.sends[1])
    text = sent["input"][-1]["content"][0]
    assert text["text"] == reply.rpartition("] ")[2]  # Without the directive.
    text["text"] = reply
    assert sent == json.loads(client.posted[3])
    # The next tool result needs its own approval.
    assert client.run_tool().error["type"] == SOFT
    assert client.trace[-1] == (402, 2, ["consumed", "consumed", "pending"])


def test_an_expired_tool_hold_that_is_sent_again_gets_a_new_hold_and_no_send(agent):
    client = agent()
    first = _to_tool_hold(client).error["pending_id"]
    client.expire_hold()
    again = client.send()
    assert (again.error["type"], again.error["reason"]) == (
        SOFT,
        "projected_exceeds_context_window_percent",
    )
    assert again.error["pending_id"] != first
    assert client.trace[-1] == (402, 1, ["consumed", "discarded", "pending"])


@pytest.mark.parametrize("reply", REPLIES)
@pytest.mark.parametrize("held", ["task", "tool result"])
def test_an_enforced_pause_keeps_the_hold_pending_and_sends_nothing(
    agent, monkeypatch, held, reply
):
    """The historical baseline of SGR-01 names a consumed hold here. That has changed.

    The pause now comes before the approval is used. So the hold still waits, and the same
    reply releases it when the pause is gone.
    """
    client = agent()
    hold = (client.say(TASK) if held == "task" else _to_tool_hold(client)).error["pending_id"]
    (_, sends, holds), audits = client.trace[-1], client.audits
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    for paused in (client.say(reply), client.send()):
        assert (paused.error["type"], paused.error["pending_id"]) == (PAUSE, hold)
        assert client.trace[-1] == (402, sends, holds)
    assert holds[-1] == "pending" and client.audits == audits
    reservations = client.rows("guard.db", "SELECT status FROM budget_reservations")
    assert len(reservations) == sends
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "advise")
    assert client.send().status == 200
    assert client.trace[-1] == (200, sends + 1, [*holds[:-1], "consumed"])
    assert client.sends[-1] == client.posted[0 if held == "task" else 2]


def test_an_enforced_pause_opens_no_hold_for_a_tool_result(agent, provider, monkeypatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", "enforce")
    client = agent()
    client.history += [client._message("user", "input_text", TASK), provider.call()]
    for step in (client.run_tool(), client.say("yes")):
        assert step.error["type"] == PAUSE and "pending_id" not in step.error
    assert client.trace == [(402, 0, [])] * 2 and client.audits == []


# SGR-03


UNKNOWN = ("failed", "upstream_outcome_unknown")
LEFT = ("failed", "handler_exit_unrecorded")
DONE = ("completed", "")
MEASURED = (200, "provider_usage_rate_estimate")
ESTIMATED = (200, "local_usage_rate_estimate")
REFUSED = (400, "non_success_cost_unmeasured")
# What the client got, the reservation, the plan of the send, and the usage row.
OUTCOMES = [
    ("success", False, 200, "settled", DONE, MEASURED),
    ("success", True, 200, "settled", DONE, MEASURED),
    ("provider error", False, 400, "settled", DONE, REFUSED),
    ("provider error", True, 400, "settled", DONE, REFUSED),
    # The outcome is unknown, so the reservation stays and there is no cost.
    ("interrupted", False, 502, "active", UNKNOWN, None),
    ("interrupted", True, 200, "active", UNKNOWN, None),
    # The cost is an estimate, and the row says so.
    ("no usage", False, 200, "settled", DONE, ESTIMATED),
    ("no usage", True, 200, "settled", DONE, ESTIMATED),
    # The client got nothing. No row says that it left.
    ("client leaves before", False, None, "settled", DONE, MEASURED),
    ("client leaves before", True, None, "active", LEFT, None),
    ("client leaves before, no usage", False, None, "active", LEFT, None),
    ("client leaves the stream", True, None, "settled", DONE, ESTIMATED),
]


def _only(client: _Agent, file: str, table: str, where: str = "1") -> dict[str, Any]:
    (row,) = client.rows(file, f"SELECT * FROM {table} WHERE {where}")
    return row


def _records(client: _Agent) -> list[dict[str, Any]]:
    """Each row that is left of the approved send, from the hold to the usage."""
    client.settle()
    found = client.rows("guard.db", "SELECT * FROM pending_requests")
    found += client.audits
    for table in ("budget_reservations", "budget_guard_coverage"):
        found += client.rows("guard.db", f"SELECT * FROM {table}")
    found += client.rows("home/execution_ledger.db", "SELECT * FROM execution_plans")
    return found + client.rows("monitor.db", "SELECT * FROM requests")


@pytest.mark.parametrize(
    "mode,stream,status,reserved,plan,usage",
    OUTCOMES,
    ids=[f"{mode}-{'stream' if stream else 'json'}" for mode, stream, *_ in OUTCOMES],
)
def test_an_approved_send_can_be_followed_from_its_reservation_to_its_result(
    agent, provider, mode, stream, status, reserved, plan, usage
):
    client = agent(stream)
    hold = client.say(TASK).error["pending_id"]
    provider.mode = mode
    client.history.append(client._message("user", "input_text", "yes"))
    if status is None:
        client.leave()
    else:
        answer = client.send()
        assert answer.status == status
    records = _records(client)
    assert client.holds == ["consumed"]
    assert [(row["event_type"], row["pending_id"]) for row in client.audits] == [
        ("block", hold),
        ("replay", hold),
    ]
    assert client.sends == [client.posted[0]]

    # Also when the client got no answer, the record of the approval names its send.
    ticket = _only(client, "guard.db", "budget_reservations")
    name = ticket["reservation_id"]
    attempt = _only(client, "guard.db", "budget_guard_coverage", f"reservation_id='{name}'")
    sent = _only(client, "home/execution_ledger.db", "execution_plans")
    assert sent["request_id"] == ticket["request_id"]
    assert json.loads(client.audits[1]["extra_json"]) == {"request_id": ticket["request_id"]}
    if status is not None:
        assert answer.request_id == ticket["request_id"]
    assert (ticket["status"], attempt["attempts"]) == (reserved, 1)
    assert (sent["status"], sent["failure_reason"]) == plan
    rows = client.rows("monitor.db", "SELECT * FROM requests")
    if usage is None:
        assert rows == [] and ticket["actual_cost_usd"] is None
    else:
        (row,) = rows
        assert row["guard_reservation_id"] == name
        assert (row["status_code"], row["cost_basis"]) == usage
        assert row["estimated_cost"] == pytest.approx(ticket["actual_cost_usd"])
        assert (row["estimated_cost"] > 0) == (row["status_code"] == 200)
    # After the approval no record has a text of the conversation.
    stored = repr(records)
    assert TASK not in stored and _CHUNK[:40] not in stored


@pytest.mark.parametrize(
    "approval,evaluate",
    [
        ("yes", "built-in"),
        ("yes", "wrapped"),
        ("[TPK: allow=once] continue", "built-in"),
        ("[TPK: allow=once] continue", "wrapped"),
        ("late yes", "built-in"),
        ("late yes", "wrapped"),
        # With a replaced ``evaluate`` a directive in a new request approves no spend.
        ("direct", "built-in"),
    ],
)
def test_the_record_of_an_approval_names_its_send(agent, monkeypatch, approval, evaluate):
    if evaluate == "wrapped":
        built_in = tokenpak_guard.evaluate
        monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: built_in(*a, **k))
    client = agent()
    if approval == "direct":  # The directive comes with the question, so there is no hold.
        answer = client.say(f"[TPK: allow=once] {TASK}")
    else:
        client.say(TASK)
        if approval == "late yes":
            client.expire_hold()
        answer = client.say(approval.removeprefix("late "))
    assert answer.status == 200
    client.settle()
    approved = client.audits[-1]
    ticket = _only(client, "guard.db", "budget_reservations")
    sent = _only(client, "home/execution_ledger.db", "execution_plans")
    assert json.loads(approved["extra_json"]) == {"request_id": ticket["request_id"]}
    assert ticket["request_id"] == sent["request_id"] == answer.request_id
    holds = client.rows("guard.db", "SELECT pending_id FROM pending_requests")
    assert approved["pending_id"] == (holds[0]["pending_id"] if holds else "")
    held = approval in ("yes", "[TPK: allow=once] continue")
    assert approved["event_type"] == ("replay" if held else "tip_bypass")


def test_an_approved_request_without_a_free_slot_records_no_send(agent, provider, monkeypatch):
    class Full:
        def acquire(self, timeout: float = 0) -> bool:
            return False

    client = agent()
    client.say(TASK)
    monkeypatch.setattr(server, "_get_upstream_semaphore", lambda *_args: Full())
    assert client.say("yes").status == 503
    assert client.trace[-1] == (503, 0, ["consumed"])
    client.settle()
    assert _only(client, "guard.db", "budget_reservations")["status"] == "released"
    coverage = client.rows("guard.db", "SELECT * FROM budget_guard_coverage")
    assert [(row["attempts"], row["state"]) for row in coverage] == [(0, "unsent")] * 2
    assert client.rows("home/execution_ledger.db", "SELECT * FROM execution_plans") == []
    assert client.rows("monitor.db", "SELECT * FROM requests") == []


@pytest.mark.parametrize("provider", [False], indirect=True, ids=["not-listening"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tries", [1, 2])
def test_a_refused_connection_is_recorded_as_unsent(agent, monkeypatch, tries, stream):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", str(tries))
    counted = []
    send_failed = RequestAccounting.send_failed
    monkeypatch.setattr(
        RequestAccounting,
        "send_failed",
        lambda *args: counted.append(args[0].attempts) or send_failed(*args),
    )
    client = agent(stream)
    client.say(TASK)
    assert client.say("yes").status == 502
    client.settle()
    assert counted == list(range(1, tries + 1))
    ticket = _only(client, "guard.db", "budget_reservations")
    assert (ticket["status"], ticket["actual_cost_usd"]) == ("released", None)
    # The row still names the reservation that was released.
    name = ticket["reservation_id"]
    attempt = _only(client, "guard.db", "budget_guard_coverage", f"reservation_id='{name}'")
    assert (attempt["attempts"], attempt["state"]) == (0, "unsent")
    assert attempt["ended_at"] is not None
    assert client.rows("monitor.db", "SELECT * FROM requests") == []


def _causes(client: _Agent) -> list[tuple[str, str | None]]:
    return [
        (row["event_type"], json.loads(row["extra_json"] or "{}").get("cause"))
        for row in client.audits
    ]


@pytest.mark.parametrize("calls", ["custom_tool_call", "function_call"])
def test_the_record_of_each_hold_has_its_cause(agent, provider, calls):
    provider.calls = calls
    client = agent()
    second = _to_tool_hold(client).error["pending_id"]
    retry = client.send()
    assert (retry.error["pending_id"], retry.error["reason"]) == (second, "anti_loop_cache")
    # After 30 seconds the hold answers a retry itself, and quick repeats share one record.
    client.make_holds_older(31)
    for _ in range(3):
        late = client.send()
        assert (late.status, late.error["pending_id"]) == (402, second)
    assert client.trace[-1] == (402, 1, ["consumed", "pending"])
    assert client.say("[TPK: allow=once] continue").status == 200
    # In place of the tool result there is a new question.
    client.history.pop()
    third = client.say("Now audit the invoices.").error["pending_id"]
    assert _causes(client) == [
        ("block", "question"),
        ("replay", None),
        ("block", "tool_result"),
        ("anti_loop_hit", "retry"),
        ("pending_waiting", "retry"),
        ("replay", None),
        ("block", "question"),
    ]
    first = client.audits[0]["pending_id"]
    assert [row["pending_id"] for row in client.audits] == [first] * 2 + [second] * 4 + [third]
    stored = repr([(row["reason"], row["extra_json"]) for row in client.audits])
    assert TASK not in stored and "invoices" not in stored and "call_" not in stored


def test_a_retry_behind_a_hold_gets_a_record_again_after_its_time(agent):
    client = agent()
    _to_tool_hold(client)
    client.make_holds_older(31)
    client.send()
    with closing(sqlite3.connect(client.folder / "guard.db")) as conn, conn:
        conn.execute("UPDATE spend_guard_audit SET ts=ts-31")
    client.send()
    assert _causes(client)[3:] == [("pending_waiting", "retry")] * 2


def test_a_tool_result_behind_an_unanswered_hold_is_no_retry(agent, provider):
    client = agent()
    hold = client.say(TASK).error["pending_id"]
    client.history.append(provider.call())
    later = client.run_tool()
    assert (later.status, later.error["pending_id"]) == (402, hold)
    assert client.trace[-1] == (402, 0, ["pending"])
    assert _causes(client) == [("block", "question"), ("pending_waiting", "tool_result")]


def test_a_request_of_an_expired_hold_that_comes_again_is_a_retry(agent):
    client = agent()
    _to_tool_hold(client)
    client.expire_hold()
    client.make_holds_older(31)
    assert client.send().error["type"] == SOFT
    assert _causes(client)[2:] == [("block", "tool_result"), ("block", "retry")]


def test_a_request_with_an_unknown_newest_item_says_so(agent):
    client = agent()
    assert client.send().error["type"] == SOFT  # The history ends with an answer.
    assert _causes(client) == [("block", "unknown")]
