# SPDX-License-Identifier: Apache-2.0
"""The proxy never repeats a request that the provider can have processed.

Each request goes through a real proxy, with a local stand-in for the provider.
"""

from __future__ import annotations

import asyncio
import gzip
import http.client
import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import httpcore
import httpx
import pytest
from h2.errors import ErrorCodes
from h2.events import ConnectionTerminated, StreamReset

from tokenpak.core import config_loader
from tokenpak.proxy import circuit_breaker, connection_pool, server, server_async, tokenpak_guard
from tokenpak.proxy._failed_send import NOT_SENT_EXCEPTIONS
from tokenpak.proxy.upstream_retry import UpstreamRetryPolicy

pytestmark = pytest.mark.needs_proxy

MODEL = "claude-fable-5-2"
MESSAGES = "/v1/messages"
SESSION = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": "synthetic-session"}
ANSWER = {
    "type": "message",
    "model": MODEL,
    "content": [],
    "usage": {"input_tokens": 5, "output_tokens": 1},
}
UNKNOWN = [
    httpx.RemoteProtocolError,
    httpx.LocalProtocolError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
]
LONG = "read this " * 2_000
EVENTS = [
    b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"input_tokens":5}}}\n\n',
    b'event: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":1}}\n\n',
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
]


class _Events(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A stream that can be read once, part by part."""

    def __iter__(self):
        yield from EVENTS

    async def __aiter__(self):
        for part in EVENTS:
            yield part


class _CutBody(httpx.SyncByteStream, httpx.AsyncByteStream):
    def __init__(self, error=httpx.RemoteProtocolError, close_error=None):
        self.error, self.close_error = error, close_error

    def __iter__(self):
        yield b'{"type":"message"'
        raise self.error if isinstance(self.error, Exception) else self.error("peer closed")

    async def __aiter__(self):
        for part in self:
            yield part

    def close(self):
        if self.close_error is not None:
            raise self.close_error("synthetic failure while closing")

    async def aclose(self):
        self.close()


def cut(status, error=httpx.ReadError, close_error=None, headers=()):
    """An answer whose body breaks off with *error*."""
    headers = [("content-type", "application/json"), *headers]
    return httpx.Response(status, headers=headers, stream=_CutBody(error, close_error))


def reset_stream(code, by_provider=True):
    """The error of HTTPX after the end of an HTTP/2 stream."""
    event = StreamReset(stream_id=1, error_code=code, remote_reset=by_provider)
    error = httpx.RemoteProtocolError("synthetic failure")
    error.__cause__ = httpcore.RemoteProtocolError(event)
    return error


def goaway(last_stream, code=ErrorCodes.NO_ERROR):
    """The error of HTTPX after the provider ended an HTTP/2 connection."""
    event = ConnectionTerminated()
    event.error_code, event.last_stream_id = code, last_stream
    error = httpx.RemoteProtocolError("synthetic failure")
    error.__cause__ = httpcore.RemoteProtocolError(event)
    return error


def reply(step, stream=False):
    """The provider's answer for a status, an error or a ready response."""
    if isinstance(step, Exception):
        raise step
    if isinstance(step, type):
        raise step("synthetic failure")
    if isinstance(step, httpx.Response):
        return step
    if step == 200 and stream:
        headers = {"content-type": "text/event-stream"}
        return httpx.Response(200, headers=headers, stream=_Events())
    return httpx.Response(step, json=ANSWER if step == 200 else {"type": "error", "code": step})


def check_answer(status, body, stream):
    """A success is the whole answer of the provider, and no error after a 200."""
    if status == 200 and stream:
        assert body == b"".join(EVENTS)
    elif status == 200:
        assert json.loads(body) == ANSWER


def cut_answer():
    return cut(200, httpx.RemoteProtocolError)


def cut_json():
    headers = {"content-type": "application/json"}
    return httpx.Response(200, headers=headers, content=b'{"type":"message", "text":"unfinis')


@pytest.fixture
def proxy(recording_proxy, tmp_path, monkeypatch):
    """``turn(steps, text)`` sends one client request; the provider answers in order."""
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path / "recovery"))

    def turn(steps, text="hello", *, stream=False, method="POST", url=MESSAGES, complete=True):
        """With *complete*, a success must be the whole answer."""
        left = list(steps)
        recording_proxy.received.clear()
        recording_proxy.answer = lambda _: reply(left.pop(0) if left else 200, stream)
        body = {
            "model": MODEL,
            "max_tokens": 9,
            "stream": stream,
            "messages": [{"role": "user", "content": text}],
        }
        answer = recording_proxy.send(method, url, body if method == "POST" else None, SESSION)
        if complete:
            check_answer(answer.status, answer.body, stream)
        return answer.status, len(recording_proxy.received), answer.body

    recording_proxy.turn = turn
    return recording_proxy


