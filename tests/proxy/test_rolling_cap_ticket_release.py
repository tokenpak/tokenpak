# SPDX-License-Identifier: Apache-2.0
"""The projected spend of a request is freed when the provider never got it.

A cap that the operator sets applies to all traffic. A ticket that stays behind
after a local refusal or an outage would then hold every later request.
"""

from __future__ import annotations

import http.client
import json
import time
from contextlib import contextmanager

import httpx
import pytest

from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy import server as server_module
from tokenpak.proxy.circuit_breaker import CircuitBreakerRegistry
from tokenpak.proxy.spend_guard import rolling_caps as rc
from tokenpak.proxy.spend_guard.reservation import ReservationStore

pytestmark = pytest.mark.needs_proxy

URL = "https://api.anthropic.com/v1/messages"
MODEL = "claude-sonnet-4-5"
REPLY = {
    "id": "m",
    "type": "message",
    "role": "assistant",
    "model": MODEL,
    "content": [{"type": "text", "text": "ok"}],
    "stop_reason": "end_turn",
    "usage": {
        "input_tokens": 3,
        "output_tokens": 1,
        "cache_read_input_tokens": 90_000,
        "cache_creation_input_tokens": 0,
    },
}


class Pool:
    """Stands in for the connections to the provider."""

    def __init__(self):
        self.script = []
        self.sent = 0

    def request(self, *_args, **_kwargs):
        self.sent += 1
        step = self.script.pop(0) if self.script else 200
        request = httpx.Request("POST", URL)
        if isinstance(step, type):
            raise step("provider unavailable", request=request)
        return httpx.Response(step, request=request, json=REPLY if step == 200 else {})

    @contextmanager
    def stream(self, *_args, **_kwargs):
        if self.script[:1] != ["cut"]:
            yield self.request()
            return
        self.script.pop(0)
        self.sent += 1

        class Cut(httpx.SyncByteStream):
            def __iter__(self):
                yield b'event: message_start\ndata: {"type":"message_start"}\n\n'
                raise httpx.ReadError("connection lost")

        yield httpx.Response(
            200,
            request=httpx.Request("POST", URL),
            headers={"Content-Type": "text/event-stream"},
            stream=Cut(),
        )

    def close(self):
        pass


@pytest.fixture
def proxy(tmp_path, monkeypatch, forwarding_proxy, request):
    assert monitor_module._stop_db_write_queue(timeout=3)
    db = tmp_path / "monitor.db"
    config = tmp_path / "config.json"
    guard = {"enabled": True, "audit_db_path": str(tmp_path / "guard.db")}
    guard.update(getattr(request, "param", {"rolling_caps_per_fleet_max_cost_usd": 1.0}))
    config.write_text(json.dumps({"spend_guard": guard}))
    for name in ("COST_USD", "TOKENS", "CACHE_READ"):
        monkeypatch.delenv(f"TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_{name}", raising=False)
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_DB", str(db))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "2")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(db))
    monkeypatch.setattr(rc, "_DEFAULT_MONITOR_DB", str(db))
    breakers = CircuitBreakerRegistry()
    monkeypatch.setattr(server_module, "get_circuit_breaker_registry", lambda: breakers)
    rc.reset_caches_for_testing()
    running = forwarding_proxy()
    running._connection_pool.close()
    running._connection_pool = Pool()
    running.start(blocking=False)
    yield running
    running.stop()
    rc.reset_caches_for_testing()
    assert monitor_module._stop_db_write_queue(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


def send(proxy, *, stream=False, text="hello", key=True, max_tokens=32_000):
    body = {
        "model": MODEL,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": f"{text} {time.monotonic_ns()}"}],
        "stream": stream,
    }
    headers = {"Content-Type": "application/json"}
    if key:
        headers["x-api-key"] = "test-only"
    conn = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=30)
    try:
        conn.request("POST", URL, json.dumps(body), headers)
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def settled(proxy):
    """Wait for the usage row of an answered request, which retires its ticket."""
    assert proxy.monitor.flush(timeout=5)
    deadline = time.monotonic() + 5
    while rc._INFLIGHT and time.monotonic() < deadline:
        time.sleep(0.01)
    return not rc._INFLIGHT


def test_an_answered_request_is_counted_by_its_usage(proxy):
    assert send(proxy)[0] == 200
    assert settled(proxy)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout])
def test_a_provider_that_was_not_reached_holds_no_spend(proxy, stream, error):
    proxy._connection_pool.script = [error, error]
    assert send(proxy, stream=stream)[0] == 502
    assert proxy._connection_pool.sent == 2
    assert not rc._INFLIGHT


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("refusal", [429, 503])
def test_a_refusal_before_failed_connections_holds_no_spend(proxy, stream, refusal):
    proxy._connection_pool.script = [refusal, httpx.ConnectError]
    assert send(proxy, stream=stream)[0] == 502
    assert proxy._connection_pool.sent == 2
    assert not rc._INFLIGHT


