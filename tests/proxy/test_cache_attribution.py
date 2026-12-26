# SPDX-License-Identifier: Apache-2.0
"""Who caused the cache reads of a request, what it cost, and the proxy's own time.

Each request goes through a real proxy, with a local stand-in for the provider.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from tokenpak.cli.commands import status
from tokenpak.core import config_loader
from tokenpak.core._usage_facts import ORIGINS, recorded_usage
from tokenpak.models import estimate_cost
from tokenpak.proxy import server
from tokenpak.proxy._cache_attribution import (
    cache_markers,
    cache_origin,
    price_request,
    whole_prompt,
)
from tokenpak.telemetry.pricing_rates import _model_costs

#: USD for a million tokens: 8 input, 40 output, 0.2 read, 10 and 16 for a write.
CLAUDE = "claude-fable-5-2"
SIGN_IN = {"Authorization": "Bearer synthetic", "x-api-key": "k", "x-goog-api-key": "k"}
#: The proxy passes the body of these requests on unchanged.
CLAUDE_CODE = {**SIGN_IN, "X-Claude-Code-Session-Id": "synthetic-session"}
MARKER = {"cache_control": {"type": "ephemeral"}}
MESSAGES = "/v1/messages"
CHAT = "/v1/chat/completions"
GEMINI = "/v1beta/models/gemini-2.5-flash:generateContent"


def claude(text="hello", *, system="You help.", marked=False):
    block = {"type": "text", "text": text, **(MARKER if marked else {})}
    body = {"model": CLAUDE, "max_tokens": 9, "messages": [{"role": "user", "content": [block]}]}
    return body | ({"system": system} if system else {})


def claude_answer(**usage):
    counts = {"input_tokens": 1_000, "output_tokens": 100, "cache_read_input_tokens": 8_000}
    return {"type": "message", "model": CLAUDE, "content": [], "usage": {**counts, **usage}}


def chat(text="hello"):
    return {"model": "gpt-6.2-sol", "messages": [{"role": "user", "content": text}]}


CHAT_ANSWER = {
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "x"}}],
    "usage": {
        "prompt_tokens": 12_000,
        "completion_tokens": 100,
        "total_tokens": 12_100,
        "prompt_tokens_details": {"cached_tokens": 8_000},
    },
}
GEMINI_ANSWER = {
    "candidates": [{"content": {"parts": [{"text": "x"}]}}],
    "usageMetadata": {
        "promptTokenCount": 12_000,
        "candidatesTokenCount": 100,
        "totalTokenCount": 12_100,
        "cachedContentTokenCount": 8_000,
    },
}


def rows(proxy, tmp_path, *columns, count=1):
    """The ledger. The proxy writes a row after the client has the answer."""
    until = time.monotonic() + 5
    while True:
        assert proxy.monitor.flush(timeout=5)
        with closing(sqlite3.connect(tmp_path / "monitor.db")) as conn:
            found = conn.execute(
                f"SELECT {', '.join(columns)} FROM requests ORDER BY id"
            ).fetchall()
        if len(found) >= count or time.monotonic() > until:
            return found
        time.sleep(0.02)


CASES = {
    "TokenPak sets the only markers": (MESSAGES, claude(), {}, claude_answer(), "proxy"),
    # TokenPak adds no marker to a request that has one.
    "marked by the client": (MESSAGES, claude(marked=True), {}, claude_answer(), "client"),
    "passed on, marked by the client": (
        MESSAGES,
        claude(marked=True),
        CLAUDE_CODE,
        claude_answer(),
        "client",
    ),
    # Anthropic caches nothing without a marker, so something is unknown here.
    "passed on without a marker": (MESSAGES, claude(), CLAUDE_CODE, claude_answer(), "unknown"),
    "a text about markers": (
        MESSAGES,
        claude('Set "cache_control" here.'),
        CLAUDE_CODE,
        claude_answer(),
        "unknown",
    ),
    "automatic": (CHAT, chat(), {}, CHAT_ANSWER, "provider_auto"),
    "automatic, a text about markers": (
        CHAT,
        chat('{"cache_control": 1}'),
        {},
        CHAT_ANSWER,
        "provider_auto",
    ),
    "Gemini": (
        GEMINI,
        {"contents": [{"role": "user", "parts": [{"text": "x"}]}]},
        {},
        GEMINI_ANSWER,
        "provider_auto",
    ),
    "Gemini, a cache of the client": (
        GEMINI,
        {"contents": [{"role": "user", "parts": [{"text": "x"}]}], "cachedContent": "cachedContents/1"},
        {},
        GEMINI_ANSWER,
        "client",
    ),
}  # fmt: skip


@pytest.mark.parametrize("case", CASES)
def test_the_origin_of_the_cache_reads(recording_proxy, tmp_path, case):
    url, body, headers, answer, origin = CASES[case]
    recording_proxy.answer = lambda request: httpx.Response(200, json=answer)
    assert recording_proxy.send("POST", url, body, headers or SIGN_IN).status == 200
    assert rows(recording_proxy, tmp_path, "cache_origin", "cache_read_tokens") == [(origin, 8_000)]
    # Only TokenPak adds markers, and only where it says so.
    sent, client = (
        cache_markers(recording_proxy.received[0].content),
        cache_markers(json.dumps(body).encode()),
    )
    assert (sent > client) == (case == "TokenPak sets the only markers")

    stats = recording_proxy.stats()
    detail = dict.fromkeys(ORIGINS, 0) | {origin: 8_000}
    assert stats["cache_read_by_origin_detail"] == detail
    old_name = "unknown" if origin == "provider_auto" else origin
    assert stats["cache_read_by_origin"] == {"client": 0, "proxy": 0, "unknown": 0, old_name: 8_000}
    saved = {"proxy": 8_000 * (8 - 0.2) / 1e6}.get(origin, 0)
    assert stats["session"]["proxy_cache_saved"] == pytest.approx(saved)


@pytest.mark.parametrize(
    ("client", "sent", "changed", "automatic", "estimated", "origin"),
    [
        (0, 0, False, False, False, "unknown"),
        (0, 0, False, True, False, "provider_auto"),
        (0, 0, False, True, True, "unknown"),  # no provider said that it read a cache
        (0, 2, True, False, False, "proxy"),
        (0, 1, False, True, False, "proxy"),  # set by another step than the usual one
        (2, 2, False, True, False, "client"),
        (3, 2, False, False, False, "client"),  # one too many, or removed by a filter
        (2, 2, True, False, False, "unknown"),  # the same number, but other markers
        (2, 3, False, False, False, "unknown"),
        (2, 2, False, False, True, "unknown"),
    ],
)
def test_the_rule(client, sent, changed, automatic, estimated, origin):
    assert (
        cache_origin(
            from_client=client,
            sent=sent,
            changed=changed,
            automatic=automatic,
            estimated=estimated,
        )
        == origin
    )


def sse(*events):
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("lifetimes", "cost"),
    [
        # 1,000 at 8, 8,000 at 0.2, 100 output at 40, and 2,000 written.
        ({"ephemeral_1h_input_tokens": 2_000}, 0.0136 + 0.032),
        ({"ephemeral_5m_input_tokens": 2_000}, 0.0136 + 0.020),
        ({"ephemeral_5m_input_tokens": 500, "ephemeral_1h_input_tokens": 1_500}, 0.0136 + 0.029),
        (None, 0.0136 + 0.020),
    ],
)
def test_a_cache_write_for_one_hour_costs_more(recording_proxy, tmp_path, stream, lifetimes, cost):
    answer = claude_answer(cache_creation_input_tokens=2_000, cache_creation=lifetimes)
    body, kind = json.dumps(answer).encode(), "application/json"
    if stream:
        start = {"type": "message_start", "message": answer}
        end = {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}
        end["usage"] = {"output_tokens": 100}
        body, kind = sse(start, end, {"type": "message_stop"}), "text/event-stream"
    recording_proxy.answer = lambda request: httpx.Response(
        200, content=iter([body]), headers={"Content-Type": kind}
    )
    sent = {**claude(marked=True), "stream": stream}
    assert recording_proxy.send("POST", MESSAGES, sent, CLAUDE_CODE).status == 200
    ((recorded,),) = rows(recording_proxy, tmp_path, "estimated_cost")
    assert recorded == pytest.approx(cost)
    session = recording_proxy.stats()["session"]
    assert session["cost"] == pytest.approx(cost)
    assert session["prompt_tokens"] == 11_000


@pytest.mark.parametrize("model", [CLAUDE, "gpt-6.2-sol", "gemini-2.5-pro", "", "not-known"])
@pytest.mark.parametrize("prompt", [0, 10_000, 300_000])
def test_the_price_of_a_request(model, prompt):
    """Without known lifetimes it is the usual estimate."""
    read, written = prompt // 2, prompt // 10
    counts = {"prompt_tokens": prompt, "output_tokens": 70, "read": read, "written": written}
    price = price_request(model, **counts, written_5m=0, written_1h=0, removed=1_000)
    assert price.cost == pytest.approx(estimate_cost(model, prompt, 70, read, written))
    rate = (estimate_cost(model, prompt, 0) / prompt) if prompt else estimate_cost(model, 1, 0)
    assert price.removed == pytest.approx(1_000 * rate)
    uncached = estimate_cost(model, prompt, 70, 0, written)
    assert price.cache_reads == pytest.approx(uncached - price.cost, abs=1e-12)


def test_a_held_request_keeps_its_own_markers(recording_proxy, tmp_path, monkeypatch):
    """The proxy sends the held request of the client after a "yes" in another one."""
    guard = {"enabled": True, "dollar_cap_enabled_by_default": True, "block_cost_usd": 0.0002}
    guard["audit_db_path"] = str(tmp_path / "guard.db")
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": guard}))
    monkeypatch.setattr(config_loader, "_config", None)
    recording_proxy.answer = lambda request: httpx.Response(200, json=claude_answer())
    held = claude("read this " * 2_000, marked=True)
    assert recording_proxy.send("POST", MESSAGES, held, CLAUDE_CODE).status == 402
    assert recording_proxy.send("POST", MESSAGES, claude("yes"), CLAUDE_CODE).status == 200
    (sent,) = recording_proxy.received
    assert b"read this" in sent.content and cache_markers(sent.content) == 1
    assert rows(recording_proxy, tmp_path, "cache_origin") == [("client",)]
    assert recording_proxy.stats()["session"]["proxy_cache_saved"] == 0


def shorter(body, model, trace):
    """Compression that removes a text, with its own two estimates."""
    data = json.loads(body)
    data["messages"][0]["content"] = "short"
    return json.dumps(data).encode(), 300, 1_000, 0


def unchanged(body, model, trace):
    return body, 300, 1_000, 0


@pytest.mark.parametrize(("hook", "removed"), [(shorter, 700), (unchanged, 0)])
def test_only_removed_tokens_count_as_compression(recording_proxy, tmp_path, hook, removed):
    """The difference of two estimates is no saving when the body is the same."""
    recording_proxy.request_hook = hook
    recording_proxy.answer = lambda request: httpx.Response(200, json=CHAT_ANSWER)
    assert recording_proxy.send("POST", CHAT, chat("long " * 500), SIGN_IN).status == 200
    columns = ("proxy_compressed_tokens", "compressed_tokens", "would_have_saved")
    assert rows(recording_proxy, tmp_path, *columns) == [(removed,) * 3]
    session = recording_proxy.stats()["session"]
    assert session["saved_tokens"] == removed
    assert session["cost_saved"] == pytest.approx(estimate_cost("gpt-6.2-sol", removed, 0))


def test_a_hook_that_fails_removes_nothing(recording_proxy, tmp_path):
    def broken(body, model, trace):
        raise RuntimeError("synthetic")

    recording_proxy.request_hook = broken
    recording_proxy.answer = lambda request: httpx.Response(200, json=claude_answer())
    assert recording_proxy.send("POST", MESSAGES, claude(), SIGN_IN).status == 200
    columns = ("proxy_compressed_tokens", "cache_origin")
    assert rows(recording_proxy, tmp_path, *columns) == [(0, "unknown")]


def slow_answer(request):
    time.sleep(0.4)
    return httpx.Response(200, json=CHAT_ANSWER)


def slow_stream(request):
    time.sleep(0.2)

    def parts():
        time.sleep(0.2)
        yield sse({"choices": [], "usage": CHAT_ANSWER["usage"]}) + b"data: [DONE]\n\n"

    return httpx.Response(200, content=parts(), headers={"Content-Type": "text/event-stream"})


@pytest.mark.parametrize(("stream", "answer"), [(False, slow_answer), (True, slow_stream)])
@pytest.mark.parametrize("own", [0.0, 0.3])
def test_the_time_of_the_proxy(recording_proxy, tmp_path, stream, answer, own):
    """The wait for the provider, 0.4 seconds, is no work of the proxy."""

    def hook(body, model, trace):
        time.sleep(own)
        return body, 10, 10, 0

    recording_proxy.request_hook = hook
    recording_proxy.answer = answer
    assert recording_proxy.send("POST", CHAT, {**chat(), "stream": stream}, SIGN_IN).status == 200
    ((overhead, whole),) = rows(recording_proxy, tmp_path, "proxy_overhead_ms", "latency_ms")
    # The clock behind ``sleep`` and ``latency_ms`` has steps of 16 ms on Windows.
    assert own * 1000 - 20 <= overhead <= whole - 370


def test_a_retry_is_no_work_of_the_proxy(recording_proxy, tmp_path):
    def answer(request):
        time.sleep(0.2)
        return httpx.Response(503 if len(recording_proxy.received) == 1 else 200, json=CHAT_ANSWER)

    recording_proxy.answer = answer
    assert recording_proxy.send("POST", CHAT, chat(), SIGN_IN).status == 200
    assert len(recording_proxy.received) == 2
    ((overhead, whole),) = rows(recording_proxy, tmp_path, "proxy_overhead_ms", "latency_ms")
    assert overhead <= whole - 370


def test_the_wait_for_a_free_slot_is_no_work_of_the_proxy(recording_proxy, tmp_path, monkeypatch):
    class Slot:
        def acquire(self, timeout):
            time.sleep(0.4)
            return True

        def release(self):
            pass

    monkeypatch.setattr(server, "_get_upstream_semaphore", lambda *_: Slot())
    recording_proxy.answer = lambda request: httpx.Response(200, json=CHAT_ANSWER)
    assert recording_proxy.send("POST", CHAT, chat(), SIGN_IN).status == 200
    ((overhead, whole),) = rows(recording_proxy, tmp_path, "proxy_overhead_ms", "latency_ms")
    assert overhead <= whole - 370


def test_status_shows_the_real_counts_of_a_running_proxy(recording_proxy, tmp_path, capsys):
    recording_proxy.answer = lambda request: httpx.Response(200, json=CHAT_ANSWER)
    for _ in range(3):
        assert recording_proxy.send("POST", CHAT, chat(), SIGN_IN).status == 200
    recording_proxy.answer = lambda request: httpx.Response(200, json=claude_answer())
    assert recording_proxy.send("POST", MESSAGES, claude(), SIGN_IN).status == 200
    base = f"http://127.0.0.1:{recording_proxy.port}"
    assert len(rows(recording_proxy, tmp_path, "id", count=4)) == 4
    ledger = str(tmp_path / "monitor.db")
    status.run(proxy_base=base, db_path=ledger, no_meme=True)
    screen = " ".join(capsys.readouterr().out.split())
    # 3 requests of 12,000 tokens and one of 9,000. Each read 8,000 from a cache.
    model = "gpt-6.2-sol"
    less = 3 * (estimate_cost(model, 12_000, 0) - estimate_cost(model, 12_000, 0, 8_000))
    for line in (
        "Input tokens 45.0K sent to provider",
        "Token cache rate 71% 32.0K of 45.0K input tokens",
        "client: 0 proxy: 8,000 provider: 24.0K unknown: 0",
        "Proxy cache $0.06 8,000 tokens",
        f"Platform cache ${less:.2f} 24.0K tokens provider/client cache",
    ):
        assert line in screen, (line, screen)
    assert "Unattributed cache" not in screen
    totals = status._calculate_fleet_savings(ledger, None)
    assert sum(model["input_tokens"] for model in totals["models"]) == 45_000
    session = recording_proxy.stats()["session"]
    assert round(session["cost"], 2) == totals["totals"]["with_cost"]
    assert recording_proxy.session_stats()["prompt_tokens"] == 45_000
    metrics = recording_proxy.send("GET", "/metrics").body.decode()
    assert f"tokenpak_cache_hit_ratio {round(32 / 45, 4)}" in metrics


@pytest.mark.parametrize("count", [{}, {"prompt_tokens": 5_000}])
def test_status_without_a_right_count_of_the_provider(recording_proxy, tmp_path, capsys, count):
    """Without one the proxy estimates the text of the messages, without the cached part."""
    usage = {"completion_tokens": 100, "prompt_tokens_details": {"cached_tokens": 8_000}}
    answer = {**CHAT_ANSWER, "usage": {**usage, **count}}
    recording_proxy.answer = lambda request: httpx.Response(200, json=answer)
    assert recording_proxy.send("POST", CHAT, chat("hello " * 300), SIGN_IN).status == 200
    ((cost,),) = rows(recording_proxy, tmp_path, "estimated_cost")
    ledger = str(tmp_path / "monitor.db")
    (costs,) = _model_costs(ledger, [None])
    session = recording_proxy.stats()["session"]
    assert session["prompt_tokens"] == costs["gpt-6.2-sol"].prompt_tokens
    assert session["prompt_tokens"] == 8_000 if count else session["prompt_tokens"] > 8_000
    assert session["cost"] == pytest.approx(cost) == pytest.approx(costs["gpt-6.2-sol"].cost)
    base = f"http://127.0.0.1:{recording_proxy.port}"
    status.run(proxy_base=base, db_path=ledger, no_meme=True)
    screen = " ".join(capsys.readouterr().out.split())
    assert f"Token cache rate {100 if count else 9}" in screen and "8,000 of 8," in screen


@pytest.mark.parametrize(
    ("counted", "cached", "whole"),
    [(0, 0, 0), (12_000, 8_000, 12_000), (8_000, 8_000, 8_000), (450, 8_000, 8_450), (0, 5, 5)],
)
def test_the_whole_prompt(counted, cached, whole):
    assert whole_prompt(counted, cached, by_provider=False) == whole
    assert whole_prompt(counted, cached, by_provider=True) == max(counted, cached)
    row = {"input_tokens": counted, "cache_read_tokens": cached, "cache_creation_tokens": 0}
    assert (recorded_usage(row).uncached_input or 0) + cached == whole