@pytest.fixture
def guard(proxy, tmp_path, monkeypatch):
    """Turn Spend Guard on, so that the long text needs an approval."""

    def on(**settings):
        settings = {
            "enabled": True,
            "dollar_cap_enabled_by_default": True,
            "block_cost_usd": 0.01,
            "audit_db_path": str(tmp_path / "guard.db"),
            **settings,
        }
        (tmp_path / "config.json").write_text(json.dumps({"spend_guard": settings}))
        monkeypatch.setattr(config_loader, "_config", None)

    on()
    proxy.guard = on
    return proxy


@pytest.fixture(params=["sync", "async"])
def either(request, proxy, monkeypatch):
    """``turn`` of the usual proxy, or of the experimental async one."""
    if request.param == "sync":
        return proxy.turn
    monkeypatch.setattr(server_async, "_proxy_server_ref", proxy)

    def turn(steps, text=None, *, stream=False, complete=True):
        left, sends = list(steps), []

        def upstream(received):
            sends.append(received)
            return reply(left.pop(0) if left else 200, stream)

        payload = {"model": MODEL, "max_tokens": 9, "stream": stream, "messages": []}
        if text is not None:
            payload["messages"].append({"role": "user", "content": text})

        async def receive():
            return {"type": "http.request", "body": json.dumps(payload).encode()}

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                monkeypatch.setattr(server_async, "_async_client", client)
                incoming = server_async.Request(
                    {"type": "http", "method": "POST", "path": MESSAGES, "headers": []}, receive
                )
                answer = await server_async._forward_request(
                    incoming, "https://api.anthropic.com" + MESSAGES
                )
                if hasattr(answer, "body_iterator"):
                    return answer.status_code, b"".join([c async for c in answer.body_iterator])
                return answer.status_code, answer.body

        status, body = asyncio.run(run())
        if complete:
            check_answer(status, body, stream)
        return status, len(sends), body

    return turn


@pytest.mark.parametrize("stream", [False, True])
def test_failed_send_does_not_save_prompt_text(either, tmp_path, monkeypatch, stream):
    monkeypatch.delenv("TOKENPAK_RETRY_PERSIST_BODY", raising=False)
    marker = "synthetic-request-body"
    status, sends, _ = either(
        [cut(200) if stream else httpx.ReadError], marker, stream=stream, complete=False
    )
    assert status in (200, 502) and sends == 1
    records = list((tmp_path / "recovery").glob("*.json"))
    assert len(records) == 1
    text = records[0].read_text()
    assert marker not in text
    assert "body_preview_utf8" not in json.loads(text)


def query(path, statement):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(statement).fetchall()


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", UNKNOWN)
def test_a_request_with_an_unknown_outcome_is_sent_once(proxy, error, stream):
    status, sends, body = proxy.turn([error], stream=stream)
    assert (status, sends) == (502, 1)
    detail = json.loads(body)["error"]
    assert detail["type"] == "upstream_terminal_failure"
    assert "did not send it again" in detail["message"]


