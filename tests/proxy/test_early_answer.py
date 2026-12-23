# SPDX-License-Identifier: Apache-2.0
"""A provider can refuse a large HTTP/2 request before it has read all of it."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing

import h2.config
import h2.connection
import h2.events
import h2.exceptions
import httpcore
import httpx
import pytest
from h2.errors import ErrorCodes
from h2.settings import SettingCodes

from tokenpak.core import config_loader
from tokenpak.proxy import _early_answer, circuit_breaker, server
from tokenpak.proxy.connection_pool import ConnectionPool, PoolConfig

SESSION = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": "synthetic-session"}
ANSWER = {
    "type": "message",
    "model": "claude-fable-5-2",
    "content": [],
    "usage": {"input_tokens": 5, "output_tokens": 1},
}
EVENT = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
REFUSAL = b'{"type":"error","error":{"type":"synthetic","message":"early"}}'
RESERVATIONS = "SELECT status FROM budget_reservations ORDER BY rowid"
LARGE = "x" * 200_000
# A provider that has given no permission to send more than this.
WINDOW = 65_535


class _Connection:
    """One HTTP/2 connection of the provider."""

    def __init__(self, provider: _Provider, peer: socket.socket, number: int) -> None:
        self.provider, self.peer, self.number = provider, peer, number
        self.bodies: dict[int, bytearray] = {}
        self.lock = threading.RLock()
        self.http = h2.connection.H2Connection(h2.config.H2Configuration(client_side=False))
        self.http.initiate_connection()
        self.http.update_settings({SettingCodes.MAX_CONCURRENT_STREAMS: provider.streams})
        self.flush()

    def flush(self) -> None:
        if data := self.http.data_to_send():
            self.peer.sendall(data)

    def answer(self, stream: int, status: int, body: bytes, end: bool = True) -> None:
        with self.lock:
            kind = "text/event-stream" if body == EVENT else "application/json"
            self.http.send_headers(stream, [(":status", str(status)), ("content-type", kind)])
            self.http.send_data(stream, body, end_stream=end)
            self.flush()

    def run(self) -> None:
        ended = False
        try:
            while data := self.peer.recv(65_536):
                if ended:  # Closing with unread data would destroy the answer.
                    continue
                try:
                    with self.lock:
                        for event in self.http.receive_data(data):
                            self.on(event)
                        self.flush()
                except h2.exceptions.ProtocolError:
                    ended = True
        except OSError:
            pass
        finally:
            self.provider.closed.append(self.number)
            self.peer.close()

    def on(self, event: h2.events.Event) -> None:
        if isinstance(event, h2.events.RequestReceived):
            self.bodies[event.stream_id] = bytearray()
            self.provider.sends.append((self.number, event.stream_id))
        elif isinstance(event, h2.events.DataReceived):
            body = self.bodies[event.stream_id]
            before = len(body)
            body += event.data
            early = self.provider.early
            if early is None or event.stream_id in self.provider.spared:
                self.http.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
            elif event.data:
                # The connection stays open for others, but this stream may send no more.
                self.http.increment_flow_control_window(event.flow_controlled_length)
                if before < WINDOW <= len(body):
                    early(self, event.stream_id)
        elif isinstance(event, h2.events.StreamEnded):
            self.provider.complete(self, event.stream_id, bytes(self.bodies[event.stream_id]))


class _Provider:
    """A local HTTP/2 provider."""

    def __init__(self) -> None:
        self.socket = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}/v1/messages"
        self.streams = 100
        # What to do after the first part of a body. None reads it all.
        self.early: Callable[[_Connection, int], None] | None = None
        # Streams that the provider reads to the end in any case.
        self.spared: set[int] = set()
        self.complete = self.answers
        # The connection and the stream of each request.
        self.sends: list[tuple[int, int]] = []
        self.closed: list[int] = []
        self.received: list[str] = []
        threading.Thread(target=self.listen, daemon=True).start()

    def listen(self) -> None:
        number = 0
        while True:
            try:
                peer, _ = self.socket.accept()
            except OSError:
                return
            number += 1
            threading.Thread(target=_Connection(self, peer, number).run, daemon=True).start()

    def answers(self, connection: _Connection, stream: int, body: bytes) -> None:
        self.received.append(hashlib.sha256(body).hexdigest())
        streaming = b'"stream": true' in body
        connection.answer(stream, 200, EVENT if streaming else json.dumps(ANSWER).encode())


def resets(code: ErrorCodes) -> Callable[[_Connection, int], None]:
    return lambda connection, stream: connection.http.reset_stream(stream, code)


def refuses(status: int, reset: bool) -> Callable[[_Connection, int], None]:
    """Answer at once, and then reset the stream or only stop reading."""

    def early(connection: _Connection, stream: int) -> None:
        connection.answer(stream, status, REFUSAL)
        if reset:
            connection.http.reset_stream(stream, ErrorCodes.NO_ERROR)

    return early


def once(early: Callable[[_Connection, int], None]) -> Callable[[_Connection, int], None]:
    """Do *early* for the first request only."""

    def first(connection: _Connection, stream: int) -> None:
        connection.provider.early = None
        early(connection, stream)

    return first


def _wait_for(condition: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _http2_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(http1=False, http2=True, timeout=timeout)


@pytest.fixture
def provider() -> Iterator[_Provider]:
    provider = _Provider()
    yield provider
    provider.socket.close()


@pytest.fixture
def proxy(recording_proxy, provider, tmp_path, monkeypatch):
    """``turn()`` sends one large request to *provider* through the proxy."""
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "3")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0")
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RECOVERY_DIR", str(tmp_path / "recovery"))
    monkeypatch.setattr(server, "INTERCEPT_HOSTS", {*server.INTERCEPT_HOSTS, "127.0.0.1"})
    recording_proxy._connection_pool._make_client = _http2_client

    def turn(stream=False):
        body = {
            "model": ANSWER["model"],
            "max_tokens": 9,
            "stream": stream,
            "messages": [{"role": "user", "content": LARGE}],
        }
        provider.sends.clear()
        answer = recording_proxy.send("POST", provider.url, body, SESSION)
        return answer.status, len(provider.sends), answer.body

    recording_proxy.turn = turn
    return recording_proxy


def _query(path, statement):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute(statement).fetchall()


@pytest.mark.parametrize("stream", [False, True])
def test_a_refused_upload_is_repeated_at_once(proxy, provider, stream):
    provider.early = once(resets(ErrorCodes.REFUSED_STREAM))
    status, sends, body = proxy.turn(stream)
    assert (status, sends) == (200, 2)
    assert b"message_stop" in body if stream else json.loads(body) == ANSWER


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("last_stream", [0, 1])
def test_a_goaway_during_an_upload(proxy, provider, last_stream, stream):
    """Only a GOAWAY that excludes the stream allows another send."""
    provider.early = once(
        lambda connection, _: connection.http.close_connection(last_stream_id=last_stream)
    )
    assert proxy.turn(stream)[:2] == ((502, 1) if last_stream else (200, 2))


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("answered", [False, True])
@pytest.mark.parametrize(
    "code", [ErrorCodes.NO_ERROR, ErrorCodes.CANCEL, ErrorCodes.INTERNAL_ERROR]
)
def test_any_other_reset_of_an_upload_is_not_repeated(proxy, provider, code, answered, stream):
    """Also when a success had begun."""

    def early(connection, number):
        if answered:
            connection.answer(number, 200, EVENT, end=False)
        connection.http.reset_stream(number, code)

    provider.early = early
    status, sends, body = proxy.turn(stream)
    assert sends == 1
    assert b"can charge it again" in body
    assert status == (200 if answered and stream else 502)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reset", [False, True])
@pytest.mark.parametrize("status", [400, 413, 429, 500, 503, 504])
def test_an_early_answer_is_like_any_other_answer(
    proxy, provider, tmp_path, monkeypatch, status, reset, stream
):
    """The client, the number of sends and all records are the same as after a whole upload."""
    settings = {
        "enabled": True,
        "reservations_enabled": True,
        "block_cost_usd": 100,
        "audit_db_path": str(tmp_path / "guard.db"),
    }
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": settings}))
    monkeypatch.setattr(config_loader, "_config", None)
    receipts = []
    monkeypatch.setattr(proxy, "_record_execution_receipt", receipts.append)
    seen = []
    for early in (None, refuses(status, reset)):
        provider.early = early
        provider.complete = lambda connection, number, _: connection.answer(number, status, REFUSAL)
        monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
        receipts.clear()
        answer = proxy.turn(stream)
        assert proxy.shutdown.wait_for_drain(timeout=5)
        if status != 504:  # Its charge is open, so the hold stays.
            _wait_for(lambda: _query(tmp_path / "guard.db", RESERVATIONS)[-1] != ("active",))
        breakers = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
        seen.append(
            (
                answer,
                [(b["total_successes"], b["total_failures"]) for b in breakers],
                [receipt.outcome for receipt in receipts],
                _query(
                    tmp_path / "home" / "execution_ledger.db",
                    "SELECT status, failure_reason FROM execution_plans ORDER BY rowid",
                )[-1],
                _query(tmp_path / "guard.db", RESERVATIONS)[-1],
            )
        )
    whole, early_one = seen
    assert early_one == whole
    assert whole[0][0] == status
    assert whole[0][1] == (3 if status in (429, 503) else 1)
    assert whole[0][2] == REFUSAL
    assert whole[2] == ["error"]


@pytest.mark.parametrize("last_stream", [0, 1])
def test_an_early_answer_before_the_end_of_the_connection(proxy, provider, last_stream):
    def early(connection, number):
        connection.answer(number, 413, REFUSAL)
        connection.http.close_connection(last_stream_id=last_stream)
        connection.flush()
        connection.peer.shutdown(socket.SHUT_WR)

    provider.early = early
    assert proxy.turn() == (413, 1, REFUSAL)


def test_a_cut_connection_gets_no_other_request(provider):
    """Also for requests without a session, which share one client."""
    pool = ConnectionPool(PoolConfig())
    pool._make_client = _http2_client
    try:
        for early in (refuses(413, False), refuses(413, True)):
            provider.sends.clear()
            provider.early = None
            assert pool.request("POST", provider.url, content=b"{}").status_code == 200
            provider.early = once(early)
            assert pool.request("POST", provider.url, content=b"x" * 99_999).status_code == 413
            assert pool.request("POST", provider.url, content=b"{}").status_code == 200
            (first, _), (cut, _), (after, _) = provider.sends
            assert first == cut != after
    finally:
        pool.close()


@pytest.mark.parametrize("streams", [2, 100])
@pytest.mark.parametrize("reset", [False, True])
def test_a_cut_upload_does_not_disturb_other_streams(provider, reset, streams):
    """With two streams at a time, the third request waits for the place of the cut one."""
    provider.streams = streams
    provider.spared = {1}
    waiting = threading.Event()
    connections = {}
    parts = [b"%05d" % number for number in range(400)]
    results = {}

    def complete(connection, number, body):
        connections[body] = connection
        if body == b"long":
            connection.answer(number, 200, b"start", end=False)
        else:
            connection.answer(number, 200, body)

    def early(connection, number):
        connections["cut"] = connection
        waiting.set()

    provider.complete, provider.early = complete, early
    with _http2_client() as client:

        def send(name: str, body: bytes) -> threading.Thread:
            def run() -> None:
                try:
                    answer = client.post(provider.url, content=body)
                    results[name] = answer.status_code, answer.content
                except Exception as error:
                    results[name] = error

            thread = threading.Thread(target=run, daemon=True)
            thread.start()
            return thread

        with client.stream("POST", provider.url, content=b"long") as long:
            received = long.iter_raw()
            assert next(received) == b"start"
            cut = send("cut", b"x" * 99_999)
            assert waiting.wait(10)
            third = send("third", b"third") if streams == 2 else None
            if third is not None:
                (used,) = client._transport._pool.connections
                _wait_for(lambda: used._connection._request_count == 3)
            connection = connections["cut"]
            with connection.lock:
                refuses(413, reset)(connection, 3)
                connection.flush()
            cut.join(10)
            assert results["cut"] == (413, REFUSAL)
            third = third or send("third", b"third")
            third.join(10)
            assert results["third"] == (200, b"third")
            for part in parts:
                with connection.lock:
                    connection.http.send_data(1, part)
                    connection.flush()
            with connection.lock:
                connection.http.end_stream(1)
                connection.flush()
            assert b"".join(received) == b"".join(parts)
        # The third request got a new connection, and the old one closes at its end.
        assert provider.sends == [(1, 1), (1, 3), (2, 1)]
        _wait_for(lambda: provider.closed == [1])


@pytest.mark.parametrize(
    ("size", "answers_early"),
    [
        (0, False),
        (1, False),
        (WINDOW, False),
        (WINDOW + 1, False),
        (1_000_000, False),
        (WINDOW + 1, True),
        (1_000_000, True),
    ],
)
def test_an_upload_that_is_not_refused_is_complete(provider, size, answers_early):
    """Also when a success arrives before the end, and the provider still reads."""
    body = (bytes(range(256)) * (size // 256 + 1))[:size]

    def early(connection, number):
        provider.spared.add(number)
        connection.answer(number, 200, b"{}")
        connection.http.increment_flow_control_window(2**24, stream_id=number)

    def complete(connection, number, got):
        provider.received.append(hashlib.sha256(got).hexdigest())
        if not answers_early:
            connection.answer(number, 200, b"{}")

    provider.early, provider.complete = early if answers_early else None, complete
    with _http2_client() as client:
        for _ in range(2):
            assert client.post(provider.url, content=body).status_code == 200
    _wait_for(lambda: len(provider.received) == 2)
    assert provider.received == [hashlib.sha256(body).hexdigest()] * 2
    assert provider.sends == [(1, 1), (1, 3)]


def _copy(**changed) -> type:
    """The class of ``httpcore`` as it was before, with some changes."""
    methods = {**vars(httpcore.HTTP2Connection), **ORIGINAL, **changed}
    dropped = {"__dict__", "__weakref__"}
    kept = {name: value for name, value in methods.items() if name not in dropped and value}
    return type("HTTP2Connection", httpcore.HTTP2Connection.__bases__, kept)


def _original(name: str):
    """The method of ``httpcore`` from its source, without the replacement."""
    from httpcore._sync import http2

    scope = dict(vars(http2))
    exec(compile(inspect.getsource(http2), http2.__file__, "exec"), scope)
    return vars(scope["HTTP2Connection"])[name]


ORIGINAL = {name: _original(name) for name in _early_answer._REPLACED}


def _other_arguments(self, request):
    self._send_stream_data(request, 1, b"")
    self._send_end_stream(request, 1)


def _other_form(self, request, stream_id):
    return self._h2_state.flow(stream_id)


@pytest.mark.parametrize(
    "connection",
    [
        None,
        type("HTTP2Connection", (), {}),
        _copy(_wait_for_outgoing_flow=None),
        _copy(_send_request_body=None),
        _copy(_send_request_body=_other_arguments),
        _copy(_wait_for_outgoing_flow=_other_form),
        _copy(_wait_for_outgoing_flow=len),
        _copy(_response_closed=_other_form),
    ],
)
def test_an_unknown_httpcore_stays_as_it_is(connection, caplog):
    before = dict(vars(connection)) if connection else {}
    with caplog.at_level(logging.INFO):
        assert _early_answer.install(connection) is False
    assert (dict(vars(connection)) if connection else {}) == before
    assert len(caplog.records) == 1


def test_the_installed_httpcore_is_known(caplog):
    connection = _copy()
    assert _early_answer.install(connection)
    for name, method in ORIGINAL.items():
        assert vars(connection)[name] is not method
        assert getattr(httpcore.HTTP2Connection, name).__module__ == _early_answer.__name__
    assert caplog.records == []


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("early", [resets(ErrorCodes.REFUSED_STREAM), refuses(503, True)])
def test_without_the_replacement_a_refusal_ends_at_the_read_limit(
    proxy, provider, monkeypatch, early, stream
):
    for name, method in ORIGINAL.items():
        monkeypatch.setattr(httpcore.HTTP2Connection, name, method)
    proxy._connection_pool._make_client = lambda: _http2_client(0.5)
    provider.early = early
    status, sends, body = proxy.turn(stream)
    assert (status, sends) == (502, 1)
    assert b"did not answer in time" in body
