# SPDX-License-Identifier: Apache-2.0
"""A session's requests reuse its upstream connections, safely and countably."""

from __future__ import annotations

import http.client
import json
import socket
import struct
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from tests.proxy._proxy_subprocess import free_port
from tokenpak.proxy import circuit_breaker, connection_pool
from tokenpak.proxy import server as proxy_server
from tokenpak.proxy.connection_pool import ConnectionPool, PoolConfig
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.spend_guard import rolling_caps
from tokenpak.proxy.upstream_retry import UpstreamRetryPolicy

WINDOWS = sys.platform == "win32"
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
        # Reset each connection after reading its request.
        self.resets = False
        # Close each connection after reading its request.
        self.closes = False
        # From the second request of a connection, send nothing more.
        self.stalls = False
        self.stopped = threading.Event()
        # Send only the first part of these answers.
        self.cuts = False
        self.headers: dict[str, str] = {}

    @property
    def netloc(self) -> str:
        return f"127.0.0.1:{self.server_address[1]}"

    @property
    def url(self) -> str:
        return f"http://{self.netloc}/v1/messages"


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
        again = self.requests > 1
        cut = self.server.cuts and again
        if again and not cut and self.server.stalls:
            self.server.stopped.wait(60)
        if self.server.hangs_up and self.requests > 1:
            self.close_connection = True
            return
        if self.server.barrier is not None:
            self.server.barrier.wait(timeout=10)
        if self.server.closes:
            self.close_connection = True
            return
        if self.server.resets:
            self.connection.setsockopt(
                socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if WINDOWS else "ii", 1, 0)
            )
            self.connection.close()
            self.close_connection = True
            return
        self.send_response(200)
        for name, value in self.server.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(REPLY)))
        self.send_header("Set-Cookie", "account=first-caller; Path=/")
        self.end_headers()
        if cut:
            self.wfile.write(REPLY[:5])
            if self.server.stalls:
                self.server.stopped.wait(60)
            self.close_connection = True
            return
        self.wfile.write(REPLY)


@pytest.fixture
def provider() -> Iterator[_Provider]:
    server = _Provider()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.stopped.set()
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
    assert pool.active_providers == [provider.netloc]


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
    client = pool._session_clients[(provider.netloc, "session-a")][0]
    pool._idle_since[client] -= pool._config.keepalive_expiry + 1
    _turn(pool, provider.url, "session-a")
    assert provider.connections == 2
    assert pool._session_clients[(provider.netloc, "session-a")][0] is not client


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
    client = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=100)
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
def test_a_request_with_one_send_does_not_risk_an_idle_connection(proxy, provider, stream):
    provider.hangs_up = True
    header = {"x-tokenpak-deterministic": "true"}
    for _ in range(3):
        assert _client_turn(proxy, provider, stream=stream, **header) == (200, REPLY)
    assert provider.connections == 3


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
def test_a_request_that_the_provider_read_is_not_sent_again(proxy, provider, stream):
    """The connection ends when its second request arrives, so the outcome is unknown.

    The client gets the error once. Its own next request gets a new connection.
    """
    provider.hangs_up = True
    assert _client_turn(proxy, provider, stream=stream) == (200, REPLY)
    status, body = _client_turn(proxy, provider, stream=stream)
    assert status == 502
    assert "did not send it again" in json.loads(body)["error"]["message"]
    assert len(provider.cookies) == 2
    assert _client_turn(proxy, provider, stream=stream) == (200, REPLY)
    assert provider.connections == 2


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
def test_a_connection_that_ended_between_turns_fails_no_turn(proxy, provider, stream):
    """The usual end of an idle connection: the pool sees it before it sends."""
    for turn in range(1, 4):
        assert _client_turn(proxy, provider, stream=stream) == (200, REPLY)
        assert provider.connections == turn
        connection = next(iter(proxy._connection_pool._network_streams.values()))
        provider.sockets[-1].shutdown(socket.SHUT_RDWR)
        deadline = time.monotonic() + 5
        while connection.get_extra_info("is_readable") is not True:
            assert time.monotonic() < deadline
            time.sleep(0.01)
    assert len(provider.cookies) == 3


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
def test_repeat_of_the_client_does_not_take_another_dead_connection(proxy, provider, clock, stream):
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
    assert _client_turn(proxy, provider, **request)[0] == 502
    assert _client_turn(proxy, provider, **request) == (200, REPLY)
    assert provider.connections == count + 1