@pytest.mark.parametrize("answer", [cut_answer, cut_json])
def test_a_cut_answer_is_not_asked_for_again(proxy, answer):
    status, sends, body = proxy.turn([answer()])
    assert (status, sends) == (502, 1)
    assert "did not send it again" in json.loads(body)["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [502, 504])
def test_the_json_error_of_a_gateway_goes_to_the_client_unchanged(either, status, stream):
    """It is the text of the provider, so it gets no warning of TokenPak."""
    text = b'{"error": {"message":  "gateway timeout"}}'
    received = either([httpx.Response(status, stream=httpx.ByteStream(text))], stream=stream)
    assert received == (status, 1, text)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("step", [*NOT_SENT_EXCEPTIONS, 429, 503])
def test_an_unsent_or_refused_request_is_repeated(proxy, step, stream):
    assert proxy.turn([step, step], stream=stream)[:2] == (200, 3)


@pytest.mark.parametrize("stream", [False, True])
def test_an_unknown_outcome_ends_the_repeats(proxy, monkeypatch, stream):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "4")  # the last one would succeed
    steps = [httpx.ConnectError, 503, httpx.ReadError]
    assert proxy.turn(steps, stream=stream)[:2] == (502, 3)


def test_a_connection_that_failed_last_is_no_unknown_outcome(proxy):
    status, sends, body = proxy.turn([503, httpx.ConnectError, httpx.ConnectError])
    assert (status, sends) == (502, 3)
    assert "charged" not in json.loads(body)["error"]["message"]


@pytest.mark.parametrize("step", [*UNKNOWN, 502, 504, cut_json])
def test_a_get_request_is_still_repeated(proxy, step):
    step = step() if step is cut_json else step
    assert proxy.turn([step], method="GET", url="/v1/models")[:2] == (200, 2)


@pytest.mark.parametrize(("setting", "sends"), [("0", 1), ("1", 1), ("2", 2), ("5", 5)])
def test_the_setting_still_limits_the_sends(proxy, monkeypatch, setting, sends):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", setting)
    assert proxy.turn([503] * 9)[:2] == (503, sends)
    circuit_breaker._reset_registry_for_testing()
    assert proxy.turn([httpx.ReadError] * 9)[:2] == (502, 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "approval", ["yes", "[TIP: allow=once] go", "[TIP: bypass=on max=$9] go", "[TIP: max=$9] go"]
)
@pytest.mark.parametrize(
    ("step", "expected"),
    [
        (503, (503, 1)),
        (504, (504, 1)),
        (httpx.ReadError, (502, 1)),
        (429, (200, 2)),
        (httpx.ConnectError, (200, 2)),
    ],
)
def test_one_approval_gives_one_send_that_the_provider_can_accept(
    guard, approval, step, expected, stream
):
    if approval == "yes":
        assert guard.turn([], LONG, stream=stream)[:2] == (402, 0)
        text = approval
    else:
        text = f"{approval} {LONG}"
    assert guard.turn([step], text, stream=stream)[:2] == expected


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("approval", ["yes", "[TIP: allow=once] go " + LONG])
def test_one_approval_gives_one_send_with_a_replaced_evaluate(guard, monkeypatch, approval, stream):
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")  # It takes the directive out.
    built_in = tokenpak_guard.evaluate
    monkeypatch.setattr(tokenpak_guard, "evaluate", lambda *a, **k: built_in(*a, **k))
    if approval == "yes":
        assert guard.turn([], LONG, stream=stream)[:2] == (402, 0)
    assert guard.turn([503], approval, stream=stream)[:2] == (503, 1)


def test_a_late_yes_is_one_approval_too(guard, tmp_path):
    assert guard.turn([], LONG)[:2] == (402, 0)
    with closing(sqlite3.connect(tmp_path / "guard.db")) as conn, conn:
        conn.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 1,))
    body = [{"role": "user", "content": LONG}, {"role": "assistant", "content": "held"}]
    body.append({"role": "user", "content": "yes"})
    guard.received.clear()
    guard.answer = lambda _: reply(503)
    payload = {"model": MODEL, "max_tokens": 9, "messages": body}
    assert guard.send("POST", MESSAGES, payload, SESSION).status == 503
    assert len(guard.received) == 1


