# SPDX-License-Identifier: Apache-2.0
"""Each request that goes to a provider ends with one record, and the client gets an end.

The provider is a plain socket on loopback, so the errors are those of the real HTTP client.
"""

from __future__ import annotations

import gzip
import json
import os
import selectors
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, config, inflight_registry, monitor, server

pytestmark = pytest.mark.needs_proxy

ROUTES = {
    "/v1/messages": {"x-api-key": "synthetic"},
    "/v1/chat/completions": {"Authorization": "Bearer sk-synthetic"},
    # With another kind of token, this path goes to the ChatGPT backend.
    "/v1/responses": {"Authorization": "Bearer sk-synthetic"},
}
EVENT = (
    b"event: message_start\n"
    b'data: {"type":"message_start","message":{"usage":{"input_tokens":5,"output_tokens":1}}}\n\n'
)


def _chunk(data: bytes) -> bytes:
    return b"%x\r\n%s\r\n" % (len(data), data)


def _reset(connection: socket.socket) -> None:
    layout = "hh" if sys.platform == "win32" else "ii"
    connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(layout, 1, 0))
    connection.close()


class _Provider:
    """Reads each request completely, and then misbehaves as ``mode`` says."""

    def __init__(self, listens: bool = True) -> None:
        # Without ``listen``, the port is taken and refuses each connection.
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.mode = ""
        self.sends = 0
        self.answer, self.encoding = b"{}", ""
        self.asked, self.proceed, self.cut_off = (threading.Event() for _ in range(3))
        self.closing = False
        self.accepting = threading.Thread(target=self._accept, daemon=True)
        if listens:
            self.listener.listen()
            self.accepting.start()

    def _accept(self) -> None:
        while True:
            connection, _ = self.listener.accept()
            if self.closing:
                connection.close()
                return
            threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection: socket.socket) -> None:
        with connection, connection.makefile("rb") as received:
            length = 0
            while (line := received.readline()) not in (b"\r\n", b""):
                name, _, value = line.partition(b":")
                if name.lower() == b"content-length":
                    length = int(value)
            stream = json.loads(received.read(length)).get("stream")
            self.sends += 1
            self.asked.set()
            kind = b"text/event-stream" if stream else b"application/json"
            head = b"HTTP/1.1 200 OK\r\nContent-Type: %s\r\nTransfer-Encoding: chunked\r\n\r\n"
            if self.encoding:
                kind += b"\r\nContent-Encoding: " + self.encoding.encode()
            head, part = head % kind, EVENT if stream else b'{"id": "m", "typ'
            try:
                if self.mode == "silent":
                    self.proceed.wait(30)
                elif self.mode == "headers":
                    connection.sendall(head)
                elif self.mode == "middle":
                    connection.sendall(head + _chunk(part))
                elif self.mode == "bad chunk":
                    connection.sendall(head + _chunk(part) + b"ZZ\r\nnot a chunk\r\n")
                elif self.mode == "whole":
                    self.proceed.wait(30)
                    connection.sendall(
                        head + _chunk(EVENT if stream else self.answer) + b"0\r\n\r\n"
                    )
                elif self.mode == "endless":
                    connection.sendall(head)
                    while not self.proceed.wait(0.02):
                        connection.sendall(_chunk(part))
            except OSError:
                self.cut_off.set()

    def close(self) -> None:
        self.proceed.set()
        if self.accepting.is_alive():
            # Closing a socket does not end an ``accept`` of another thread on each system.
            self.closing = True
            socket.create_connection(self.listener.getsockname(), timeout=5).close()
            self.accepting.join(5)
            assert not self.accepting.is_alive()
        self.listener.close()


@pytest.fixture
def provider(request):
    provider = _Provider(listens=getattr(request, "param", True))
    yield provider
    provider.close()


