# SPDX-License-Identifier: Apache-2.0
"""`tokenpak stop`, `restart` and `start` with real processes."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from tests._loopback_server import ThreadingLoopbackHTTPServer
from tests.proxy._proxy_subprocess import ProxyProc
from tokenpak import _cli_core as cli
from tokenpak.cli.commands import menu, uninstall
from tokenpak.cli.exit_codes import EXIT_BUSY
from tokenpak.core.config_validator import ConfigValidator
from tokenpak.core.runtime import lifecycle
from tokenpak.platform import process

WORDS = 10


class _SlowAnswer(BaseHTTPRequestHandler):
    """A provider that streams an answer and waits for the test in the middle."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        pass

    def _event(self, **event: object) -> None:
        data = f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode()
        self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))

    def do_POST(self) -> None:
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        message = {"id": "m", "type": "message", "role": "assistant", "content": []}
        message |= {"model": "claude-sonnet-4-5", "usage": {"input_tokens": 9, "output_tokens": 1}}
        self._event(type="message_start", message=message)
        text = {"type": "text_delta", "text": "word "}
        block = {"type": "text", "text": ""}
        self._event(type="content_block_start", index=0, content_block=block)
        for number in range(WORDS):
            self._event(type="content_block_delta", index=0, delta=text)
            if number == 1:
                self.server.began.set()  # type: ignore[attr-defined]
                self.server.go_on.wait(60)  # type: ignore[attr-defined]
        self._event(type="content_block_stop", index=0)
        usage = {"output_tokens": WORDS}
        self._event(type="message_delta", delta={"stop_reason": "end_turn"}, usage=usage)
        self._event(type="message_stop")
        self.wfile.write(b"0\r\n\r\n")


@pytest.fixture
def provider() -> Iterator[ThreadingLoopbackHTTPServer]:
    server = ThreadingLoopbackHTTPServer(("127.0.0.1", 0), _SlowAnswer)
    server.began, server.go_on = threading.Event(), threading.Event()  # type: ignore[attr-defined]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.go_on.set()  # type: ignore[attr-defined]
    server.shutdown()
    server.server_close()


@pytest.fixture
def proxy(provider: ThreadingLoopbackHTTPServer, monkeypatch) -> Iterator[ProxyProc]:
    """A proxy with a PID file, as after `tokenpak start`."""
    running = ProxyProc(f"http://127.0.0.1:{provider.server_address[1]}")
    try:
        running.wait_ready()
        monkeypatch.setenv("TOKENPAK_HOME", str(running.home))
        monkeypatch.setenv("TOKENPAK_PORT", str(running.port))
        monkeypatch.delenv("TOKENPAK_SHUTDOWN_TIMEOUT", raising=False)
        record = running.home / "proxy.pid"
        record.write_text((running.home / "launcher.pid").read_text())
        yield running
    finally:
        running.cleanup()


class _Request(threading.Thread):
    """One streamed request to the proxy."""

    def __init__(self, port: int) -> None:
        super().__init__(daemon=True)
        self.port, self.answer = port, b""
        self.start()

    def run(self) -> None:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        body = {"model": "claude-sonnet-4-5", "max_tokens": 32, "stream": True}
        body["messages"] = [{"role": "user", "content": "hi"}]
        headers = {"Content-Type": "application/json", "x-api-key": "test-key"}
        try:
            connection.request("POST", "/v1/messages", json.dumps(body), headers)
            self.answer = connection.getresponse().read()
        except (OSError, http.client.HTTPException) as error:
            self.answer = repr(error).encode()
        finally:
            connection.close()


def _tokenpak(*words: str) -> int:
    args = cli.build_parser().parse_args(list(words))
    return args.func(args)


def _rows(proxy: ProxyProc) -> list[tuple[int, int]]:
    connection = sqlite3.connect(proxy.db_path)
    try:
        return connection.execute("SELECT status_code, output_tokens FROM requests").fetchall()
    finally:
        connection.close()


