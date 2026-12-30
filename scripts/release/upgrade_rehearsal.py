# SPDX-License-Identifier: Apache-2.0
"""Rehearse an upgrade and a downgrade with open holds, on macOS, Linux or Windows.

    python scripts/release/upgrade_rehearsal.py --candidate dist/tokenpak-X-py3-none-any.whl
        --output result.json [--previous X.Y.Z]

pip downloads the previous release and the dependencies of both versions first. After that,
each TokenPak process runs in a disposable home, with a provider on this computer and a port
of its own. A guard in the environment refuses every other computer, and port 8766.

The result names each check as ``passed``, ``failed`` or ``not available`` (the previous
release does not have the function). Exit code 0 needs every check to be ``passed``. The
result also has the time to a first hold. No check depends on this time.
A plain HTTP client sends the requests. This is a script and not a user session: it shows
nothing about permission dialogs, the sleep of the computer, a login, or a real client.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "claude-sonnet-4-5"
WORDS = 52_500  # Of a held request: about 92% of the window of the model.
KILOBYTES = (100, 500)  # Of the requests whose first hold is timed.
TIMED = 10  # For each size, after the first request of the process.
# The running proxy changes these files by itself.
OWN_WORK = (".db", ".db-wal", ".db-shm", ".log", ".lock")
NOT_SHOWN = [
    "real client: a plain HTTP client sent the requests",
    "real provider",
    "real user session",
    "permission dialogs",
    "sleep",
    "login",
]
WINDOWS = os.name == "nt"
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
OLD_AIDER = r"(?m)^anthropic-api-base: "
# Python loads this file in each process of the environment, also in the proxy. pip only
# reads the files that are already here (--no-index).
GUARD = """
import sys

LOCAL = {None, "", "127.0.0.1", "::1", "localhost", "0.0.0.0", "::"}


def guard(event, args):
    port = None
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host = args[0]
    elif event in ("socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg"):
        if not isinstance(args[1], tuple):
            return
        host, port = args[1][:2]
    else:
        return
    if isinstance(host, bytes):
        host = host.decode()
    if host not in LOCAL or port == 8766:
        raise OSError("the rehearsal refused this connection")


sys.addaudithook(guard)
"""
# Each process also notes which package it starts with. The file list has the hash of each
# file, so this shows the difference also between two wheels with the same version number.
NOTE = """
import hashlib
import os
from pathlib import Path

for record in Path(__file__).parent.glob("tokenpak-*.dist-info/RECORD"):
    note = Path(sys.prefix).parent / "started" / str(os.getpid())
    note.write_text(hashlib.sha256(record.read_bytes()).hexdigest(), encoding="utf-8")