def _allow_loopback_only(patch=setattr) -> list[object]:
    """Refuse each other address before the lookup or the connection. Returns the refused ones."""
    refused: list[object] = []

    def guard(owner, name, host_of):
        real = getattr(owner, name)

        def call(*args, **kwargs):
            host = host_of(args)
            if host not in ("127.0.0.1", b"127.0.0.1", "::1", "localhost"):
                refused.append(host)
                raise OSError("this test allows loopback only")
            return real(*args, **kwargs)

        patch(owner, name, call)

    guard(socket.socket, "connect", lambda args: args[1][0])
    guard(socket.socket, "connect_ex", lambda args: args[1][0])
    guard(socket, "getaddrinfo", lambda args: args[0])
    return refused


@pytest.fixture
def loopback_only(monkeypatch):
    """No request of these tests can leave this computer, whatever its route is."""
    refused = _allow_loopback_only(monkeypatch.setattr)
    yield
    assert refused == []


PROXY_VARIABLES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


def _settings(tmp_path: Path, provider: _Provider) -> dict[str, str]:
    guard = {
        "enabled": True,
        "reservations_enabled": True,
        "audit_db_path": str(tmp_path / "guard.db"),
    }
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": guard}))
    return {
        # Also turns off the proxy in the settings of Windows and macOS.
        "NO_PROXY": "*",
        "TOKENPAK_HOME": str(tmp_path / "home"),
        "TOKENPAK_COMPANION_JOURNAL_DIR": str(tmp_path / "journal"),
        "TOKENPAK_CONFIG": str(tmp_path / "config.json"),
        "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
        "TOKENPAK_POOL_READ_TIMEOUT": "1",
        "TOKENPAK_UPSTREAM_RECOVERY_DIR": str(tmp_path / "recovery"),
        "TOKENPAK_UPSTREAM_RETRIES": "3",
        "TOKENPAK_UPSTREAM_RETRY_BASE_WAIT": "0",
        **{
            f"TOKENPAK_UPSTREAM_{name}": provider.url
            for name in ("ANTHROPIC", "OPENAI", "OPENAI_CHAT", "OPENAI_RESPONSES", "OPENAI_CODEX")
        },
    }


@pytest.fixture
def proxy(tmp_path, monkeypatch, provider, loopback_only, forwarding_proxy):
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    for name, value in _settings(tmp_path, provider).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=3)
    running = forwarding_proxy()
    running.log_lines, running.traces, running.clients = [], [], []
    setup = server._ProxyHandler.setup
    monkeypatch.setattr(
        server._ProxyHandler,
        "setup",
        lambda handler: running.clients.append(handler.request) or setup(handler),
    )
    monkeypatch.setattr(server, "log_request", lambda **line: running.log_lines.append(line))
    store = running.trace_storage.store
    monkeypatch.setattr(
        running.trace_storage, "store", lambda trace: running.traces.append(trace) or store(trace)
    )
    running.start(blocking=False)
    yield running
    provider.close()
    running.stop()
    monitor._stop_db_write_queue(timeout=3)
    with monitor._DB_LOCK:
        if monitor._DB_CONNECTION is not None:
            monitor._DB_CONNECTION.close()
        monitor._DB_CONNECTION = monitor._DB_CONNECTION_PATH = None


def _ask(port: int, path: str, stream: bool, **headers: str) -> socket.socket:
    body = {"model": "claude-sonnet-4-5" if path == "/v1/messages" else "gpt-4o", "stream": stream}
    if path == "/v1/responses":
        body.update(input="hello", max_output_tokens=9)
    else:
        body.update(messages=[{"role": "user", "content": "hello"}], max_tokens=9)
    raw = json.dumps(body).encode()
    headers = {
        "Host": f"127.0.0.1:{port}",
        "Content-Type": "application/json",
        "X-Claude-Code-Session-Id": "synthetic-session",
        "Content-Length": str(len(raw)),
        **ROUTES[path],
        **headers,
    }
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    client = socket.create_connection(("127.0.0.1", port), timeout=20)
    client.sendall(f"POST {path} HTTP/1.1\r\n{head}\r\n".encode() + raw)
    return client


