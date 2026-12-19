# SPDX-License-Identifier: Apache-2.0
"""A session's requests reuse its upstream connections, safely and countably."""

from __future__ import annotations

import http.client
import json
import socket
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.connection_pool import ConnectionPool, PoolConfig
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard import rolling_caps
from tokenpak.proxy.upstream_retry import UpstreamRetryPolicy

REPLY = b'data: {"type":"message_stop"}\n\n'


class _Provider(ThreadingHTTPServer):
    """Keep-alive provider double that records connections and cookies."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ProviderHandler)
        self.connections = 0
        self.sockets: list[socket.socket] = []
        self.cookies: list[str | None] = []
        # While this is set, each request waits until `parties` are in flight.
        self.barrier: threading.Barrier | None = None
        # End each connection when its second request arrives.
        self.hangs_up = False

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1/messages"


class _ProviderHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _Provider

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def setup(self) -> None:
        super().setup()
        self.server.connections += 1
        self.server.sockets.append(self.connection)
        self.requests = 0

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.cookies.append(self.headers.get("Cookie"))
        self.requests += 1
        if self.server.hangs_up and self.requests > 1:
            self.close_connection = True
            return
        if self.server.barrier is not None:
            self.server.barrier.wait(timeout=10)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(REPLY)))
        self.send_header("Set-Cookie", "account=first-caller; Path=/")
        self.end_headers()
        self.wfile.write(REPLY)


@pytest.fixture
def provider() -> Iterator[_Provider]:
    server = _Provider()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def pool() -> Iterator[ConnectionPool]:
    pool = ConnectionPool(PoolConfig())
    yield pool
    pool.close()


def _turn(pool: ConnectionPool, url: str, session: str, **headers: str) -> None:
    with pool.stream("POST", url, content=b"{}", headers=headers, session_key=session) as reply:
        assert b"".join(reply.iter_raw()) == REPLY


def _in_parallel(count: int, call) -> None:
    errors: list[BaseException] = []

    def run() -> None:
        try:
            call()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, daemon=True) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def test_twenty_turns_of_a_session_use_one_connection(pool, provider):
    for _ in range(20):
        _turn(pool, provider.url, "session-a")

    assert provider.connections == 1
    metrics = pool.metrics()
    assert (metrics["new_connections"], metrics["reused_connections"]) == (1, 19)
    assert metrics["reuse_rate"] == 0.95
    assert pool.active_providers == ["127.0.0.1"]


def test_parallel_requests_never_share_a_connection_and_are_reused(pool, provider):
    """httpcore does not lock HTTP/2 stream IDs, so threads must not share."""
    provider.barrier = threading.Barrier(6)
    _in_parallel(6, lambda: _turn(pool, provider.url, "session-a"))
    assert provider.connections == 6

    _in_parallel(6, lambda: _turn(pool, provider.url, "session-a"))
    assert provider.connections == 6
    assert pool.metrics()["reused_connections"] == 6
    assert pool._session_client_refs == {}


def test_parallel_checkouts_prefer_the_first_free_client(pool):
    leases = [pool._checkout_session_client("h", "s") for _ in range(3)]
    assert [key for _, key in leases] == ["s", "s#2", "s#3"]
    assert len({id(client) for client, _ in leases}) == 3
    pool._release_session_client("h", "s#2", leases[1][0])

    again, key = pool._checkout_session_client("h", "s")
    assert (again, key) == (leases[1][0], "s#2")
    # Another session whose own ID looks like a pool key stays separate from
    # the client that this session holds.
    other, other_key = pool._checkout_session_client("h", "s#3")
    assert other is not leases[2][0]
    for lease_key, client in [("s", leases[0][0]), ("s#2", again), ("s#3", leases[2][0])]:
        pool._release_session_client("h", lease_key, client)
    pool._release_session_client("h", other_key, other)
    assert pool._session_client_refs == {}


def test_no_cookie_moves_to_another_request(pool, provider):
    _turn(pool, provider.url, "session-a")
    _turn(pool, provider.url, "session-a")
    _turn(pool, provider.url, "session-a", Cookie="own=1")
    _turn(pool, provider.url, "session-b")

    assert provider.cookies == [None, None, "own=1", None]
    assert all(len(client.cookies) == 0 for client, _ in pool._session_clients.values())


def test_clients_share_one_verifying_tls_context(pool, monkeypatch):
    built = []
    real = httpx.create_ssl_context
    monkeypatch.setattr(httpx, "create_ssl_context", lambda: built.append(real()) or built[-1])
    clients = [pool._make_client() for _ in range(3)]
    try:
        assert len(built) == 1
        assert built[0].check_hostname is True
        assert built[0].verify_mode.name == "CERT_REQUIRED"
        assert all(c._transport._pool._ssl_context is built[0] for c in clients)
    finally:
        for client in clients:
            client.close()


def test_request_counts_connections_like_stream(pool, provider):
    for _ in range(3):
        pool.request("POST", provider.url, content=b"{}", session_key="session-a")
    metrics = pool.metrics()
    assert (metrics["new_connections"], metrics["reused_connections"]) == (1, 2)


@pytest.mark.parametrize("streaming", [True, False])
def test_failed_connection_attempt_is_not_counted_as_reuse(pool, streaming):
    url = f"http://127.0.0.1:{free_port()}/"
    with pytest.raises(httpx.ConnectError):
        if streaming:
            _turn(pool, url, "session-a")
        else:
            pool.request("POST", url, content=b"{}", session_key="session-a")
    metrics = pool.metrics()
    assert (metrics["new_connections"], metrics["reused_connections"]) == (1, 0)
    assert metrics["errors"] == 1


class _NetworkStream:
    """What httpx reports for a connection; readable once the provider ends it."""

    def __init__(self) -> None:
        self.readable = False

    def get_extra_info(self, name: str) -> object:
        return self.readable if name == "is_readable" else None


@pytest.mark.parametrize("streaming", [True, False])
def test_connection_that_the_provider_closed_is_not_reused(streaming):
    """httpcore reuses a dead idle HTTP/2 connection, and the request fails."""
    streams: list[_NetworkStream] = []

    class _Connection(httpx.BaseTransport):
        def __init__(self) -> None:
            self.stream = _NetworkStream()
            streams.append(self.stream)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            if self.stream.readable:
                raise httpx.WriteError("connection closed by the provider")
            return httpx.Response(
                200,
                stream=httpx.ByteStream(REPLY),
                extensions={"http_version": b"HTTP/2", "network_stream": self.stream},
            )

    pool = ConnectionPool(PoolConfig())
    pool._make_client = lambda: httpx.Client(transport=_Connection())  # type: ignore[method-assign]

    def turn() -> None:
        if streaming:
            _turn(pool, "http://provider.test/", "s")
        else:
            pool.request("POST", "http://provider.test/", session_key="s")

    try:
        turn()
        turn()
        assert len(streams) == 1
        closed = pool._session_clients[("provider.test", "s")][0]
        streams[0].readable = True
        turn()
        turn()
        assert len(streams) == 2
        assert pool.metrics()["errors"] == 0
        assert list(pool._session_clients) == [("provider.test", "s")]
        deadline = time.monotonic() + 5
        while not closed.is_closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert closed.is_closed
    finally:
        pool.close()


def test_turn_after_the_provider_closed_the_socket_succeeds(pool, provider):
    _turn(pool, provider.url, "session-a")
    provider.sockets[0].shutdown(socket.SHUT_RDWR)
    stream = next(iter(pool._network_streams.values()))
    deadline = time.monotonic() + 5
    while stream.get_extra_info("is_readable") is not True and time.monotonic() < deadline:
        time.sleep(0.01)
    _turn(pool, provider.url, "session-a")
    assert provider.connections == 2
    assert pool.metrics()["errors"] == 0


@pytest.mark.parametrize(
    ("version", "read_all", "kept"),
    [
        (b"HTTP/2", False, False),
        (b"HTTP/2", True, True),
        # httpcore closes an unfinished HTTP/1.1 connection itself.
        (b"HTTP/1.1", False, True),
    ],
)
def test_abandoned_http2_stream_closes_its_connection(version, read_all, kept):
    """httpcore does not reset an unfinished stream, so the provider would go on."""

    class _Body(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            yield b"first"
            yield b"second"

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_Body(), extensions={"http_version": version})
    )
    pool = ConnectionPool(PoolConfig())
    pool._make_client = lambda: httpx.Client(transport=transport)  # type: ignore[method-assign]
    try:
        with pool.stream("POST", "http://provider.test/", session_key="s") as reply:
            client = pool._session_clients[("provider.test", "s")][0]
            body = reply.iter_raw()
            next(body)
            if read_all:
                assert list(body) == [b"second"]
        assert (("provider.test", "s") in pool._session_clients) is kept
        deadline = time.monotonic() + 5
        while not kept and not client.is_closed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert client.is_closed is not kept
        assert pool.metrics()["evicted_clients"] == 0
    finally:
        pool.close()


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, "_shared"),
        ({"X-Claude-Code-Session-Id": "claude"}, "claude"),
        ({"session-id": "codex"}, "codex"),
        ({"thread-id": "thread"}, "thread"),
        ({"X-TokenPak-Session": "explicit", "session-id": "codex"}, "explicit"),
        ({"x-session-id": "generic", "X-Claude-Code-Session-Id": "claude"}, "generic"),
        ({"x-tokenpak-session-id": " tokenpak ", "x-session-id": "generic"}, "tokenpak"),
        ({"x-correlation-id": "one-request", "session-id": "codex"}, "codex"),
        ({"x-correlation-id": "one-request"}, "one-request"),
        ({"x-session-id": "  ", "session-id": " "}, "_shared"),
    ],
)
def test_session_key_names_the_session(headers, expected):
    message = http.client.HTTPMessage()
    for name, value in headers.items():
        message[name] = value
    assert proxy_server._upstream_session_key(message) == expected


def test_idle_time_counts_while_the_computer_sleeps(pool, provider):
    """The monotonic clock stops during sleep on Linux and macOS."""
    _turn(pool, provider.url, "session-a")
    client = pool._session_clients[("127.0.0.1", "session-a")][0]
    pool._idle_since[client] -= pool._config.keepalive_expiry + 1
    _turn(pool, provider.url, "session-a")
    assert provider.connections == 2
    assert pool._session_clients[("127.0.0.1", "session-a")][0] is not client


def test_new_connection_replaces_the_idle_one(pool, provider):
    for _ in range(3):
        pool.request("POST", provider.url, session_key="session-a", new_connection=True)
    assert provider.connections == 3
    assert len(pool._session_clients) == 1
    _turn(pool, provider.url, "session-a")
    assert provider.connections == 3


@pytest.mark.parametrize(
    ("policy", "once"),
    [
        (UpstreamRetryPolicy(), False),
        (UpstreamRetryPolicy(max_attempts=1), True),
        (UpstreamRetryPolicy(retry_enabled=False), True),
        (UpstreamRetryPolicy(deterministic=True), True),
        (UpstreamRetryPolicy(local_request_valid=False), True),
    ],
)
def test_policy_knows_which_requests_are_sent_once(policy, once):
    assert policy.sends_once is once


@pytest.fixture
def proxy(monkeypatch) -> Iterator[proxy_server.ProxyServer]:
    monkeypatch.setattr(
        proxy_server, "INTERCEPT_HOSTS", set(proxy_server.INTERCEPT_HOSTS) | {"127.0.0.1"}
    )
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    proxy = proxy_server.ProxyServer(host="127.0.0.1", port=free_port())
    proxy.start(blocking=False)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            socket.create_connection(("127.0.0.1", proxy.port), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.05)
    yield proxy
    proxy.stop()


def _client_turn(proxy, provider, *, stream: bool, **headers: str) -> tuple[int, bytes]:
    """Send one request as a client does, on its own TCP connection."""
    body = json.dumps(
        {
            "model": "claude-sonnet-4-8",
            "max_tokens": 16,
            "stream": stream,
            "messages": [{"role": "user", "content": "turn"}],
        }
    )
    client = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        client.request(
            "POST",
            provider.url,
            body=body,
            headers={"Content-Type": "application/json", "x-api-key": "test-key", **headers},
        )
        reply = client.getresponse()
        return reply.status, reply.read()
    finally:
        client.close()


@pytest.mark.needs_proxy
@pytest.mark.parametrize(
    "header", [{"X-Claude-Code-Session-Id": "claude-session"}, {"session-id": "codex"}, {}]
)
@pytest.mark.parametrize("stream", [True, False])
def test_proxy_reuses_the_provider_connection_between_turns(proxy, provider, header, stream):
    """Regression: the key was the client's port, so every turn made a handshake."""
    for _ in range(4):
        assert _client_turn(proxy, provider, stream=stream, **header) == (200, REPLY)
    assert provider.connections == 1
    assert provider.cookies == [None] * 4
    assert proxy._connection_pool.metrics()["reused_connections"] == 3


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("header", [{}, {"x-tokenpak-deterministic": "true"}])
def test_no_turn_fails_when_the_provider_ends_connections(proxy, provider, header, stream):
    """A retry hides the lost connection; a request that has none gets a new one."""
    provider.hangs_up = True
    for _ in range(3):
        assert _client_turn(proxy, provider, stream=stream, **header) == (200, REPLY)
    assert provider.connections == 3


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
def test_retry_does_not_take_another_dead_connection(proxy, provider, stream):
    """Connections of parallel requests can end together, as after a VPN change."""
    count = UpstreamRetryPolicy().max_attempts + 1
    request = {"stream": stream, "x-session-id": "parallel-session"}
    provider.barrier = threading.Barrier(count)
    with ThreadPoolExecutor(count) as clients:
        turns = [clients.submit(_client_turn, proxy, provider, **request) for _ in range(count)]
        assert [turn.result(timeout=20)[0] for turn in turns] == [200] * count
    assert provider.connections == count

    provider.barrier = None
    provider.hangs_up = True
    assert _client_turn(proxy, provider, **request) == (200, REPLY)
    assert provider.connections == count + 1