"""


class Provider(BaseHTTPRequestHandler):
    """A provider for Anthropic and OpenAI requests that notes each of them."""

    bodies: list[bytes] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.bodies.append(body)
        answer = {
            "id": "msg_rehearsal",
            "type": "message",
            "role": "assistant",
            "model": MODEL,
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 9, "output_tokens": 1},
            "content": [{"type": "text", "text": "loopback answer"}],
        }
        if self.path.endswith("/chat/completions"):
            message = {"role": "assistant", "content": "loopback answer"}
            answer = {
                "id": "chatcmpl-rehearsal",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
            }
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer looks up the name of its address, which is slow on macOS.
        self.socket.bind(self.server_address)
        self.server_address = self.socket.getsockname()
        self.server_name, self.server_port = self.server_address


class NotAvailable(Exception):
    """The previous release does not have the function."""


class Rehearsal:
    def __init__(self, work: Path, provider: int):
        self.work = work
        self.home = work / "home"
        self.state = self.home / ".tpk"
        self.home.mkdir()
        (work / "started").mkdir()
        self.version = self.package = ""  # What is installed.
        self.pid = 0  # The proxy that answered last.
        self.known = len(Provider.bodies)
        self.patience = 20.0
        self.checks: list[dict] = []
        self.times: list[dict] = []
        self.bin = work / "venv" / ("Scripts" if WINDOWS else "bin")
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.proxy = f"http://127.0.0.1:{self.port}"
        upstream = f"http://127.0.0.1:{provider}"
        system = [r"C:\Windows\System32", r"C:\Windows"] if WINDOWS else ["/usr/bin", "/bin"]
        homes = "HOME USERPROFILE APPDATA LOCALAPPDATA XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME"
        upstreams = "ANTHROPIC ANTHROPIC_MESSAGES GOOGLE GOOGLE_GENERATIVE_AI OPENAI OPENAI_CHAT"
        upstreams += " OPENAI_CODEX OPENAI_RESPONSES PASSTHROUGH"
        # A new environment: nothing of the user, and no real client on PATH. It does not
        # name the port: each command has to find the one that setup saved.
        keep = ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG")
        self.env = {key: os.environ[key] for key in keep if key in os.environ}
        self.env |= dict.fromkeys(homes.split(), str(self.home))
        self.env |= {f"TOKENPAK_UPSTREAM_{name}": upstream for name in upstreams.split()}
        self.env |= {
            "PATH": os.pathsep.join([str(self.bin), *system]),
            "PYTHONUTF8": "1",
            "TOKENPAK_NO_UPDATE_CHECK": "1",
        }

    def run(self, *command: str, code: int | None = 0) -> str:
        # To a file: a proxy in the background can keep a pipe open.
        with tempfile.TemporaryFile() as out:
            result = subprocess.run(
                [str(self.bin / command[0]), *command[1:]],
                env=self.env,
                cwd=self.work,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=subprocess.STDOUT,
                timeout=300,
            )
            out.seek(0)
            text = out.read().decode(errors="replace")
        if code is not None and result.returncode != code:
            raise AssertionError(
                f"{' '.join(command)} ended with {result.returncode}: {text[-600:]}"
            )
        return text

    def check(self, name: str, action) -> None:
        start = time.monotonic()
        entry = {"check": name, "result": "passed", "detail": ""}
        try:
            entry["detail"] = action() or ""
            self.delivered(0)
        except NotAvailable as exc:
            entry.update(result="not available", detail=str(exc))
        except Exception as exc:  # Each failure belongs in the result.
            entry.update(result="failed", detail=f"{type(exc).__name__}: {exc}")
        self.known = len(Provider.bodies)
        entry["seconds"] = round(time.monotonic() - start, 1)
        self.checks.append(entry)
        print(f"{entry['result']:>13}  {name}  {entry['detail']}", flush=True)

    def install(self, wheel: Path) -> str:
        """The documented command, and proof that the files of this wheel are installed."""
        version = wheel.name.split("-")[1]
        command = ["python", "-m", "pip", "install", "-q", "--no-index", "--upgrade"]
        for folder in (self.work / "wheels", wheel.parent):
            command += ["--find-links", str(folder)]
        if version == self.version:  # Only then pip would keep the installed files.
            command += ["--force-reinstall", "--no-deps"]
        self.run(*command, f"tokenpak=={version}")
        where = "import sysconfig; print(sysconfig.get_path('purelib'))"
        root = Path(self.run("python", "-c", where).strip())
        with zipfile.ZipFile(wheel) as archive:
            names = [name for name in archive.namelist() if name.endswith(".py")]
            assert names and all((root / n).read_bytes() == archive.read(n) for n in names), (
                "the installed files are not those of the wheel"
            )
        (record,) = root.glob("tokenpak-*.dist-info/RECORD")
        self.version, self.package = version, hashlib.sha256(record.read_bytes()).hexdigest()
        return self.run("tokenpak", "--version").strip().splitlines()[-1]

    def send(self, url: str, content: dict, session: str) -> tuple[int, bytes, bytes]:
        body = json.dumps(content).encode()
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": "rehearsal",
            "X-Claude-Code-Session-Id": session,
        }
        call = urllib.request.Request(url, body, headers)
        try:
            with OPENER.open(call, timeout=120) as response:
                return response.status, response.read(), body
        except urllib.error.HTTPError as error:
            return error.code, error.read(), body

    def request(self, session: str, messages: list[dict], base: str = "") -> tuple:
        content = {"model": MODEL, "max_tokens": 16, "messages": messages}
        return self.send((base or self.proxy) + "/v1/messages", content, session)

    def delivered(self, number: int) -> None:
        """Exactly this number of requests, of any kind, reached the provider since the last call."""
        new, self.known = len(Provider.bodies) - self.known, len(Provider.bodies)
        assert new == number, f"{new} requests reached the provider, expected {number}"

    def rows(self) -> dict[str, str]:
        """The status of each hold, by session."""
        path = (self.state / "spend_guard.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            return dict(db.execute("SELECT session_id, status FROM pending_requests"))

    def hold_records(self) -> dict[str, dict]:
        """Each hold by its ID, with every column that the table has."""
        path = (self.state / "spend_guard.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            db.row_factory = sqlite3.Row
            rows = map(dict, db.execute("SELECT * FROM pending_requests"))
            return {row["pending_id"]: row for row in rows}

    def replace_database(self) -> str:
        """Put an identical copy of the database of the guard in the place of the file."""
        path, copy = self.state / "spend_guard.db", self.work / "copy.db"
        with closing(sqlite3.connect(path)) as db:
            busy, *_ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        assert not busy, "a part of the database is still in its log"
        shutil.copy2(path, copy)
        data = copy.read_bytes()
        old = path.stat()
        try:
            os.replace(copy, path)
            new = path.stat()
            assert (old.st_dev, old.st_ino) != (new.st_dev, new.st_ino), "it is the same file"
            how = "another file with the same bytes"
        except PermissionError:
            if not WINDOWS:  # Only Windows refuses it while the proxy has the file open.
                raise
            with path.open("r+b") as file:
                file.write(data)
            how = "the same bytes, written over the open file"
        return f"{how}, SHA-256 {hashlib.sha256(data).hexdigest()[:16]}"

    def files(self) -> dict[str, bytes]:
        """Each file of the home that only a command of a person changes."""
        paths = (path for path in self.home.rglob("*") if path.is_file())
        return {
            str(path.relative_to(self.home)): path.read_bytes()
            for path in paths
            if not path.name.endswith(OWN_WORK)
        }

    def records(self) -> set[tuple]:
        """The identity of each request in the usage."""
        path = (self.state / "monitor.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            return set(db.execute("SELECT id, timestamp, model, session_id FROM requests"))

    def answers(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=2):
                return True
        except OSError:
            return False

    def health(self) -> dict:
        with OPENER.open(self.proxy + "/health", timeout=30) as response:
            return json.load(response)

    def alive(self, pid: int) -> bool:
        if not WINDOWS:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True
        import ctypes

        kernel = ctypes.WinDLL("kernel32")
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(kernel.OpenProcess(0x00100000, False, pid))  # SYNCHRONIZE
        if not handle:
            return False
        running = kernel.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT
        kernel.CloseHandle(handle)
        return running

    def ended(self, pid: int) -> None:
        limit = time.monotonic() + self.patience
        while self.alive(pid):
            assert time.monotonic() < limit, f"the old proxy (process {pid}) still runs"
            time.sleep(0.2)

    def started(self) -> str:
        """The old process has ended, and the new one loaded the installed package."""
        old, health = self.pid, self.health()
        self.pid = health["pid"]
        assert self.pid != old, f"process {old} still answers, there was no restart"
        if old:
            self.ended(old)
        # Written by the guard of this environment when the process started.
        loaded = (self.work / "started" / str(self.pid)).read_text(encoding="utf-8")
        assert loaded == self.package, "the proxy did not load the installed package"
        assert health["version"] == self.version, f"the proxy names version {health['version']}"
        return f"process {self.pid}, version {self.version}"

    def kill(self) -> None:
        # Only a process of this environment has this file.
        assert self.pid and (self.work / "started" / str(self.pid)).is_file()
        os.kill(self.pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)  # Both end it at once.


def expired(hold: dict) -> dict:
    """This open hold after its time is over: the proxy removes the held request and its route."""
    kept = ("x-tokenpak-agent", "x-tokenpak-fleet", "thread-id")
    headers = json.loads(hold["raw_request_headers"])
    return {
        **hold,
        "status": "expired",
        "raw_request_blob": b"",
        "raw_request_headers": json.dumps({k: v for k, v in headers.items() if k.lower() in kept}),
        "target_url": "",
        "held_route": "",
        "block_response": None,
    }


class Hold:
    """One request above the limit of the guard, and the answers to it."""

    def __init__(self, rehearsal: Rehearsal, name: str, *, task: bool = False):
        self.rehearsal, self.name = rehearsal, name
        self.session = f"rehearsal-{name}"
        # Unusual spaces and characters: a body that is written again would be different.
        text = f"hold {name} \u00e9  " + "one more word " * WORDS
        self.messages = [{"role": "user", "content": text}]
        if task:  # Only a request with a task can move to another session.
            self.messages = conversation(name, text)
        self.body = b""
        self.id = ""
        self.answered = False

    def open(self, old: bool = False) -> str:
        status, answer, body = self.rehearsal.request(self.session, self.messages)
        if old and status == 200:
            raise NotAvailable("the previous release does not hold this request")
        assert status == 402 and b"tokenpak_spend_guard_blocked" in answer, (status, answer[:300])
        self.rehearsal.delivered(0)
        self.body, self.id = body, json.loads(answer)["error"]["pending_id"]
        return self.waits()

    def waits(self, wanted: str = "pending") -> str:
        if not self.body:
            raise NotAvailable("this hold was not opened")
        rows = {s: status for s, status in self.rehearsal.rows().items() if self.session in s}
        assert list(rows.values()) == [wanted], f"the hold is {rows}"
        return "open"

    def reply(self, word: str) -> tuple[int, bytes]:
        reply = [
            {"role": "assistant", "content": "The request is held."},
            {"role": "user", "content": word},
        ]
        return self.rehearsal.request(self.session, self.messages + reply)[:2]

    def yes(self) -> int:
        return self.reply("yes")[0]

    def approve(self) -> str:
        self.waits()
        self.rehearsal.delivered(0)
        status = self.yes()
        self.rehearsal.delivered(1)
        assert status == 200, f"HTTP {status}"
        assert Provider.bodies[-1] == self.body, "the approval sent a changed request"
        self.answered = True
        return f"sent once, SHA-256 {hashlib.sha256(self.body).hexdigest()[:16]}"

    def once(self) -> str:
        if not self.body:
            raise NotAvailable("this hold was not opened")
        assert self.answered, "this hold was not answered"
        self.rehearsal.delivered(0)
        status = self.yes()
        self.rehearsal.delivered(0)
        return f"this answer got HTTP {status}"

    def decline(self) -> str:
        self.waits()
        self.rehearsal.delivered(0)
        status, answer = self.reply("no")
        self.rehearsal.delivered(0)
        assert status == 200, f"HTTP {status}: {answer[:300]!r}"
        notice = json.loads(answer).get("spend_guard") or {}
        found = notice.get("type"), notice.get("pending_id")
        assert found == ("tokenpak_spend_guard_cancelled", self.id), f"the answer is {notice}"
        self.waits("discarded")
        self.answered = True
        return "the answer confirms the end of this hold"

    def _transfer(self, *more: str, code: int = 0) -> str:
        command = ("tokenpak", "reroute", "transfer", "--hold-id", self.id, *more)
        return self.rehearsal.run(*command, code=code)

    def move(self) -> str:
        """The two commands of the documented way: preview and confirm."""
        self.waits()
        there = ("--destination", "rehearsal-new")
        preview = self._transfer(*there)
        self.waits()  # A preview changes nothing.
        digest = re.search(r"--confirmation-digest (\S+)", preview)
        assert digest, f"the preview has no command to confirm: {preview[-300:]}"
        confirm = (*there, "--confirmation-digest", digest[1], "--confirm")
        assert self.task() in self._transfer(*confirm), "the handoff does not have the task"
        self.waits("transferred")
        self._transfer(*confirm, code=1)
        self.waits("transferred")
        self.answered = True
        return "confirmed once, a second confirmation is refused"

    def task(self) -> str:
        return self.messages[-1]["content"]

    def moved(self) -> str:
        """After a transfer: a late yes sends nothing, and the handoff is still there."""
        detail = self.once()
        assert self.task() in self._transfer("--retrieve"), "the handoff is gone"
        return detail


def conversation(name: str, text: str) -> list[dict]:
    return [
        {"role": "user", "content": "Fix the login page."},
        {"role": "assistant", "content": text},
        {"role": "user", "content": f"Change billing/invoice.py so that it rounds totals {name}."},
    ]


def rehearse(r: Rehearsal, previous: Path, candidate: Path) -> dict:
    versions: dict[str, str] = {}
    history: set[tuple] = set()  # Each record in the usage before a change of the package.

    def install(key: str, wheel: Path):
        def action():
            if history:
                history.update(r.records())
            versions[key] = r.install(wheel)
            return versions[key]

        return action

    def restart():
        r.run("tokenpak", "restart")
        return r.started()

    def guard():
        for address in ("192.0.2.1", 443), ("127.0.0.1", 8766):
            code = f"import socket; socket.create_connection({address!r}, 2)"
            text = r.run("python", "-c", code, code=1)
            assert "the rehearsal refused" in text, text[-300:]

    settings = r.home / ".claude" / "settings.json"
    aider = r.home / ".aider.conf.yml"
    mine = {
        settings: b'{\n  "model": "example",\n  "env": {"MINE": "keep"}\n}\n',
        r.home / ".codex" / "config.toml": b'# mine, not connected\nmodel = "example"\n',
        aider: b"# mine\r\nmodel: example\r\n",
        r.home / "notes.txt": b"not of TokenPak\n",
    }
    routed: dict[Path, bytes] = {}

    def set_up():
        for path, data in mine.items():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        # Not the default profile, and the only place that gets the port.
        r.run("tokenpak", "setup", "--profile", "minimal", "--port", str(r.port), "--yes")
        saved = (r.state / "config.yaml").read_text(encoding="utf-8")
        assert re.search(r"(?m)^profile: minimal$", saved), "setup did not save the profile"
        port = rf"(?m)^proxy:\n(?: .*\n)*?  port: {r.port}$"
        assert re.search(port, saved), "setup did not save the port"
        r.run("tokenpak", "start")
        return r.started()

    def connect(client: str, route):
        def action():
            r.run("tokenpak", "integrate", client, "--apply", "--proxy-url", r.proxy)
            detail = route()
            routed.update({path: path.read_bytes() for path in mine})
            return detail

        return action

    def through(address: str, wanted: str, path: str, content: dict) -> None:
        """A request to the address in the settings reaches the provider."""
        assert address == wanted, f"the settings name {address}"
        content = {**content, "messages": [{"role": "user", "content": "hi"}]}
        status, answer, _ = r.send(address + path, content, "rehearsal-route")
        assert status == 200 and b"loopback answer" in answer, (status, answer[:300])
        r.delivered(1)

    def claude_route():
        address = json.loads(settings.read_bytes())["env"].get("ANTHROPIC_BASE_URL")
        through(address, r.proxy, "/v1/messages", {"model": MODEL, "max_tokens": 16})

    def aider_route():
        text = aider.read_text(encoding="utf-8")
        chat = re.search(r"(?m)^openai-api-base: (\S+)$", text)
        old = re.search(OLD_AIDER + r"(\S+)$", text)
        new = re.search(r'(?m)^set-env: \["ANTHROPIC_API_BASE=([^"\s]+)"\]$', text)
        assert chat and bool(old) != bool(new), "the Aider settings have no complete route"
        through(chat[1], r.proxy + "/v1", "/chat/completions", {"model": "gpt-4o"})
        messages = {"model": MODEL, "max_tokens": 16}
        through((old or new)[1], r.proxy, "/v1/messages", messages)
        if old:
            return "with the line anthropic-api-base, which stops a real Aider"
        return "with set-env"

    def aider_repair():
        """Up to 1.39.2, TokenPak wrote a line that Aider does not have."""
        repair = "tokenpak integrate aider --apply"
        old = re.search(OLD_AIDER, aider.read_text(encoding="utf-8"))
        if old:
            text = r.run("tokenpak-repair", code=None)
            assert repair in text, "tokenpak-repair does not say how to repair the Aider settings"
        r.run(*repair.split(), "--proxy-url", r.proxy)
        detail = aider_route()
        assert not re.search(OLD_AIDER, aider.read_text(encoding="utf-8")), detail
        routed[aider] = aider.read_bytes()
        return "repaired as tokenpak-repair says" if old else "nothing to repair"

    def normal_request():
        session = "rehearsal-normal"
        assert not [row for row in r.records() if session in row[-1]]
        status, answer, _ = r.request(session, [{"role": "user", "content": "hi"}])
        assert status == 200 and b"loopback answer" in answer, (status, answer[:300])
        r.delivered(1)
        limit = time.monotonic() + r.patience
        while not (own := [row for row in r.records() if session in row[-1]]):
            assert time.monotonic() < limit, "the request is not in the usage"
            time.sleep(0.5)
        assert len(own) == 1, f"the request has {len(own)} records"
        history.update(r.records())

    def remembered():
        """Before any new request: each earlier record is there, and the command counts them."""
        assert history, "no earlier record is known"
        lost = history - r.records()
        assert not lost, f"{len(lost)} of {len(history)} earlier records are gone"
        report = json.loads(r.run("tokenpak", "usage", "--days", "2", "--json"))
        assert report["request_count"] >= len(history), report["request_count"]
        return f"{len(history)} earlier records"

    def kept():
        claude_route()
        aider_route()
        changed = [str(p.relative_to(r.home)) for p in mine if p.read_bytes() != routed[p]]
        assert not changed, f"changed: {changed}"

    def killed():
        r.kill()
        r.ended(r.pid)
        r.run("tokenpak", "start")
        return r.started()

    def replaced(running: bool):
        def action():
            if not running:
                r.run("tokenpak", "stop")
                r.ended(r.pid)
            holds = r.rows()
            assert "pending" in holds.values(), "no hold is open"
            detail = r.replace_database()
            assert r.rows() == holds, "the copy has other holds"
            if not running:
                r.run("tokenpak", "start")
                r.started()
            assert r.rows() == holds, "the start changed the holds"
            return detail

        return action

    def only_report(*command: str, code: int | None = 0) -> str:
        """What the command would do. It changes no file and no hold, and leaves the proxy alone."""
        before, holds = r.files(), r.hold_records()
        assert "pending" in {hold["status"] for hold in holds.values()}, "no hold is open"
        text = r.run(*command, code=code)
        after, left = r.files(), r.hold_records()
        assert left.keys() == holds.keys(), "the command added or removed a hold"
        for key, hold in holds.items():
            if hold["status"] == "pending" and hold["expires_at"] <= time.time():
                if left[key]["status"] == "expired":  # The proxy did this, not the command.
                    hold = expired(hold)
            fields = [name for name in hold | left[key] if hold.get(name) != left[key].get(name)]
            assert not fields and hold.keys() == left[key].keys(), f"changed in a hold: {fields}"
        changed = [name for name in before | after if before.get(name) != after.get(name)]
        assert not changed, f"changed: {changed}"
        assert r.health()["pid"] == r.pid, "this is another proxy"
        return text

    def repair_report():
        # The exit code is 1 while a client needs a look by a person, as Claude Code always does.
        report = json.loads(only_report("tokenpak-repair", code=None).splitlines()[-1])
        open_items = [route for route in report["routes"] if route.get("unresolved")]
        states = {route["client"]: route["status"] for route in report["routes"]}
        assert states and not open_items, open_items
        assert not {"partial", "unverified"} & set(states.values()), states
        # Not checked by the command, so no proof: the report names them.
        manual = ", ".join(report["manual_checks"]) or "none"
        storage = ", ".join(
            f"{place['location']} {place['status']} ({', '.join(place['uncertainties']) or 'known'})"
            for place in report["storage"]
        )
        routes = ", ".join(f"{client} {state}" for client, state in states.items())
        return f"routes: {routes}; for a person: {manual}; storage: {storage}"

    def uninstall_reports():
        for how in "--soft", "--hard":
            text = only_report("tokenpak", "uninstall", how, "--dry-run")
            assert f"tokenpak uninstall {how}  (dry-run" in text, f"another mode: {text[:300]}"
            for step in "Un-route Claude Code", "Stop running proxy":
                assert f"WOULD: {step}" in text, f"{how} has no step {step!r}"
            deleted = {Path(line).name for line in re.findall(r"(?m)WOULD: Delete (.+?)\s*$", text)}
            data = {"config.yaml", "monitor.db", "spend_guard.db"}
            if how == "--hard":
                assert data <= deleted, f"--hard keeps {data - deleted}"
            else:
                assert not deleted and "WOULD: Purge" not in text, f"--soft deletes {deleted}"

    def first_holds(mode: str):
        """The time from a request to its hold, each in a session of its own."""

        def held(kilobytes: int, number: int) -> tuple[float, bool]:
            name = f"timed-{mode}-{kilobytes}-{number}"
            text = f"{name} " + "one more word " * (kilobytes * 1000 // 14)
            start = time.perf_counter()
            status, answer, _ = r.request(name, conversation(name, text))
            milliseconds = 1000 * (time.perf_counter() - start)
            assert status == 402, (status, answer[:300])
            error = json.loads(answer)["error"]
            assert error["type"] == "tokenpak_spend_guard_blocked", error["type"]
            hold = r.hold_records().get(error["pending_id"])
            assert hold and hold["status"] == "pending", "this answer has no open hold"
            assert hold["session_id"] == name, "this is the hold of another session"
            handoff = error.get("handoff") or {}
            return milliseconds, bool(handoff.get("recommended"))

        def action():
            # As variables, so that the settings of the rehearsal stay as they are.
            low = {
                "TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT": "5",
                "TOKENPAK_REROUTE_HANDOFF_MODE": mode,
            }
            r.env |= low
            try:
                r.run("tokenpak", "restart")
                r.started()
            finally:
                for name in low:
                    del r.env[name]
            lines = [f"first request of the process {held(KILOBYTES[0], 0)[0]:.0f} ms"]
            for size in KILOBYTES:
                times, offers = zip(*(held(size, number) for number in range(1, TIMED + 1)))
                entry = {
                    "mode": mode,
                    "kilobytes": size,
                    "requests": TIMED,
                    "median_ms": round(statistics.median(times)),
                    "slowest_ms": round(max(times)),
                    "with_recommendation": sum(offers),
                }
                r.times.append(entry)
                lines.append(
                    f"{size} KB: median {entry['median_ms']} ms, slowest {entry['slowest_ms']} ms, "
                    f"recommendation in {sum(offers)} of {TIMED}"
                )
            return "; ".join(lines)

        return action

    def as_before():
        changed = [p.name for p, data in mine.items() if p != settings and p.read_bytes() != data]
        assert not changed, f"changed: {changed}"
        assert json.loads(settings.read_bytes()) == json.loads(mine[settings]), "Claude settings"

    def uninstall():
        r.run("tokenpak", "integrate", "aider", "--revert")  # As docs/offline-repair.md says.
        r.run("tokenpak", "uninstall", "--soft")
        assert not r.answers(), "the proxy still answers"
        r.ended(r.pid)
        as_before()
        assert history and history <= r.records(), "earlier records are gone"

    def purge():
        own = r.state / "mine.txt"
        own.write_bytes(b"not of TokenPak\n")
        # Windows cannot remove tokenpak.exe while it runs, so Python starts the command.
        r.run("python", "-m", "tokenpak", "uninstall", "--hard", "--yes")
        r.run("python", "-c", "import tokenpak", code=1)
        as_before()
        assert own.is_file(), "a file of the user is gone"
        assert not (r.state / "spend_guard.db").exists(), "the holds are still there"

    first, second, third, fourth = (Hold(r, name) for name in ("one", "two", "three", "four"))
    fifth, sixth, seventh = Hold(r, "five"), Hold(r, "six", task=True), Hold(r, "seven")
    steps = [
        ("previous: install", install("previous", previous)),
        ("the guard refuses other computers and port 8766", guard),
        ("previous: setup and start", set_up),
        ("previous: connect Claude Code, a request arrives", connect("claude-code", claude_route)),
        ("previous: connect Aider, requests arrive", connect("aider", aider_route)),
        ("previous: a normal request is sent and counted", normal_request),
        ("previous: open hold one", lambda: first.open(old=True)),
        ("previous: open hold two", lambda: second.open(old=True)),
        ("previous: open hold five", lambda: fifth.open(old=True)),
        ("previous: open hold six", lambda: sixth.open(old=True)),
        ("upgrade: install the candidate", install("candidate", candidate)),
        ("upgrade: restart", restart),
        ("upgrade: earlier usage records stay", remembered),
        ("upgrade: hold one is still open", first.waits),
        ("upgrade: yes sends hold two once, unchanged", second.approve),
        ("upgrade: a second yes does not send hold two again", second.once),
        ("upgrade: no ends hold five, nothing is sent", fifth.decline),
        ("upgrade: a late yes does not send hold five", fifth.once),
        ("upgrade: hold six moves to another session once, nothing is sent", sixth.move),
        ("upgrade: a late yes does not send hold six", sixth.moved),
        ("upgrade: client settings stay, requests arrive", kept),
        ("upgrade: older Aider settings can be repaired", aider_repair),
        ("restart with an open hold", restart),
        ("restart: hold one is still open", first.waits),
        ("candidate: open hold seven", seventh.open),
        ("an identical copy replaces the database, the proxy runs", replaced(running=True)),
        ("replaced database: yes sends hold seven once, unchanged", seventh.approve),
        ("replaced database: a second yes does not send hold seven again", seventh.once),
        ("candidate: open hold three", third.open),
        ("an identical copy replaces the database, the proxy is stopped", replaced(running=False)),
        ("replaced database: a late yes does not send hold six", sixth.moved),
        ("hard end of the proxy and start", killed),
        ("hard end: hold three is still open", third.waits),
        ("hard end: yes sends hold one once, unchanged", first.approve),
        ("hard end: a second yes does not send hold one again", first.once),
        ("candidate: open hold four", fourth.open),
        ("downgrade: install the previous release", install("downgrade", previous)),
        ("downgrade: restart", restart),
        ("downgrade: earlier usage records stay", remembered),
        ("downgrade: hold three is still open", third.waits),
        ("downgrade: yes sends hold three once, unchanged", third.approve),
        ("downgrade: a second yes does not send hold three again", third.once),
        ("downgrade: a late yes does not send hold one again", first.once),
        ("downgrade: a late yes does not send hold two again", second.once),
        ("downgrade: a late yes does not send hold five", fifth.once),
        ("downgrade: a late yes does not send hold six", sixth.moved),
        ("downgrade: client settings stay, requests arrive", kept),
        ("second upgrade: install the candidate", install("second_upgrade", candidate)),
        ("second upgrade: restart", restart),
        ("second upgrade: earlier usage records stay", remembered),
        ("second upgrade: a late yes does not send hold three again", third.once),
        ("second upgrade: a late yes does not send hold six", sixth.moved),
        ("second upgrade: yes sends hold four once, unchanged", fourth.approve),
        ("second upgrade: client settings stay, requests arrive", kept),
        ("time to the first hold, handoff preference confirm", first_holds("confirm")),
        ("time to the first hold, handoff preference advise", first_holds("advise")),
        ("tokenpak-repair: a report without open routes, no change", repair_report),
        ("uninstall --dry-run: a plan for soft and hard, no change", uninstall_reports),
        ("soft uninstall: client settings are as before, data stays", uninstall),
        ("hard uninstall: only files of TokenPak are gone", purge),
    ]
    try:
        for name, action in steps:
            r.check(name, action)
    finally:
        if r.answers():
            try:
                r.run("tokenpak", "stop", "--force", code=None)
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"the proxy was not stopped: {exc}", file=sys.stderr)
    return versions


def prepare(work: Path, candidate: Path, previous: str) -> tuple[Path, Path]:
    """Download, make the environment and set the guard. TokenPak does not run yet."""
    wheels, old = work / "wheels", work / "previous"
    pip = [sys.executable, "-m", "pip", "download", "-q", "--only-binary", ":all:", "-d"]
    wanted = f"tokenpak=={previous}" if previous else "tokenpak"
    for target, what in ((wheels, str(candidate)), (old, wanted)):
        subprocess.run([*pip, str(target), what], check=True, timeout=600, cwd=work)
    (previous_wheel,) = old.glob("tokenpak-*.whl")
    for path in [*old.iterdir()]:  # The two TokenPak files can have the same name.
        if path != previous_wheel and not (wheels / path.name).exists():
            shutil.move(path, wheels)
    for path in wheels.glob("tokenpak-*.whl"):
        path.unlink()
    subprocess.run([sys.executable, "-m", "venv", str(work / "venv")], check=True, timeout=300)
    python = work / "venv" / ("Scripts/python.exe" if WINDOWS else "bin/python")
    where = "import sysconfig; print(sysconfig.get_path('purelib'))"
    packages = subprocess.check_output([str(python), "-I", "-c", where], text=True).strip()
    (Path(packages) / "sitecustomize.py").write_text(GUARD + NOTE, encoding="utf-8")
    return previous_wheel, candidate


def system_version() -> str:
    if sys.platform == "darwin":
        return f"macOS {platform.mac_ver()[0]}"
    if WINDOWS:
        return f"Windows {platform.version()}"
    return platform.platform()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("--candidate", type=Path, required=True, help="the wheel of the build")
    parser.add_argument("--previous", default="", help="a version on PyPI (default: the newest)")
    parser.add_argument("--output", type=Path, required=True, help="the result, a new file")
    args = parser.parse_args(argv)
    candidate = args.candidate.resolve(strict=True)
    server = Server(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with (
        args.output.open("x", encoding="utf-8") as output,
        tempfile.TemporaryDirectory(prefix="tp rehearsal ", ignore_cleanup_errors=True) as folder,
    ):
        work = Path(folder).resolve()
        old, new = prepare(work, candidate, args.previous)
        rehearsal = Rehearsal(work, server.server_port)
        versions = rehearse(rehearsal, old, new)
        results = [entry["result"] for entry in rehearsal.checks]
        report = {
            "schema": 1,
            "system": system_version(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "versions": versions,
            "wheels": {
                key: {"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                for key, path in (("previous", old), ("candidate", new))
            },
            "summary": {key: results.count(key) for key in ("passed", "failed", "not available")},
            "not_shown": NOT_SHOWN,
            "first_hold": rehearsal.times,
            "checks": rehearsal.checks,
        }
        json.dump(report, output, indent=2)
        output.write("\n")
    server.shutdown()
    print("Not shown: " + "; ".join(NOT_SHOWN) + ".")
    print(json.dumps({key: report[key] for key in ("system", "machine", "python", "summary")}))
    return 0 if set(results) == {"passed"} else 1


if __name__ == "__main__":
    sys.exit(main())
