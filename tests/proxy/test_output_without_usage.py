# SPDX-License-Identifier: Apache-2.0
"""The ledger counts the output of an answer that has no output count.

Each request goes over a socket to the proxy, with a local stand-in for the provider.
"""

import gzip
import http.client
import json
import sqlite3
import sys
import threading
import time
from contextlib import closing

import httpx
import pytest
import zstandard

from tokenpak.core.contracts.session_economics import PriceFreshness, RateProvenance, ValueState
from tokenpak.proxy import circuit_breaker, server
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.session_forecast import _build_session_economics
from tokenpak.proxy.session_forecast_calibration import _row_total
from tokenpak.proxy.spend_guard import usage_anchor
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
    "gemini, OpenAI form": (
        GEMINI.partition("/models")[0] + "/openai/chat/completions",
        False,
        json.dumps({**CHAT_WHOLE, "usage": CHAT_USAGE["usage"]}).encode(),
        77,
        "provider_usage_rate_estimate",
    ),
    "chat, the provider counts no output": (
        CHAT,
        False,
        json.dumps(
            {**CHAT_WHOLE, "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5}}
        ).encode(),
        0,
        "provider_usage_rate_estimate",
    ),
}


class Parts(httpx.SyncByteStream):
    def __init__(self, parts):
        self.parts = parts

    def __iter__(self):
        yield from self.parts


@pytest.fixture
def world(tmp_path, monkeypatch, forwarding_proxy):
    """A proxy with its own ledger. ``give`` sets the answer of the provider."""
    usage_anchor.reset_for_testing()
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
        ledger = tmp_path / "monitor.db"

        @staticmethod
        def give(parts, kind="text/event-stream", *, status=200, **headers):
            answers.append(
                lambda: httpx.Response(
                    status, stream=Parts(parts), headers={"content-type": kind, **headers}
                )
            )

        @staticmethod
        def rows(count=1):
            """The ledger. The proxy writes a row after the client has the answer."""
            until = time.monotonic() + 20
            while True:
                assert proxy.monitor.flush(timeout=5)
                with closing(sqlite3.connect(ledger)) as connection:
                    rows = connection.execute(
                        "SELECT output_tokens, provider_output_tokens, cost_basis,"
                        " estimated_cost > 0 FROM requests"
                    ).fetchall()
                if len(rows) >= count or time.monotonic() > until:
                    return rows
                time.sleep(0.05)

    yield World
    proxy.stop()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def ask(port, url, stream, session="other", **more):
    model = "claude-sonnet-4-6" if url == CLAUDE else "gpt-5.4"
    body = {"model": model, "max_tokens": 9000, "stream": stream}
    body["messages"] = [{"role": "user", "content": "hello"}]
    if url == RESPONSES:
        body = {"model": model, "input": "hello", "stream": stream}
    if url == GEMINI:
        body = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
    if more:
        body = {"model": model, "max_tokens": 9000, "stream": stream, **more}
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Content-Type": "application/json", "Authorization": "Bearer synthetic"}
    headers["X-TokenPak-Session"] = session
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
    assert world.rows() == [(output, reported, basis, 1)]


def zstd_without_an_end(*parts):
    """Each part is readable when it arrives. The last frame has no end."""
    frames = [zstandard.ZstdCompressor().compress(part) for part in parts[:-1]]
    last = zstandard.ZstdCompressor().compressobj()
    end = last.compress(parts[-1]) + last.flush(zstandard.COMPRESSOBJ_FLUSH_BLOCK)
    return b"".join(frames) + end


HALF = sse(*[claude_delta()] * 5)
COMPRESSED = {
    "gzip": ("gzip", gzip.compress(sse(START) + HALF + HALF)[:-8]),
    "zstd": ("zstd", zstd_without_an_end(sse(START) + HALF + HALF)),
    "zstd, two frames": ("zstd", zstd_without_an_end(sse(START) + HALF, HALF)),
    "zstd, then other data": (
        "ZSTD",
        zstandard.ZstdCompressor().compress(sse(START) + HALF + HALF) + b"other data",
    ),
}