def _read_all(client: socket.socket) -> tuple[int, bytes]:
    with client:
        answer = b"".join(iter(lambda: client.recv(65536), b""))
    head, _, body = answer.partition(b"\r\n\r\n")
    return int(head.split()[1]), body


def _query(path: Path, statement: str) -> list[tuple]:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(statement).fetchall()


def _plans(tmp_path: Path) -> list[tuple]:
    statement = "SELECT status, failure_reason FROM execution_plans"
    return _query(tmp_path / "home" / "execution_ledger.db", statement)


def _records(proxy, tmp_path: Path) -> dict[str, object]:
    """What is left of the only request, after its handler has ended."""
    assert proxy.shutdown.wait_for_drain(timeout=10)
    assert proxy.monitor.flush(timeout=5)
    assert inflight_registry.snapshot() == []
    (line,), (trace,) = proxy.log_lines, proxy.traces
    return {
        "plans": _plans(tmp_path),
        "holds": _query(tmp_path / "guard.db", "SELECT status FROM budget_reservations"),
        "usage rows": _query(tmp_path / "monitor.db", "SELECT status_code FROM requests"),
        "log": line["response_status"],
        "trace": trace.status,
    }


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize("mode", ["no answer", "silent", "headers", "middle", "bad chunk"])
def test_a_lost_answer_has_one_record_and_one_end(proxy, provider, tmp_path, mode, path, stream):
    provider.mode = mode
    status, body = _read_all(_ask(proxy.port, path, stream))
    if stream and mode in ("headers", "middle", "bad chunk"):
        # The status is out. The last event of the stream is the error.
        assert status == 200
        assert body.startswith(EVENT) == (mode != "headers")
        assert body.count(b"event: error") == 1 and body.endswith(b"\n\n")
        name, data = body.strip().rsplit(b"\n\n", 1)[-1].split(b"\n")
        assert name == b"event: error"
        error = json.loads(data.removeprefix(b"data: "))["error"]
    else:
        assert status == 502
        error = json.loads(body)["error"]
    assert "did not send it again" in error["message"] or "not replayed" in error["message"]
    assert provider.sends == 1
    assert _records(proxy, tmp_path) == {
        "plans": [("failed", "upstream_outcome_unknown")],
        "holds": [("active",)],
        "usage rows": [],
        "log": 502,
        "trace": "error",
    }


@pytest.mark.parametrize("provider", [False], indirect=True, ids=["not-listening"])
@pytest.mark.parametrize("stream", [False, True])
def test_a_refused_connection_has_one_record_and_no_hold(
    provider, proxy, tmp_path, monkeypatch, stream
):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    status, body = _read_all(_ask(proxy.port, "/v1/messages", stream))
    assert status == 502
    assert "charged" not in json.loads(body)["error"]["message"]
    records = _records(proxy, tmp_path)
    assert [plan[0] for plan in records["plans"]] == ["failed"]
    assert (records["holds"], records["usage rows"]) == ([("released",)], [])
    assert (records["log"], records["trace"]) == (502, "error")


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ROUTES)
def test_a_client_that_leaves_before_the_answer_leaves_one_record(
    proxy, provider, tmp_path, path, stream
):
    provider.mode = "whole"
    client = _ask(proxy.port, path, stream)
    assert provider.asked.wait(10)
    _reset(client)
    # The proxy read the whole request, so only the end of the connection is left to read.
    (connection,) = proxy.clients
    # select.select() refuses a file number above 1023, which a long test run can reach.
    with selectors.DefaultSelector() as selector:
        selector.register(connection, selectors.EVENT_READ)
        assert selector.select(10), "the proxy did not learn of the reset"
    provider.proceed.set()
    records = _records(proxy, tmp_path)
    assert provider.sends == 1
    assert [plan[0] for plan in records["plans"]] == ["failed"]
    assert records["holds"] == [("active",)]
    assert (records["log"], records["trace"]) == (0, "error")


