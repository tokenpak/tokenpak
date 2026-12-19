"""Provider-usage ledger truth for Dispatch session economics.

All response fixtures are local. The tests prove provider usage is observed
from streaming and non-streaming copies, persisted with provenance, and does
not alter the bytes relayed to the client.
"""

from __future__ import annotations

import http.client
import json
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import tokenpak.proxy.server as server_module
from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy.circuit_breaker import get_circuit_breaker_registry
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.router import ProviderRouter, estimate_cost
from tokenpak.proxy.server import (
    ProxyServer,
    _cost_observation,
    _extract_response_usage,
    _local_rate_estimated_cost_saved,
    _provider_usage_observation,
    _safe_provider_usage_observation,
)
from tokenpak.proxy.streaming import _extract_sse_usage, extract_sse_tokens
from tokenpak.services.providers import _registry as usage_registry
from tokenpak.services.providers import get_usage_parser

_FIXTURES = Path(__file__).parent.parent / "fixtures"
_JSON_BODY = (_FIXTURES / "json_response_messages.json").read_bytes()
_SSE_BODY = (_FIXTURES / "sse_response_message_delta.txt").read_bytes()

_OPENAI_USAGE = {
    "input_tokens": 100,
    "input_tokens_details": {"cached_tokens": 40},
    "output_tokens": 60,
    "output_tokens_details": {"reasoning_tokens": 25},
    "total_tokens": 160,
}
_OPENAI_JSON_BODY = json.dumps(
    {"id": "resp_ledger", "object": "response", "usage": _OPENAI_USAGE},
    separators=(",", ":"),
).encode()
_OPENAI_SSE_BODY = (
    "event: response.completed\n"
    f"data: {json.dumps({'type': 'response.completed', 'response': {'usage': _OPENAI_USAGE}}, separators=(',', ':'))}\n\n"
    "data: [DONE]\n\n"
).encode()
_GOOGLE_USAGE = {
    "promptTokenCount": 80,
    "candidatesTokenCount": 20,
    "thoughtsTokenCount": 10,
    "cachedContentTokenCount": 30,
    "totalTokenCount": 110,
}
_GOOGLE_JSON_BODY = json.dumps(
    {"candidates": [{"content": {"parts": [{"text": "ok"}]}}], "usageMetadata": _GOOGLE_USAGE},
    separators=(",", ":"),
).encode()
_GOOGLE_SSE_BODY = (
    f"data: {json.dumps({'candidates': [{'content': {'parts': [{'text': 'ok'}]}}], 'usageMetadata': _GOOGLE_USAGE}, separators=(',', ':'))}\n\n"
).encode()
_RAW_ERROR_BODY = b'{"error":"raw upstream detail"}'
_ANTHROPIC_CACHE_USAGE = {
    "input_tokens": 100,
    "output_tokens": 20,
    "cache_read_input_tokens": 1_000_000,
    "cache_creation_input_tokens": 0,
}
_ANTHROPIC_CACHE_JSON_BODY = json.dumps(
    {"type": "message", "model": "claude-fable-5-1", "usage": _ANTHROPIC_CACHE_USAGE},
    separators=(",", ":"),
).encode()
_ANTHROPIC_CACHE_SSE_BODY = (
    "event: message_start\n"
    "data: "
    + json.dumps(
        {
            "type": "message_start",
            "message": {"usage": {**_ANTHROPIC_CACHE_USAGE, "output_tokens": 0}},
        },
        separators=(",", ":"),
    )
    + '\n\nevent: message_delta\ndata: {"type":"message_delta","usage":{"output_tokens":20}}\n\n'
).encode()


