# SPDX-License-Identifier: Apache-2.0
"""Rehearse an upgrade and a downgrade with open holds, on macOS, Linux or Windows.

    python scripts/release/upgrade_rehearsal.py --candidate dist/tokenpak-X-py3-none-any.whl
        --output result.json [--previous X.Y.Z]

pip downloads the previous release and the dependencies of both versions first. After that,
each TokenPak process runs in a disposable home, with a provider on this computer and a port
of its own. A guard in the environment refuses every other computer, and port 8766.

The result names each check as ``passed``, ``failed`` or ``not available`` (the previous
release does not have the function). Exit code 0 needs every check to be ``passed``.
This is a script and not a user session: it shows nothing about permission dialogs, the
sleep of the computer, a login, or a real client.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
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
WINDOWS = os.name == "nt"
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


class Provider(BaseHTTPRequestHandler):
    """An Anthropic provider that notes each body."""

    bodies: list[bytes] = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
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
        data = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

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
        self.checks: list[dict] = []
        self.bin = work / "venv" / ("Scripts" if WINDOWS else "bin")
        with socket.create_server(("127.0.0.1", 0)) as free:
            self.port = free.getsockname()[1]
        self.proxy = f"http://127.0.0.1:{self.port}"
        upstream = f"http://127.0.0.1:{provider}"
        system = [r"C:\Windows\System32", r"C:\Windows"] if WINDOWS else ["/usr/bin", "/bin"]
        homes = "HOME USERPROFILE APPDATA LOCALAPPDATA XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME"
        upstreams = "ANTHROPIC ANTHROPIC_MESSAGES GOOGLE GOOGLE_GENERATIVE_AI OPENAI OPENAI_CHAT"
        upstreams += " OPENAI_CODEX OPENAI_RESPONSES PASSTHROUGH"
        # A new environment: nothing of the user, and no real client on PATH.
        keep = ("SYSTEMROOT", "COMSPEC", "PATHEXT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG")
        self.env = {key: os.environ[key] for key in keep if key in os.environ}
        self.env |= dict.fromkeys(homes.split(), str(self.home))
        self.env |= {f"TOKENPAK_UPSTREAM_{name}": upstream for name in upstreams.split()}
        self.env |= {
            "PATH": os.pathsep.join([str(self.bin), *system]),
            "PYTHONUTF8": "1",
            "TOKENPAK_PORT": str(self.port),
            "TOKENPAK_PROXY_URL": self.proxy,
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
        except NotAvailable as exc:
            entry.update(result="not available", detail=str(exc))
        except Exception as exc:  # Each failure belongs in the result.
            entry.update(result="failed", detail=f"{type(exc).__name__}: {exc}")
        entry["seconds"] = round(time.monotonic() - start, 1)
        self.checks.append(entry)
        print(f"{entry['result']:>13}  {name}  {entry['detail']}", flush=True)

    def install(self, wheel: Path) -> str:
        """The documented command, and proof that the files of this wheel are installed."""
        pip = ("python", "-m", "pip", "install", "-q", "--no-index", "--find-links")
        self.run(*pip, str(self.work / "wheels"), "--upgrade", str(wheel))
        # pip keeps an installed version with the same number. Only then this is necessary.
        self.run(*pip, str(self.work / "wheels"), "--force-reinstall", "--no-deps", str(wheel))
        where = "import sysconfig; print(sysconfig.get_path('purelib'))"
        root = Path(self.run("python", "-c", where).strip())
        with zipfile.ZipFile(wheel) as archive:
            names = [name for name in archive.namelist() if name.endswith(".py")]
            assert names and all((root / n).read_bytes() == archive.read(n) for n in names), (
                "the installed files are not those of the wheel"
            )
        return self.run("tokenpak", "--version").strip().splitlines()[-1]

    def request(self, session: str, messages: list[dict]) -> tuple[int, bytes, bytes]:
        body = json.dumps({"model": MODEL, "max_tokens": 16, "messages": messages}).encode()
        headers = {
            "Content-Type": "application/json",
            "anthropic-version": "2023-06-01",
            "x-api-key": "rehearsal",
            "X-Claude-Code-Session-Id": session,
        }
        call = urllib.request.Request(self.proxy + "/v1/messages", body, headers)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(call, timeout=120) as response:
                return response.status, response.read(), body
        except urllib.error.HTTPError as error:
            return error.code, error.read(), body

    def rows(self) -> dict[str, str]:
        """The status of each hold, by session."""
        path = (self.state / "spend_guard.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            return dict(db.execute("SELECT session_id, status FROM pending_requests"))

    def answers(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=2):
                return True
        except OSError:
            return False

    def kill(self) -> None:
        pid = int((self.state / "proxy.pid").read_text(encoding="utf-8").strip())
        os.kill(pid, signal.SIGTERM if WINDOWS else signal.SIGKILL)  # Both end it at once.
        limit = time.monotonic() + 20
        while self.answers():
            assert time.monotonic() < limit, "the proxy still answers after a hard end"
            time.sleep(0.2)


class Hold:
    """One request above the limit of the guard, and the answers to it."""

    def __init__(self, rehearsal: Rehearsal, name: str):
        self.rehearsal, self.name = rehearsal, name
        self.session = f"rehearsal-{name}"
        # Unusual spaces and characters: a body that is written again would be different.
        text = f"hold {name} \u00e9  " + "one more word " * 52_500  # About 92% of the window
        self.messages = [{"role": "user", "content": text}]
        self.body = b""

    def sent(self) -> int:
        return Provider.bodies.count(self.body)

    def open(self, old: bool = False) -> str:
        status, answer, self.body = self.rehearsal.request(self.session, self.messages)
        if old and status == 200:
            self.body = b""  # The later checks of this hold are not available too.
            raise NotAvailable("the previous release does not hold this request")
        assert status == 402 and b"tokenpak_spend_guard_blocked" in answer, (status, answer[:300])
        assert self.sent() == 0, "a held request went to the provider"
        return self.waits()

    def waits(self) -> str:
        if not self.body:
            raise NotAvailable("this hold was not opened")
        rows = {s: status for s, status in self.rehearsal.rows().items() if self.session in s}
        assert list(rows.values()) == ["pending"], f"the hold is {rows}"
        return "open"

    def yes(self) -> int:
        reply = [
            {"role": "assistant", "content": "The request is held."},
            {"role": "user", "content": "yes"},
        ]
        return self.rehearsal.request(self.session, self.messages + reply)[0]

    def approve(self) -> str:
        self.waits()
        assert self.sent() == 0, "it was sent before the approval"
        before = len(Provider.bodies)
        status = self.yes()
        assert (status, self.sent()) == (200, 1), f"HTTP {status}, sent {self.sent()} times"
        assert len(Provider.bodies) == before + 1, "the approval sent another request too"
        return f"sent once, SHA-256 {hashlib.sha256(self.body).hexdigest()[:16]}"

    def once(self) -> str:
        if not self.body:
            raise NotAvailable("this hold was not opened")
        assert self.sent() == 1, f"sent {self.sent()} times before the second answer"
        before = len(Provider.bodies)
        status = self.yes()
        # Any request counts, so that a changed copy of the held request is found too.
        assert len(Provider.bodies) == before, "a second answer sent it again"
        return f"the second answer got HTTP {status}"


def rehearse(r: Rehearsal, previous: Path, candidate: Path) -> dict:
    versions: dict[str, str] = {}

    def install(key: str, wheel: Path):
        def action():
            versions[key] = r.install(wheel)
            return versions[key]

        return action

    def running():
        text = r.run("tokenpak", "restart")
        assert r.answers(), text[-600:]

    def guard():
        for address in ("192.0.2.1", 443), ("127.0.0.1", 8766):
            code = f"import socket; socket.create_connection({address!r}, 2)"
            text = r.run("python", "-c", code, code=1)
            assert "the rehearsal refused" in text, text[-300:]

    settings = r.home / ".claude" / "settings.json"
    mine = {
        settings: b'{\n  "model": "example",\n  "env": {"MINE": "keep"}\n}\n',
        r.home / ".codex" / "config.toml": b'# mine\nmodel = "example"\n',
        r.home / ".aider.conf.yml": b"# mine\r\nmodel: example\r\n",
        r.home / "notes.txt": b"not of TokenPak\n",
    }
    routed: dict[Path, bytes] = {}
    usage: list[int] = []

    def requests_in_usage() -> int:
        report = json.loads(r.run("tokenpak", "usage", "--days", "2", "--json"))
        return report["request_count"]

    def set_up():
        for path, data in mine.items():
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(data)
        r.run("tokenpak", "setup", "--profile", "balanced", "--port", str(r.port), "--yes")
        for client in ("claude-code", "aider"):
            r.run("tokenpak", "integrate", client, "--apply", "--proxy-url", r.proxy)
        routed.update({path: path.read_bytes() for path in mine})
        assert r.proxy.encode() in routed[settings], "no route in the Claude Code settings"
        r.run("tokenpak", "start")

    def normal_request():
        status, answer, body = r.request("rehearsal-normal", [{"role": "user", "content": "hi"}])
        assert status == 200 and b"loopback answer" in answer and body in Provider.bodies, status
        limit = time.monotonic() + 20
        while not (count := requests_in_usage()):
            assert time.monotonic() < limit, "the request is not in the usage"
            time.sleep(0.5)
        usage.append(count)

    def kept():
        changed = [str(p.relative_to(r.home)) for p in mine if p.read_bytes() != routed[p]]
        assert not changed, f"changed: {changed}"
        count = requests_in_usage()
        assert usage and count >= usage[-1], f"{count} requests in the usage, before {usage}"
        usage.append(count)
        return f"{count} requests in the usage"

    def killed():
        r.kill()
        r.run("tokenpak", "start")
        assert r.answers(), "the proxy did not start after a hard end"

    def uninstall():
        r.run("tokenpak", "integrate", "aider", "--revert")  # As docs/offline-repair.md says.
        r.run("tokenpak", "uninstall", "--soft")
        assert not r.answers(), "the proxy still runs"
        assert json.loads(settings.read_bytes()) == json.loads(mine[settings]), "Claude settings"
        changed = [p.name for p, data in mine.items() if p != settings and p.read_bytes() != data]
        assert not changed, f"changed: {changed}"
        assert (r.state / "monitor.db").is_file(), "the usage is gone"

    def purge():
        own = r.state / "mine.txt"
        own.write_bytes(b"not of TokenPak\n")
        # Windows cannot remove tokenpak.exe while it runs, so Python starts the command.
        r.run("python", "-m", "tokenpak", "uninstall", "--hard", "--yes")
        r.run("python", "-c", "import tokenpak", code=1)
        left = [p.name for p, data in mine.items() if p != settings and p.read_bytes() != data]
        assert not left and own.is_file(), f"changed: {left}, own file kept: {own.is_file()}"
        assert json.loads(settings.read_bytes()) == json.loads(mine[settings]), "Claude settings"
        assert not (r.state / "spend_guard.db").exists(), "the holds are still there"

    first, second, third, fourth = (Hold(r, name) for name in ("one", "two", "three", "four"))
    steps = [
        ("previous: install", install("previous", previous)),
        ("the guard refuses other computers and port 8766", guard),
        ("previous: setup, client settings and start", set_up),
        ("previous: a normal request is sent and counted", normal_request),
        ("previous: open hold one", lambda: first.open(old=True)),
        ("previous: open hold two", lambda: second.open(old=True)),
        ("upgrade: install the candidate", install("candidate", candidate)),
        ("upgrade: restart", running),
        ("upgrade: hold one is still open", first.waits),
        ("upgrade: yes sends hold two once, unchanged", second.approve),
        ("upgrade: a second yes does not send hold two again", second.once),
        ("upgrade: usage and client settings stay", kept),
        ("restart with an open hold", running),
        ("restart: hold one is still open", first.waits),
        ("candidate: open hold three", third.open),
        ("hard end of the proxy and start", killed),
        ("hard end: hold three is still open", third.waits),
        ("hard end: yes sends hold one once, unchanged", first.approve),
        ("hard end: a second yes does not send hold one again", first.once),
        ("candidate: open hold four", fourth.open),
        ("downgrade: install the previous release", install("downgrade", previous)),
        ("downgrade: restart", running),
        ("downgrade: hold three is still open", third.waits),
        ("downgrade: yes sends hold three once, unchanged", third.approve),
        ("downgrade: a second yes does not send hold three again", third.once),
        ("downgrade: a late yes does not send hold one again", first.once),
        ("downgrade: a late yes does not send hold two again", second.once),
        ("downgrade: usage and client settings stay", kept),
        ("second upgrade: install the candidate", install("second_upgrade", candidate)),
        ("second upgrade: restart", running),
        ("second upgrade: a late yes does not send hold three again", third.once),
        ("second upgrade: yes sends hold four once, unchanged", fourth.approve),
        ("second upgrade: usage and client settings stay", kept),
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
    (Path(packages) / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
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
            "not_shown": ["real user session", "permission dialogs", "sleep", "login"],
            "checks": rehearsal.checks,
        }
        json.dump(report, output, indent=2)
        output.write("\n")
    server.shutdown()
    print(json.dumps({key: report[key] for key in ("system", "machine", "python", "summary")}))
    return 0 if set(results) == {"passed"} else 1


if __name__ == "__main__":
    sys.exit(main())
