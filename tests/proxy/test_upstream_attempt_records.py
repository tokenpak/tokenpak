# SPDX-License-Identifier: Apache-2.0
"""Each request that goes to a provider ends with one record, and the client gets an end.

The provider is a plain socket on loopback, so the errors are those of the real HTTP client.
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import struct
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.proxy import circuit_breaker, inflight_registry, monitor, server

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

    def __init__(self) -> None:
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.listener.getsockname()[1]}"
        self.mode = ""
        self.sends = 0
        self.asked, self.proceed, self.cut_off = (threading.Event() for _ in range(3))
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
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
                    connection.sendall(head + _chunk(EVENT if stream else b"{}") + b"0\r\n\r\n")
                elif self.mode == "endless":
                    connection.sendall(head)
                    while not self.proceed.wait(0.02):
                        connection.sendall(_chunk(part))
            except OSError:
                self.cut_off.set()

    def close(self) -> None:
        self.proceed.set()
        self.listener.close()


@pytest.fixture
def provider():
    provider = _Provider()
    yield provider
    provider.close()


@pytest.fixture
def loopback_only(monkeypatch):
    """No request of these tests can leave this computer, whatever its route is."""
    refused: list[object] = []

    def guard(name, host_of):
        real = getattr(socket if name == "getaddrinfo" else socket.socket, name)

        def call(*args, **kwargs):
            host = host_of(args)
            if host not in ("127.0.0.1", b"127.0.0.1", "::1", "localhost"):
                refused.append(host)
                raise OSError("this test allows loopback only")
            return real(*args, **kwargs)

        monkeypatch.setattr(socket if name == "getaddrinfo" else socket.socket, name, call)

    guard("connect", lambda args: args[1][0])
    guard("connect_ex", lambda args: args[1][0])
    guard("getaddrinfo", lambda args: args[0])
    yield
    assert refused == []


def _settings(tmp_path: Path, provider: _Provider) -> dict[str, str]:
    guard = {
        "enabled": True,
        "reservations_enabled": True,
        "audit_db_path": str(tmp_path / "guard.db"),
    }
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": guard}))
    return {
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
    for name, value in _settings(tmp_path, provider).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    assert monitor._stop_db_write_queue(timeout=3)
    running = forwarding_proxy()
    running.log_lines, running.traces = [], []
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


@pytest.mark.parametrize("stream", [False, True])
def test_a_refused_connection_has_one_record_and_no_hold(
    proxy, provider, tmp_path, monkeypatch, stream
):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "1")
    provider.listener.close()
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
    time.sleep(0.2)
    provider.proceed.set()
    records = _records(proxy, tmp_path)
    assert provider.sends == 1
    assert [plan[0] for plan in records["plans"]] == ["failed"]
    assert records["holds"] == [("active",)]
    assert (records["log"], records["trace"]) == (0, "error")


@pytest.mark.parametrize("path", ROUTES)
def test_a_client_that_leaves_a_stream_ends_it_with_one_record(proxy, provider, tmp_path, path):
    provider.mode = "endless"
    client = _ask(proxy.port, path, True)
    received = b""
    while EVENT not in received:
        received += client.recv(4096)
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


_PROXY_PROCESS = """
import sys
from tokenpak.proxy import config
config.MONITOR_DB = sys.argv[1]
from tokenpak.proxy.server import ProxyServer
proxy = ProxyServer(host="127.0.0.1", port=0, shutdown_timeout=0.5)
proxy.start(blocking=False)
print("port", proxy.port, flush=True)
sys.stdin.readline()
proxy.stop()
"""


def _start_process(tmp_path: Path, provider: _Provider) -> tuple[subprocess.Popen, int]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    env.update(_settings(tmp_path, provider), TOKENPAK_POOL_READ_TIMEOUT="60")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    with (tmp_path / "stderr.log").open("ab") as errors:
        process = subprocess.Popen(
            [sys.executable, "-c", _PROXY_PROCESS, str(tmp_path / "monitor.db")],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errors,
            text=True,
        )
    for line in process.stdout:
        if line.startswith("port "):
            # Read the rest, so that the process never waits for the pipe.
            threading.Thread(target=process.stdout.read, daemon=True).start()
            return process, int(line.split()[1])
    process.kill()
    raise AssertionError((tmp_path / "stderr.log").read_text())


@pytest.mark.timeout(90)
@pytest.mark.parametrize("stream", [False, True])
def test_a_stop_during_a_request_ends_it_and_the_next_start_records_it(tmp_path, provider, stream):
    provider.mode = "silent"
    plan = {"X-TIP-Plan-ID": "synthetic-plan"}
    process, port = _start_process(tmp_path, provider)
    try:
        client = _ask(port, "/v1/messages", stream, **plan)
        assert provider.asked.wait(20)
        process.stdin.write("\n")
        process.stdin.flush()
        with client:
            try:
                assert client.recv(1) == b""
            except ConnectionError:
                pass  # The end of the process resets the connection.
        process.wait(20)
    finally:
        process.kill()
        process.wait(10)
    assert _plans(tmp_path) == [("in_flight", "")]

    process, port = _start_process(tmp_path, provider)
    try:
        assert _plans(tmp_path) == [("failed", "proxy_restart_detected")]
        status, body = _read_all(_ask(port, "/v1/messages", stream, **plan))
        assert (status, provider.sends) == (502, 1)
        assert json.loads(body)["error"]["type"] == "proxy_restart_detected"
    finally:
        process.kill()
        process.wait(10)
    holds = _query(tmp_path / "guard.db", "SELECT status FROM budget_reservations")
    assert holds == [("active",)]