def test_other_requests_keep_the_repeat_after_a_503(guard):
    assert guard.turn([503])[:2] == (200, 2)
    longer = LONG * 4
    guard.guard(block_cost_usd=0, default_context_window_percent=1)
    assert guard.turn([503], "[TIP: allow=session] go " + longer)[:2] == (200, 2)
    assert guard.turn([503], "again " + longer)[:2] == (200, 2)


def test_an_approved_request_does_not_use_an_idle_connection(guard, monkeypatch):
    asked = []
    pool = guard._connection_pool
    send = pool.request
    monkeypatch.setattr(
        pool, "request", lambda *a, **k: asked.append(k["new_connection"]) or send(*a, **k)
    )
    assert guard.turn([])[:2] == (200, 1)
    assert guard.turn([], "[TIP: allow=once] go " + LONG)[:2] == (200, 1)
    assert asked == [False, True]


@pytest.mark.parametrize(
    ("step", "plan", "hold"),
    [
        (httpx.ReadError, "upstream_outcome_unknown", "active"),
        (502, "upstream_outcome_unknown", "active"),
        (504, "upstream_outcome_unknown", "active"),
        ((502, httpx.ConnectTimeout), "upstream_outcome_unknown", "active"),
        ((200, httpx.ConnectError), "upstream_outcome_unknown", "active"),
        (httpx.ConnectError, "handler_exit_unrecorded", "released"),
        ([503, httpx.ConnectError, httpx.ConnectError], "handler_exit_unrecorded", "released"),
        ([429, httpx.ConnectTimeout, httpx.PoolTimeout], "handler_exit_unrecorded", "released"),
        ([503, httpx.ReadError], "upstream_outcome_unknown", "active"),
    ],
)
@pytest.mark.parametrize("stream", [False, True])
def test_the_records_keep_an_unknown_outcome_apart(guard, tmp_path, step, plan, hold, stream):
    guard.guard(reservations_enabled=True)
    steps = [step] * 3
    if isinstance(step, list):
        steps = step
    elif isinstance(step, tuple):
        steps = [cut(*step)]
    begun = stream and step == (200, httpx.ConnectError)
    expected = 200 if begun else 504 if step == 504 else 502
    assert guard.turn(steps, stream=stream, complete=not begun)[0] == expected
    assert guard.shutdown.wait_for_drain(timeout=5)
    plans = query(
        tmp_path / "home" / "execution_ledger.db",
        "SELECT status, failure_reason FROM execution_plans",
    )
    assert plans == [("failed", plan)]
    assert query(tmp_path / "guard.db", "SELECT status FROM budget_reservations") == [(hold,)]
    (provider,) = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
    assert provider["total_failures"] == 1


@pytest.mark.parametrize("method", [None, "POST", "PUT", "PATCH", "DELETE", "get", ""])
def test_only_get_and_head_count_as_safe(method):
    policy = UpstreamRetryPolicy.from_env(b"{}", method=method)
    assert not policy.retry_for_exception(
        httpx.ReadError("synthetic"), 0, stream_started=False
    ).should_retry


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("error", [httpx.ReadError, httpx.RemoteProtocolError, httpx.ConnectError])
def test_a_refusal_counts_also_when_its_body_breaks_off(either, status, error, stream):
    assert either([cut(status, error)], stream=stream)[:2] == (200, 2)
    received = either([cut(status, error) for _ in range(9)], stream=stream)
    assert received[:2] == (status, 3)
    assert f"refused the request with HTTP {status}" in json.loads(received[2])["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", NOT_SENT_EXCEPTIONS)
def test_no_error_type_counts_as_unsent_after_the_answer_began(either, error, stream):
    status, sends, body = either([cut(502, error)], stream=stream)
    assert sends == 1
    assert "can charge it again" in body.decode()
    if not stream:
        assert status == 502


