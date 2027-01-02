# SPDX-License-Identifier: Apache-2.0
"""Offline coverage for upstream stream failure phases in pipeline traces."""

import gzip
import http.client
import json
import logging
import zlib
from contextlib import contextmanager
from threading import Event

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy import inflight_registry
from tokenpak.proxy import server as proxy_server_module
from tokenpak.proxy.circuit_breaker import CircuitBreakerRegistry
from tokenpak.proxy.server import ProxyServer

pytestmark = pytest.mark.needs_proxy
_BODY_CHUNK = b"data: mock-upstream-body\n\n"
_ANTHROPIC = "https://api.anthropic.com/v1/messages"
_CHAT = "https://api.openai.com/v1/chat/completions"
_RESPONSES = "https://api.openai.com/v1/responses"
_GEMINI = (
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-mock:streamGenerateContent"
)
_GEMINI_SSE = _GEMINI + "?alt=sse"
_TURNS = [{"role": "user", "content": "mock"}]
_KEY = "mock-client-key"
#: The body and the key of a request, by provider address.
_REQUESTS = {
    _ANTHROPIC: (
        {"model": "claude-sonnet-4-8", "stream": True, "messages": []},
        {"x-api-key": _KEY},
    ),
    _CHAT: (
        {"model": "gpt-mock", "stream": True, "messages": _TURNS},
        {"Authorization": f"Bearer {_KEY}"},
    ),
    _RESPONSES: (
        {"model": "gpt-mock", "stream": True, "input": "mock"},
        {"Authorization": f"Bearer {_KEY}"},
    ),
    _GEMINI: (
        {"contents": [{"role": "user", "parts": [{"text": "mock"}]}]},
        {"x-goog-api-key": _KEY},
    ),
}


class _FailingBody(httpx.SyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    def __iter__(self):
        yield from self.chunks
        raise httpx.ReadError("mock-upstream-error-detail")


class _MockPool:
    def __init__(self, responses, encoding=""):
        self.responses = iter(responses)
        self.headers = {"Content-Type": "text/event-stream"}
        if encoding:
            self.headers["Content-Encoding"] = encoding
        self.attempts = 0

    @contextmanager
    def stream(self, *args, **kwargs):
        self.attempts += 1
        status, chunks = next(self.responses)
        if status is None:
            raise httpx.ConnectError("mock-upstream-error-detail")
        if status == 0:
            raise httpx.ReadError("mock-upstream-error-detail")
        response = httpx.Response(
            status,
            request=httpx.Request("POST", "https://api.anthropic.com/v1/messages"),
            headers=self.headers,
            stream=_FailingBody(chunks),
        )
        try:
            yield response
        finally:
            response.close()

    def close(self):
        pass


def _broken_stream(monkeypatch, tmp_path, pool, url=_ANTHROPIC):
    """Send one request through a real proxy. Return the client's answer and the trace."""
    registry = CircuitBreakerRegistry()
    monkeypatch.setattr(proxy_server_module, "get_circuit_breaker_registry", lambda: registry)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "2")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0.01")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    proxy._connection_pool.close()
    proxy._connection_pool = pool
    proxy.start(blocking=False)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    request, key = _REQUESTS.get(url.partition("?")[0], _REQUESTS[_CHAT])
    try:
        conn.request(
            "POST",
            url,
            body=json.dumps(request),
            headers={"Content-Type": "application/json", **key},
        )
        response = conn.getresponse()
        answer = response.status, response.read()
        conn.request("GET", "/trace/last")
        return answer, json.loads(conn.getresponse().read())
    finally:
        conn.close()
        proxy.stop()


def _failures(trace):
    return [
        stage["details"] for stage in trace["stages"] if stage["name"] == "upstream_stream_failure"
    ]