def test_stop_lets_a_running_answer_finish(proxy, provider, capsys):
    request = _Request(proxy.port)
    assert provider.began.wait(30)
    threading.Timer(1.5, provider.go_on.set).start()

    assert _tokenpak("stop") == 0

    assert proxy.proc.wait(5) == 0
    request.join(5)
    assert request.answer.count(b'"text_delta"') == WORDS
    assert b"message_stop" in request.answer
    assert _rows(proxy) == [(200, WORDS)]
    assert not (proxy.home / "proxy.pid").exists()
    said = capsys.readouterr().out
    assert "The proxy finishes its running requests (at most 50 seconds)..." in said
    assert "Proxy stopped (PID " in said


def test_a_proxy_that_does_not_end_in_time_stays_and_force_ends_it(
    proxy, provider, monkeypatch, capsys
):
    monkeypatch.setattr(lifecycle, "STOP_MARGIN_S", 0.0)
    monkeypatch.setenv("TOKENPAK_SHUTDOWN_TIMEOUT", "0.5")
    monkeypatch.setattr(cli, "cmd_start", lambda args: pytest.fail("started a second proxy"))
    record = proxy.home / "proxy.pid"
    pid = int(record.read_text())
    _Request(proxy.port)
    assert provider.began.wait(30)

    assert _tokenpak("restart") == 1
    assert f"The proxy (PID {pid}) has not ended yet" in capsys.readouterr().out
    assert uninstall._stop_proxy()[0] == uninstall._OUTCOME_FAIL
    assert int(record.read_text()) == pid
    assert process.pid_alive(pid)

    assert _tokenpak("stop", "--force") == 0
    assert "Proxy stopped (PID " in capsys.readouterr().out
    assert not process.pid_alive(pid)
    assert not record.exists()


def test_nobody_waits_and_the_proxy_still_finishes(proxy, provider, monkeypatch, capsys):
    """Ctrl+C on a `tokenpak restart` that waits."""
    monkeypatch.setattr(ConfigValidator, "validate", lambda *_: [])
    monkeypatch.setattr(process, "start_background", lambda *_, **__: pytest.fail("a second proxy"))
    pid = int((proxy.home / "proxy.pid").read_text())
    request = _Request(proxy.port)
    assert provider.began.wait(30)

    real_sleep = time.sleep

    def ctrl_c(_seconds):
        monkeypatch.setattr(time, "sleep", real_sleep)
        raise KeyboardInterrupt

    monkeypatch.setattr(time, "sleep", ctrl_c)
    assert _tokenpak("restart") == 130
    assert f"The proxy (PID {pid}) still ends" in capsys.readouterr().out

    # It answers until then, but it is no proxy for new work.
    deadline = time.monotonic() + 10
    while not lifecycle.probe_health(proxy.port)[1].get("is_shutting_down"):
        assert time.monotonic() < deadline
        real_sleep(0.05)
    assert _tokenpak("start") == EXIT_BUSY
    assert "is stopping" in capsys.readouterr().out
    setup = ["setup", "--start", "--yes", "--profile", "balanced", "--port", str(proxy.port)]
    assert _tokenpak(*setup) == EXIT_BUSY
    assert "is stopping" in capsys.readouterr().out

    provider.go_on.set()
    assert proxy.proc.wait(15) == 0
    request.join(5)
    assert b"message_stop" in request.answer


def test_uninstall_deletes_nothing_that_a_running_proxy_uses(tmp_path, monkeypatch, capsys):
    home = tmp_path / ".tpk"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    (home / "monitor.db").write_text("rows")
    (home / "proxy.pid").write_text("7")
    monkeypatch.setattr(lifecycle, "stop_proxy", lambda *_: "still_running")
    for step in ("_teardown_codex", "_unroute_settings"):
        monkeypatch.setattr(uninstall, step, lambda: (uninstall._OUTCOME_NOOP, ""))
    monkeypatch.setattr(uninstall, "_remove_package", lambda *_: pytest.fail("pip"))
    assert _tokenpak("uninstall", "--hard", "--yes") == 1
    assert (home / "monitor.db").read_text() == "rows"
    said = capsys.readouterr().out
    assert "tokenpak stop --force" in said
    assert "not deleted: the proxy still runs" in said
    assert "stop it, then run uninstall again" in said