@pytest.mark.parametrize("stream", [False, True])
def test_one_approval_gives_one_send_after_a_cut_gateway_error(guard, stream):
    text = "[TIP: allow=once] go " + LONG
    steps = [cut(502, httpx.ConnectTimeout)]
    assert guard.turn(steps, text, stream=stream)[:2] == (502, 1)


@pytest.mark.parametrize("stream", [False, True])
def test_a_refused_http2_stream_is_repeated(either, stream):
    assert either([reset_stream(ErrorCodes.REFUSED_STREAM)], stream=stream)[:2] == (200, 2)


@pytest.mark.parametrize(
    "error",
    [
        reset_stream(ErrorCodes.CANCEL),
        reset_stream(ErrorCodes.INTERNAL_ERROR),
        reset_stream(ErrorCodes.REFUSED_STREAM, by_provider=False),
    ],
)
def test_any_other_end_of_an_http2_stream_is_not_repeated(either, error):
    assert either([error])[:2] == (502, 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("code", [ErrorCodes.NO_ERROR, ErrorCodes.ENHANCE_YOUR_CALM])
def test_an_http2_stream_after_the_last_one_is_repeated(either, code, stream):
    """The provider names the last stream that it accepted. Zero is none."""
    assert either([goaway(0, code)], stream=stream)[:2] == (200, 2)
    assert either([goaway(1, code)], stream=stream)[:2] == (502, 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("last_stream", "sends"), [(1, 2), (3, 1), (5, 1)])
def test_the_stream_of_the_request_decides_after_a_goaway(proxy, last_stream, sends, stream):
    left = [goaway(last_stream), None]

    def answer(request):
        trace = request.extensions["trace"]
        trace("http2.send_request_headers.started", {"request": request, "stream_id": 3})
        trace("http2.send_request_body.failed", {"exception": None})
        return reply(left.pop(0) or 200, stream)

    proxy.received.clear()
    proxy.answer = answer
    payload = {"model": MODEL, "max_tokens": 9, "stream": stream, "messages": []}
    status = proxy.send("POST", MESSAGES, payload, SESSION).status
    assert (status, len(proxy.received)) == (200 if sends == 2 else 502, sends)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", [reset_stream(ErrorCodes.REFUSED_STREAM), goaway(0)])
def test_a_refused_http2_stream_holds_no_spend(guard, tmp_path, error, stream):
    guard.guard(reservations_enabled=True)
    refused = [error] * 3
    assert guard.turn(refused, stream=stream)[:2] == (502, 3)
    assert guard.shutdown.wait_for_drain(timeout=5)
    assert query(tmp_path / "guard.db", "SELECT status FROM budget_reservations") == [("released",)]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("step", [*UNKNOWN, *NOT_SENT_EXCEPTIONS, 200, "gzip"])
def test_the_client_gets_no_internal_text(either, tmp_path, step, stream):
    if step == "gzip":
        steps = [httpx.Response(200, headers={"content-encoding": "gzip"}, stream=_CutBody())]
    else:
        steps = [cut(200)] if step == 200 else [step] * 3
    text = either(steps, stream=stream, complete=False)[2].decode()
    for internal in ("synthetic failure", "peer closed", "recovery_record", tmp_path.name):
        assert internal not in text
    if step != "gzip" or not stream:  # see the test of a compressed stream
        assert ("can charge it again" in text) is (step not in NOT_SENT_EXCEPTIONS)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [502, 504])
def test_an_error_page_of_a_gateway_gets_the_warning(proxy, status, stream):
    """TokenPak replaces a body that is not JSON. That text is ours."""
    page = httpx.Response(status, headers={"content-type": "text/html"}, content=b"<h1>Bad</h1>")
    received = proxy.turn([page], stream=stream)
    assert received[:2] == (status, 1)
    assert "can charge it again" in json.loads(received[2])["error"]["message"]
    page = httpx.Response(status, content=b"<h1>Bad</h1>")
    assert b"charge" not in proxy.turn([page] * 3, method="GET", url="/v1/models")[2]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("retries", ["2", "5"])
