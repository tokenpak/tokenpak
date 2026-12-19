# SPDX-License-Identifier: Apache-2.0
"""The ledger counts the output of an answer that has no output count.

Each request goes over a socket to the proxy, with a local stand-in for the provider.
"""

import gzip
import http.client
import json
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, server
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.streaming import received_output_tokens

CLAUDE = "https://api.anthropic.com/v1/messages"
CHAT = "https://api.openai.com/v1/chat/completions"
RESPONSES = "https://api.openai.com/v1/responses"
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
TEXT = "word " * 800  # 4,000 characters, so 1,000 tokens
PIECE = TEXT[:400]


def sse(*events):
    return b"".join(
        b"data: " + (event if type(event) is bytes else json.dumps(event).encode()) + b"\n\n"
        for event in events
    )


def claude_delta(kind="text_delta", field="text"):
    return {"type": "content_block_delta", "index": 0, "delta": {"type": kind, field: PIECE}}


def chat_delta(**delta):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}


USAGE = {"input_tokens": 50, "cache_read_input_tokens": 7, "cache_creation_input_tokens": 0}
START = {
    "type": "message_start",
    "message": {
        "model": "claude-sonnet-4-6",
        "content": [],
        "usage": {**USAGE, "output_tokens": 3},
    },
}
END = {
    "type": "message_delta",
    "delta": {"stop_reason": "end_turn"},
    "usage": {"output_tokens": 1234},
}
CHAT_TEXT = [chat_delta(content=PIECE)] * 10
CHAT_END = [{"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}, b"[DONE]"]
CHAT_USAGE = {
    "choices": [],
    "usage": {"prompt_tokens": 5, "completion_tokens": 77, "total_tokens": 82},
}
CHAT_WHOLE = {"choices": [{"index": 0, "message": {"role": "assistant", "content": TEXT}}]}
RESPONSE_WHOLE = {
    "status": "completed",
    "output": [{"type": "message", "content": [{"type": "output_text", "text": TEXT}]}],
}
GEMINI_WHOLE = {"candidates": [{"content": {"role": "model", "parts": [{"text": TEXT}]}}]}
#: target, whether it streams, answer of the provider, output tokens, basis of the cost
ANSWERS = {
    "chat stream": (CHAT, True, sse(*CHAT_TEXT, *CHAT_END), 1000, "local_usage_rate_estimate"),
    "chat stream with usage": (
        CHAT,
        True,
        sse(*CHAT_TEXT, *CHAT_END[:1], CHAT_USAGE, b"[DONE]"),
        77,
        "provider_usage_rate_estimate",
    ),
    "chat": (CHAT, False, json.dumps(CHAT_WHOLE).encode(), 1000, "local_usage_rate_estimate"),
    "claude stream": (
        CLAUDE,
        True,
        sse(START, *[claude_delta()] * 10, END, {"type": "message_stop"}),
        1234,
        "provider_usage_rate_estimate",
    ),
    "claude stream without an end": (
        CLAUDE,
        True,
        sse(START, *[claude_delta()] * 10),
        1000,
        "mixed_usage_rate_estimate",
    ),
    "claude": (
        CLAUDE,
        False,
        json.dumps({"content": [{"type": "text", "text": TEXT}]}).encode(),
        1000,
        "local_usage_rate_estimate",
    ),
    "responses": (
        RESPONSES,
        False,
        json.dumps(RESPONSE_WHOLE).encode(),
        1000,
        "local_usage_rate_estimate",
    ),
    "gemini": (GEMINI, False, json.dumps(GEMINI_WHOLE).encode(), 1000, "local_usage_rate_estimate"),
}


class Parts(httpx.SyncByteStream):
    def __init__(self, parts):
        self.parts = parts

    def __iter__(self):
        yield from self.parts


@pytest.fixture
def world(tmp_path, monkeypatch, forwarding_proxy):
    """A proxy with its own ledger. ``give`` sets the answer of the provider."""
    registry = circuit_breaker.CircuitBreakerRegistry()
    monkeypatch.setattr(circuit_breaker, "_registry", registry)
    ledger = tmp_path / "monitor.db"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_PASSTHROUGH", "1")
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(ledger))
    assert monitor_module._stop_db_write_queue(timeout=3)
    answers = []
    proxy = forwarding_proxy()
    proxy._connection_pool._make_client = lambda: httpx.Client(
        transport=httpx.MockTransport(lambda request: answers[-1]())
    )
    proxy.start(blocking=False)

    class World:
        port = proxy.port
        breakers = registry.all_statuses

        @staticmethod
        def give(parts, kind="text/event-stream", **headers):
            answers.append(
                lambda: httpx.Response(
                    200, stream=Parts(parts), headers={"content-type": kind, **headers}
                )
            )

        @staticmethod
        def row():
            assert proxy.monitor.flush(timeout=5)
            with closing(sqlite3.connect(ledger)) as connection:
                return connection.execute(
                    "SELECT output_tokens, provider_output_tokens, cost_basis,"
                    " estimated_cost > 0 FROM requests"
                ).fetchall()

    yield World
    proxy.stop()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def ask(port, url, stream, **options):
    model = "claude-sonnet-4-6" if url == CLAUDE else "gpt-5.4"
    body = {"model": model, "max_tokens": 9000, "stream": stream}
    body["messages"] = [{"role": "user", "content": "hello"}]
    if url == RESPONSES:
        body = {"model": model, "input": "hello", "stream": stream}
    if url == GEMINI:
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer synthetic"}
    client.request("POST", url, json.dumps(body).encode(), headers)
    return client


@pytest.mark.parametrize("name", ANSWERS)
def test_the_ledger_has_the_output(name, world):
    url, stream, body, output, basis = ANSWERS[name]
    world.give([body], "text/event-stream" if stream else "application/json")
    with closing(ask(world.port, url, stream)) as client:
        answer = client.getresponse()
        assert (answer.status, answer.read()) == (200, body)
    reported = output if basis.startswith("provider") else None
    assert world.row() == [(output, reported, basis, 1)]


def test_a_compressed_stream_without_an_end(world):
    body = gzip.compress(sse(START, *[claude_delta()] * 10))[:-8]
    world.give([body], **{"content-encoding": "gzip"})
    with closing(ask(world.port, CLAUDE, True)) as client:
        assert client.getresponse().read() == body
    assert world.row() == [(1000, None, "mixed_usage_rate_estimate", 1)]


def response_delta(kind):
    return {"type": f"response.{kind}.delta", "item_id": "i", "delta": PIECE}


CALL = {"index": 0, "id": "call", "function": {"name": "tool", "arguments": PIECE}}
#: Events with 100 tokens of output each, and the tokens of names next to it.
EVENTS = {
    "claude thinking": (claude_delta("thinking_delta", "thinking"), 100),
    "claude tool input": (claude_delta("input_json_delta", "partial_json"), 100),
    "claude tool name": ({"type": "content_block_start", "content_block": {"name": PIECE}}, 100),
    "claude signature": (claude_delta("signature_delta", "signature"), 0),
    "chat refusal": (chat_delta(refusal=PIECE), 100),
    "chat reasoning": (chat_delta(reasoning_content=PIECE), 100),
    "chat reasoning, other name": (chat_delta(reasoning=PIECE, reasoning_details=[PIECE]), 100),
    "chat tool call": (chat_delta(tool_calls=[CALL]), 101),
    "chat log probabilities": (
        {"choices": [{"delta": {"content": PIECE}, "logprobs": {"content": [{"text": PIECE}]}}]},
        100,
    ),
    "completion": ({"choices": [{"text": PIECE}]}, 100),
    "responses text": (response_delta("output_text"), 100),
    "responses reasoning": (response_delta("reasoning_summary_text"), 100),
    "responses tool input": (response_delta("function_call_arguments"), 100),
    "responses sound": (response_delta("audio"), 0),
    "responses text again": ({"type": "response.output_text.done", "text": PIECE}, 0),
    "responses item again": (
        {"type": "response.output_item.done", "item": RESPONSE_WHOLE["output"][0]},
        0,
    ),
    "gemini": ({"candidates": [{"content": {"parts": [{"text": PIECE}]}}]}, 100),
    "gemini call": (
        {"candidates": [{"content": {"parts": [{"functionCall": {"args": {"a": PIECE}}}]}}]},
        103,
    ),
    "no event": ([PIECE], 0),
}


@pytest.mark.parametrize("name", EVENTS)
def test_the_generated_text_of_an_event_counts_one_time(name):
    event, tokens = EVENTS[name]
    assert received_output_tokens(sse(event), streaming=True) == tokens


def test_the_results_of_tools_in_an_answer_are_no_output():
    answer = {
        "content": [
            {"type": "server_tool_use", "name": "tool", "input": {"a": PIECE}},
            {"type": "web_search_tool_result", "content": [{"title": TEXT, "url": TEXT}]},
        ],
        "text": {"format": {"type": TEXT}},
    }
    assert received_output_tokens(json.dumps(answer).encode(), streaming=False) == 104
    call = {"type": "mcp_call", "name": "tool", "arguments": PIECE, "output": TEXT}
    body = json.dumps({"output": [call]}).encode()
    assert received_output_tokens(body, streaming=False) == 101


def test_an_answer_that_is_no_json_has_no_output():
    for body in (b"", b"not json", b"[]", b"null", b'{"content": 5, "output": true}'):
        assert received_output_tokens(body, streaming=False) == 0
        assert received_output_tokens(b"data: " + body + b"\n\n", streaming=True) == 0


@pytest.mark.parametrize("kind", [BrokenPipeError, ConnectionResetError, ConnectionAbortedError])
def test_a_client_that_is_gone(kind):
    """Windows raises the last one."""
    assert server._is_client_disconnect_error(kind())
    assert not server._is_client_disconnect_error(ConnectionRefusedError())


@pytest.mark.parametrize("read_all", [True, False])
def test_a_client_that_stops_reading_is_no_failure_of_the_provider(read_all, world):
    """Esc in a coding tool. Windows has another error for a client that read all."""
    gone, sent = threading.Event(), []
    first = sse(START, *[claude_delta()] * 10)

    def parts():
        yield first
        assert gone.wait(20)
        for _ in range(5000):
            sent.append(1)
            yield sse(claude_delta())

    world.give(parts())
    client = ask(world.port, CLAUDE, True)
    connection = client.sock
    answer = client.getresponse()
    assert answer.read(len(first) if read_all else 1000)
    answer.close()
    client.close()
    connection.close()
    gone.set()
    until = time.monotonic() + 20
    while not (rows := world.row()) and time.monotonic() < until:
        time.sleep(0.05)
    [(output, reported, basis, _)] = rows
    assert len(sent) < 5000, "the proxy stops to read the answer"
    assert (reported, basis) == (None, "mixed_usage_rate_estimate")
    assert 1000 <= output <= 1000 + 100 * len(sent)
    assert [breaker["failures_in_window"] for breaker in world.breakers().values()] == [0]