class _UsageFixtureHandler(BaseHTTPRequestHandler):
    def log_message(self, _format, *args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        request_body = self.rfile.read(length) if length else b""
        self.server.last_request_body = request_body  # type: ignore[attr-defined]
        status = self.server.response_status  # type: ignore[attr-defined]
        provider = self.server.usage_provider  # type: ignore[attr-defined]
        is_streaming = "streamGenerateContent" in self.path or "alt=sse" in self.path
        try:
            is_streaming = is_streaming or bool(json.loads(request_body).get("stream"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

        if status >= 400:
            response_body = _RAW_ERROR_BODY
            content_type = "application/json"
        elif provider == "anthropic":
            response_body = (
                _ANTHROPIC_CACHE_SSE_BODY if is_streaming else _ANTHROPIC_CACHE_JSON_BODY
            )
            content_type = "text/event-stream" if is_streaming else "application/json"
        elif provider == "google":
            response_body = _GOOGLE_SSE_BODY if is_streaming else _GOOGLE_JSON_BODY
            content_type = "text/event-stream" if is_streaming else "application/json"
        else:
            response_body = _OPENAI_SSE_BODY if is_streaming else _OPENAI_JSON_BODY
            content_type = "text/event-stream" if is_streaming else "application/json"

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)


@contextmanager
def _usage_upstream(provider: str, *, status: int = 200):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UsageFixtureHandler)
    server.usage_provider = provider  # type: ignore[attr-defined]
    server.response_status = status  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()


def _post(
    proxy_port: int,
    target: str,
    *,
    stream: bool,
    payload: dict[str, object] | None = None,
) -> tuple[int, bytes]:
    if payload is None:
        payload = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "ledger truth probe"}],
            "stream": stream,
        }
    body = json.dumps(payload).encode()
    conn = http.client.HTTPConnection("127.0.0.1", proxy_port, timeout=60)
    try:
        conn.request(
            "POST",
            target,
            body=body,
            headers={"Content-Type": "application/json", "x-api-key": "test-key"},
        )
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _start_test_proxy(
    monkeypatch: pytest.MonkeyPatch,
    db: Path,
    *,
    provider: str,
    upstream_base: str,
) -> tuple[ProxyServer, int]:
    import tokenpak.proxy.config as proxy_config

    monkeypatch.setattr(proxy_config, "MONITOR_DB", str(db))
    monkeypatch.setattr(
        server_module,
        "INTERCEPT_HOSTS",
        set(server_module.INTERCEPT_HOSTS) | {"127.0.0.1"},
    )
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")

    http_server_type = server_module._ThreadedHTTPServer

    def bind_ephemeral(address, handler):
        return http_server_type((address[0], 0), handler)

    monkeypatch.setattr(server_module, "_ThreadedHTTPServer", bind_ephemeral)
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    proxy.router = ProviderRouter(
        custom_urls={provider: upstream_base},
        custom_hosts={upstream_base: provider},
    )
    proxy.start(blocking=False)
    assert proxy._server is not None
    assert proxy.monitor is not None
    # These tests own persistence/call-site truth, not the process-global
    # async writer (covered by test_monitor_write_truth.py). Stop the empty
    # queue so request rows use Monitor.log()'s synchronous fallback and one
    # slow filesystem drain cannot poison later writer-lifecycle tests.
    assert proxy.monitor.stop(timeout=20.0)
    port = int(proxy._server.server_address[1])
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return proxy, port
        except OSError:
            time.sleep(0.05)
    proxy.stop()
    pytest.fail("proxy did not open its listener")


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    "model, cost",
    [
        # Independently derived from the published prices, for example
        # 100 * $10/M + 20 * $50/M + 1M * $0.25/M = $0.252.
        ("claude-fable-5-1", 0.252),
        ("claude-opus-5-5", 0.2008),
        # A prompt over 100,000 tokens: 100 * $0.50/M + 20 * $2.50/M + 1M * $0.05/M.
        ("claude-haiku-5-5", 0.0501),
    ],
)
def test_proxy_persists_explicit_catalog_cache_rates_in_both_wire_modes(
    tmp_path, monkeypatch, model, cost
):
    db = tmp_path / "cache-rates-monitor.db"
    with _usage_upstream("anthropic") as upstream:
        upstream_base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch, db, provider="anthropic", upstream_base=upstream_base
        )
        try:
            for stream, expected_body in [
                (False, _ANTHROPIC_CACHE_JSON_BODY),
                (True, _ANTHROPIC_CACHE_SSE_BODY),
            ]:
                payload = {
                    "model": model,
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "cache pricing probe"}],
                    "stream": stream,
                }
                status, body = _post(
                    port, upstream_base + "/v1/messages", stream=stream, payload=payload
                )
                assert status == 200 and body == expected_body
                assert upstream.last_request_body == json.dumps(payload).encode()
            assert proxy.monitor is not None
            assert proxy.monitor.flush(timeout=20.0)
            with sqlite3.connect(str(db)) as connection:
                rows = connection.execute(
                    "SELECT provider_input_tokens, provider_output_tokens, "
                    "provider_cache_read_tokens, provider_cache_creation_tokens, "
                    "estimated_cost, cost_basis, pricing_source, stream_mode "
                    "FROM requests ORDER BY id"
                ).fetchall()
        finally:
            proxy.stop()

    assert len(rows) == 2
    for row in rows:
        assert row[:4] == (100, 20, 1_000_000, 0)
        assert row[4] == pytest.approx(cost)
        assert row[5:7] == ("provider_usage_rate_estimate", "seed")
    assert [row[7] for row in rows] == ["json", "sse"]


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
@pytest.mark.parametrize("stream", [False, True])
def test_the_counters_of_the_proxy_leave_refused_requests_out(tmp_path, monkeypatch, stream):
    """A refused request has an estimated input, but the provider used and charged nothing."""
    from tokenpak.cache import telemetry

    monkeypatch.setattr(telemetry, "_collector", None, raising=False)
    collector = telemetry.get_collector()
    with _usage_upstream("anthropic") as upstream:
        base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch, tmp_path / "m.db", provider="anthropic", upstream_base=base
        )
        try:
            seen = []
            for status in (200, 400, 529):
                upstream.response_status = status
                payload = {
                    "model": "claude-fable-5-1",
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": "word " * 5_000}],
                    "stream": stream,
                }
                last_request = proxy._last_request
                answer = _post(port, base + "/v1/messages", stream=stream, payload=payload)
                assert answer[0] == status
                # The proxy counts a request after it has sent the answer.
                deadline = time.time() + 10
                while proxy._last_request is last_request and time.time() < deadline:
                    time.sleep(0.01)
                seen.append((proxy.stats()["session"], proxy.session_stats(), collector.summary()))
        finally:
            proxy.stop()
    (first, first_stats, cache), *_, (last, last_stats, last_cache) = seen
    assert (first["requests"], first["refused_requests"]) == (1, 0)
    assert (last["requests"], last["refused_requests"]) == (3, 2)
    assert first["input_tokens"] > 0 and first["cost"] > 0
    assert {k for k in first if first[k] != last[k]} == {"requests", "refused_requests"}
    changed = {k for k in first_stats if first_stats[k] != last_stats[k]} - {"uptime_hours"}
    assert changed == {"session_requests", "refused_requests"}
    assert cache == last_cache


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
def test_a_request_that_the_proxy_changed_keeps_its_model(tmp_path, monkeypatch):
    """The guard removes the directive. The ledger then had the model "unknown" and no cost."""
    db = tmp_path / "changed-monitor.db"
    with _usage_upstream("anthropic") as upstream:
        base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(monkeypatch, db, provider="anthropic", upstream_base=base)
        monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
        try:
            for text in ("go", "[TIP: reroute=skip] go"):
                payload = {
                    "model": "claude-fable-5-1",
                    "max_tokens": 32,
                    "messages": [{"role": "user", "content": text}],
                }
                status, _ = _post(port, base + "/v1/messages", stream=False, payload=payload)
                assert status == 200
                assert json.loads(upstream.last_request_body)["messages"][0]["content"] == "go"
            assert proxy.monitor is not None and proxy.monitor.flush(timeout=20.0)
            with sqlite3.connect(str(db)) as connection:
                rows = connection.execute(
                    "SELECT model, estimated_cost, cost_basis FROM requests ORDER BY id"
                ).fetchall()
        finally:
            proxy.stop()
    assert rows[0][0] == "claude-fable-5-1" and rows[0][1] > 0
    assert rows[1] == rows[0]


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
def test_a_request_that_the_proxy_changed_is_still_validated(tmp_path, monkeypatch):
    """Strict validation skipped the request when the size in its header was wrong."""
    from tokenpak.core.validation import request_validator

    monkeypatch.setattr(
        request_validator, "_validator", request_validator.RequestValidator(mode="strict")
    )
    with _usage_upstream("anthropic") as upstream:
        base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch, tmp_path / "strict-monitor.db", provider="anthropic", upstream_base=base
        )
        monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
        try:
            # TokenPak removes the directive, and adds a cache marker to a plain system prompt.
            for text, more in (("go", {}), ("[TIP: reroute=skip] go", {}), ("go", {"system": "x"})):
                payload = {
                    "model": "claude-fable-5-1",
                    "messages": [{"role": "user", "content": text}],
                    **more,
                }
                status, _ = _post(port, base + "/v1/messages", stream=False, payload=payload)
                assert status == 400, (text, more)
        finally:
            proxy.stop()