@pytest.mark.parametrize(
    "command, code, title",
    [
        ("stop", 0, "Proxy stopped"),
        ("stop", 1, "Proxy not stopped"),
        ("start", EXIT_BUSY, "Proxy not started"),
        ("restart", 1, "Proxy not restarted"),
    ],
)
def test_the_menu_shows_the_result(monkeypatch, capsys, command, code, title):
    monkeypatch.setattr(menu, "_exec", lambda *_, **__: code)
    monkeypatch.setattr(menu, "_return_prompt", lambda **_: True)
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    menu._dispatch(command)
    assert title in capsys.readouterr().out


def test_uninstall_waits_until_the_proxy_has_ended(proxy):
    pid = int((proxy.home / "proxy.pid").read_text())
    outcome, detail = uninstall._stop_proxy()
    assert (outcome, f"stopped proxy PID {pid}" in detail) == (uninstall._OUTCOME_DONE, True)
    assert proxy.proc.wait(5) == 0


def test_a_second_proxy_gets_neither_the_port_nor_the_pid_file(proxy):
    """On Windows, two proxies could have the same port. The file then named the second one."""
    record = proxy.home / "proxy.pid"
    before = record.read_text()
    second = subprocess.run(
        [sys.executable, "-m", "tokenpak.proxy.server"],
        env={**proxy._env, "TOKENPAK_HOME": str(proxy.home)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert second.returncode != 0
    assert f"Port {proxy.port} is already in use" in second.stdout + second.stderr
    assert record.read_text() == before


def test_the_pid_file_belongs_to_the_proxy_that_listens(tmp_path, monkeypatch):
    """The whole life of `python -m tokenpak.proxy.server`."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PORT", str(port))
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    log = tmp_path / "said.txt"
    with log.open("wb") as said:
        command = [sys.executable, "-m", "tokenpak.proxy.server"]
        proc = process.start_background(command, env=env, stdout=said, stderr=said)
    try:
        started = lifecycle.await_start(proc, port, timeout=30)
        assert started.running, log.read_text(encoding="utf-8", errors="replace")
        pid, _ = lifecycle.read_pid()
        assert pid == started.health_payload["pid"]
        assert process.request_stop(pid)
        assert proc.wait(15) == 0
        assert lifecycle.read_pid() == (None, "")  # The proxy removes its own file.
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_proxy_stops_after_the_program_that_read_its_output(tmp_path, monkeypatch):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PORT", str(port))
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    command = [sys.executable, "-m", "tokenpak.proxy.server"]
    proc = process.start_background(command, env=env, stdout=subprocess.PIPE)
    try:
        assert lifecycle.await_start(proc, port, timeout=30).running
        assert proc.stdout is not None
        proc.stdout.close()
        pid, _ = lifecycle.read_pid()
        assert pid is not None and process.request_stop(pid)
        assert proc.wait(15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_a_proxy_without_a_pid_file_does_not_start(tmp_path, monkeypatch):
    """Nobody could stop it."""
    (tmp_path / "proxy.pid").mkdir()
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    command = [sys.executable, "-m", "tokenpak.proxy.server"]
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "TOKENPAK_PORT": "0"}
    ended = subprocess.run(command, env=env, capture_output=True, timeout=60)
    assert ended.returncode == 1
    assert b"proxy.pid" in ended.stderr


def test_a_second_server_in_one_process_gets_its_own_stop_request(monkeypatch):
    monkeypatch.setattr(process, "_stop_callback", None)
    if os.name != "nt":
        process.on_stop_request(lambda: pytest.fail("POSIX sends a signal"))
        return
    first, second = threading.Event(), threading.Event()
    process.on_stop_request(first.set)
    assert process.request_stop(os.getpid())
    assert first.wait(5)
    process.on_stop_request(second.set)
    assert not second.wait(0.3)  # The request to the first server is over.
    assert process.request_stop(os.getpid())
    assert second.wait(5)


@pytest.fixture
def other(tmp_path, monkeypatch) -> Iterator[subprocess.Popen]:
    """A program that is no proxy, and whose number is in the PID file."""
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    command = ["sleep", "60"]
    if os.name == "nt":
        command = [sys._base_executable, "-c", "import time; time.sleep(60)"]
    program = subprocess.Popen(command, cwd=tmp_path)
    (tmp_path / "proxy.pid").write_text(str(program.pid))
    yield program
    program.kill()
    program.wait()


@pytest.mark.parametrize("words", [["stop"], ["stop", "--force"]])
def test_a_program_that_got_the_number_later_is_not_stopped(other, tmp_path, capsys, words):
    record = tmp_path / "proxy.pid"
    an_hour_ago = time.time() - 3600
    os.utime(record, (an_hour_ago, an_hour_ago))
    assert _tokenpak(*words) == 0
    assert "is now another program, not the proxy" in capsys.readouterr().out
    assert other.poll() is None
    assert not record.exists()


def test_a_failed_start_keeps_the_record_of_a_running_proxy(other, tmp_path, monkeypatch):
    """Two `tokenpak start` at the same time: one gets the port."""
    record = tmp_path / "proxy.pid"
    number = record.read_text()
    record.unlink()

    def lost(_proc, port):
        record.write_text(number)  # The other command wins.
        return lifecycle.LifecycleSnapshot(port=port)

    monkeypatch.setattr(process, "start_background", lambda *_, **__: None)
    monkeypatch.setattr(lifecycle, "await_start", lost)
    monkeypatch.setattr(ConfigValidator, "validate", lambda *_: [])
    assert _tokenpak("start") != 0
    assert record.read_text() == number


def test_a_stop_keeps_the_record_of_a_proxy_that_started_meanwhile(other, tmp_path, monkeypatch):
    record = tmp_path / "proxy.pid"
    number = record.read_text()
    record.write_text("7")

    def stopped(_pid, _record, **_options):
        record.write_text(number)
        return "stopped"

    monkeypatch.setattr(lifecycle, "stop_proxy", stopped)
    assert _tokenpak("stop") == 0
    assert record.read_text() == number


@pytest.mark.parametrize("more", [2**31, 2**32, 2**64])
def test_a_number_that_is_too_large_names_no_process(other, tmp_path, capsys, more):
    (tmp_path / "proxy.pid").write_text(str(other.pid + more))
    assert _tokenpak("stop") == 0
    assert "Proxy was not running" in capsys.readouterr().out
    assert other.poll() is None


@pytest.mark.skipif(os.name != "nt", reason="POSIX has SIGTERM for every program")
def test_a_proxy_of_an_older_version_is_ended_on_windows(other, tmp_path, capsys):
    """It has no way to be asked, so it is ended as before."""
    assert process.request_stop(other.pid) is False
    assert _tokenpak("stop") == 0
    assert "Proxy stopped (PID " in capsys.readouterr().out
    assert other.poll() is not None


@pytest.mark.skipif(os.name == "nt", reason="Windows compares the start time")
def test_the_command_line_names_the_program(other):
    assert process.command_line(other.pid) == "sleep 60"
    assert process.command_line(2**30) is None


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such state")
@pytest.mark.parametrize("linux", [True, False], ids=["proc", "ps"])
def test_a_program_that_ended_and_waits_for_its_parent_is_not_alive(other, monkeypatch, linux):
    """A proxy that `tokenpak menu` started is such a program on macOS."""
    if linux and not process.is_linux():
        pytest.skip("reads /proc")
    monkeypatch.setattr(process, "is_linux", lambda: linux)
    assert process.pid_alive(other.pid)
    other.kill()
    deadline = time.monotonic() + 5
    while process.pid_alive(other.pid) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not process.pid_alive(other.pid)


def test_the_process_table_names_parents_and_programs(other):
    table = process.table()
    assert table[other.pid][0] == os.getpid()
    parent, name = table[os.getpid()]
    assert parent == os.getppid()
    assert name.lower().startswith("python")


def test_no_second_listener_on_a_port_and_a_quick_restart(monkeypatch):
    from tokenpak.proxy.server import _ProxyHandler, _ThreadedHTTPServer

    first = _ThreadedHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    address = first.server_address
    with pytest.raises(OSError):
        _ThreadedHTTPServer(address, _ProxyHandler)
    with socket.create_connection(address), first.socket.accept()[0]:
        first.server_close()  # A connection that the old listener had accepted.
    _ThreadedHTTPServer(address, _ProxyHandler).server_close()


@pytest.mark.parametrize("which", ["proxy", "monitor"])
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_a_server_listens_without_a_name_lookup(monkeypatch, which, host):
    """The lookup took 35 seconds on macOS, and `tokenpak start` waits for 15."""
    from tokenpak.proxy.server import _ProxyHandler, _ThreadedHTTPServer
    from tokenpak.telemetry.monitoring.server import MonitorHandler, ThreadedHTTPServer

    def refuse(*_):
        pytest.fail("looked up a name")

    for lookup in ("getfqdn", "gethostbyaddr", "gethostbyname", "getnameinfo"):
        monkeypatch.setattr(socket, lookup, refuse)
    server_class, handler = {
        "proxy": (_ThreadedHTTPServer, _ProxyHandler),
        "monitor": (ThreadedHTTPServer, MonitorHandler),
    }[which]
    server = server_class((host, 0), handler)
    try:
        port = server.server_address[1]
        assert (server.server_name, server.server_port) == (host, port)
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
    finally:
        server.server_close()


def test_no_second_listener_on_the_address_of_all_networks():
    """On Windows, this needs an option of its own, or local requests could reach either proxy."""
    from tokenpak.proxy.server import _ProxyHandler, _ThreadedHTTPServer

    first = _ThreadedHTTPServer(("127.0.0.1", 0), _ProxyHandler)
    address = ("0.0.0.0", first.server_address[1])
    second = _ThreadedHTTPServer(address, _ProxyHandler, bind_and_activate=False)
    try:
        if not process.is_macos():
            with pytest.raises(OSError):
                second.server_bind()
            return
        # macOS allows it, and gives a local request to the more exact address.
        second.server_bind()
        second.server_activate()
        first.socket.settimeout(5)
        second.socket.settimeout(0.2)
        for _ in range(3):
            with socket.create_connection(first.server_address, timeout=5) as request:
                accepted, source = first.socket.accept()
                accepted.close()
                assert source == request.getsockname()
        with pytest.raises(socket.timeout):
            second.socket.accept()
    finally:
        first.server_close()
        second.server_close()


def test_a_background_program_has_no_part_in_the_terminal(monkeypatch):
    seen: dict[str, object] = {}
    monkeypatch.setattr(subprocess, "Popen", lambda command, **options: seen.update(options))
    process.start_background(["x"])
    assert seen["stdin"] == subprocess.DEVNULL
    if os.name == "nt":
        new_group = subprocess.CREATE_NEW_PROCESS_GROUP
        assert seen["creationflags"] == subprocess.CREATE_NO_WINDOW | new_group
    else:
        assert seen["start_new_session"] is True


@pytest.fixture
def asked(monkeypatch) -> list[bool]:
    """Answers of `pid_alive` for a process that was asked to stop; the last one stays."""
    answers = [True]
    monkeypatch.setattr(process, "request_stop", lambda pid: True)
    monkeypatch.setattr(process, "command_line", lambda pid: None)
    monkeypatch.setattr(
        process, "pid_alive", lambda pid: answers.pop(0) if len(answers) > 1 else answers[0]
    )
    monkeypatch.setattr(lifecycle, "STOP_MARGIN_S", 0.2)
    return answers


@pytest.mark.parametrize("value", ["0", "-5", "nan"])
def test_the_stop_waits_for_a_limited_time(asked, monkeypatch, value):
    monkeypatch.setenv("TOKENPAK_SHUTDOWN_TIMEOUT", value)
    assert lifecycle.stop_proxy(7, Path("proxy.pid")) == "still_running"


def test_a_quick_stop_says_nothing_about_waiting(asked, monkeypatch):
    monkeypatch.setenv("TOKENPAK_SHUTDOWN_TIMEOUT", "soon")  # No number: the default of 30.
    asked[:] = [True, True, True, False]
    said: list[float] = []
    assert lifecycle.stop_proxy(7, Path("proxy.pid"), waiting=said.append) == "stopped"
    assert said == []


def test_nothing_to_stop(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_PORT", "1")
    assert _tokenpak("stop") == 0
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    Path(tmp_path / "proxy.pid").write_text(str(gone.pid))
    assert _tokenpak("stop") == 0
    said = capsys.readouterr().out
    assert "No proxy PID on record" in said
    assert f"Proxy was not running (stale PID {gone.pid} from " in said
    assert not (tmp_path / "proxy.pid").exists()