@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_says_nothing_about_a_later_send(either, monkeypatch, status, retries, stream):
    """A transport can raise the same exception object for two sends."""
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", retries)
    error = httpx.ReadError("synthetic failure")
    answered, sends, body = either([cut(status, error), error], stream=stream)
    assert (answered, sends) == (502, 2)
    assert "can charge it again" in json.loads(body)["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [200, 502, 504])
def test_an_error_while_closing_does_not_hide_the_answer(either, status, stream):
    steps = [cut(status, httpx.ReadError, httpx.ConnectError)]
    answered, sends, body = either(steps, stream=stream, complete=False)
    assert sends == 1
    assert b"can charge it again" in body
    if not stream:
        assert answered == 502


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_with_other_text_than_ascii_goes_to_the_client(guard, status, stream):
    guard.guard(enabled=False)
    headers = [(b"X-Upstream", b"caf\xe9"), (b"Content-Length", b"90")]
    guard.answer = lambda _: cut(status, headers=headers)
    payload = {"model": MODEL, "max_tokens": 9, "stream": stream, "messages": []}
    answer = guard.send("POST", MESSAGES, payload, SESSION)
    assert answer.status == status
    assert answer.getheader("X-Upstream") == "caf\xe9"
    assert "refused the request" in json.loads(answer.body)["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("directive", "mode", "guard_on", "expected"),
    [
        ("allow=once", "enforce", False, (503, 1)),
        ("allow=once", "enforce", True, (503, 1)),
        ("bypass=on", "enforce", False, (503, 1)),
        ("bypass", "enforce", True, (503, 1)),
        ("allow=session bypass=on", "enforce", False, (200, 2)),
        ('allow=once reason="avoid allow=session"', "enforce", False, (503, 1)),
        ('allow=once reason="avoid allow=session"', "enforce", True, (503, 1)),
        ('reroute=skip allow="once"', "enforce", False, (503, 1)),
        ('reroute=skip reason="not allow=once"', "enforce", False, (200, 2)),
        ("reroute=skip allow=once", "enforce", False, (503, 1)),
        ("reroute=skip", "enforce", False, (200, 2)),
        ("allow=session", "enforce", False, (200, 2)),
        ("allow=once", "advise", False, (200, 2)),  # nothing was paused
    ],
)
def test_an_approval_after_a_reroute_pause_gives_one_send(
    guard, monkeypatch, directive, mode, expected, guard_on, stream
):
    guard.guard(enabled=guard_on, block_cost_usd=0)
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    monkeypatch.setenv("TOKENPAK_REROUTE_WRITE_HANDOFF", "0")
    history = [
        {"role": "user", "content": "Refactor the ledger. " * 40_000},
        {"role": "assistant", "content": "Done. " * 2_000},
    ]

    def turn(text):
        left = [503]
        guard.received.clear()
        guard.answer = lambda _: reply(left.pop() if left else 200, stream)
        messages = [*history, {"role": "user", "content": text}]
        payload = {"model": MODEL, "max_tokens": 9, "stream": stream, "messages": messages}
        answer = guard.send("POST", MESSAGES, payload, SESSION)
        check_answer(answer.status, answer.body, stream)
        return answer.status, len(guard.received)

    if mode == "enforce":
        assert turn("Write a haiku about tea") == (402, 0)
    assert turn(f"[TIP: {directive}] Write a haiku about tea") == expected


def _damaged(status):
    """An answer whose body is not in the encoding that its header names."""
    headers = {"content-type": "application/json", "content-encoding": "gzip"}
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(b"not gzip"))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_with_a_damaged_body_is_a_refusal(either, status, stream):
    assert either([_damaged(status)], stream=stream)[:2] == (200, 2)
    received = either([_damaged(status) for _ in range(3)], stream=stream)
    assert received[:2] == (status, 3)
    assert "refused the request" in json.loads(received[2])["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_with_a_damaged_body_holds_no_spend(guard, tmp_path, status, stream):
    guard.guard(reservations_enabled=True)
    steps = [_damaged(status), httpx.ConnectError, httpx.ConnectError]
    assert guard.turn(steps, stream=stream)[:2] == (502, 3)
    assert guard.shutdown.wait_for_drain(timeout=5)
    assert query(tmp_path / "guard.db", "SELECT status FROM budget_reservations") == [("released",)]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("error", "new_connections"),
    [
        (reset_stream(ErrorCodes.INTERNAL_ERROR), 0),
        (httpx.RemoteProtocolError("illegal status line"), 0),
        (httpx.RemoteProtocolError("Server disconnected"), 1),
    ],
)
def test_each_quick_failure_on_an_old_connection_counts(
    proxy, monkeypatch, error, new_connections, stream
):
    """Only the end of the connection also gives the next requests new ones."""
    still = SimpleNamespace(monotonic=lambda: 1000.0, time=time.time, sleep=time.sleep)
    monkeypatch.setattr(connection_pool, "time", still)

    def fails(request):
        # What httpcore reports for a request on a connection from before.
        request.extensions["trace"]("http2.send_request_body.complete", {})
        raise error

    connection = object()
    left = [
        lambda _: httpx.Response(200, json=ANSWER, extensions={"network_stream": connection}),
        fails,
    ]
    proxy.answer = lambda request: left.pop(0)(request)
    payload = {"model": MODEL, "max_tokens": 9, "stream": stream, "messages": []}
    first = {**payload, "stream": False}
    assert proxy.send("POST", MESSAGES, first, SESSION).status == 200
    assert proxy.send("POST", MESSAGES, payload, SESSION).status == 502
    (provider,) = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
    assert (provider["total_failures"], provider["failures_in_window"]) == (1, 1)
    assert len(proxy._connection_pool._new_connections_until) == new_connections