def test_anthropic_sse_usage_is_merged_without_changing_source_bytes():
    before = bytes(_SSE_BODY)
    usage = _extract_sse_usage(_SSE_BODY)
    tokens = extract_sse_tokens(_SSE_BODY)

    assert _SSE_BODY == before
    assert usage == {
        "input_tokens": 42,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "output_tokens": 12,
    }
    assert tokens["output_tokens"] == 12
    assert tokens["cache_read_input_tokens"] == 0
    assert tokens["cache_creation_input_tokens"] == 0


def test_openai_responses_stream_usage_and_request_effort_are_truthful():
    raw_usage = {
        "input_tokens": 100,
        "input_tokens_details": {"cached_tokens": 40},
        "output_tokens": 60,
        "output_tokens_details": {"reasoning_tokens": 25},
        "total_tokens": 160,
    }
    stream = (
        "event: response.completed\n"
        f"data: {json.dumps({'type': 'response.completed', 'response': {'usage': raw_usage}})}\n\n"
        "data: [DONE]\n\n"
    ).encode()

    assert _extract_sse_usage(stream) == raw_usage
    assert extract_sse_tokens(stream)["cache_read_input_tokens"] == 40

    observed = _provider_usage_observation(
        "openai-codex",
        raw_usage,
        b'{"reasoning":{"effort":"high"}}',
    )
    assert observed == {
        "reasoning_tokens": 25,
        "visible_output_tokens": 35,
        "total_billable_tokens": 160,
        "reasoning_effort": "high",
        "reasoning_usage_source": "provider_usage_object",
        "provider_usage_ref": observed["provider_usage_ref"],
        "provider_input_tokens": 100,
        "provider_input_tokens_include_cache": True,
        "provider_output_tokens": 60,
        "provider_cache_read_tokens": 40,
        "provider_cache_creation_tokens": None,
        "provider_usage_source": "provider_usage_object",
        "provider_usage_confidence": "high",
        "reasoning_effort_source": "request_body",
        "reasoning_effort_raw": "high",
    }
    assert observed["provider_usage_ref"]


@pytest.mark.parametrize(
    ("request_body", "expected_effort", "expected_raw", "expected_source"),
    [
        (b"{}", "", "", ""),
        (b'{"output_config":{}}', "", "", ""),
        (b'{"output_config":{"effort":null}}', "", "", ""),
        (
            b'{"output_config":{"effort":"unknown"}}',
            "",
            "unknown",
            "request_body_unrecognized",
        ),
        (
            b'{"output_config":{"effort":"max"}}',
            "max",
            "max",
            "request_body",
        ),
    ],
)
def test_anthropic_effort_absence_and_explicit_unknown_stay_distinct(
    request_body,
    expected_effort,
    expected_raw,
    expected_source,
):
    before = bytes(request_body)
    observed = _provider_usage_observation(
        "anthropic",
        {"input_tokens": 4, "output_tokens": 2},
        request_body,
    )
    assert request_body == before
    assert observed["reasoning_effort"] == expected_effort
    assert observed["reasoning_effort_raw"] == expected_raw
    assert observed["reasoning_effort_source"] == expected_source