USAGE = {
    "/v1/messages": {
        "input_tokens": 50,
        "output_tokens": 7,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    },
    "/v1/chat/completions": {
        "prompt_tokens": 50,
        "completion_tokens": 7,
        "total_tokens": 57,
        "prompt_tokens_details": {"cached_tokens": 0},
    },
    "/v1/responses": {
        "input_tokens": 50,
        "output_tokens": 7,
        "total_tokens": 57,
        "input_tokens_details": {"cached_tokens": 0},
    },
}
COST_ROW = "SELECT status_code, input_tokens, output_tokens, estimated_cost FROM requests"
HOLD = "SELECT status, actual_cost_usd, actual_tokens FROM budget_reservations"


def _leave_before_the_answer(proxy, provider, path: str) -> None:
    provider.mode = "whole"
    client = _ask(proxy.port, path, False)
    assert provider.asked.wait(10)
    _reset(client)
    with selectors.DefaultSelector() as selector:
        selector.register(proxy.clients[-1], selectors.EVENT_READ)
        assert selector.select(10), "the proxy did not learn of the reset"
    provider.proceed.set()


def _breaker_counts() -> tuple[int, int]:
    states = circuit_breaker.get_circuit_breaker_registry().all_statuses().values()
    return tuple(sum(s[f"total_{kind}"] for s in states) for kind in ("failures", "successes"))


@pytest.mark.parametrize("encoding", ["", "gzip"])
@pytest.mark.parametrize("path", ROUTES)
def test_a_finished_answer_costs_the_same_without_its_client(
    proxy, provider, tmp_path, path, encoding
):
    answer = json.dumps({"id": "m", "usage": USAGE[path]}).encode()
    provider.answer = gzip.compress(answer) if encoding else answer
    provider.encoding = encoding
    _leave_before_the_answer(proxy, provider, path)
    assert _records(proxy, tmp_path) == {
        "plans": [("completed", "")],
        "holds": [("settled",)],
        "usage rows": [(200,)],
        "log": 0,
        "trace": "complete",
    }
    assert proxy.log_lines[0]["extra"]["outcome"] == "client_disconnect"
    assert "accounting_error" not in proxy.log_lines[0]["extra"]
    assert _breaker_counts() == (0, 0)
    assert (proxy.session["requests"], proxy.session["errors"]) == (1, 0)

    # A client that stays gets the same row and the same settlement.
    assert _read_all(_ask(proxy.port, path, False))[0] == 200
    assert proxy.shutdown.wait_for_drain(timeout=10) and proxy.monitor.flush(timeout=5)
    left, stayed = _query(tmp_path / "monitor.db", COST_ROW)
    assert left == stayed and left[2] == 7 and left[3] > 0
    left, stayed = _query(tmp_path / "guard.db", HOLD)
    assert left == stayed and left[0] == "settled"
    assert provider.sends == proxy.session["requests"] == 2


@pytest.mark.parametrize(
    "usage",
    [
        None,
        {},
        [],
        "50",
        {"input_tokens": 50},
        {"output_tokens": 7},
        {"input_tokens": None, "output_tokens": 7},
        {"input_tokens": 50, "output_tokens": -7},
        {"input_tokens": 50, "output_tokens": 7.5},
        {"input_tokens": 50, "output_tokens": True},
        {"input_tokens": float("nan"), "output_tokens": float("inf")},
    ],
    ids=str,
)
def test_a_finished_answer_without_its_counts_keeps_the_hold(proxy, provider, tmp_path, usage):
    provider.answer = json.dumps({"id": "m", "usage": usage}).encode()
    _leave_before_the_answer(proxy, provider, "/v1/messages")
    records = _records(proxy, tmp_path)
    assert (records["holds"], records["usage rows"]) == ([("active",)], [])
    assert (records["log"], records["trace"]) == (0, "error")
    assert provider.sends == 1 and _breaker_counts() == (0, 0)