@pytest.mark.timeout(20)
def test_a_cycle_in_an_exception_chain_ends(proxy):
    error = httpx.ReadError("synthetic failure")
    error.__cause__ = error
    assert proxy.turn([error])[:2] == (502, 1)


def test_the_error_after_a_restart_says_that_a_charge_is_possible(proxy, monkeypatch):
    monkeypatch.setattr(
        server, "_execution_ledger_check_restart_recovered_failure", lambda _: {"status": "failed"}
    )
    status, sends, body = proxy.turn([])
    assert (status, sends) == (502, 0)
    assert "can charge it again" in json.loads(body)["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 502, 503, 504])
def test_the_pool_learns_of_each_body_that_breaks_off(proxy, monkeypatch, status, stream):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    expected = status if status in (429, 503) else 502
    assert proxy.turn([cut(status)], stream=stream)[:2] == (expected, 1)
    assert proxy.shutdown.wait_for_drain(timeout=30)  # A stream ends for the client first.
    metrics = proxy._connection_pool.metrics()
    assert (metrics["errors"], metrics["evicted_clients"]) == (1, 1)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_an_error_while_closing_does_not_hide_a_refusal(either, status, stream):
    def step():
        return cut(status, httpx.ReadError, httpx.CloseError)

    assert either([step()], stream=stream)[:2] == (200, 2)
    received = either([step() for _ in range(3)], stream=stream)
    assert received[:2] == (status, 3)
    assert "refused the request" in json.loads(received[2])["error"]["message"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [429, 503])
def test_a_refusal_with_an_error_while_closing_holds_no_spend(guard, tmp_path, status, stream):
    """The records are those of a refusal that arrived whole."""
    guard.guard(reservations_enabled=True)
    for steps in ([status] * 3, [cut(status, httpx.ReadError, httpx.CloseError) for _ in "123"]):
        assert guard.turn(steps, stream=stream)[:2] == (status, 3)
    failed = [cut(status, httpx.ReadError, httpx.CloseError), httpx.ConnectError]
    assert guard.turn([*failed, httpx.ConnectError], stream=stream)[:2] == (502, 3)
    assert guard.shutdown.wait_for_drain(timeout=5)
    assert guard.monitor.flush(timeout=5)
    statement = "SELECT status FROM budget_reservations ORDER BY rowid"
    whole, broken, released = [row[0] for row in query(tmp_path / "guard.db", statement)]
    assert whole == broken != "active"
    assert released == "released"


def test_an_unknown_error_while_closing_is_no_proof_of_an_unsent_request(either):
    status, sends, body = either([httpx.CloseError])
    assert (status, sends) == (502, 1)
    assert b"can charge it again" in body


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("status", "failures"), [(502, 1), (504, 1), (429, 0)])
def test_a_client_that_leaves_does_not_hide_the_answer(
    guard, tmp_path, monkeypatch, status, failures, stream
):
    guard.guard(reservations_enabled=True)
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")

    def gone(*_args, **_kwargs):
        raise BrokenPipeError("client left")

    monkeypatch.setattr(server._ProxyHandler, "_send_provider_headers", gone)
    with pytest.raises((http.client.HTTPException, OSError)):
        guard.turn([status], stream=stream)
    assert guard.shutdown.wait_for_drain(timeout=5)
    plans = query(
        tmp_path / "home" / "execution_ledger.db",
        "SELECT status, failure_reason FROM execution_plans",
    )
    reason = "upstream_outcome_unknown" if failures else "handler_exit_unrecorded"
    assert plans == [("failed", reason)]
    statuses = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
    assert sum(provider["total_failures"] for provider in statuses) == failures


