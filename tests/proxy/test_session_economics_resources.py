"""Bound local ledger readers when status callers time out and retry."""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    "failure", [None, ValueError, TimeoutError, BrokenPipeError, ConnectionResetError]
)
def test_economics_slot_released_on_every_exit(failure):
    from tokenpak.proxy.server import _ProxyHandler

    slots = threading.BoundedSemaphore(1)
    connection, peer = socket.socketpair()
    connection.settimeout(7)

    def evaluate():
        assert connection.gettimeout() == 5
        assert not slots.acquire(False)
        if failure:
            raise failure("synthetic")

    handler = SimpleNamespace(
        _ps=SimpleNamespace(_session_economics_slots=slots),
        connection=connection,
        _handle_admitted_session_economics=evaluate,
    )
    try:
        if failure:
            with pytest.raises(failure):
                _ProxyHandler._handle_session_economics(handler)
        else:
            _ProxyHandler._handle_session_economics(handler)
        assert slots.acquire(False)
        assert connection.gettimeout() == 7
    finally:
        connection.close()
        peer.close()


@pytest.mark.parametrize("method", ["gettimeout", "settimeout", "restore"])
def test_socket_failure_releases_slot(method):
    from tokenpak.proxy.server import _ProxyHandler

    slots = threading.BoundedSemaphore(1)

    class Connection:
        calls = 0

        def gettimeout(self):
            if method == "gettimeout":
                raise OSError("synthetic")
            return None

        def settimeout(self, _):
            self.calls += 1
            if method == "restore" and self.calls == 1:
                return
            raise OSError("synthetic")

    handler = SimpleNamespace(
        _ps=SimpleNamespace(_session_economics_slots=slots),
        connection=Connection(),
        _handle_admitted_session_economics=lambda: None,
    )
    with pytest.raises(OSError):
        _ProxyHandler._handle_session_economics(handler)
    assert slots.acquire(False)


def test_capacity_rejection_does_not_open_a_reader():
    from tokenpak.proxy.server import _ProxyHandler

    slots = threading.BoundedSemaphore(1)
    assert slots.acquire(False)
    replies = []
    handler = SimpleNamespace(
        _ps=SimpleNamespace(_session_economics_slots=slots),
        _send_json=lambda data, **kwargs: replies.append((data, kwargs)),
    )
    _ProxyHandler._handle_session_economics(handler)
    assert replies == [({"error": "session_economics_capacity"}, {"status": 503})]
    assert not slots.acquire(False)
    slots.release()


@pytest.mark.skipif(sys.platform != "linux", reason="real procfs descriptors and TCP states")
def test_departed_status_callers_do_not_accumulate_readers(tmp_path):
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "TOKENPAK_HOME": str(tmp_path),
        "TOKENPAK_DB": str(tmp_path / "monitor.db"),
        "TOKENPAK_SPEND_GUARD_ENABLED": "0",
        "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
    }
    result = subprocess.run(
        [sys.executable, __file__], env=env, capture_output=True, text=True, timeout=45
    )
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads(next(line for line in result.stdout.splitlines() if line.startswith("{")))
    assert data["peak_db"] <= data["baseline"]["db"] + 4, data
    assert data["peak_departed"] <= 1, data
    assert data["settled"]["departed"] == 0, data
    assert data["health"] == 200, data
    assert data["success"] == 200, data


def _probe():
    import resource
    import sqlite3

    from tokenpak.proxy.server import ProxyServer

    proxy = ProxyServer(host="127.0.0.1", port=0)
    proxy.start(blocking=False)
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
    writer = sqlite3.connect(proxy.monitor.db_path)
    writer.executemany(
        "INSERT INTO requests(timestamp,session_id,model,status_code,input_tokens,output_tokens,estimated_cost,latency_ms,reasoning_effort) VALUES(?,?,?,?,?,?,?,?,?)",
        [
            (
                "2026-12-03T00:00:00+00:00",
                f"s{i}",
                "claude-sonnet-4-5",
                200,
                1000,
                100,
                0.01,
                1000,
                "none",
            )
            for i in range(400)
            for _ in range(20)
        ],
    )
    writer.commit()
    port = proxy._server.server_port

    def snapshot():
        db = 0
        inodes = set()
        for fd in Path("/proc/self/fd").iterdir():
            try:
                target = os.readlink(fd)
            except OSError:
                continue
            db += "monitor.db" in target
            if target.startswith("socket:["):
                inodes.add(target[8:-1])
        departed = 0
        for line in Path("/proc/self/net/tcp").read_text().splitlines()[1:]:
            fields = line.split()
            departed += fields[9] in inodes and fields[3] == "08"
        return {"db": db, "departed": departed, "threads": threading.active_count()}

    def request(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            conn.request(method, path, body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            response.read()
            return response.status
        finally:
            conn.close()

    try:
        baseline = snapshot()
        peak_db = baseline["db"]
        peak_departed = 0
        payload = b'{"session_id":"s399"}'
        for _ in range(12):
            client = socket.create_connection(("127.0.0.1", port))
            client.sendall(
                b"POST /v1/messages/session-economics HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: "
                + str(len(payload)).encode()
                + b"\r\n\r\n"
                + payload
            )
            time.sleep(0.05)
            client.close()
            sample = snapshot()
            peak_db = max(peak_db, sample["db"])
            peak_departed = max(peak_departed, sample["departed"])
        health = request("GET", "/health")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and snapshot()["departed"]:
            time.sleep(0.05)
        settled = snapshot()
        success = request("POST", "/v1/messages/session-economics", payload)
        # A caller that stalls mid-body owns one slot for at most five seconds.
        # It cannot start a SQL scan or prevent health checks, and its timeout
        # must release admission for the next successful caller.
        stalled = socket.create_connection(("127.0.0.1", port), timeout=7)
        try:
            stalled.sendall(
                b"POST /v1/messages/session-economics HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100\r\n\r\n{"
            )
            time.sleep(0.1)
            assert request("POST", "/v1/messages/session-economics", payload) == 503
            assert request("GET", "/health") == 200
            assert stalled.recv(1024) == b""
        finally:
            stalled.close()
        assert request("POST", "/v1/messages/session-economics", payload) == 200
        print(
            json.dumps(
                {
                    "baseline": baseline,
                    "peak_db": peak_db,
                    "peak_departed": peak_departed,
                    "settled": settled,
                    "health": health,
                    "success": success,
                }
            )
        )
    finally:
        writer.close()
        proxy.stop()


if __name__ == "__main__":
    _probe()