class _Clock:
    """The time of the pool and the circuit breaker. Only a test moves it."""

    def __init__(self) -> None:
        self.now = 1000.0
        # Seconds between the end of a send and the answer.
        self.answer_after = 0.0
        # If set, the requests wait for each other, and then this time passes once.
        self.together: threading.Barrier | None = None
        # The step in which the proxy reads with a short limit, and never in another.
        self.gives_up_in = ""

    def move(self) -> None:
        self.now += self.answer_after

    def sent(self) -> None:
        if self.together is None:
            self.move()
        else:
            self.together.wait(timeout=20)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    clock = _Clock()
    times = SimpleNamespace(monotonic=lambda: clock.now, time=time.time, sleep=time.sleep)
    monkeypatch.setattr(circuit_breaker, "time", times)
    monkeypatch.setattr(connection_pool, "time", times)

    class Trace(connection_pool._ConnectTrace):
        def __call__(self, name, info) -> None:
            super().__call__(name, info)
            if name.endswith(".receive_response_headers.started"):
                clock.sent()
            if clock.gives_up_in and name.endswith(f".{clock.gives_up_in}.started"):
                info["request"].extensions["timeout"]["read"] = 0.1

    monkeypatch.setattr(connection_pool, "_ConnectTrace", Trace)
    return clock


@pytest.fixture
def breaker(monkeypatch, clock):
    registry = circuit_breaker.CircuitBreakerRegistry()
    monkeypatch.setattr(circuit_breaker, "_registry", registry)
    return registry


def _states(registry) -> set[str]:
    return {status["state"] for status in registry.all_statuses().values()}


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
def test_a_provider_that_ends_each_reused_connection_stays_usable(proxy, provider, breaker, stream):
    """One failure shows the problem. The requests after it get new connections."""
    provider.hangs_up = True
    turns = [_client_turn(proxy, provider, stream=stream)[0] for _ in range(11)]
    assert turns == [200, 502] + [200] * 9
    assert len(provider.cookies) == 11
    assert _states(breaker) == {"closed"}
    (status,) = breaker.all_statuses().values()
    assert status["total_failures"] == 1


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("warm", [True, False])
@pytest.mark.parametrize("ending", ["resets", "closes"])
def test_connections_that_end_together_do_not_stop_the_provider(
    proxy, provider, breaker, stream, warm, ending
):
    def all_sessions() -> list[int]:
        provider.barrier = threading.Barrier(6)
        with ThreadPoolExecutor(6) as clients:
            turns = [
                clients.submit(
                    _client_turn, proxy, provider, stream=stream, **{"x-session-id": f"s{n}"}
                )
                for n in range(6)
            ]
            return [turn.result(timeout=20)[0] for turn in turns]

    if warm:
        assert all_sessions() == [200] * 6
    setattr(provider, ending, True)
    assert all_sessions() == [502] * 6
    assert _states(breaker) == {"closed"}
    setattr(provider, ending, False)
    assert all_sessions() == [200] * 6


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("warm", [True, False])
def test_a_provider_that_is_down_still_opens_the_circuit(
    proxy, provider, breaker, clock, stream, warm
):
    if warm:
        for number in range(6):
            _client_turn(proxy, provider, stream=stream, **{"x-session-id": f"s{number}"})
    provider.resets = True
    # The ends of the first second can have one cause. Those after it count, so the
    # fifth failure is the eighth end. With six answers before, half must fail.
    for number in range(9 if warm else 8):
        assert "open" not in _states(breaker)
        session = {"x-session-id": f"s{number % 6}"}
        assert _client_turn(proxy, provider, stream=stream, **session)[0] == 502
        clock.now += 0.3
    assert _states(breaker) == {"open"}
    sent = len(provider.cookies)
    assert _client_turn(proxy, provider, stream=stream)[0] == 503
    assert len(provider.cookies) == sent