def test_traffic_continues_directly_after_an_outage(proxy):
    """Each request projects about half of the cap, so two left over would block."""
    proxy._connection_pool.script = [httpx.ConnectError] * 8
    assert [send(proxy)[0] for _ in range(4)] == [502] * 4
    assert send(proxy)[0] == 200


@pytest.mark.parametrize("stream", [False, True])
def test_a_request_that_the_provider_got_stays_counted(proxy, stream):
    """Nothing records its usage, so the projection is all that a cap can see."""
    proxy._connection_pool.script = [httpx.ReadTimeout, httpx.ConnectError]
    assert send(proxy, stream=stream)[0] == 502
    assert len(rc._INFLIGHT) == 1


def test_a_stream_that_breaks_stays_counted(proxy):
    proxy._connection_pool.script = ["cut"]
    send(proxy, stream=True)
    assert len(rc._INFLIGHT) == 1


def _open_breaker(monkeypatch):
    class Open(CircuitBreakerRegistry):
        def allow_request(self, *_args, **_kwargs):
            return False

    monkeypatch.setattr(server_module, "get_circuit_breaker_registry", Open)


def _no_free_slot(monkeypatch):
    class Full:
        def acquire(self, **_kwargs):
            return False

    monkeypatch.setattr(server_module, "_get_upstream_semaphore", lambda *_args: Full())


@pytest.mark.parametrize(
    ("arrange", "request_args", "status", "reaches_spend_check"),
    [
        (_open_breaker, {}, 503, True),
        (_no_free_slot, {}, 503, True),
        (None, {"key": False}, 401, True),
        (
            lambda monkeypatch: monkeypatch.setenv("TOKENPAK_DLP_MODE", "block"),
            {"text": "AKIA" + "Q3EXAMPLE7KEYZ2W"},
            403,
            False,
        ),
    ],
    ids=["breaker-open", "no-free-slot", "no-credentials", "blocked-content"],
)
def test_a_local_refusal_frees_its_spend_before_the_answer(
    proxy, monkeypatch, arrange, request_args, status, reaches_spend_check
):
    admitted = []
    admit = rc.admit_pending_spend
    monkeypatch.setattr(
        rc, "admit_pending_spend", lambda *a, **kw: admitted.append(admit(*a, **kw)) or admitted[-1]
    )
    if arrange:
        arrange(monkeypatch)
    assert send(proxy, **request_args)[0] == status
    assert not rc._INFLIGHT
    assert proxy._connection_pool.sent == 0
    if reaches_spend_check:
        assert admitted, "the request must get as far as the spend check"
    else:
        assert not admitted, "DLP block refuses before post-transform spend admission"


TOKEN_CAP = {
    "rolling_caps_per_agent_max_cost_usd": 0,
    "rolling_caps_per_fleet_max_cost_usd": 0,
    "rolling_caps_per_fleet_max_tokens_total": 90_100,
}


@pytest.mark.parametrize(
    ("proxy", "refused"),
    [(TOKEN_CAP, False), ({**TOKEN_CAP, "reservations_enabled": True}, True)],
    indirect=["proxy"],
    ids=["rolling-cap", "reservation-store"],
)
def test_only_the_reservation_store_counts_cached_input(proxy, refused, tmp_path):
    assert send(proxy, max_tokens=8)[0] == 200
    assert settled(proxy)
    status, raw = send(proxy, max_tokens=200)
    assert status == (402 if refused else 200), raw
    assert (b"per_fleet_tokens_total" in raw) is refused
    if refused:
        store = ReservationStore(tmp_path / "guard.db", tmp_path / "monitor.db")
        recorded = store.snapshot("test-session", 3600)["recorded_usage"]
        assert recorded["fleet_tokens_total"] > 90_000


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status", [502, 504])
def test_a_gateway_error_stays_counted_until_the_time_limit(proxy, monkeypatch, status, stream):
    """The server behind the gateway can have done the work and charged for it."""
    proxy._connection_pool.script = [status]
    assert send(proxy, stream=stream)[0] == status
    assert proxy.monitor.flush(timeout=5)
    ((_, cost, *_),) = rc._INFLIGHT.values()
    assert cost > 0
    monkeypatch.setattr(rc, "_INFLIGHT_TTL_SEC", 0.0)
    time.sleep(0.05)
    assert not any(rc._pending_spend_totals("").values())
    assert not rc._INFLIGHT