@pytest.mark.parametrize(
    ("responses", "phases", "status"),
    [
        (
            [(None, ()), (None, ())],
            ["before_response_headers", "before_response_headers"],
            502,
        ),
        ([(0, ())], ["before_response_headers"], 502),
        (
            [(None, ()), (200, (b"",))],
            ["before_response_headers", "before_first_body_chunk"],
            200,
        ),
        ([(200, (_BODY_CHUNK,))], ["after_body_chunk"], 200),
        (
            [(503, (_BODY_CHUNK,)), (200, (b"",))],
            ["after_body_chunk", "before_first_body_chunk"],
            200,
        ),
    ],
    ids=[
        "before-headers",
        "unknown-outcome",
        "after-empty-chunk",
        "after-body-chunk",
        "retry-drain",
    ],
)
def test_upstream_stream_failure_phases(monkeypatch, tmp_path, responses, phases, status):
    pool = _MockPool(responses)
    (answer_status, answer), trace = _broken_stream(monkeypatch, tmp_path, pool)
    assert answer_status == status
    assert answer.startswith(_BODY_CHUNK) == (responses[0][0] == 200)
    assert pool.attempts == len(responses)
    assert trace["status"] == "error"
    assert trace["model"] == "claude-sonnet-4-8"
    assert _failures(trace) == [
        {"attempt": attempt, "phase": phase} for attempt, phase in enumerate(phases, start=1)
    ]
    assert all(stage["name"] != "upstream_attempt_unrecorded" for stage in trace["stages"])
    for private_value in (
        "mock-client-key",
        "mock-upstream-error-detail",
        "mock-upstream-body",
    ):
        assert private_value not in json.dumps(trace)


def _assert_client_answer(answer, received):
    """The client gets each byte of the provider and then one error event, in every phase."""
    status, body = answer
    assert status == 200 and body.startswith(received + b"\n\nevent: error\n")
    assert body.count(b"upstream_stream_terminal_failure") == 1


def _event(**fields):
    return b"data: " + json.dumps(fields, ensure_ascii=False).encode() + b"\n\n"


def _candidate(text="", index=0, **fields):
    part = {"content": {"parts": [{"text": text}]}, "index": index, **fields}
    return {"candidates": [part]}


_STOP = _event(type="message_stop")
_TEXT = _event(type="content_block_delta", delta={"text": "message_stop data: [DONE]"})
_CHAT_END = _event(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}])
_DONE = b"data: [DONE]\n\n"
_GEMINI_STOP = _event(**_candidate(finishReason="STOP"))
_ENDS = {
    _ANTHROPIC: _STOP,
    _CHAT: _DONE,
    _RESPONSES: _event(type="response.completed", response={}),
    _GEMINI_SSE: _GEMINI_STOP,
}
_MORE_THAN_THE_LIMIT = 2_100_000
_READ = _TEXT * 200  # A provider sends a long stream in many parts.


def _list(*events):
    return json.dumps(events, indent=1).encode()


_LIST = _list(_candidate("a"), _candidate("b", finishReason="STOP"))


