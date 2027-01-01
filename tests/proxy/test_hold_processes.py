# SPDX-License-Identifier: Apache-2.0
"""Holds with real proxy processes: two on one home, a process that dies, a lost answer.

The provider is on loopback and counts what arrives. Each case counts the sends of the held
request itself: at most one for an approval, none for a refusal.
"""

from __future__ import annotations

import http.client
import io
import json
import os
import shlex
import socket
import sqlite3
import struct
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from collections import Counter
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any

import pytest

from tests._loopback_server import ThreadingLoopbackHTTPServer
from tests.proxy import _proxy_subprocess
from tests.proxy._proxy_subprocess import ProxyProc
from tests.proxy.test_handoff_mode import run_command
from tokenpak import __version__

pytestmark = [pytest.mark.needs_proxy, pytest.mark.timeout(300)]

ALLOW = "[TPK: allow=once] go"
WAIT = 60  # Seconds for one step on a slow computer. No test waits this long if all is well.
#: Refusals of a proxy that waited in vain for another program that uses the same database, for
#: example on a busy computer. Such a proxy asks no question and sends nothing.
NOT_VERIFIED = {"guard_state_busy", "limit_unmeasurable"}

#: Starts the proxy of the other process tests. It refuses each connection to another computer
#: and to the default port, and can end the process at one point of an approval.
LAUNCHER = """
import os
import sys

LOCAL = {None, "", "127.0.0.1", "::1", "localhost"}


def guard(event, args):
    port = None
    if event == "socket.getaddrinfo":
        host = args[0]
    elif event in ("socket.connect", "socket.bind") and isinstance(args[1], tuple):
        host, port = args[1][:2]
    else:
        return
    if (host.decode() if isinstance(host, bytes) else host) not in LOCAL or port == 8766:
        raise OSError("the test refused this connection")


sys.addaudithook(guard)

from tests.proxy._stub_proxy_launcher import main
from tokenpak.proxy.tokenpak_guard import approvals, pending


def ends(owner, name, before):
    real = getattr(owner, name)

    def call(*args, **kwargs):
        if before:
            os._exit(77)
        real(*args, **kwargs)
        os._exit(77)

    setattr(owner, name, call)


store = approvals.ContextApprovals
point = os.environ.get("TOKENPAK_TEST_ENDS")
if point == "before the claim":
    ends(store, "consume_held", True)
    ends(store, "consume_expired", True)
elif point == "in the claim":  # The hold is closed in a transaction without its commit.
    ends(store, "_record_answer", True)
elif point == "after the claim":
    ends(store, "consume_held", False)
    ends(store, "consume_expired", False)
main()
"""