def test_counts_that_no_price_can_use_are_no_failure_of_the_provider(proxy, provider, tmp_path):
    usage = {**USAGE["/v1/messages"], "output_tokens": 10**400}
    provider.answer = json.dumps({"id": "m", "usage": usage}).encode()
    _leave_before_the_answer(proxy, provider, "/v1/messages")
    records = _records(proxy, tmp_path)
    assert (records["holds"], records["usage rows"], records["log"]) == ([("active",)], [], 0)
    assert _breaker_counts() == (0, 0) and proxy.session["errors"] == 0


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionAbortedError, TimeoutError, OSError])
@pytest.mark.parametrize("point", ["headers", "body"])
def test_a_write_that_fails_halfway_records_the_cost_once(
    proxy, provider, tmp_path, monkeypatch, point, error
):
    provider.mode = "whole"
    provider.proceed.set()
    provider.answer = json.dumps({"id": "m", "usage": USAGE["/v1/messages"]}).encode()
    writes = []
    setup = server._ProxyHandler.setup

    class Half:
        """Sends a half of the headers or of the body, and then fails."""

        def __init__(self, target):
            self.target = target

        def write(self, data):
            writes.append(bytes(data))
            if len(writes) == (1 if point == "headers" else 2):
                self.target.write(data[: len(data) // 2])
                raise error("synthetic")
            return self.target.write(data)

        def __getattr__(self, name):
            return getattr(self.target, name)

    def half_setup(handler):
        setup(handler)
        handler.wfile = Half(handler.wfile)

    monkeypatch.setattr(server._ProxyHandler, "setup", half_setup)
    with _ask(proxy.port, "/v1/messages", False) as client:
        received = b"".join(iter(lambda: client.recv(65536), b""))
    assert provider.answer not in received
    # Nothing follows the half that was written.
    assert len(writes) == (1 if point == "headers" else 2)
    assert _records(proxy, tmp_path) == {
        "plans": [("completed", "")],
        "holds": [("settled",)],
        "usage rows": [(200,)],
        "log": 0,
        "trace": "complete",
    }
    assert proxy.log_lines[0]["extra"]["disconnect_type"] == error.__name__
    assert provider.sends == 1 and _breaker_counts() == (0, 0)


def test_a_client_that_leaves_while_the_proxy_stops_is_counted(proxy, provider, tmp_path):
    provider.mode = "whole"
    provider.answer = json.dumps({"id": "m", "usage": USAGE["/v1/messages"]}).encode()
    client = _ask(proxy.port, "/v1/messages", False)
    assert provider.asked.wait(10)
    stopping = threading.Thread(target=proxy.stop, daemon=True)
    stopping.start()
    deadline = time.monotonic() + 10
    while not proxy.shutdown.is_shutting_down and time.monotonic() < deadline:
        time.sleep(0.01)
    assert proxy.shutdown.is_shutting_down
    _reset(client)
    provider.proceed.set()
    stopping.join(20)
    assert not stopping.is_alive()
    # The stop itself wrote the row.
    assert _query(tmp_path / "monitor.db", "SELECT status_code FROM requests") == [(200,)]
    holds = _query(tmp_path / "guard.db", "SELECT status FROM budget_reservations")
    assert holds == [("settled",)] and provider.sends == 1


@pytest.mark.parametrize("path", ROUTES)
def test_a_client_that_leaves_a_stream_ends_it_with_one_record(proxy, provider, tmp_path, path):
    provider.mode = "endless"
    client = _ask(proxy.port, path, True)
    received = b""
    while EVENT not in received:
        piece = client.recv(4096)
        assert piece, received
        received += piece
    _reset(client)
    assert provider.cut_off.wait(10)
    assert provider.sends == 1
    assert _records(proxy, tmp_path) == {
        "plans": [("completed", "")],
        "holds": [("settled",)],
        "usage rows": [(200,)],
        "log": 200,
        "trace": "complete",
    }


OUTSIDE = "192.0.2.1"  # Reserved for documentation (RFC 5737).


def _proxy_process(monitor_db: str) -> None:
    """The child process: a proxy that stops after a line on stdin."""
    refused = _allow_loopback_only()
    config.MONITOR_DB = monitor_db
    proxy = server.ProxyServer(host="127.0.0.1", port=0, shutdown_timeout=0.5)
    # The client of the proxy itself cannot reach another address.
    try:
        proxy._connection_pool.request("GET", f"http://{OUTSIDE}/")
    except httpx.ConnectError:
        print("refused", *refused, flush=True)
    refused.clear()
    proxy.start(blocking=False)
    print("port", proxy.port, flush=True)
    sys.stdin.readline()
    proxy.stop()
    sys.exit(f"refused: {refused}" if refused else 0)


def _start_process(tmp_path: Path, provider: _Provider) -> tuple[subprocess.Popen, int]:
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith("TOKENPAK_") and name.upper() not in PROXY_VARIABLES
    }
    env.update(_settings(tmp_path, provider), TOKENPAK_POOL_READ_TIMEOUT="60")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    program = f"import sys; from {__name__} import _proxy_process; _proxy_process(sys.argv[1])"
    with (tmp_path / "stderr.log").open("ab") as errors:
        process = subprocess.Popen(
            [sys.executable, "-c", program, str(tmp_path / "monitor.db")],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
        )
    lines = []
    for line in process.stdout:
        lines.append(line.strip())
        if line.startswith("port "):
            # Read the rest, so that the process never waits for the pipe.
            threading.Thread(target=process.stdout.read, daemon=True).start()
            if f"refused {OUTSIDE}" in lines:
                return process, int(line.split()[1])
            break
    process.kill()
    process.wait(10)
    raise AssertionError((lines, (tmp_path / "stderr.log").read_text()))


def _ask_to_stop(process: subprocess.Popen) -> None:
    process.stdin.write("\n")
    process.stdin.flush()


def _kill(process: subprocess.Popen) -> None:
    """Leave no process behind, also after a failed test."""
    process.kill()
    process.wait(10)
    process.stdin.close()


@pytest.mark.timeout(90)
@pytest.mark.parametrize("stream", [False, True])
def test_a_stop_during_a_request_ends_it_and_the_next_start_records_it(
    tmp_path, provider, monkeypatch, stream
):
    # The proxy of the computer that runs the test is not used.
    monkeypatch.setenv("HTTP_PROXY", f"http://{OUTSIDE}:9")
    provider.mode = "silent"
    plan = {"X-TIP-Plan-ID": "synthetic-plan"}
    process, port = _start_process(tmp_path, provider)
    try:
        client = _ask(port, "/v1/messages", stream, **plan)
        assert provider.asked.wait(20)
        _ask_to_stop(process)
        with client:
            try:
                assert client.recv(1) == b""
            except ConnectionError:
                pass  # The end of the process resets the connection.
        assert process.wait(20) == 0, (tmp_path / "stderr.log").read_text()
    finally:
        _kill(process)
    assert _plans(tmp_path) == [("in_flight", "")]

    process, port = _start_process(tmp_path, provider)
    try:
        assert _plans(tmp_path) == [("failed", "proxy_restart_detected")]
        status, body = _read_all(_ask(port, "/v1/messages", stream, **plan))
        assert (status, provider.sends) == (502, 1)
        assert json.loads(body)["error"]["type"] == "proxy_restart_detected"
        _ask_to_stop(process)
        assert process.wait(20) == 0, (tmp_path / "stderr.log").read_text()
    finally:
        _kill(process)
    holds = _query(tmp_path / "guard.db", "SELECT status FROM budget_reservations")
    assert holds == [("active",)]