def test_effort_precedence_is_provider_then_explicit_request_shape():
    provider_wins = _provider_usage_observation(
        "openai",
        {
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
            "reasoning_effort": "xhigh",
        },
        b'{"output_config":{"effort":"high"}}',
    )
    assert provider_wins["reasoning_effort"] == "xhigh"
    assert provider_wins["reasoning_effort_raw"] == "xhigh"
    assert provider_wins["reasoning_effort_source"] == "provider_usage_object"

    request_conflict = _provider_usage_observation(
        "anthropic",
        {"input_tokens": 10, "output_tokens": 5},
        (
            b'{"reasoning_effort":"low","reasoning":{"effort":"medium"},'
            b'"output_config":{"effort":"high"}}'
        ),
    )
    assert request_conflict["reasoning_effort"] == "low"
    assert request_conflict["reasoning_effort_raw"] == "low"
    assert request_conflict["reasoning_effort_source"] == "request_body"


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"usage": {"input_tokens": 1, "output_tokens": 2}},
            {"input_tokens": 1, "output_tokens": 2},
        ),
        (
            {"usageMetadata": {"promptTokenCount": 3, "candidatesTokenCount": 4}},
            {"promptTokenCount": 3, "candidatesTokenCount": 4},
        ),
        (
            {"response": {"usage": {"input_tokens": 5, "output_tokens": 6}}},
            {"input_tokens": 5, "output_tokens": 6},
        ),
    ],
)
def test_nonstream_usage_shapes_are_observed(payload, expected):
    wire = json.dumps(payload, separators=(",", ":")).encode()
    before = bytes(wire)
    assert _extract_response_usage(wire) == expected
    assert wire == before


def test_missing_usage_is_unknown_not_provider_zero():
    observed = _provider_usage_observation(
        "openai",
        None,
        b'{"reasoning_effort":"low"}',
    )
    assert observed["provider_usage_source"] == "unavailable"
    assert observed["provider_usage_confidence"] == "unknown"
    assert observed["provider_input_tokens"] is None
    assert observed["provider_output_tokens"] is None
    assert observed["total_billable_tokens"] is None
    assert observed["reasoning_effort"] == "low"
    assert observed["reasoning_effort_source"] == "request_body"
    assert observed["reasoning_effort_raw"] == "low"