@pytest.mark.parametrize("name", COMPRESSED)
def test_a_compressed_stream_without_an_end(world, name):
    encoding, body = COMPRESSED[name]
    world.give([body], **{"content-encoding": encoding})
    with closing(ask(world.port, CLAUDE, True)) as client:
        assert client.getresponse().read() == body
    assert world.rows() == [(1000, None, "mixed_usage_rate_estimate", 1)]


def test_a_compressed_stream_that_is_not_readable_has_no_output(world):
    world.give([b"not compressed"], **{"content-encoding": "zstd"})
    with closing(ask(world.port, CLAUDE, True)) as client:
        assert client.getresponse().read() == b"not compressed"
    assert world.rows() == [(0, None, "local_usage_rate_estimate", 1)]


def test_a_refused_answer_has_no_output(world):
    world.give([json.dumps({"content": TEXT}).encode()], "application/json", status=400)
    with closing(ask(world.port, CLAUDE, False)) as client:
        assert client.getresponse().status == 400
    assert world.rows() == [(0, None, "non_success_cost_unmeasured", 0)]


def test_an_answer_that_is_too_deep_is_no_failure_of_the_provider(world):
    """Six failures in a row would block the provider for a minute."""
    content = TEXT
    # Too deep for the estimate, but not for the JSON decoder of an older Python.
    for _ in range(900 if sys.version_info >= (3, 12) else 490):
        content = {"content": content}
    body = json.dumps({"content": content, "usage": {"input_tokens": 5}}).encode()
    for _ in range(6):
        world.give([body], "application/json")
        with closing(ask(world.port, CLAUDE, False)) as client:
            assert client.getresponse().status == 200
    assert len(world.rows(6)) == 6
    assert [breaker["failures_in_window"] for breaker in world.breakers().values()] == [0]


def test_the_forecast_history_has_the_output_of_a_stopped_answer():
    counts = {
        "provider_usage_provider": "anthropic",
        "provider_input_tokens": 50,
        "provider_output_tokens": None,
        "provider_cache_read_tokens": 7,
        "provider_cache_creation_tokens": 0,
        "input_tokens": 57,
        "output_tokens": 1000,
        "cache_read_tokens": 7,
        "cache_creation_tokens": 0,
    }
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.row_factory = sqlite3.Row
        columns = ", ".join(f"? AS {name}" for name in counts)
        row = connection.execute(f"SELECT {columns}", tuple(counts.values())).fetchone()
        assert _row_total(row) == 1057


CLAUDE_INPUT = {"input_tokens": 1000, "cache_read_input_tokens": 0}
CLAUDE_INPUT = {**CLAUDE_INPUT, "cache_creation_input_tokens": 0, "output_tokens": 3}
CLAUDE_START = {**START, "message": {**START["message"], "usage": CLAUDE_INPUT}}
RESPONSE_USAGE = {"input_tokens": 1000, "output_tokens": 1234, "total_tokens": 2234}
#: The parts of a stream before its end, the end, and the input of a stopped answer.
#: OpenAI sends all counts at the end. The proxy knows the input from the answer before.
STOPPED = {
    "claude": (CLAUDE, [CLAUDE_START, *[claude_delta()] * 10], [END, {"type": "message_stop"}]),
    "responses": (
        RESPONSES,
        [{"type": "response.output_text.delta", "delta": PIECE}] * 10,
        [{"type": "response.completed", "response": {"usage": RESPONSE_USAGE}}],
    ),
}