@pytest.mark.needs_proxy
def test_request_refused_at_the_limit_returns_its_projected_spend(
    proxy, provider, monkeypatch, tmp_path
):
    Monitor(tmp_path / "monitor.db").stop()
    monkeypatch.setattr(rolling_caps, "_DEFAULT_MONITOR_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    rolling_caps.reset_caches_for_testing()
    settled = []
    monkeypatch.setattr(rolling_caps, "settle_pending_spend", settled.append)
    monkeypatch.setattr(proxy_server, "_UPSTREAM_CONCURRENCY", 1)
    monkeypatch.setattr(proxy_server, "_UPSTREAM_ACQUIRE_TIMEOUT", 0.05)
    provider.barrier = threading.Barrier(2)  # holds the first request
    # The agent header puts the request under the built-in caps, so it projects spend.
    request = {
        "stream": True,
        "x-session-id": "session-at-the-limit",
        "x-tokenpak-agent": "worker",
    }
    first = threading.Thread(
        target=_client_turn, args=(proxy, provider), kwargs=request, daemon=True
    )
    first.start()
    deadline = time.monotonic() + 10
    while not provider.cookies and time.monotonic() < deadline:
        time.sleep(0.01)
    status, body = _client_turn(proxy, provider, **request)
    assert status == 503
    assert b"upstream_concurrency_exhausted" in body
    assert len(settled) == 1 and settled[0] in rolling_caps._INFLIGHT
    provider.barrier.wait(timeout=10)
    first.join(timeout=10)
    assert provider.connections == 1