def test_unknown_request_effort_retains_raw_provenance():
    observed = _provider_usage_observation(
        "openai-codex",
        {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        b'{"reasoning":{"effort":"future-effort"}}',
    )
    assert observed["reasoning_effort"] == ""
    assert observed["reasoning_effort_raw"] == "future-effort"
    assert observed["reasoning_effort_source"] == "request_body_unrecognized"


def test_sse_data_line_without_space_is_valid():
    raw_usage = {"input_tokens": 4, "output_tokens": 2, "total_tokens": 6}
    stream = (
        f"data:{json.dumps({'type': 'response.completed', 'response': {'usage': raw_usage}})}\n\n"
        "data:[DONE]\n\n"
    ).encode()
    assert _extract_sse_usage(stream) == raw_usage
    assert extract_sse_tokens(stream)["output_tokens"] == 2


def test_route_provider_identity_drives_codex_and_custom_parser_selection(monkeypatch):
    codex_route = ProviderRouter().route(
        "https://chatgpt.com/backend-api/codex/responses",
        {},
        b'{"model":"gpt-5.6-sol"}',
    )
    assert codex_route.provider == "openai-codex"
    assert (
        _provider_usage_observation(
            codex_route.provider,
            {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5},
            b"{}",
        )["provider_input_tokens"]
        == 3
    )

    custom_base = "http://127.0.0.1:43210"
    custom_router = ProviderRouter(
        custom_urls={"custom-acme": custom_base},
        custom_hosts={custom_base: "custom-acme"},
    )
    custom_route = custom_router.route(
        f"{custom_base}/v1/responses",
        {},
        b'{"model":"acme-reasoner"}',
    )
    assert custom_route.provider == "custom-acme"
    monkeypatch.setitem(
        usage_registry._REGISTRY,
        custom_route.provider,
        get_usage_parser("openai"),
    )
    assert (
        _provider_usage_observation(
            custom_route.provider,
            {"input_tokens": 7, "output_tokens": 1, "total_tokens": 8},
            b"{}",
        )["provider_input_tokens"]
        == 7
    )


def test_third_party_parser_failure_is_logged_and_keeps_usage_unknown(monkeypatch, caplog):
    def broken_parser(_usage):
        raise RuntimeError("parser probe failure")

    monkeypatch.setitem(usage_registry._REGISTRY, "custom-broken", broken_parser)
    observed = _safe_provider_usage_observation(
        "custom-broken",
        {"input_tokens": 7},
        b'{"reasoning":{"effort":"xhigh"}}',
    )

    assert observed["provider_usage_source"] == "unavailable"
    assert observed["provider_usage_confidence"] == "unknown"
    assert observed["provider_input_tokens"] is None
    assert observed["reasoning_effort_raw"] == "xhigh"
    assert "provider usage parser failed" in caplog.text


def test_cost_observation_uses_provider_counts_and_labels_price_provenance():
    anthropic_usage = _provider_usage_observation(
        "anthropic",
        {
            "input_tokens": 100,
            "output_tokens": 50,
            "cache_read_input_tokens": 25,
            "cache_creation_input_tokens": 10,
        },
        b"{}",
    )
    observed = _cost_observation(
        provider="anthropic",
        model="claude-sonnet-4-5",
        status_code=200,
        usage=anthropic_usage,
        fallback_input_tokens=999,
        fallback_output_tokens=999,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )
    assert observed == {
        "input_tokens": 135,
        "output_tokens": 50,
        "cache_read_tokens": 25,
        "cache_creation_tokens": 10,
        "cost_basis": "provider_usage_rate_estimate",
        "pricing_source": "seed",
    }

    seeded_openai = _cost_observation(
        provider="openai",
        model="gpt-5.6-sol",
        status_code=200,
        usage=_provider_usage_observation(
            "openai",
            {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            b"{}",
        ),
        fallback_input_tokens=999,
        fallback_output_tokens=999,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )
    assert seeded_openai["pricing_source"] == "seed"

    inferred = _cost_observation(
        provider="openai",
        model="gpt-unlisted",
        status_code=200,
        usage=_provider_usage_observation(
            "openai",
            {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            b"{}",
        ),
        fallback_input_tokens=999,
        fallback_output_tokens=999,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )
    assert inferred["pricing_source"] == "inferred"

    subscription = _cost_observation(
        provider="openai-codex",
        model="gpt-5.6-sol",
        status_code=200,
        usage=_provider_usage_observation(
            "openai-codex",
            {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            b"{}",
        ),
        fallback_input_tokens=999,
        fallback_output_tokens=999,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )
    assert subscription["cost_basis"] == "subscription_billed_cost_unknown"
    assert subscription["pricing_source"] == "unknown"


def test_estimated_parser_counts_do_not_replace_local_cost_inputs(monkeypatch):
    def estimated_parser(_usage):
        return {
            "input_tokens": 1,
            "visible_output_tokens": 1,
            "reasoning_tokens": None,
            "total_output_tokens": 1,
            "total_billable_tokens": 2,
            "reasoning_effort": None,
            "usage_source": "estimated",
            "provider_usage_ref": None,
        }

    monkeypatch.setitem(usage_registry._REGISTRY, "custom-estimated", estimated_parser)
    monkeypatch.setitem(
        usage_registry._INPUT_TOKENS_INCLUDE_CACHE,
        "custom-estimated",
        True,
    )
    observed_usage = _provider_usage_observation(
        "custom-estimated",
        {"input_tokens": 1, "output_tokens": 1},
        b"{}",
    )
    observed_cost = _cost_observation(
        provider="custom-estimated",
        model="custom-model",
        status_code=200,
        usage=observed_usage,
        fallback_input_tokens=70,
        fallback_output_tokens=30,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )

    assert observed_usage["provider_usage_source"] == "estimated"
    assert observed_cost["input_tokens"] == 70
    assert observed_cost["output_tokens"] == 30
    assert observed_cost["cost_basis"] == "route_cost_unknown"


def test_custom_provider_can_declare_catalog_cost_policy(monkeypatch):
    provider = "custom-catalog"
    monkeypatch.setitem(usage_registry._REGISTRY, provider, get_usage_parser("openai"))
    monkeypatch.setitem(usage_registry._INPUT_TOKENS_INCLUDE_CACHE, provider, True)
    monkeypatch.setitem(usage_registry._COST_POLICIES, provider, "catalog_rate_estimate")

    observed = _cost_observation(
        provider=provider,
        model="gpt-unlisted",
        status_code=200,
        usage=_provider_usage_observation(
            provider,
            {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            b"{}",
        ),
        fallback_input_tokens=999,
        fallback_output_tokens=999,
        fallback_cache_read_tokens=0,
        fallback_cache_creation_tokens=0,
    )

    assert observed["input_tokens"] == 10
    assert observed["output_tokens"] == 2
    assert observed["cost_basis"] == "provider_usage_rate_estimate"
    assert observed["pricing_source"] == "inferred"


def test_cost_saved_uses_one_local_token_scale():
    expected = estimate_cost("claude-sonnet-4-5", 100, 20, 10, 5) - estimate_cost(
        "claude-sonnet-4-5", 70, 20, 10, 5
    )

    observed = _local_rate_estimated_cost_saved(
        model="claude-sonnet-4-5",
        input_tokens=100,
        sent_input_tokens=70,
        output_tokens=20,
        cache_read_tokens=10,
        cache_creation_tokens=5,
    )

    assert observed == pytest.approx(expected)


def test_monitor_log_persists_provider_usage_and_provenance(tmp_path):
    db = tmp_path / "monitor.db"
    monitor = Monitor(db_path=str(db))
    assert monitor.stop(timeout=20.0)
    monitor.log(
        model="gpt-test",
        input_tokens=110,
        output_tokens=60,
        cost=0.01,
        latency_ms=10,
        status_code=200,
        endpoint="local-test",
        reasoning_tokens=25,
        visible_output_tokens=35,
        total_billable_tokens=160,
        reasoning_effort="high",
        reasoning_usage_source="provider_usage_object",
        provider_usage_ref="abcdef123456",
        provider_usage_provider="openai",
        provider_input_tokens=100,
        provider_output_tokens=60,
        provider_cache_read_tokens=40,
        provider_cache_creation_tokens=None,
        provider_usage_source="provider_usage_object",
        provider_usage_confidence="high",
        reasoning_effort_source="request_body",
        reasoning_effort_raw="high",
        cost_basis="provider_usage_rate_estimate",
        pricing_source="seed",
        stream_mode="json",
    )
    monitor.log(
        model="unknown-model",
        input_tokens=0,
        output_tokens=0,
        cost=0.0,
        latency_ms=10,
        status_code=200,
        endpoint="local-test-missing-usage",
    )
    assert monitor.flush(timeout=10.0)
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT reasoning_tokens, visible_output_tokens, total_billable_tokens, "
            "reasoning_effort, reasoning_usage_source, provider_usage_ref, "
            "provider_usage_provider, "
            "provider_input_tokens, provider_output_tokens, provider_cache_read_tokens, "
            "provider_cache_creation_tokens, provider_usage_source, "
            "provider_usage_confidence, reasoning_effort_source, reasoning_effort_raw, "
            "cost_basis, pricing_source, stream_mode "
            "FROM requests "
            "ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
        monitor.stop(timeout=5.0)
    assert rows[0] == (
        25,
        35,
        160,
        "high",
        "provider_usage_object",
        "abcdef123456",
        "openai",
        100,
        60,
        40,
        None,
        "provider_usage_object",
        "high",
        "request_body",
        "high",
        "provider_usage_rate_estimate",
        "seed",
        "json",
    )
    assert rows[1] == (
        None,
        None,
        None,
        "",
        "",
        "",
        "",
        None,
        None,
        None,
        None,
        "",
        "",
        "",
        "",
        "",
        "",
        "",
    )


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
def test_real_proxy_persists_equivalent_usage_without_rewriting_responses(
    tmp_path,
    monkeypatch,
    stub_upstream,
):
    """Exercise the actual response and Monitor.log call sites in both modes."""
    db = tmp_path / "monitor.db"
    import tokenpak.proxy.config as proxy_config

    monkeypatch.setattr(proxy_config, "MONITOR_DB", str(db))
    monkeypatch.setattr(
        server_module,
        "INTERCEPT_HOSTS",
        set(server_module.INTERCEPT_HOSTS) | {"127.0.0.1"},
    )
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", "0")

    upstream_base = f"http://127.0.0.1:{stub_upstream.server_port}"
    target = f"{upstream_base}/v1/messages"
    http_server_type = server_module._ThreadedHTTPServer

    def bind_ephemeral(address, handler):
        return http_server_type((address[0], 0), handler)

    monkeypatch.setattr(server_module, "_ThreadedHTTPServer", bind_ephemeral)
    proxy = ProxyServer(host="127.0.0.1", port=free_port())
    proxy.router = ProviderRouter(
        custom_urls={"anthropic": upstream_base},
        custom_hosts={upstream_base: "anthropic"},
    )
    proxy.start(blocking=False)
    assert proxy._server is not None
    assert proxy.monitor is not None
    assert proxy.monitor.stop(timeout=20.0)
    port = int(proxy._server.server_address[1])
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.05)
    else:
        proxy.stop()
        pytest.fail("proxy did not open its listener")

    try:
        nonstream_payload = {
            "model": "claude-sonnet-4-5",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "ledger truth probe"}],
            "output_config": {"effort": "high"},
            "stream": False,
        }
        nonstream_wire = json.dumps(nonstream_payload).encode()
        nonstream_status, nonstream_body = _post(
            port, target, stream=False, payload=nonstream_payload
        )
        nonstream_forwarded = stub_upstream.last_request_body
        stream_payload = {**nonstream_payload, "stream": True}
        stream_wire = json.dumps(stream_payload).encode()
        stream_status, stream_body = _post(port, target, stream=True, payload=stream_payload)
        stream_forwarded = stub_upstream.last_request_body
        assert nonstream_status == stream_status == 200
        assert nonstream_body == _JSON_BODY
        assert stream_body == _SSE_BODY
        assert nonstream_forwarded == nonstream_wire
        assert stream_forwarded == stream_wire
        assert proxy.monitor is not None
        assert proxy.monitor.flush(timeout=10.0)

        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute(
                "SELECT provider_input_tokens, provider_output_tokens, "
                "provider_cache_read_tokens, provider_cache_creation_tokens, "
                "total_billable_tokens, provider_usage_source, "
                "provider_usage_confidence, provider_usage_provider, cost_basis, "
                "pricing_source, estimated_cost, stream_mode, "
                "event_transform_applied FROM requests ORDER BY id"
            ).fetchall()
            effort_rows = conn.execute(
                "SELECT reasoning_effort, reasoning_effort_source, reasoning_effort_raw "
                "FROM requests ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
    finally:
        proxy.stop()

    expected_cost = estimate_cost("claude-sonnet-4-5", 42, 12, 0, 0)
    assert [row[:-3] for row in rows] == [
        (
            42,
            12,
            0,
            0,
            54,
            "provider_usage_object",
            "high",
            "anthropic",
            "provider_usage_rate_estimate",
            "seed",
        ),
        (
            42,
            12,
            0,
            0,
            54,
            "provider_usage_object",
            "high",
            "anthropic",
            "provider_usage_rate_estimate",
            "seed",
        ),
    ]
    assert [row[-2:] for row in rows] == [("json", 0), ("sse", 0)]
    assert rows[0][-3] == pytest.approx(expected_cost)
    assert rows[1][-3] == pytest.approx(expected_cost)
    assert effort_rows == [
        ("high", "request_body", "high"),
        ("high", "request_body", "high"),
    ]


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
def test_real_proxy_serves_zero_length_body_request_without_spurious_failure(
    tmp_path,
    monkeypatch,
    stub_upstream,
):
    """A model-endpoint POST with no body must not crash post-response telemetry.

    ``is_model_request`` is decided from the URL alone, so a genuinely empty
    body (a client that opens the request with nothing to send) reaches it.
    Before the fix, the handler's own body-or-None read
    (``content_length > 0``) left ``body = None`` here, which reached
    ``json.loads(None)`` inside ``_extract_request_reasoning_effort`` — once
    via ``_provider_usage_observation``'s normal call, caught by
    ``_safe_provider_usage_observation``'s ``except`` clause, and again via
    that same clause's own fallback call, which reused the same ``None``
    body and raised a second, unguarded ``TypeError``. That escaped into the
    handler's outer exception handling and was recorded as a genuine
    provider/session failure — a circuit-breaker failure, a session error,
    and a synthetic 502 log entry — for a request whose 200 response had
    already reached the client, and the usage observation for that request
    was never persisted at all.
    """
    db = tmp_path / "monitor.db"
    upstream_base = f"http://127.0.0.1:{stub_upstream.server_port}"
    target = f"{upstream_base}/v1/messages"

    proxy, port = _start_test_proxy(
        monkeypatch, db, provider="anthropic", upstream_base=upstream_base
    )

    registry = get_circuit_breaker_registry()
    registry._breakers.pop("127.0.0.1", None)  # clean slate for this test
    breaker_calls: dict[str, list[str]] = {"success": [], "failure": []}
    real_success, real_failure = registry.record_success, registry.record_failure

    def spy_success(provider):
        breaker_calls["success"].append(provider)
        return real_success(provider)

    def spy_failure(provider):
        breaker_calls["failure"].append(provider)
        return real_failure(provider)

    monkeypatch.setattr(registry, "record_success", spy_success)
    monkeypatch.setattr(registry, "record_failure", spy_failure)

    log_calls: list[dict[str, object]] = []

    def spy_log_request(**kwargs):
        log_calls.append(kwargs)

    monkeypatch.setattr(server_module, "log_request", spy_log_request)

    errors_before = proxy.session["errors"]

    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        try:
            # No `body=` kwarg at all — http.client still sends
            # `Content-Length: 0`, matching a real client's bodyless POST.
            conn.request(
                "POST",
                target,
                headers={"Content-Type": "application/json", "x-api-key": "test-key"},
            )
            response = conn.getresponse()
            status, response_body = response.status, response.read()
        finally:
            conn.close()

        assert status == 200
        assert response_body == _JSON_BODY

        assert proxy.monitor is not None
        assert proxy.monitor.flush(timeout=10.0)

        conn2 = sqlite3.connect(str(db))
        try:
            rows = conn2.execute(
                "SELECT status_code, provider_usage_source, total_billable_tokens "
                "FROM requests ORDER BY id"
            ).fetchall()
        finally:
            conn2.close()
    finally:
        proxy.stop()
        registry._breakers.pop("127.0.0.1", None)

    # The usage observation for the served request was actually persisted —
    # not lost to a crash before ps.monitor.log() is ever reached.
    assert rows == [(200, "provider_usage_object", 54)]

    # No spurious failure accounting for a request that succeeded.
    assert proxy.session["errors"] == errors_before
    assert "127.0.0.1" in breaker_calls["success"]
    assert "127.0.0.1" not in breaker_calls["failure"]
    assert not any(call.get("response_status") == 502 for call in log_calls)


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    (
        "provider",
        "json_path",
        "stream_path",
        "json_body",
        "stream_body",
        "expected_facts",
        "expected_cost_basis",
    ),
    [
        (
            "openai-codex",
            "/v1/responses",
            "/v1/responses",
            _OPENAI_JSON_BODY,
            _OPENAI_SSE_BODY,
            (100, 60, 40, None, 25, 35, 160),
            "subscription_billed_cost_unknown",
        ),
        (
            "google",
            "/v1beta/models/gemini-2.5-pro:generateContent",
            "/v1beta/models/gemini-2.5-pro:streamGenerateContent?alt=sse",
            _GOOGLE_JSON_BODY,
            _GOOGLE_SSE_BODY,
            (80, 30, 30, None, 10, 20, 110),
            "provider_usage_rate_estimate",
        ),
    ],
)
def test_real_proxy_persists_openai_codex_and_google_json_sse_parity(
    tmp_path,
    monkeypatch,
    provider,
    json_path,
    stream_path,
    json_body,
    stream_body,
    expected_facts,
    expected_cost_basis,
):
    db = tmp_path / f"{provider}-monitor.db"
    with _usage_upstream(provider) as upstream:
        upstream_base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch,
            db,
            provider=provider,
            upstream_base=upstream_base,
        )
        try:
            if provider == "google":
                # A valid provider response must persist even when the local
                # request estimator sees zero text tokens.
                json_payload = {
                    "model": "gemini-2.5-pro",
                    "contents": [{"role": "user", "parts": []}],
                }
                stream_payload = dict(json_payload)
            else:
                json_payload = {
                    "model": "gpt-5.6-sol",
                    "input": "ledger truth probe",
                    "reasoning": {"effort": "high"},
                    "stream": False,
                }
                stream_payload = {**json_payload, "stream": True}

            json_status, relayed_json = _post(
                port,
                f"{upstream_base}{json_path}",
                stream=False,
                payload=json_payload,
            )
            json_forwarded = upstream.last_request_body  # type: ignore[attr-defined]
            stream_status, relayed_stream = _post(
                port,
                f"{upstream_base}{stream_path}",
                stream=True,
                payload=stream_payload,
            )
            stream_forwarded = upstream.last_request_body  # type: ignore[attr-defined]
            assert json_status == stream_status == 200
            assert relayed_json == json_body
            assert relayed_stream == stream_body
            assert json_forwarded == json.dumps(json_payload).encode()
            assert stream_forwarded == json.dumps(stream_payload).encode()
            assert proxy.monitor is not None
            assert proxy.monitor.flush(timeout=20.0)

            with sqlite3.connect(str(db)) as conn:
                rows = conn.execute(
                    "SELECT provider_input_tokens, provider_output_tokens, "
                    "provider_cache_read_tokens, provider_cache_creation_tokens, "
                    "reasoning_tokens, visible_output_tokens, total_billable_tokens, "
                    "provider_usage_source, provider_usage_confidence, "
                    "provider_usage_provider, cost_basis, pricing_source, stream_mode, "
                    "event_transform_applied FROM requests ORDER BY id"
                ).fetchall()
                effort_rows = conn.execute(
                    "SELECT reasoning_effort, reasoning_effort_source, reasoning_effort_raw "
                    "FROM requests ORDER BY id"
                ).fetchall()
        finally:
            proxy.stop()

    assert len(rows) == 2
    assert [row[:7] for row in rows] == [expected_facts, expected_facts]
    assert [row[7:10] for row in rows] == [
        ("provider_usage_object", "high", provider),
        ("provider_usage_object", "high", provider),
    ]
    assert [row[10] for row in rows] == [expected_cost_basis, expected_cost_basis]
    if provider == "openai-codex":
        assert [row[11] for row in rows] == ["unknown", "unknown"]
        assert effort_rows == [
            ("high", "request_body", "high"),
            ("high", "request_body", "high"),
        ]
    else:
        assert all(row[11] in {"seed", "discovered", "inferred"} for row in rows)
        assert effort_rows == [("", "", ""), ("", "", "")]
    assert [row[12:] for row in rows] == [("json", 0), ("sse", 0)]


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
def test_real_proxy_custom_parser_stays_route_cost_unknown(tmp_path, monkeypatch):
    provider = "custom-acme"
    monkeypatch.setitem(usage_registry._REGISTRY, provider, get_usage_parser("openai"))
    monkeypatch.setitem(usage_registry._INPUT_TOKENS_INCLUDE_CACHE, provider, True)
    monkeypatch.delitem(usage_registry._COST_POLICIES, provider, raising=False)

    db = tmp_path / "custom-monitor.db"
    with _usage_upstream(provider) as upstream:
        upstream_base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch,
            db,
            provider=provider,
            upstream_base=upstream_base,
        )
        try:
            status, relayed = _post(
                port,
                f"{upstream_base}/v1/responses",
                stream=False,
                payload={"model": "custom-model", "input": "probe", "stream": False},
            )
            assert status == 200
            assert relayed == _OPENAI_JSON_BODY
            assert proxy.monitor is not None
            assert proxy.monitor.flush(timeout=20.0)
            with sqlite3.connect(str(db)) as conn:
                row = conn.execute(
                    "SELECT provider_usage_provider, provider_input_tokens, "
                    "provider_output_tokens, provider_usage_source, cost_basis, "
                    "pricing_source, event_transform_applied FROM requests"
                ).fetchone()
        finally:
            proxy.stop()

    assert row == (
        provider,
        100,
        60,
        "provider_usage_object",
        "route_cost_unknown",
        "unknown",
        0,
    )