@pytest.mark.parametrize("name", STOPPED)
def test_a_stopped_answer_does_not_hide_the_use_of_its_session(world, name):
    url, parts, end = STOPPED[name]
    whole, stopped = sse(*parts, *end), sse(*parts)

    def economics(turns):
        rates = RateProvenance("1", "2026-01-01T00:00:00+00:00", "test", PriceFreshness.FRESH)
        assert len(world.rows(turns)) == turns
        return _build_session_economics(
            "session", monitor_db_path=str(world.ledger), rate_provenance=rates
        )

    def send(body):
        world.give([body])
        with closing(ask(world.port, url, True, session="session")) as client:
            client.getresponse().read()

    send(whole)
    send(whole)
    before = economics(2)
    assert before.facts.output_tokens.value == 2 * 1234
    send(stopped)
    last = economics(3).state.context_tokens
    send(whole)
    after = economics(4)
    # A fact is a count of the provider, and one is missing.
    assert after.facts.output_tokens.state is ValueState.UNAVAILABLE
    # $3 and $15 for a million tokens, or $2.50 and $15
    assert after.facts.cost_usd.state is ValueState.ESTIMATED
    if url == CLAUDE:
        assert after.recorded_usage.facts.output_tokens.value == 3 * 1234
        assert after.facts.input_tokens.value == 4000
        assert after.facts.cost_usd.value == pytest.approx((4000 * 3 + 4702 * 15) / 1e6)
        assert last.value == 1000
    else:
        assert after.facts.input_tokens.state is ValueState.UNAVAILABLE
        # The provider has the text of the stopped request in its cache.
        cost = (3000 * 2.5 + 1000 * 0.25 + 4702 * 15) / 1e6
        assert after.facts.cost_usd.value == pytest.approx(cost)
        assert last.state is ValueState.UNAVAILABLE, "the stopped answer is the last one"
    with closing(sqlite3.connect(world.ledger)) as connection:
        rows = connection.execute(
            "SELECT input_tokens, cache_read_tokens, cache_origin FROM requests"
        )
        rows = rows.fetchall()
    assert rows[0] == rows[1] == rows[3] and rows[0][1] == 0
    if url == RESPONSES:
        # Readers add the two counts. The provider did not say who filled its cache.
        assert rows[2] == (0, 1000, "unknown")
    else:
        assert rows[2] == rows[0]
    assert after.state.context_tokens.value == 1000
    burn = after.state.burn_tokens_per_turn
    assert (burn.state, before.state.burn_tokens_per_turn.state) == (
        ValueState.ESTIMATED,
        ValueState.OBSERVED,
    )
    assert 2000 < burn.value < 2234 or (url == RESPONSES and burn.value == 2234)
    assert after.state.burn_usd_per_turn.state is ValueState.ESTIMATED
    assert after.runway.status == before.runway.status


HELLO = {"role": "user", "content": "hello"}
ADDRESS = {"type": "url", "url": "https://example.com/a.png"}
LONG = {  # Requests with 1,000 tokens, most of them not in the words of the user.
    "system": (CLAUDE, {"system": TEXT, "messages": [HELLO]}),
    "instructions": (RESPONSES, {"instructions": TEXT, "input": [HELLO]}),
    "tool result": (
        RESPONSES,
        {"input": [{"type": "function_call_output", "call_id": "1", "output": TEXT}, HELLO]},
    ),
    "file": (  # Its address does not show its size, so it is not in the count.
        CLAUDE,
        {
            "system": TEXT,
            "messages": [{"role": "user", "content": [{"type": "image", "source": ADDRESS}]}],
        },
    ),
    "gemini": (GEMINI, {"contents": [{"role": "user", "parts": [{"text": TEXT}]}]}),
    "tools": (
        CHAT,
        {
            "messages": [HELLO],
            "tools": [{"type": "function", "function": {"name": "a", "description": TEXT}}],
        },
    ),
}


@pytest.mark.parametrize("status, end", [(200, []), (400, []), (200, STOPPED["responses"][2])])
@pytest.mark.parametrize("name", LONG)
def test_an_answer_without_an_input_count_has_all_input(name, status, end, world):
    url, request = LONG[name]
    world.give([sse(*STOPPED["responses"][1], *end)], status=status)
    with closing(ask(world.port, url, True, **request)) as client:
        assert client.getresponse().status == status
    world.rows()
    with closing(sqlite3.connect(world.ledger)) as connection:
        [(counted, cached, cost)] = connection.execute(
            "SELECT input_tokens, cache_read_tokens, estimated_cost FROM requests"
        )
    assert cached == 0, "the provider has not seen this text before"
    if status == 200 and not end:
        assert 1000 <= counted < 1100
        # The model in a Gemini address decides the price.
        rate, output_rate = {CLAUDE: (3, 15), GEMINI: (0.3, 2.5)}.get(url, (2.5, 15))
        assert cost == pytest.approx((counted * rate + 1000 * output_rate) / 1e6)
    else:
        assert counted < 10 or name == "gemini", "the simple count of the proxy"
        assert (cost > 0) == (status == 200)


