# SPDX-License-Identifier: Apache-2.0
"""``POST /v1/messages/session-economics`` does not pile up work, and its callers can wait."""

from __future__ import annotations

import http.client
import io
import json
import socket
import threading
import time
from types import SimpleNamespace
from urllib.error import HTTPError

import httpx
import pytest

from tokenpak.cli import _ui
from tokenpak.cli.commands import dashboard, status
from tokenpak.companion.mcp import tools
from tokenpak.proxy import forecast_endpoint, server
from tokenpak.status import binding, snapshot, worker
from tokenpak.status.snapshot import StatusSnapshot

PATH = "/v1/messages/session-economics"
LIMIT = 2


@pytest.fixture
def ask(recording_proxy, tmp_path, monkeypatch):
    """``ask(body)`` through a real proxy: status, headers and answer."""
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    port = recording_proxy.port

    def ask(body=b'{"session_id":"one"}', timeout=10):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            connection.request("POST", PATH, body, {"Content-Type": "application/json"})
            answer = connection.getresponse()
            return answer.status, answer.headers, json.loads(answer.read())
        finally:
            connection.close()

    ask.port = port
    return ask


@pytest.fixture
def slow(monkeypatch):
    """Evaluations that wait for ``release``; ``running`` and ``most`` count them."""
    state = SimpleNamespace(running=0, most=0, release=threading.Event(), fail=None)
    lock = threading.Lock()

    def evaluate(*_args, **_kwargs):
        with lock:
            state.running += 1
            state.most = max(state.most, state.running)
        try:
            state.release.wait(20)
            if state.fail:
                raise state.fail
            return SimpleNamespace(to_json=lambda: '{"ok":true}')
        finally:
            with lock:
                state.running -= 1

    monkeypatch.setattr(forecast_endpoint, "_build_session_economics_response", evaluate)
    yield state
    state.release.set()


def _wait_for(condition):
    end = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < end
        time.sleep(0.01)


def test_callers_that_leave_do_not_pile_up_work(ask, slow):
    body = b'{"session_id":"one"}'
    head = f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n"
    for _ in range(8):
        with socket.create_connection(("127.0.0.1", ask.port), timeout=5) as client:
            client.sendall(head.encode() + body)
            time.sleep(0.1)
    _wait_for(lambda: slow.running >= LIMIT)
    time.sleep(0.3)
    assert slow.most == LIMIT

    code, headers, answer = ask(timeout=5)
    assert (code, answer["error"]["type"]) == (503, "session_economics_busy")
    assert headers["Retry-After"] == "5"

    slow.release.set()
    _wait_for(lambda: slow.running == 0)
    assert ask()[::2] == (200, {"ok": True})


@pytest.mark.parametrize("place", ["evaluation", "default_session", "database"])
def test_an_error_frees_the_place(ask, slow, monkeypatch, place):
    slow.release.set()

    def fail(*_args, **_kwargs):
        raise RuntimeError("test")

    with monkeypatch.context() as broken:
        if place == "evaluation":
            slow.fail = RuntimeError("test")
        elif place == "default_session":
            broken.setattr(forecast_endpoint, "resolve_default_session_id", fail)
        else:
            broken.setattr("tokenpak._paths.monitor_db", fail)
        for _ in range(LIMIT + 1):
            try:
                assert ask(b"{}")[0] != 503
            except (http.client.HTTPException, OSError):
                assert place != "evaluation"  # The connection ends without an answer.
    slow.fail = None
    assert ask()[0] == 200