@pytest.mark.needs_proxy
@pytest.mark.timeout(120)
@pytest.mark.parametrize(
    ("raw", "replaced"), [(_RAW_ERROR_BODY, False), (b"raw upstream detail", True)]
)
def test_real_proxy_marks_only_replaced_error_bodies_as_transformed(
    tmp_path, monkeypatch, raw, replaced
):
    monkeypatch.setitem(globals(), "_RAW_ERROR_BODY", raw)
    provider = "custom-error"
    db = tmp_path / "error-monitor.db"
    with _usage_upstream(provider, status=418) as upstream:
        upstream_base = f"http://127.0.0.1:{upstream.server_port}"
        proxy, port = _start_test_proxy(
            monkeypatch,
            db,
            provider=provider,
            upstream_base=upstream_base,
        )
        try:
            responses = [
                _post(
                    port,
                    f"{upstream_base}/v1/responses",
                    stream=stream,
                    payload={"model": "custom-model", "input": "probe", "stream": stream},
                )
                for stream in (False, True)
            ]
            assert [status for status, _ in responses] == [418, 418]
            assert [body != raw for _, body in responses] == [replaced, replaced]
            assert proxy.monitor is not None
            # The response body can reach the client before the request
            # handler's finally block retires its in-flight lease and queues
            # telemetry. Drain that owned boundary before flushing the writer.
            assert proxy.shutdown.wait_for_drain(timeout=20.0)
            assert proxy.monitor.flush(timeout=20.0)
            with sqlite3.connect(str(db)) as conn:
                rows = conn.execute(
                    "SELECT status_code, provider_usage_source, cost_basis, "
                    "stream_mode, event_transform_applied FROM requests ORDER BY id"
                ).fetchall()
        finally:
            proxy.stop()

    assert rows == [
        (418, "unavailable", "non_success_cost_unmeasured", "json", int(replaced)),
        (418, "unavailable", "non_success_cost_unmeasured", "sse", int(replaced)),
    ]