FAILED = {"type": "response.failed", "response": {"status": "failed", "error": {"code": "x"}}}
#: An address, a request for a stream, and the answer. It has status 200 and no tokens.
NO_ANSWER = {
    "claude error": (CLAUDE, True, sse({"type": "error", "error": {"type": "overloaded_error"}})),
    "error without a reason": (CLAUDE, True, sse({"type": "error"})),
    "responses error": (RESPONSES, True, sse({"type": "response.created"}, FAILED)),
    "chat error": (CHAT, True, sse({"error": {"message": "overloaded"}})),
    "whole error": (CHAT, False, b'{"error": {"message": "no such model"}}'),
}


@pytest.mark.parametrize("name", NO_ANSWER)
def test_an_error_in_place_of_an_answer_has_no_input_estimate(name, world):
    url, stream, answer = NO_ANSWER[name]
    request = {"system": TEXT, "instructions": TEXT, "messages": [HELLO], "input": [HELLO]}
    parts = {CLAUDE: ("system", "messages"), CHAT: ("messages",)}.get(
        url, ("instructions", "input")
    )
    request = {part: request[part] for part in parts}
    if url == CHAT:
        request["tools"] = LONG["tools"][1]["tools"]
    world.give([answer], "text/event-stream" if stream else "application/json")
    with closing(ask(world.port, url, stream, **request)) as client:
        assert client.getresponse().read() == answer
    world.rows()
    with closing(sqlite3.connect(world.ledger)) as connection:
        [(counted, cached)] = connection.execute(
            "SELECT input_tokens, cache_read_tokens FROM requests"
        )
    assert counted < 10, "the simple count of the proxy"
    assert cached == 0


def test_a_token_count_is_not_recorded_as_a_model_request(world):
    answer = b'{"input_tokens": 1000}'
    world.give([answer], "application/json")
    url = RESPONSES + "/input_tokens"
    with closing(ask(world.port, url, False, instructions=TEXT, input=[HELLO])) as client:
        # Read to the end of the connection, and not only of the answer. The proxy closes
        # it when the request is complete, so a row of the count would be here before the
        # row of the model request after it.
        assert client.getresponse().fp.read() == answer
    answer = json.dumps(RESPONSE_WHOLE).encode()
    world.give([answer], "application/json")
    with closing(ask(world.port, RESPONSES, False, instructions=TEXT, input=[HELLO])) as client:
        assert client.getresponse().read() == answer
    assert world.rows() == [(1000, None, "local_usage_rate_estimate", 1)]
    with closing(sqlite3.connect(world.ledger)) as connection:
        assert connection.execute("SELECT endpoint FROM requests").fetchall() == [(RESPONSES,)]


def test_an_error_after_a_part_of_the_answer_has_all_input(world):
    world.give([sse(response_delta("output_text"), FAILED)])
    with closing(ask(world.port, RESPONSES, True, instructions=TEXT, input=[HELLO])) as client:
        client.getresponse().read()
    assert [row[0] for row in world.rows()] == [100]
    with closing(sqlite3.connect(world.ledger)) as connection:
        [(counted,)] = connection.execute("SELECT input_tokens FROM requests")
    assert 1000 <= counted < 1100


def test_a_stop_before_the_first_event_has_all_input(world):
    world.give([sse([PIECE])])
    with closing(ask(world.port, RESPONSES, True, instructions=TEXT, input=[HELLO])) as client:
        client.getresponse().read()
    world.rows()
    with closing(sqlite3.connect(world.ledger)) as connection:
        [(counted,)] = connection.execute("SELECT input_tokens FROM requests")
    assert 1000 <= counted < 1100


@pytest.mark.parametrize("wait_for_headers", [True, False])
def test_a_client_that_stops_before_the_first_part(wait_for_headers, world):
    """The part that the client does not read has the input count of the provider."""
    gone = threading.Event()

    def parts():
        assert gone.wait(20)
        for _ in range(200):
            yield sse(START, *[claude_delta()] * 10)
            time.sleep(0.01)

    world.give(parts())
    client = ask(world.port, CLAUDE, True)
    if wait_for_headers:
        client.getresponse().close()
    client.close()
    gone.set()
    [(output, reported, basis, _)] = world.rows()
    assert (reported, basis) == (None, "mixed_usage_rate_estimate")
    assert output >= 1000
    assert [breaker["failures_in_window"] for breaker in world.breakers().values()] == [0]