@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("failure", ["handshake", "no answer", "end", "reset"])
def test_a_provider_that_fails_slowly_opens_the_circuit(
    proxy, provider, breaker, clock, monkeypatch, failure, stream
):
    """All clients wait together, so their failures arrive together too."""
    config = proxy._connection_pool._config
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")
    sessions = [{"x-session-id": f"s{number}"} for number in range(6)]
    silent = socket.create_server(("127.0.0.1", 0), backlog=64)
    target = provider
    if failure == "handshake":
        config.connect_timeout = 0.3
        port = silent.getsockname()[1]
        target = SimpleNamespace(url=f"https://127.0.0.1:{port}/v1/messages")
    elif failure == "no answer":
        config.read_timeout = 0.3
        target = SimpleNamespace(url=f"http://127.0.0.1:{silent.getsockname()[1]}/v1/messages")
    else:
        for session in sessions:
            _client_turn(proxy, provider, stream=stream, **session)
        breaker.reset_all()
        clock.answer_after = 1.1
        clock.together = threading.Barrier(6, action=clock.move)
        provider.closes, provider.resets = failure == "end", failure == "reset"
    with silent, ThreadPoolExecutor(6) as clients:
        # Ends that arrive together count once, so they need a second time.
        ends = failure in ("end", "reset")
        for _ in range(2 if ends else 1):
            assert _states(breaker) <= {"closed"}
            turns = [
                clients.submit(_client_turn, proxy, target, stream=stream, **session)
                for session in sessions
            ]
            # The last client can find the circuit open already.
            assert {turn.result(timeout=20)[0] for turn in turns} <= {502, 503}
            clock.now += 60
    assert _states(breaker) == {"open"}


@pytest.mark.timeout(120)
@pytest.mark.needs_proxy
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize(
    ("failure", "new_connections"),
    [
        ("timeout", False),
        ("quick end", True),
        ("late end", False),
        ("cut body", True),
        ("stalled body", True),
    ],
)
def test_each_failure_on_an_old_connection_counts(
    proxy, provider, breaker, clock, stream, failure, new_connections
):
    """No limit applies to a turn that must succeed, however slow the machine is."""
    assert _client_turn(proxy, provider, stream=stream) == (200, REPLY)
    provider.cuts = failure.endswith("body")
    provider.hangs_up = failure.endswith("end")
    steps = {"timeout": "receive_response_headers", "stalled body": "receive_response_body"}
    clock.gives_up_in = steps.get(failure, "")
    provider.stalls = failure in steps
    clock.answer_after = 1.1 if failure == "late end" else 0.0
    _client_turn(proxy, provider, stream=stream)
    (status,) = breaker.all_statuses().values()
    assert (status["total_failures"], status["failures_in_window"]) == (1, 1)

    provider.cuts = provider.hangs_up = provider.stalls = False
    clock.gives_up_in = ""
    before = provider.connections
    for _ in range(3):
        assert _client_turn(proxy, provider, stream=stream) == (200, REPLY)
    assert provider.connections == before + (3 if new_connections else 1)


def test_a_failed_connection_says_nothing_about_another_port(pool, provider, clock):
    provider.hangs_up = True
    _turn(pool, provider.url, "session-a")
    with pytest.raises(httpx.HTTPError):
        _turn(pool, provider.url, "session-a")
    with _Provider() as other:
        threading.Thread(target=other.serve_forever, daemon=True).start()
        for _ in range(3):
            _turn(pool, other.url, "session-b")
        assert other.connections == 1

        # The same session keeps its connection to the other port.
        _turn(pool, other.url, "session-a")
        before = other.connections
        pool._new_connections_until.clear()
        provider.hangs_up = False
        _turn(pool, provider.url, "session-a")
        provider.hangs_up = True
        with pytest.raises(httpx.HTTPError):
            _turn(pool, provider.url, "session-a")
        _turn(pool, other.url, "session-a")
        assert other.connections == before
        other.shutdown()


