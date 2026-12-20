# SPDX-License-Identifier: Apache-2.0
"""A client that stops in the middle of its request does not hold the proxy."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
import time
from contextlib import closing

import httpx
import pytest

from tokenpak.core import config_loader
from tokenpak.proxy import circuit_breaker, request_body
from tokenpak.proxy.request_body import ClientReader, ClientStalled, read_timeout

LIMIT = 0.4
URL = "https://api.anthropic.com/v1/messages"
MESSAGE = {
    "model": "claude-opus-5-5",
    "max_tokens": 5,
    "messages": [{"role": "user", "content": "hi"}],
}
BODY = json.dumps(MESSAGE).encode()


@pytest.fixture
def proxy(recording_proxy, monkeypatch):
    monkeypatch.setenv(request_body.READ_TIMEOUT_ENV, str(LIMIT))
    return recording_proxy


def connect(proxy, data: bytes = b"") -> socket.socket:
    client = socket.create_connection(("127.0.0.1", proxy.port), timeout=15)
    client.sendall(data)
    return client


def head(
    target: str = URL, method: str = "POST", length: object = len(BODY), more: str = ""
) -> bytes:
    size = f"Content-Length: {length}\r\n" if length is not None else ""
    return (
        f"{method} {target} HTTP/1.1\r\nHost: 127.0.0.1\r\nx-api-key: k\r\n"
        f"Content-Type: application/json\r\n{size}{more}\r\n"
    ).encode()


def rest(client: socket.socket) -> bytes:
    """The answer, up to the end of the connection."""
    with closing(client):
        parts = []
        while part := client.recv(65_536):
            parts.append(part)
    return b"".join(parts)


def status(answer: bytes) -> int:
    return int(answer.split(b" ", 2)[1]) if answer else 0


def workers() -> set[threading.Thread]:
    return {t for t in threading.enumerate() if "_handle" in t.name or "process_request" in t.name}


def wait_until(check, seconds: float = 5) -> bool:
    end = time.perf_counter() + seconds
    while not (done := check()) and time.perf_counter() < end:
        time.sleep(0.01)
    return done


# ── A request that stops ─────────────────────────────────────────────────────

LOCAL = [
    "/v1/messages/count_tokens",
    "/v1/messages/session-economics",
    "/v1/messages/forecast",
    "/v1/messages/reroute",
    "/v1/export/csv",
    "/ingest",
    "/ingest/batch",
    "/tpk/v1/optimize",
    "/tpk/v1/tokens/estimate",
]


@pytest.mark.parametrize("target", [URL, "/v1/messages", "/v1/messages/batches", *LOCAL])
def test_a_body_that_stops(proxy, target):
    before, start = workers(), time.perf_counter()
    answer = rest(connect(proxy, head(target) + BODY[:20]))
    assert status(answer) == 408 and b'"request_timeout"' in answer
    assert request_body.READ_TIMEOUT_ENV.encode() in answer
    assert LIMIT * 0.8 < time.perf_counter() - start < 5
    assert wait_until(lambda: workers() <= before)
    assert proxy.received == []


@pytest.mark.parametrize("method", ["GET", "PUT", "PATCH", "DELETE"])
def test_the_other_verbs(proxy, method):
    target = "https://api.anthropic.com/v1/files/x"
    assert status(rest(connect(proxy, head(target, method) + b"{"))) == 408
    assert proxy.received == []


@pytest.mark.parametrize("part", [b"", b"5", b"5\r\n", b"5\r\nab", b"2\r\nab\r\n", b"0\r\n"])
def test_chunks_that_stop(proxy, part):
    start = head(length=None, more="Transfer-Encoding: chunked\r\n")
    assert status(rest(connect(proxy, start + part))) == 408
    assert proxy.received == []


def test_a_head_that_stops(proxy):
    assert status(rest(connect(proxy, head()[:-2]))) == 408
    assert status(rest(connect(proxy, b"GET /health HTTP/1.1\r\nHost: 127.0"))) == 408
    assert rest(connect(proxy, b"GET /hea")) == b""  # No verb yet, so no answer.
    assert proxy.received == []


def test_a_connection_without_a_request_ends_quietly(proxy):
    before = workers()
    assert rest(connect(proxy)) == b""
    assert wait_until(lambda: workers() <= before)


def test_a_client_that_goes_away_is_no_stall(proxy):
    client = connect(proxy, head() + BODY[:20])
    client.shutdown(socket.SHUT_WR)
    assert status(rest(client)) == 400
    assert proxy.received == []


def test_single_bytes_do_not_hold_the_connection(proxy):
    client = connect(proxy, head(length=10_000))
    start = time.perf_counter()
    with pytest.raises(OSError):
        while time.perf_counter() - start < 10:
            client.sendall(b" ")
            time.sleep(0.05)
    client.close()
    assert time.perf_counter() - start < 5


# ── A request that only takes long ───────────────────────────────────────────


class Line:
    """A connection with a clock of its own. One byte arrives every *gap* seconds."""

    def __init__(self, gap: float) -> None:
        self.now, self.gap, self.limit = 100.0, gap, None

    def gettimeout(self):
        return self.limit

    def settimeout(self, seconds):
        self.limit = seconds

    def recv_into(self, buffer) -> int:
        wait = min(self.gap, self.limit)
        self.now += wait
        if wait < self.gap:
            raise TimeoutError
        buffer[:1] = b" "
        return 1


@pytest.mark.parametrize(("gap", "ends"), [(0.004, True), (0.0011, True), (0.0009, False)])
def test_many_bytes_with_short_gaps_do_not_hold_the_connection(monkeypatch, gap, ends):
    """250 bytes in a second are too few, however short the gaps are."""
    line = Line(gap)
    monkeypatch.setattr(request_body.time, "perf_counter", lambda: line.now)
    reader = ClientReader(line, LIMIT)
    try:
        for _ in range(20_000):
            reader.readinto(bytearray(10))
    except ClientStalled:
        pass
    assert reader.stalled == ends and line.limit is None
    if ends:  # Each second uses up what its bytes do not give back.
        assert line.now - 100 == pytest.approx(LIMIT / (1 - 0.001 / gap), rel=0.05)


def test_a_slow_body_gets_through(proxy):
    """Longer than the limit, but the client does not stop."""
    body = BODY + b" " * 9_000
    client = connect(proxy, head(length=len(body)))
    start = time.perf_counter()
    for index in range(0, len(body), 600):
        client.sendall(body[index : index + 600])
        time.sleep(0.06)
    assert time.perf_counter() - start > 2 * LIMIT
    assert status(rest(client)) == 200
    assert [request.content for request in proxy.received] == [body]


def test_chunks_with_short_stops(proxy):
    client = connect(proxy, head(length=None, more="Transfer-Encoding: chunked\r\n"))
    time.sleep(LIMIT / 4)
    client.sendall(f"{len(BODY):x}\r\n".encode() + BODY[:9])
    time.sleep(LIMIT / 4)
    client.sendall(BODY[9:] + b"\r\n0\r\n\r\n")
    assert status(rest(client)) == 200
    assert [request.content for request in proxy.received] == [BODY]


def stream(pause: float, parts: int = 3):
    for index in range(parts):
        time.sleep(pause)
        yield b"event: ping\ndata: " + str(index).encode() + b"\n\n"


def test_a_slow_answer_is_not_cut(proxy):
    proxy.answer = lambda request: httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content=stream(1.5 * LIMIT)
    )
    body = json.dumps({**MESSAGE, "stream": True}).encode()
    answer = rest(connect(proxy, head(length=len(body)) + body))
    assert status(answer) == 200
    assert answer.count(b"event: ping") == 3


def test_a_client_that_reads_late_gets_the_whole_answer(proxy):
    """The time limit must not be on the socket while the proxy writes."""
    size = 30_000_000
    proxy.answer = lambda request: httpx.Response(
        200, headers={"content-type": "application/json"}, content=iter([b" " * size, b"{}"])
    )
    client = connect(proxy, head() + BODY)
    time.sleep(3 * LIMIT)
    answer = rest(client)
    assert status(answer) == 200
    assert len(answer.split(b"\r\n\r\n", 1)[1]) == size + 2


# ── What the proxy holds for the request ─────────────────────────────────────


def test_no_failure_of_the_provider(proxy):
    for _ in range(6):
        assert status(rest(connect(proxy, head() + BODY[:20]))) == 408
    breaker = circuit_breaker.get_circuit_breaker_registry()
    assert breaker.allow_request("anthropic")
    assert status(rest(connect(proxy, head() + BODY))) == 200


def test_the_records_of_the_spend_guard_are_closed(proxy, tmp_path, monkeypatch):
    db = tmp_path / "audit.db"
    guard = {"enabled": True, "reservations_enabled": True, "audit_db_path": str(db)}
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": guard}))
    monkeypatch.setattr(config_loader, "_config", None)
    for _ in range(2):
        assert status(rest(connect(proxy, head() + BODY[:20]))) == 408
    with closing(sqlite3.connect(db)) as conn:
        open_ones = "SELECT count(*), count(ended_at), sum(attempts) FROM budget_guard_coverage"
        assert conn.execute(open_ones).fetchone() == (2, 2, 0)
        assert conn.execute("SELECT count(*) FROM budget_reservations").fetchone() == (0,)
    assert status(rest(connect(proxy, head() + BODY))) == 200


def test_the_place_of_a_background_agent_is_free_again(proxy):
    tagged = head("/v1/messages", more="X-Tokenpak-Agent: helper\r\n")
    client = connect(proxy, tagged + BODY[:20])
    assert wait_until(lambda: proxy._agent_gate.snapshot()["in_flight"] == 1)
    assert status(rest(client)) == 408
    assert wait_until(lambda: proxy._agent_gate.snapshot()["in_flight"] == 0)


def test_a_stop_does_not_wait_for_ever(recording_proxy, monkeypatch):
    monkeypatch.setenv(request_body.READ_TIMEOUT_ENV, "1")
    client = connect(recording_proxy, head() + BODY[:20])
    assert wait_until(lambda: recording_proxy.shutdown.in_flight_count() == 1)
    start = time.perf_counter()
    recording_proxy.stop()
    assert time.perf_counter() - start < 10
    assert recording_proxy.shutdown.in_flight_count() == 0
    assert status(rest(client)) == 408


# ── The setting and the reader ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 30.0),
        ("5", 5.0),
        ("0.5", 0.5),
        ("0", None),
        ("-1", 30.0),
        ("", 30.0),
        ("abc", 30.0),
        ("nan", 30.0),
        ("inf", 30.0),
        ("1e300", 86_400.0),
        ("9" * 5_000, 30.0),
    ],
)
def test_the_setting(monkeypatch, value, expected):
    monkeypatch.delenv(request_body.READ_TIMEOUT_ENV, raising=False)
    if value is not None:
        monkeypatch.setenv(request_body.READ_TIMEOUT_ENV, value)
    assert read_timeout() == expected


def test_no_limit(recording_proxy, monkeypatch):
    monkeypatch.setenv(request_body.READ_TIMEOUT_ENV, "0")
    client = connect(recording_proxy, head() + BODY[:20])
    time.sleep(0.5)
    client.sendall(BODY[20:])
    assert status(rest(client)) == 200


@pytest.fixture
def pair():
    one, two = socket.socketpair()
    with one, two:
        yield one, two


def test_the_reader_leaves_the_socket_as_it_was(pair):
    one, two = pair
    reader = ClientReader(one, 0.05)
    for before in (None, 5.0):
        one.settimeout(before)
        two.sendall(b"x")
        assert reader.readinto(bytearray(9)) == 1
        assert one.gettimeout() == before
        with pytest.raises(ClientStalled):
            reader.readinto(bytearray(9))
        assert one.gettimeout() == before and reader.stalled


def test_a_shorter_limit_on_the_socket_stays(pair):
    one, _two = pair
    one.settimeout(0.05)
    start = time.perf_counter()
    with pytest.raises(ClientStalled):
        ClientReader(one, 30).readinto(bytearray(9))
    assert time.perf_counter() - start < 5


def test_without_time_left_only_waiting_data_counts(pair):
    ours, theirs = pair
    reader = ClientReader(ours, LIMIT)
    reader._left = -0.1
    theirs.sendall(b"abc")
    assert wait_until(lambda: ours.recv(3, socket.MSG_PEEK) == b"abc")
    assert reader.read(3) == b"abc" and not reader.stalled
    start = time.perf_counter()
    with pytest.raises(ClientStalled):
        reader.read(1)
    assert reader.stalled and time.perf_counter() - start < LIMIT / 2


def test_a_socket_that_does_not_wait(pair):
    one, two = pair
    one.setblocking(False)
    reader = ClientReader(one, 0.05)
    assert reader.readinto(bytearray(9)) is None and not reader.stalled
    two.sendall(b"abc")
    assert wait_until(lambda: reader.readinto(bytearray(9)) == 3)
    assert one.gettimeout() == 0