@pytest.mark.parametrize("reservations", [True, False])
def test_a_token_cap_sees_the_output_of_a_stopped_answer(
    reservations, world, tmp_path, monkeypatch
):
    """Each request allows 9,000 tokens of output and gets 1,000. The third one is too much."""
    guard = {
        "enabled": True,
        "audit_db_path": str(tmp_path / "guard.db"),
        "reservations_enabled": reservations,
        "rolling_caps_per_fleet_max_cost_usd": 0,
        "rolling_caps_per_fleet_max_tokens_total": 10_500,
    }
    settings = {"spend_guard": guard}
    config = tmp_path / "config.json"
    config.write_text(json.dumps(settings))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))  # Read for the reservations.
    monkeypatch.setattr("tokenpak.core.config_loader._config", settings)
    monkeypatch.setenv("TOKENPAK_DB", str(world.ledger))
    world.give([sse(START, *[claude_delta()] * 10)])
    statuses = []
    for count in (1, 2, 3):
        with closing(ask(world.port, CLAUDE, True)) as client:
            answer = client.getresponse()
            answer.read()
        statuses.append(answer.status)
        if answer.status == 200:
            assert len(world.rows(count)) == count
    assert statuses == [200, 200, 402]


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
    "chat reasoning, both names": (chat_delta(reasoning=PIECE, reasoning_content=PIECE), 100),
    "chat tool call": (chat_delta(tool_calls=[CALL]), 101),
    "chat tool call, old form": (chat_delta(function_call=CALL["function"]), 101),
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
    "gemini code": (
        {"candidates": [{"content": {"parts": [{"executableCode": {"code": PIECE}}]}}]},
        100,
    ),
    "claude tool without input": (
        {"type": "content_block_start", "content_block": {"name": PIECE, "input": {}}},
        100,
    ),
    "claude tool input in another script": (
        {"type": "content_block_start", "content_block": {"input": {"a": "é" * 392}}},
        101,
    ),
    "no event": ([PIECE], 0),
}


@pytest.mark.parametrize("name", EVENTS)
def test_the_generated_text_of_an_event_counts_one_time(name):
    event, tokens = EVENTS[name]
    assert received_output_tokens(sse(event), streaming=True) == tokens


@pytest.mark.parametrize(
    "block",
    [
        {"type": "web_fetch_tool_result", "content": {"content": {"data": TEXT}, "url": TEXT}},
        {"type": "mcp_tool_result", "content": [{"type": "text", "text": TEXT}]},
        {"type": "text_editor_code_execution_tool_result", "content": {"content": TEXT}},
        {"type": "advisor_tool_result", "content": {"text": TEXT}},
    ],
    ids=lambda block: block["type"],
)
def test_the_result_of_a_tool_is_no_output(block):
    start = {"type": "content_block_start", "content_block": block}
    assert received_output_tokens(sse(claude_delta(), start), streaming=True) == 100
    answer = json.dumps({"content": [{"type": "text", "text": PIECE}, block]}).encode()
    assert received_output_tokens(answer, streaming=False) == 100


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "queued", "output": [], "usage": None, "reasoning": {"summary": "detailed"}},
        {"object": "error", "message": TEXT, "code": 400},
    ],
    ids=["settings", "error"],
)
def test_the_other_fields_of_an_answer_are_no_output(answer):
    assert received_output_tokens(json.dumps(answer).encode(), streaming=False) == 0


def test_the_summary_of_reasoning_is_output():
    item = {"type": "reasoning", "summary": [{"type": "summary_text", "text": PIECE}]}
    body = json.dumps({"output": [item, {"type": "code_interpreter_call", "code": PIECE}]})
    assert received_output_tokens(body.encode(), streaming=False) == 200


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
    [(output, reported, basis, _)] = world.rows()
    assert len(sent) < 5000, "the proxy stops to read the answer"
    assert (reported, basis) == (None, "mixed_usage_rate_estimate")
    assert 1000 <= output <= 1000 + 100 * len(sent)
    assert [breaker["failures_in_window"] for breaker in world.breakers().values()] == [0]