@pytest.mark.parametrize(
    ("failed", "other", "kept"),
    [
        ("http://provider.test/", "https://provider.test/", True),
        ("https://provider.test/", "http://provider.test/", True),
        ("https://provider.test/", "https://provider.test:443/", False),
        ("http://provider.test:80/", "http://PROVIDER.test/", False),
    ],
)
def test_the_rule_after_a_failure_is_for_one_origin(pool, clock, failed, other, kept):
    fails = []

    def answer(request: httpx.Request) -> httpx.Response:
        request.extensions["trace"]("http11.send_request_body.complete", {})
        if fails:
            raise httpx.RemoteProtocolError("Server disconnected")
        return httpx.Response(200, extensions={"network_stream": object()})

    pool._make_client = lambda: httpx.Client(transport=httpx.MockTransport(answer))
    pool.request("POST", failed, session_key="a")
    pool.request("POST", other, session_key="b")
    client = pool._session_clients[("provider.test", "b")][0]
    fails.append(True)
    with pytest.raises(httpx.HTTPError):
        pool.request("POST", failed, session_key="a")
    fails.clear()
    pool.request("POST", other, session_key="b")
    assert (pool._session_clients[("provider.test", "b")][0] is client) is kept


def test_an_old_failure_is_forgotten(pool, provider, clock):
    provider.hangs_up = True
    with _Provider() as other:
        other.hangs_up = True
        threading.Thread(target=other.serve_forever, daemon=True).start()
        for url in (provider.url, other.url):
            _turn(pool, url, "session-a")
            with pytest.raises(httpx.HTTPError):
                _turn(pool, url, "session-a")
            clock.now += connection_pool._NEW_CONNECTIONS_SECONDS
        other.shutdown()
    assert len(pool._new_connections_until) == 1


def test_new_connections_after_a_failure_end_after_a_while(pool, provider, clock):
    provider.hangs_up = True
    _turn(pool, provider.url, "session-a")
    with pytest.raises(httpx.HTTPError):
        _turn(pool, provider.url, "session-a")
    provider.hangs_up = False
    for session in ("session-a", "session-b"):
        before = provider.connections
        for _ in range(3):
            _turn(pool, provider.url, session)
        assert provider.connections == before + 3
    clock.now += connection_pool._NEW_CONNECTIONS_SECONDS
    _turn(pool, provider.url, "session-a")  # The idle client is too old now.
    before = provider.connections
    for _ in range(3):
        _turn(pool, provider.url, "session-a")
    assert provider.connections == before


@pytest.mark.parametrize(
    ("announced", "used"),
    [
        ("timeout=5, max=100", True),
        ("Timeout=5", True),
        ("max=100 , TIMEOUT = 5", True),
        ("xtimeout=5", False),
        ("x-timeout=5, max=5", False),
    ],
)
def test_the_announced_idle_limit_of_the_provider_is_used(pool, provider, announced, used):
    """The provider ends the connection after 5 s, so this side ends it after 4."""
    provider.headers = {"Keep-Alive": announced}
    _turn(pool, provider.url, "session-a")
    for idle, connections in ((3, 1), (4.5, 2 if used else 1)):
        client = pool._session_clients[(provider.netloc, "session-a")][0]
        pool._idle_since[client] -= idle
        _turn(pool, provider.url, "session-a")
        assert provider.connections == connections


@pytest.mark.parametrize("failed", ["work", "work#7", "work#2"])
def test_a_failure_closes_only_connections_of_its_session(pool, failed):
    """Names such as "work#2" are also the pool keys of the clients of "work"."""
    names = ["work", "work", "work#7", "work#blue", "work#2", "work#2"]
    leases = {}
    for number, name in enumerate(names):
        client, key = pool._checkout_session_client("h", name)
        leases[number] = (name, key, client)
    assert len({id(client) for _, _, client in leases.values()}) == len(names)
    other, other_key = pool._checkout_session_client("elsewhere", failed)
    for _, key, client in [*leases.values()]:
        pool._release_session_client("h", key, client)
    pool._release_session_client("elsewhere", other_key, other)

    client, key = pool._checkout_session_client("h", failed)
    pool._evict_client("h", key, client)
    pool._release_session_client("h", key, client)
    left = {id(client) for client, _ in pool._session_clients.values()}
    assert left == {id(other)} | {id(c) for name, _, c in leases.values() if name != failed}


def test_a_session_does_not_take_or_close_the_client_of_another(pool):
    first, key = pool._checkout_session_client("h", "work")
    second, second_key = pool._checkout_session_client("h", "work")
    assert second_key == "work#2"
    pool._release_session_client("h", key, first)
    pool._release_session_client("h", second_key, second)
    other, other_key = pool._checkout_session_client("h", "work#2", new_connection=True)
    assert other not in (first, second)
    assert len(pool._session_clients) == 3
    pool._release_session_client("h", other_key, other)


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