@pytest.mark.parametrize(
    ("url", "chunks"),
    [
        (_ANTHROPIC, (_TEXT, b"event: message_stop\n" + _STOP)),
        (_ANTHROPIC, (_TEXT * 20, _STOP)),
        (_ANTHROPIC, (_TEXT, _STOP[:20], _STOP[20:-1], _STOP[-1:])),
        (_ANTHROPIC, (_TEXT, _STOP.replace(b"\n", b"\r\n"))),
        (_ANTHROPIC, (_TEXT, _STOP, b": ping\n\n", b"data: cut")),
        (_ANTHROPIC, (_STOP, b": ping\n\n" * 20, b"\n\n" * 20)),
        (_ANTHROPIC, (*[_READ] * (_MORE_THAN_THE_LIMIT // len(_READ) + 1), _STOP)),
        (_RESPONSES, (_event(type="response.completed", response={"text": "a\u2028b"}),)),
        (_RESPONSES, (_event(type="response.incomplete", response={}),)),
        (_RESPONSES, (_event(type="response.failed", response={}),)),
        (_CHAT, (_CHAT_END, _event(choices=[], usage={}), _DONE)),
        (_CHAT, (_event(choices=[{"index": 0, "delta": {"content": "a"}}]), _DONE)),
        (_CHAT, (_event(choices=[{"index": 0, "finish_reason": "length"}]), _DONE)),
        (_CHAT, (_event(choices=[{"index": 0, "finish_reason": "content_filter"}]), _DONE)),
        (_ANTHROPIC, (_event(type="message_delta", delta={"stop_reason": "max_tokens"}), _STOP)),
        (_ANTHROPIC, (_event(type="message_delta", delta={"stop_reason": "refusal"}), _STOP)),
        (_GEMINI_SSE, (_event(**_candidate("a")), _GEMINI_STOP)),
        (_GEMINI_SSE, (_event(**_candidate("a", finishReason="MAX_TOKENS")),)),
        (_GEMINI_SSE, (_event(**_candidate(finishReason="SAFETY")),)),
        (
            _GEMINI_SSE,
            (
                _event(**_candidate("b", 1, finishReason="STOP")),
                _event(**_candidate("a")) * 20,
                _GEMINI_STOP,
            ),
        ),
        (_GEMINI_SSE, (_event(promptFeedback={"blockReason": "SAFETY"}),)),
        (_GEMINI, (_LIST[:30], _LIST[30:])),
        (_GEMINI_SSE, (_GEMINI_STOP, b": ping\n")),
        (_GEMINI_SSE, (_GEMINI_STOP, b": ping\n: pi")),
        (_GEMINI_SSE, (_GEMINI_STOP, _DONE)),
    ],
    ids=[
        "anthropic",
        "anthropic-long",
        "anthropic-split",
        "anthropic-crlf",
        "anthropic-then-other-data",
        "anthropic-then-pings",
        "anthropic-more-than-the-limit",
        "responses-completed",
        "responses-incomplete",
        "responses-failed",
        "chat",
        "chat-without-finish-reason",
        "chat-length",
        "chat-content-filter",
        "anthropic-length",
        "anthropic-refusal",
        "gemini",
        "gemini-length",
        "gemini-content-filter",
        "gemini-two-candidates",
        "gemini-blocked-prompt",
        "gemini-list",
        "gemini-then-comment",
        "gemini-then-cut-comment",
        "gemini-then-done",
    ],
)
def test_a_failure_after_the_end_marker_is_not_mid_stream(monkeypatch, tmp_path, url, chunks):
    answer, trace = _broken_stream(monkeypatch, tmp_path, _MockPool([(200, chunks)]), url)
    _assert_client_answer(answer, b"".join(chunks))
    assert trace["status"] == "error"
    assert _failures(trace) == [{"attempt": 1, "phase": "after_protocol_completion"}]


@pytest.mark.parametrize("encoding", ["gzip", "deflate"])
@pytest.mark.parametrize(
    ("events", "phase"),
    [
        (_TEXT + _STOP, "after_protocol_completion"),
        (_TEXT + _STOP[:-1], "after_body_chunk"),
        (_TEXT * (_MORE_THAN_THE_LIMIT // len(_TEXT)) + _STOP, "after_body_chunk"),
    ],
    ids=["after-the-end", "before-the-end", "more-than-the-limit"],
)
def test_the_end_marker_is_found_in_an_encoded_stream(
    monkeypatch, tmp_path, encoding, events, phase
):
    received = gzip.compress(events) if encoding == "gzip" else zlib.compress(events)
    # The transport can fail before the last bytes of the encoding, which hold no text.
    received = received[:-4] if encoding == "gzip" else received
    chunks = (received[:15], received[15:])
    pool = _MockPool([(200, chunks)], encoding)
    answer, trace = _broken_stream(monkeypatch, tmp_path, pool)
    assert answer == (200, received)
    assert _failures(trace) == [{"attempt": 1, "phase": phase}]


@pytest.mark.parametrize(
    ("url", "chunks"),
    [
        (_ANTHROPIC, (_TEXT,)),
        (_ANTHROPIC, (_TEXT, _STOP[:-1])),
        (_ANTHROPIC, (b"event: message_stop\n\n", b": message_stop\n\n")),
        (_ANTHROPIC, (_event(type="error", error={"type": "overloaded_error"}),)),
        (_ANTHROPIC, (_event(type=["message_stop"]), b"data: " + b"[" * 100_000 + b"\n\n")),
        (_CHAT, (_CHAT_END,)),
        (_CHAT, ('data: {"text": "\u2028data: [DONE]\u2028"}\n\n'.encode(),)),
        (_GEMINI_SSE, (_GEMINI_STOP, _event(**_candidate("b")))),
        (_GEMINI_SSE, (_GEMINI_STOP, _event(**_candidate("b"))[:-1])),
        (_GEMINI_SSE, (_event(**_candidate("a", 1)), _GEMINI_STOP)),
        (
            _GEMINI_SSE,
            (_event(**_candidate("b", 1)), _event(**_candidate("a")) * 20, _GEMINI_STOP),
        ),
        (
            _GEMINI_SSE,
            (b"data: {not json}\n\n", _event(**_candidate("a")) * 20, _GEMINI_STOP),
        ),
        (
            _GEMINI_SSE,
            (_event(**_candidate("a", finishReason="FINISH_REASON_UNSPECIFIED")),),
        ),
        (
            _GEMINI_SSE,
            (_event(promptFeedback={"blockReason": "BLOCK_REASON_UNSPECIFIED"}),),
        ),
        (_GEMINI, (_LIST[:-1],)),
        (_GEMINI, (_list(_candidate("a"), {"error": {"code": 503}}),)),
        (_GEMINI_SSE, (_event(**_candidate("a", finishReason=1)),)),
        (_GEMINI_SSE, (_event(**_candidate("a", finishReason={"name": "STOP"})),)),
        (_GEMINI_SSE, (_event(**_candidate("a", finishReason=" ")),)),
        (_GEMINI_SSE, (_event(**_candidate("a" * _MORE_THAN_THE_LIMIT)), _GEMINI_STOP)),
        (
            _GEMINI,
            (_list(_candidate("a" * _MORE_THAN_THE_LIMIT), _candidate(finishReason="STOP")),),
        ),
        (_RESPONSES, (_event(type="response.completed", text="a" * _MORE_THAN_THE_LIMIT),)),
        (_CHAT, (_event(type="[DONE]"),)),
        (_CHAT, (b'data: "[DONE]"\n\n', b'data: ["[DONE]"]\n\n')),
        (_ANTHROPIC, (b'data: "message_stop"\n\n', b"data: message_stop\n\n")),
        (_ANTHROPIC, (b"data: [" + _STOP[6:-2] + b"]\n\n", _event(type={"message_stop": 1}))),
        (_RESPONSES, (_event(type="a", response={"type": "response.completed"}),)),
        (_GEMINI_SSE, (_GEMINI_STOP, b": ping\ndata: {")),
        (_GEMINI_SSE, (_GEMINI_STOP, b": ping\ndat")),
        (_GEMINI_SSE, (_GEMINI_STOP, _event(candidates={"0": {}}))),
        (_GEMINI_SSE, (_GEMINI_STOP, b'data: "a"\n\n')),
        (
            _GEMINI_SSE,
            (_event(**_candidate("a", "prompt")), _event(promptFeedback={"blockReason": "SAFETY"})),
        ),
    ],
    ids=[
        "marker-in-text",
        "marker-without-blank-line",
        "marker-without-data",
        "provider-error",
        "unreadable-events",
        "chat-finish-without-done",
        "chat-done-in-text",
        "gemini-text-after-finish",
        "gemini-cut-event-after-finish",
        "gemini-open-candidate",
        "gemini-long-silent-candidate",
        "gemini-unreadable-event",
        "gemini-unspecified-finish",
        "gemini-unspecified-block",
        "gemini-open-list",
        "gemini-list-with-error",
        "gemini-number-as-reason",
        "gemini-object-as-reason",
        "gemini-blank-reason",
        "gemini-more-than-the-limit",
        "gemini-list-more-than-the-limit",
        "end-event-more-than-the-limit",
        "chat-done-as-type",
        "chat-done-as-json-text",
        "anthropic-end-as-text",
        "anthropic-end-in-another-value",
        "responses-end-in-another-field",
        "gemini-comment-then-cut-event",
        "gemini-cut-field-name",
        "gemini-candidates-not-a-list",
        "gemini-event-not-an-object",
        "gemini-index-like-the-prompt",
    ],
)
def test_a_failure_before_the_end_marker_stays_mid_stream(monkeypatch, tmp_path, url, chunks):
    answer, trace = _broken_stream(monkeypatch, tmp_path, _MockPool([(200, chunks)]), url)
    _assert_client_answer(answer, b"".join(chunks))
    assert _failures(trace) == [{"attempt": 1, "phase": "after_body_chunk"}]


@pytest.mark.parametrize(
    "url",
    [*_ENDS, "https://api.openai.com/v1/completions"],
    ids=["anthropic", "chat", "responses", "gemini", "other"],
)
def test_the_end_marker_of_another_protocol_does_not_count(monkeypatch, tmp_path, url):
    received = b"".join(end for other, end in _ENDS.items() if other != url)
    answer, trace = _broken_stream(monkeypatch, tmp_path, _MockPool([(200, (received,))]), url)
    _assert_client_answer(answer, received)
    assert _failures(trace) == [{"attempt": 1, "phase": "after_body_chunk"}]


def test_the_encoding_identity_is_not_compressed(monkeypatch, tmp_path):
    chunks = (*[_READ] * (_MORE_THAN_THE_LIMIT // len(_READ) + 1), _STOP)
    pool = _MockPool([(200, chunks)], "Identity")
    _, trace = _broken_stream(monkeypatch, tmp_path, pool)
    assert _failures(trace) == [{"attempt": 1, "phase": "after_protocol_completion"}]


@pytest.mark.parametrize("encoding", ["zstd", "br", "gzip, gzip", "gzip, identity", "unknown"])
def test_another_encoding_names_no_end_and_is_not_decoded(monkeypatch, tmp_path, encoding):
    # One small part of these can decode to very much text, or the encoding is not known.
    received = _TEXT + _STOP
    if encoding == "zstd":
        received = pytest.importorskip("zstandard").compress(received)
    for _ in range(encoding.count("gzip")):
        received = gzip.compress(received)
    decoded = []
    original = proxy_server_module.httpx.Response.iter_bytes
    monkeypatch.setattr(
        proxy_server_module.httpx.Response,
        "iter_bytes",
        lambda *args, **kwargs: decoded.append(1) or original(*args, **kwargs),
    )
    pool = _MockPool([(200, (received,))], encoding)
    answer, trace = _broken_stream(monkeypatch, tmp_path, pool)
    assert answer == (200, received)
    assert _failures(trace) == [{"attempt": 1, "phase": "after_body_chunk"}]
    assert decoded == []


def test_a_damaged_encoding_names_no_end_and_puts_no_detail_in_the_log(caplog):
    from tokenpak.proxy.streaming import stream_end_received

    compress = zlib.compressobj()
    received = compress.compress(_TEXT + _STOP) + compress.flush(zlib.Z_FULL_FLUSH)
    assert stream_end_received(received, _ANTHROPIC, "deflate")
    with caplog.at_level(logging.DEBUG, "tokenpak.proxy.streaming"):
        assert not stream_end_received(received + b"\xff" * 2000, _ANTHROPIC, "deflate")
    assert [(log.message, log.exc_info) for log in caplog.records] == [
        ("the encoded stream is not readable", None)
    ]


class _UnrecordedPool:
    attempts = 0

    def request(self, *args, **kwargs):
        self.attempts += 1
        raise RuntimeError("mock-private-exception-detail")

    @contextmanager
    def stream(self, *args, **kwargs):
        yield self.request(*args, **kwargs)

    def close(self):
        pass


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("trace_mode", ["enabled", "disabled", "broken_sink"])
def test_attempt_exit_without_recorded_outcome(monkeypatch, tmp_path, streaming, trace_mode):
    # The in-flight registry finish() is the last cleanup step on every exit
    # path, so it signals that the handler's exit safety nets have run.
    cleaned_up = Event()
    original_finish = inflight_registry.finish

    def finish(*args, **kwargs):
        try:
            return original_finish(*args, **kwargs)
        finally:
            cleaned_up.set()

    monkeypatch.setattr(inflight_registry, "finish", finish)
    original_fail_plan = proxy_server_module._execution_ledger_fail_plan
    fail_plan_reasons = []

    def fail_plan(*args, **kwargs):
        fail_plan_reasons.append(kwargs.get("reason"))
        return original_fail_plan(*args, **kwargs)

    monkeypatch.setattr(proxy_server_module, "_execution_ledger_fail_plan", fail_plan)
    original_begin_plan = proxy_server_module._execution_ledger_begin_plan
    begun_plans = []

    def begin_plan(*args, **kwargs):
        begun_plans.append(args[0] if args else kwargs.get("plan_id"))
        return original_begin_plan(*args, **kwargs)

    monkeypatch.setattr(proxy_server_module, "_execution_ledger_begin_plan", begin_plan)
    registry = CircuitBreakerRegistry()
    monkeypatch.setattr(proxy_server_module, "get_circuit_breaker_registry", lambda: registry)
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path))
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    if trace_mode == "disabled":
        proxy._intercept_hosts = set()
    elif trace_mode == "broken_sink":

        def broken_store(trace):
            raise RuntimeError("mock-trace-store-failure")

        monkeypatch.setattr(proxy.trace_storage, "store", broken_store)
    pool = _UnrecordedPool()
    proxy._connection_pool.close()
    proxy._connection_pool = pool
    proxy.start(blocking=False)
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=10)
    try:
        conn.request(
            "POST",
            "https://api.anthropic.com/v1/messages",
            body=json.dumps(
                {
                    "model": "claude-sonnet-4-8",
                    "stream": streaming,
                    "messages": [{"role": "user", "content": "mock-private-request-content"}],
                }
            ),
            headers={"Content-Type": "application/json", "x-api-key": "mock-private-key"},
        )
        response = conn.getresponse()
        assert response.status == 502
        response.read()
        assert pool.attempts == 1
        assert cleaned_up.wait(5), "handler cleanup did not run"
        # The exit safety net fails only a plan this request began.
        assert fail_plan_reasons == ["handler_exit_unrecorded"] * len(begun_plans)
        conn.request("GET", "/trace/last")
        response = conn.getresponse()
        raw_trace = response.read().decode()
        if trace_mode != "enabled":
            assert json.loads(raw_trace) == {"error": "no_traces"}
            return
        assert response.status == 200
        trace = json.loads(raw_trace)
        assert trace["status"] == "error"
        assert trace["model"] == "claude-sonnet-4-8"
        assert [
            stage["details"]
            for stage in trace["stages"]
            if stage["name"] == "upstream_attempt_unrecorded"
        ] == [{"attempt": 1, "streaming": streaming, "reason": "handler_exit_unrecorded"}]
        for private_value in (
            "mock-private-exception-detail",
            "mock-private-request-content",
            "mock-private-key",
        ):
            assert private_value not in raw_trace
    finally:
        conn.close()
        proxy.stop()