class _Provider(BaseHTTPRequestHandler):
    """Notes each request, and then answers, or fails as ``mode`` says."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.bodies.append(body)
        self.server.arrived.set()
        mode = self.server.mode
        if mode == "wait":
            self.server.go_on.wait(WAIT)
        if mode in ("wait", "lost"):
            return self.reset()
        answer = {"id": "m", "type": "message", "role": "assistant", "stop_reason": "end_turn"}
        answer |= {"model": "claude-sonnet-4-5", "content": [{"type": "text", "text": "ok"}]}
        data = json.dumps(answer | {"usage": {"input_tokens": 9, "output_tokens": 1}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if mode == "half":
            self.wfile.write(data[: len(data) // 2])
            return self.reset()
        self.wfile.write(data)

    def reset(self) -> None:
        layout = "hh" if sys.platform == "win32" else "ii"
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(layout, 1, 0))
        self.close_connection = True


class _Server(ThreadingLoopbackHTTPServer):
    def handle_error(self, request: Any, client_address: Any) -> None:
        """A proxy that ended has closed its connection. That is no news here."""


@pytest.fixture
def provider():
    server = _Server(("127.0.0.1", 0), _Provider)
    server.bodies, server.mode = [], ""
    server.arrived, server.go_on = threading.Event(), threading.Event()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.go_on.set()
    server.shutdown()
    server.server_close()
    thread.join(WAIT)


class _Home:
    """One home folder of TokenPak, and the proxies that work on it."""

    def __init__(self, folder: Path, provider: Any, reservations: bool) -> None:
        self.folder, self.provider, self.reservations = folder, provider, reservations
        self.db = folder / "spend_guard.db"
        self.proxies: list[ProxyProc] = []
        folder.mkdir()
        limits = {"block_tokens": 20_000, "block_cost_usd": 0.03, "hard_block_cost_usd": 100.0}
        limits |= {"warn_tokens": 10_000, "warn_cost_usd": 0.01}
        guard = {"enabled": True, "reservations_enabled": reservations, **limits}
        settings = {"spend_guard": guard, "reroute": {"handoff_mode": "confirm"}}
        (folder / "config.json").write_text(json.dumps(settings), encoding="utf-8")

    def start(self, count: int = 1, **more: str) -> list[ProxyProc]:
        """Proxies that run at the same time, each on a free port."""
        shared = {
            "HOME": str(self.folder),
            "USERPROFILE": str(self.folder),
            "NO_PROXY": "*",
            "TOKENPAK_HOME": str(self.folder),
            "TOKENPAK_COMPANION_JOURNAL_DIR": str(self.folder / "journal"),
            "TOKENPAK_CONFIG": str(self.folder / "config.json"),
            "TOKENPAK_DB": str(self.folder / "monitor.db"),
            "TOKENPAK_SPEND_GUARD_ENABLED": "1",
            "TOKENPAK_CREDS_ROUTER_ENABLED": "0",
            **more,
        }
        url = f"http://127.0.0.1:{self.provider.server_address[1]}"
        started = []
        for _ in range(count):
            started.append(ProxyProc(url, extra_env=shared))
            self.proxies.append(started[-1])
        for proxy in started:
            proxy.wait_ready(WAIT)
        return started

    def rows(self, statement: str, *values: object) -> list[tuple]:
        until = time.monotonic() + 5
        while True:
            try:
                with closing(sqlite3.connect(self.db, timeout=WAIT)) as conn, conn:
                    return conn.execute(statement, values).fetchall()
            except sqlite3.OperationalError as exc:
                # In a virtual environment on Windows, a killed proxy ends a moment after its launcher.
                if "disk I/O" not in str(exc) or time.monotonic() > until:
                    raise
            time.sleep(0.05)

    def status(self, session: str) -> list[str]:
        """The state of each hold of this session, the oldest first."""
        statement = "SELECT status FROM pending_requests WHERE session_id = ? ORDER BY created_at"
        return [status for (status,) in self.rows(statement, session)]

    def expire(self, sessions: str = "%") -> None:
        change = "UPDATE pending_requests SET expires_at = ? WHERE session_id LIKE ?"
        self.rows(change, time.time() - 1, sessions)

    def sends(self, session: str) -> int:
        """How often the held request of this session arrived, alone or with its answer."""
        return sum(task(session).encode() in body for body in self.provider.bodies)

    def reserved(self) -> list[str]:
        """The reservations that still count, after the last answer is in the books."""
        deadline = time.monotonic() + WAIT
        while True:
            found = self.rows("SELECT status FROM budget_reservations")
            left = [status for (status,) in found if status not in ("settled", "released")]
            if not left or self.provider.mode or time.monotonic() > deadline:
                return left
            time.sleep(0.05)


def task(session: str) -> str:
    return f"Rewrite the invoice of {session}."


def large(session: str) -> list[dict[str, str]]:
    return [
        {"role": "user", "content": "Fix the login page."},
        {"role": "assistant", "content": "Done. " + "ledger " * 22_000},
        {"role": "user", "content": task(session)},
    ]


def answered(session: str, words: str) -> list[dict[str, str]]:
    """The whole conversation with the answer of the user, as a client sends it."""
    held = {"role": "assistant", "content": "The request is held."}
    return [*large(session), held, {"role": "user", "content": words}]


def ask(
    proxy: ProxyProc,
    session: str,
    messages: list[dict[str, str]],
    stream: bool = False,
    agent: str = "",
) -> tuple[int, bytes]:
    """The answer of the proxy, or status 0 if the proxy ended without one.

    A proxy that could not verify the request gets it again, as from a user. The provider
    counts each send of the held request, also one that such a proxy denies.
    """
    deadline = time.monotonic() + WAIT
    while True:
        status, answer = ask_once(proxy, session, messages, stream, agent)
        if status not in (402, 503) or time.monotonic() > deadline:
            return status, answer
        error = json.loads(answer)["error"]
        if error.get("pending_id") or error.get("reason") not in NOT_VERIFIED:
            return status, answer
        time.sleep(0.2)


def ask_once(
    proxy: ProxyProc, session: str, messages: list[dict[str, str]], stream: bool, agent: str
) -> tuple[int, bytes]:
    body = {"model": "claude-sonnet-4-5", "max_tokens": 32, "messages": messages}
    headers = {"Content-Type": "application/json", "x-api-key": "synthetic"}
    headers["X-Claude-Code-Session-Id"] = session
    if agent:
        headers["X-Claude-Code-Agent-Id"] = agent
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=WAIT)
    try:
        data = json.dumps({**body, "stream": stream})
        connection.request("POST", "/v1/messages", data, headers)
        response = connection.getresponse()
        return response.status, response.read()
    except (ConnectionError, http.client.HTTPException):
        return 0, b""
    finally:
        connection.close()


def hold(proxy: ProxyProc, session: str, stream: bool = False) -> str:
    status, body = ask(proxy, session, large(session), stream)
    error = json.loads(body)["error"]
    assert status == 402 and error["pending_id"], error
    return error["pending_id"]


def say(proxy: ProxyProc, session: str, words: str) -> tuple[int, bytes]:
    return ask(proxy, session, [{"role": "user", "content": words}])


def together(*calls: Any) -> list[Any]:
    """The results of calls that start at the same moment, each in its own thread."""
    results: list[Any] = [None] * len(calls)
    barrier = threading.Barrier(len(calls))

    def run(number: int) -> None:
        barrier.wait(WAIT)
        results[number] = calls[number]()

    threads = [threading.Thread(target=run, args=(n,), daemon=True) for n in range(len(calls))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2 * WAIT)
        assert not thread.is_alive()
    return results


@pytest.fixture(params=[False, True], ids=["plain", "reservations"])
def home(request, tmp_path, monkeypatch, provider):
    launcher = tmp_path / "launcher.py"
    launcher.write_text(LAUNCHER, encoding="utf-8")
    monkeypatch.setattr(_proxy_subprocess, "LAUNCHER", launcher)
    home = _Home(tmp_path / "home", provider, request.param)
    try:
        yield home
    finally:
        for proxy in home.proxies:
            proxy.cleanup()


# ---------------------------------------------------------------------------
# Two proxies on one home
# ---------------------------------------------------------------------------


PAIRS = [
    ("yes", "yes"),
    ("yes", "no"),
    ("no", "yes"),
    (ALLOW, ALLOW),
    (ALLOW, "yes"),
    ("no", ALLOW),
]


def test_two_proxies_send_a_held_request_once(home):
    """Two answers to one hold at the same moment, one at each proxy."""
    proxies = home.start(2)
    ends = Counter()
    for number, pair in enumerate(PAIRS * 4):
        session = f"session-{number}"
        hold(proxies[number % 2], session)

        def answer(side: int, session: str = session, pair: tuple = pair, number: int = number):
            # Neither proxy is always the first. The result has to be right in each order.
            time.sleep(0.02 * (number // len(PAIRS)) * (side == number % 2))
            return say(proxies[side], session, pair[side])

        together(lambda: answer(0), lambda: answer(1))
        (status,) = home.status(session)
        assert home.sends(session) == (status == "consumed"), (pair, status)
        assert status == "consumed" if "no" not in pair else status in ("consumed", "discarded")
        ends[status] += 1
    assert ends["consumed"] >= 12
    assert not home.reservations or home.reserved() == []


def test_two_proxies_ask_one_question_for_one_request(home):
    proxies = home.start(2)
    for number in range(6):
        session = f"session-{number}"
        ids = together(*(lambda proxy=proxy: hold(proxy, session) for proxy in proxies))
        assert ids[0] == ids[1] and home.status(session) == ["pending"]
        together(*(lambda proxy=proxy: say(proxy, session, "yes") for proxy in proxies))
        assert (home.sends(session), home.status(session)) == (1, ["consumed"])


def test_two_proxies_count_a_late_answer_once(home):
    """After its time, the request comes again with the answer. One of the two can go."""
    proxies = home.start(2)
    for number in range(6):
        session = f"session-{number}"
        hold(proxies[0], session)
        home.expire()
        late = answered(session, "yes")
        together(*(lambda proxy=proxy: ask(proxy, session, late) for proxy in proxies))
        assert home.sends(session) == 1
        assert home.status(session)[0] == "consumed"
        assert "consumed" not in home.status(session)[1:]


def test_a_transfer_and_two_proxies_have_one_winner(home, capsys, monkeypatch):
    """This process is a third one on the same home: it confirms the transfer."""
    monkeypatch.setenv("TOKENPAK_HOME", str(home.folder))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(home.folder / "config.json"))
    proxies = home.start(2)
    for number in range(8):
        session = f"session-{number}"
        held = hold(proxies[0], session)
        there = f"--hold-id {held} --destination new-{number}"
        shown = run_command(f"tokenpak reroute transfer {there}", capsys)
        (confirm,) = [line for line in shown.out.splitlines() if line.endswith("--confirm")]

        def answer(proxy: ProxyProc, session: str = session, number: int = number):
            time.sleep(0.03 * number)
            return say(proxy, session, "yes")

        done, *_ = together(
            lambda: run_command(confirm.strip(), capsys), *(lambda p=p: answer(p) for p in proxies)
        )
        (status,) = home.status(session)
        assert (home.sends(session), done.code) == {"consumed": (1, 1), "transferred": (0, 0)}[
            status
        ]
    assert not home.reservations or home.reserved() == []


def test_a_hold_outlives_the_proxy_that_asked(home):
    first, second = home.start(2)
    hold(first, "one")
    hold(first, "two")
    first.sigkill()
    assert say(second, "one", "yes")[0] == 200
    assert say(second, "two", "no")[0] == 200
    (third,) = home.start()
    for session in ("one", "two"):  # The same answer again is a new question, and is not sent.
        assert ask(third, session, answered(session, "yes"))[0] == 402
    assert (home.sends("one"), home.sends("two")) == (1, 0)


# ---------------------------------------------------------------------------
# A proxy that dies during an approval
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("late", [False, True], ids=["live", "late"])
@pytest.mark.parametrize(
    "point, status",
    [("before the claim", "pending"), ("in the claim", "pending"), ("after the claim", "consumed")],
)
def test_a_proxy_that_dies_before_the_send_sends_nothing_later(home, point, status, late):
    """The end of a process at each step from the answer of the user to the send.

    Before the claim is in the store, the hold waits, and the same answer sends it. After the
    claim nobody knows if the request is out. So the answer is used, and the user is asked again.
    """
    (proxy,) = home.start(1, TOKENPAK_TEST_ENDS=point)
    hold(proxy, "one")
    if late:
        home.expire()
    assert ask(proxy, "one", answered("one", "yes")) == (0, b"")
    assert proxy.proc.wait(WAIT) == 77
    assert (home.sends("one"), home.status("one")) == (0, [status])

    (again,) = home.start()
    codes = [ask(again, "one", answered("one", "yes"))[0] for _ in range(3)]
    sent = int(status == "pending")
    assert codes == ([200, 402, 402] if sent else [402, 402, 402])
    assert (home.sends("one"), home.status("one")) == (sent, ["consumed", "pending"])
    # The request is not lost: the new question has an answer of its own.
    assert say(again, "one", "yes")[0] == 200
    assert (home.sends("one"), home.status("one")) == (sent + 1, ["consumed", "consumed"])
    assert not home.reservations or home.reserved() == []


# ---------------------------------------------------------------------------
# The answer of the provider does not arrive
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("failure", ["lost", "half", "proxy ends"])
def test_an_approved_request_without_an_answer_is_not_sent_again(home, failure, stream):
    """The provider has the request. Nobody sends it again without a new answer of the user."""
    (proxy,) = home.start()
    hold(proxy, "one", stream)
    home.provider.mode = "wait" if failure == "proxy ends" else failure
    if failure == "proxy ends":
        client = threading.Thread(target=say, args=(proxy, "one", "yes"), daemon=True)
        client.start()
        assert home.provider.arrived.wait(WAIT)
        proxy.sigkill()
        home.provider.go_on.set()
        client.join(WAIT)
        assert not client.is_alive()
    else:
        status, body = say(proxy, "one", "yes")
        # A stream has begun already, so its error is its last event.
        assert status == (200 if stream and failure == "half" else 502), body
        assert b"terminally_failed" in body and b'"retryable": false' in body
    assert (home.sends("one"), home.status("one")) == (1, ["consumed"])
    # The provider can have done the work, so the reservation still counts.
    assert not home.reservations or home.reserved() == ["active"]

    home.provider.mode = ""
    if failure == "proxy ends":
        (proxy,) = home.start()
    for _ in range(3):  # A client that repeats a failed request by itself.
        assert ask(proxy, "one", answered("one", "yes"), stream)[0] == 402
    assert (home.sends("one"), home.status("one")) == (1, ["consumed", "pending"])
    assert ask(proxy, "one", answered("one", "no"), stream)[0] == 200
    assert (home.sends("one"), home.status("one")) == (1, ["consumed", "discarded"])


# ---------------------------------------------------------------------------
# An older release on the same home
# ---------------------------------------------------------------------------


OLDER = "1.40.1"

#: The session of each hold, the answer of the user, and the state of the hold after it.
ANSWERS = {
    "yes": ("yes", "consumed"),
    "allow": (ALLOW, "consumed"),
    "no": ("no", "discarded"),
    "cancel": ("[TPK: cancel]", "discarded"),
    "late-yes": ("yes", "consumed"),
    "late-allow": (ALLOW, "consumed"),
    "late-no": ("no", "discarded"),
}


@pytest.fixture(scope="module")
def older(tmp_path_factory) -> dict[str, str]:
    """The variable that starts a proxy of an older release, from the history of this clone."""
    folder = tmp_path_factory.mktemp("older")
    command = ["git", "-C", str(_proxy_subprocess.REPO_ROOT), "archive", f"v{OLDER}", "tokenpak"]
    packed = subprocess.run(command, capture_output=True, timeout=WAIT)
    if packed.returncode:
        pytest.skip(f"this clone does not have the tag v{OLDER}")
    with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as tar:
        tar.extractall(folder, filter="data")
    return {"PYTHONPATH": os.pathsep.join([str(folder), str(_proxy_subprocess.REPO_ROOT)])}


def version(proxy: ProxyProc) -> str:
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
        f"{proxy.base}/health", timeout=WAIT
    ) as response:
        return json.loads(response.read())["version"]


def transfer(proxy: ProxyProc, held: str, destination: str) -> None:
    """The preview and the confirmed transfer, with the command of the release of this proxy."""

    def run(*words: str) -> str:
        command = [sys.executable, "-m", "tokenpak", "reroute", "transfer", *words]
        done = subprocess.run(command, env=proxy._env, capture_output=True, timeout=WAIT)
        assert done.returncode == 0, (done.stdout + done.stderr).decode()
        return done.stdout.decode()

    shown = run("--hold-id", held, "--destination", destination)
    (line,) = [line for line in shown.splitlines() if line.endswith("--confirm")]
    words = [word.strip("'") for word in shlex.split(line, posix=False)]
    assert words[:3] == ["tokenpak", "reroute", "transfer"]
    assert task("moved") in run(*words[3:])


@pytest.mark.parametrize("change", ["upgrade", "downgrade"])
def test_an_open_hold_has_one_end_at_the_other_release(home, older, change):
    there, back = ({}, older) if change == "upgrade" else (older, {})
    (first,) = home.start(**back)
    held = {session: hold(first, session) for session in [*ANSWERS, "moved", "waits"]}
    assert version(first) == (OLDER if back else __version__)
    first.stop()

    (second,) = home.start(**there)
    assert version(second) == (OLDER if there else __version__)
    home.expire("late-%")
    for session, (words, status) in ANSWERS.items():
        ask(second, session, answered(session, words))
        assert home.status(session)[0] == status, session
        assert home.sends(session) == (status == "consumed"), session
    transfer(second, held["moved"], "new")
    # A sub-agent of the same session answers nothing, at no release.
    assert ask(second, "waits", answered("waits", "yes"), agent="agent-1")[0] == 402
    assert (home.sends("waits"), home.status("waits")) == (0, ["pending"])
    second.stop()

    # Back at the first release, no answer brings a closed hold to life.
    before = len(home.provider.bodies)
    (third,) = home.start(**back)
    for session in [*ANSWERS, "moved"]:
        assert ask(third, session, answered(session, "yes"))[0] == 402, session
    assert home.status("moved")[0] == "transferred"
    # The open hold waited for all that time.
    assert len(home.provider.bodies) == before
    assert say(third, "waits", "yes")[0] == 200
    assert (home.sends("waits"), home.status("waits")) == (1, ["consumed"])
    assert not home.reservations or home.reserved() == []


def test_two_releases_at_work_on_one_home_send_a_held_request_once(home, older):
    """The old proxy still runs after an upgrade, and both get an answer to the same hold."""
    proxies = [*home.start(), *home.start(**older)]
    assert [version(proxy) for proxy in proxies] == [__version__, OLDER]
    for number, pair in enumerate(PAIRS * 2):
        session = f"session-{number}"
        hold(proxies[number % 2], session)
        together(*(lambda s=side: say(proxies[s], session, pair[s]) for side in (0, 1)))
        (status,) = home.status(session)
        assert home.sends(session) == (status == "consumed"), (pair, status)
        assert status == "consumed" if "no" not in pair else status in ("consumed", "discarded")
    assert not home.reservations or home.reserved() == []