@pytest.mark.parametrize("sends", ["nothing", "slowly"])
def test_a_body_that_never_ends_is_refused(ask, slow, monkeypatch, sends):
    monkeypatch.setattr(server._ProxyHandler, "_economics_body_seconds", 0.5, raising=False)
    slow.release.set()
    head = f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nContent-Length: 100000000\r\n\r\n{{"
    done = threading.Event()
    with socket.create_connection(("127.0.0.1", ask.port), timeout=5) as client:
        client.sendall(head.encode())

        def send():
            while sends == "slowly" and not done.wait(0.05):
                try:
                    client.sendall(b" " * 500)
                except OSError:
                    return

        sender = threading.Thread(target=send)
        sender.start()
        try:
            answer = client.recv(4096)
        finally:
            done.set()
            sender.join()
    assert answer.startswith(b"HTTP/1.1 408 ") or answer.startswith(b"HTTP/1.0 408 ")
    assert ask()[0] == 200


@pytest.mark.parametrize("sends", ["nothing", "slowly", "steadily"])
def test_a_chunked_body_has_the_same_total_time(ask, slow, monkeypatch, sends):
    """The general limit grows with the data, so it does not end a steady sender."""
    monkeypatch.setattr(server._ProxyHandler, "_economics_body_seconds", 0.5)
    slow.release.set()
    piece = {"nothing": b"", "slowly": b"1\r\n \r\n", "steadily": b"1f4\r\n" + b" " * 500 + b"\r\n"}
    head = (
        f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n1\r\n{{\r\n"
    )
    answer, start = b"", time.monotonic()
    with socket.create_connection(("127.0.0.1", ask.port), timeout=0.02) as client:
        client.sendall(head.encode())
        while not answer and time.monotonic() - start < 4:
            try:
                client.sendall(piece[sends])
                answer = client.recv(4096)
            except TimeoutError:
                pass
            except ConnectionError:  # The end met data on its way, so the answer is lost.
                assert sends == "steadily"
                break
        else:
            assert answer.split()[1:2] == [b"408"]
    assert slow.most == 0  # The wait takes no place.
    assert ask()[0] == 200


def test_a_chunked_body_in_time_is_read(ask, slow):
    slow.release.set()
    parts = (b'{"session_id":', b'"one"}', b"")
    body = b"".join(b"%x\r\n%b\r\n" % (len(part), part) for part in parts)
    head = f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\n\r\n"
    with socket.create_connection(("127.0.0.1", ask.port), timeout=5) as client:
        client.sendall(head.encode() + body)
        assert client.recv(4096).split()[1] == b"200"


def test_a_body_in_pieces_is_read(ask, slow):
    slow.release.set()
    body = b'{"session_id":"one"}'
    head = f"POST {PATH} HTTP/1.1\r\nHost: localhost\r\nContent-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", ask.port), timeout=5) as client:
        client.sendall(head.encode())
        for at in range(0, len(body), 5):
            time.sleep(0.05)
            client.sendall(body[at : at + 5])
        assert b" 200 " in client.recv(4096).split(b"\r\n")[0]


# -- the callers ---------------------------------------------------------------


@pytest.fixture
def busy(monkeypatch, ask, slow):
    """A real proxy whose places are all taken."""
    waiting = [threading.Thread(target=ask) for _ in range(LIMIT)]
    for thread in waiting:
        thread.start()
    _wait_for(lambda: slow.running == LIMIT)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv(binding.ENV, raising=False)
    monkeypatch.setenv("TOKENPAK_PORT", str(ask.port))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    yield f"http://127.0.0.1:{ask.port}"
    slow.release.set()
    for thread in waiting:
        thread.join()


def test_the_footer_keeps_its_last_values_and_waits(busy, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "current_session", lambda: "one")
    folder = tmp_path / "status"
    folder.mkdir()
    for name in ("one.line", "one.json"):
        (folder / name).write_text("old")
    assert worker.refresh(tmp_path, busy, "unknown") is False  # False defers the next read
    assert [(folder / name).read_text() for name in ("one.line", "one.json")] == ["old", "old"]


def test_only_the_busy_answer_is_busy(monkeypatch):
    def answer(code, body=b'{"error":{"type":"session_economics_busy"}}'):
        def open_(*_args, **_kwargs):
            raise HTTPError("http://127.0.0.1", code, "test", {}, io.BytesIO(body))

        monkeypatch.setattr(snapshot, "build_opener", lambda *_a: SimpleNamespace(open=open_))
        return snapshot.fetch_snapshot("one", "http://127.0.0.1:1")

    assert answer(503).busy is True
    assert answer(500).busy is False
    for body in (b"", b"[]", b'{"error":"x"}', b'{"error":{"type":"service_unavailable"}}'):
        assert answer(503, body).busy is False
    assert "busy" not in StatusSnapshot("one", 1.0, busy=True).to_dict()


def test_status_and_dashboard_say_that_the_proxy_is_busy(busy, ask):
    assert status._session_economics_json(busy) == {
        "unavailable": True,
        "reason": "proxy is busy, try again later",
    }
    assert dashboard._collect_session_economics(ask.port) == {
        "unavailable": True,
        "reason": "proxy is busy, try again later",
    }


def test_the_watch_view_shows_no_zero(busy):
    frame = _ui.render_watch_frame(busy, use_color=False)
    assert "session unavailable" in frame and "[UNKNOWN]" in frame
    assert "$0.00 (0 turns)" not in frame


def test_the_companion_tool_gives_no_error(busy, monkeypatch):
    monkeypatch.setattr(tools, "_proxy_base_url", lambda: busy)
    answer = json.loads(tools._handle_session_economics(tools.CompanionState(), {}))
    assert answer["unavailable"] is True and "error" not in answer


# -- a proxy that stops also answers 503, and that is not "busy" ---------------


@pytest.fixture
def stopping(ask, recording_proxy, monkeypatch):
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv(binding.ENV, raising=False)
    recording_proxy.shutdown.begin()
    code, _headers, answer = ask()
    assert (code, answer["error"]["type"]) == (503, "service_unavailable")
    return f"http://127.0.0.1:{ask.port}", answer


def test_the_companion_tool_passes_the_shutdown_answer_on(stopping, monkeypatch):
    monkeypatch.setattr(tools, "_proxy_base_url", lambda: stopping[0])
    answer = json.loads(tools._handle_session_economics(tools.CompanionState(), {}))
    assert answer == stopping[1]


@pytest.mark.parametrize("body", [[], None, "x"])
def test_the_companion_tool_passes_a_503_without_an_object_on(monkeypatch, body):
    monkeypatch.setattr(tools, "_proxy_post", lambda *_a: (503, body))
    answer = json.loads(tools._handle_session_economics(tools.CompanionState(), {}))
    assert answer == body


def test_status_does_not_call_a_stopping_proxy_busy(stopping):
    answer = status._session_economics_json(stopping[0])
    assert answer == {"unavailable": True, "reason": "proxy not reachable"}


def test_the_dashboard_does_not_call_a_stopping_proxy_busy(stopping, ask):
    answer = dashboard._collect_session_economics(ask.port)
    assert answer == {"unavailable": True, "reason": "proxy not reachable"}


def test_the_footer_does_not_wait_for_a_stopping_proxy(stopping, tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "current_session", lambda: "one")
    assert snapshot.fetch_snapshot("one", stopping[0]).busy is False
    assert worker.refresh(tmp_path, stopping[0], "unknown") is True


def test_the_watch_view_shows_the_numbers_of_the_proxy(ask, recording_proxy, capsys):
    """With a real answer: the cost, the turns and the guard come from its own fields."""
    message = {
        "id": "m",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-5",
        "content": [],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 200_000, "output_tokens": 3_000},
    }
    recording_proxy.answer = lambda _request: httpx.Response(200, json=message)
    body = {"model": "claude-sonnet-4-5", "max_tokens": 5, "messages": []}
    body["messages"].append({"role": "user", "content": "hello"})
    headers = {"X-Claude-Code-Session-Id": "one", "x-api-key": "test"}
    url = "https://api.anthropic.com/v1/messages"
    for _ in range(2):
        assert recording_proxy.send("POST", url, body, headers).status == 200
    _wait_for(lambda: ask()[2]["session"]["turns_observed"] == 2)

    answer = ask()[2]
    cost = answer["facts"]["cost_usd"]["value"]
    assert cost > 0 and answer["runway"]["guard_state"] == "unknown"
    _ui.run_status_watch(f"http://127.0.0.1:{ask.port}", session_id="one", once=True)
    shown = capsys.readouterr().out
    assert f"[UNKNOWN]  session ~${cost:.2f} est (2 turns)" in shown

    _ui.run_status_watch(f"http://127.0.0.1:{ask.port}", session_id="other", once=True)
    assert "[UNKNOWN]  session cost unknown (0 turns)" in capsys.readouterr().out