@pytest.mark.parametrize("answer", [200, 429, 503])
def test_a_get_request_with_a_damaged_body_is_not_repeated(proxy, answer):
    status, sends, body = proxy.turn([_damaged(answer)], method="GET", url="/v1/models")
    assert (status, sends) == (502, 1)
    assert json.loads(body)["error"]["type"] == "proxy_error"


def test_a_compressed_stream_that_breaks_off_only_ends(proxy):
    """Plain text behind compressed parts would damage what the client got."""
    part = gzip.compress(EVENTS[0])

    class Cut(httpx.SyncByteStream):
        def __iter__(self):
            yield part
            raise httpx.ReadError("synthetic failure")

    headers = {"content-type": "text/event-stream", "content-encoding": "gzip"}
    answer = httpx.Response(200, headers=headers, stream=Cut())
    assert proxy.turn([answer], stream=True, complete=False) == (200, 1, part)


def test_a_first_failure_on_a_new_client_is_no_failure_of_an_old_connection(proxy):
    """A transport can give its stream without reporting that it connected."""
    answer = cut(502)
    answer.extensions["network_stream"] = object()
    assert proxy.turn([answer])[:2] == (502, 1)
    assert not proxy._connection_pool._new_connections_until


@pytest.mark.parametrize("encoding", ["gzip", "unknown"])
def test_no_text_follows_a_stream_that_the_client_cannot_read(either, encoding):
    """The body is damaged, or has an encoding that TokenPak does not know."""
    headers = {"content-type": "text/event-stream", "content-encoding": encoding}
    body = httpx.ByteStream(b"not gzip") if encoding == "gzip" else _CutBody()
    answer = httpx.Response(200, headers=headers, stream=body)
    status, sends, received = either([answer], stream=True, complete=False)
    assert (status, sends) == (200, 1)
    assert received in (b"", b"not gzip", b'{"type":"message"')


@pytest.mark.parametrize("stream", [False, True])
def test_an_http_500_ends_the_group_of_lost_connections(proxy, monkeypatch, stream):
    now = [1000.0]
    clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time, sleep=time.sleep)
    monkeypatch.setattr(circuit_breaker, "time", clock)
    lost = httpx.ReadError("synthetic failure")
    lost.__cause__ = ConnectionResetError()
    assert proxy.turn([lost], stream=stream)[:2] == (502, 1)
    now[0] += 2
    assert proxy.turn([500], stream=stream)[:2] == (500, 1)
    for _ in range(3):
        assert proxy.turn([lost], stream=stream)[:2] == (502, 1)
    (provider,) = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
    assert (provider["state"], provider["failures_in_window"]) == ("closed", 3)
