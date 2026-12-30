# SPDX-License-Identifier: Apache-2.0
"""The upgrade rehearsal cannot pass without its checks. No installation, no proxy."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

import pytest

from scripts.release import upgrade_rehearsal as script


@pytest.fixture
def run(tmp_path, monkeypatch):
    wheel = tmp_path / "tokenpak-9.9.9-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    output = tmp_path / "result.json"
    monkeypatch.setattr(script, "prepare", lambda work, candidate, previous: (wheel, wheel))

    def run(*actions):
        def rehearse(rehearsal, old, new):
            for action in actions:
                rehearsal.check("a check", action)
            return {"previous": "1", "candidate": "2"}

        monkeypatch.setattr(script, "rehearse", rehearse)
        return script.main(["--candidate", str(wheel), "--output", str(output)]), output

    return run


def missing():
    raise script.NotAvailable("not in the previous release")


def broken():
    raise AssertionError("sent twice")


def test_the_result_names_the_computer_and_both_versions(run):
    code, output = run(lambda: "fine")
    report = json.loads(output.read_text(encoding="utf-8"))
    assert code == 0
    assert all(report[key] for key in ("system", "machine", "python"))
    assert report["versions"] == {"previous": "1", "candidate": "2"}
    assert report["summary"] == {"passed": 1, "failed": 0, "not available": 0}


@pytest.mark.parametrize(
    ("actions", "results"),
    [
        ((lambda: "", missing), ["passed", "not available"]),
        ((lambda: "", broken), ["passed", "failed"]),
        ((), []),
    ],
)
def test_only_passed_checks_give_exit_code_0(run, actions, results):
    code, output = run(*actions)
    report = json.loads(output.read_text(encoding="utf-8"))
    assert code == 1
    assert [entry["result"] for entry in report["checks"]] == results


def test_a_result_that_cannot_be_written_stops_the_rehearsal(run, tmp_path):
    (tmp_path / "result.json").write_text("an old result", encoding="utf-8")
    with pytest.raises(FileExistsError):
        run(lambda: "")
    assert (tmp_path / "result.json").read_text(encoding="utf-8") == "an old result"


@pytest.mark.parametrize(
    ("event", "args", "refused"),
    [
        ("socket.connect", (None, ("127.0.0.1", 8766)), True),
        ("socket.connect", (None, ("::1", 8766, 0, 0)), True),
        ("socket.bind", (None, ("127.0.0.1", 8766)), True),
        ("socket.connect", (None, ("192.0.2.1", 443)), True),
        ("socket.getaddrinfo", (b"example.com", 443, 0, 0, 0), True),
        ("socket.connect", (None, ("127.0.0.1", 50000)), False),
        ("socket.connect", (None, "/tmp/socket"), False),
        ("socket.getaddrinfo", ("localhost", 50000, 0, 0, 0), False),
    ],
)
def test_the_guard_refuses_other_computers_and_the_default_port(event, args, refused):
    program: dict = {}
    exec(script.GUARD.replace("sys.addaudithook(guard)", ""), program)
    if refused:
        with pytest.raises(OSError, match="rehearsal refused"):
            program["guard"](event, args)
    else:
        program["guard"](event, args)


@pytest.fixture(autouse=True)
def no_bodies(monkeypatch):
    monkeypatch.setattr(script.Provider, "bodies", [])


class _World(script.Rehearsal):
    """A small TokenPak in memory, with real files. One ``fault`` in one ``step`` breaks it."""

    def __init__(self, work, step="", fault=""):
        super().__init__(work, 1)
        self.step, self.fault, self.current = step, fault, ""
        self.patience = 0.0
        self.site = work / "site"
        self.live, self.next, self.requests = {}, 100, set()
        self.holds, self.saved = {}, {}

    def check(self, name, action):
        self.current = name
        if self.broken("lost"):
            self.holds.clear()
        if self.broken("usage database erased"):
            self.requests.clear()
        super().check(name, action)

    def broken(self, fault):
        return self.current == self.step and self.fault == fault

    # The commands.
    def run(self, *command, code=0):
        text = " ".join(command)
        if self.broken(self.fault) and self.fault[:3] == "no " and self.fault[3:] in text:
            return ""
        if "pip install" in text:
            self._install(command)
        elif "sysconfig" in text:
            return str(self.site)
        elif "socket" in text:
            refused = "the rehearsal refused this connection"
            return "a connection" if self.broken("open network") else refused
        elif "import tokenpak" in text:
            assert not (self.site / "tokenpak").exists() or self.broken("no import")
        elif "--version" in text:
            return "tokenpak " + self.version
        elif "integrate" in text:
            self._integrate(command)
        elif command == ("tokenpak-repair",):
            return "run `tokenpak integrate aider --apply`" if self._new() else ""
        elif "usage" in text:
            return json.dumps({"request_count": len(self.requests)})
        elif "uninstall" in text:
            self._uninstall("--hard" in text)
        elif command[1] == "setup":
            assert "TOKENPAK_PORT" not in self.env and "TOKENPAK_PROXY_URL" not in self.env
            profile = "balanced" if self.broken("other profile") else command[3]
            port = 8766 if self.broken("other port") else command[5]
            self.state.mkdir()
            config = f"proxy:\n  port: {port}\n  host: localhost\nprofile: {profile}\n"
            (self.state / "config.yaml").write_text(config)
        elif command[1] in ("start", "restart"):
            if command[1] == "restart" and not self.broken("old process stays"):
                self.live.clear()
            if not self.live or self.broken("old process stays"):
                self._start()
        return ""

    def _new(self):
        return (self.site / "tokenpak/__init__.py").read_text().startswith("new")

    def _install(self, command):
        version = command[-1].split("==")[1]
        assert ("--force-reinstall" in command) == (version == self.version)
        folder = Path(command[command.index("--find-links", 8 + 1) + 1])
        with zipfile.ZipFile(next(folder.glob("*.whl"))) as wheel:
            wheel.extractall(self.site)

    def _start(self):
        self.next += 1
        record = (self.site / "tokenpak-1.dist-info/RECORD").read_bytes()
        if self.broken("other package"):
            record += b"other"
        note = self.work / "started" / str(self.next)
        note.write_text(hashlib.sha256(record).hexdigest())
        self.live[self.next] = self.version + "0" * self.broken("other version")

    def _integrate(self, command):
        name = ".aider.conf.yml" if "aider" in command else ".claude/settings.json"
        path = self.home / name
        original = self.saved.setdefault(path, path.read_bytes())
        if "--revert" in command:
            path.write_bytes(original)
        elif "aider" not in command:
            data = json.loads(original)
            data["env"]["ANTHROPIC_BASE_URL"] = self.proxy
            path.write_text(json.dumps(data))
        else:
            line = "anthropic-api-base: " + self.proxy
            if self._new() and not self.broken("old line"):
                line = f'set-env: ["ANTHROPIC_API_BASE={self.proxy}"]'
            if self.broken("half a route"):
                line = ""
            lines = f"openai-api-base: {self.proxy}/v1\n{line}\n"
            path.write_bytes(original + lines.encode())

    def _uninstall(self, hard):
        self.live.clear()
        path = self.home / ".claude/settings.json"
        path.write_bytes(self.saved[path])
        if hard:
            (self.site / "tokenpak/__init__.py").unlink()
            (self.site / "tokenpak").rmdir()
        if self.broken("too much"):
            (self.home / "notes.txt").write_text("changed")

    # The proxy.
    def health(self):
        pid = max(self.live)
        return {"pid": pid, "version": self.live[pid]}

    def alive(self, pid):
        return pid in self.live

    def answers(self):
        return bool(self.live)

    def kill(self):
        if not self.broken("no kill"):
            self.live.clear()

    def rows(self):
        return {name: status for name, (status, _) in self.holds.items()}

    def records(self):
        return set(self.requests)

    def _deliver(self, body, session=""):
        script.Provider.bodies.append(body)
        if not self.broken("not recorded"):
            self.next += 1
            self.requests.add((self.next, session))

    def send(self, url, content, session):
        body = json.dumps(content).encode()
        if self.broken("edited settings"):
            (self.home / "notes.txt").write_text("changed")
        if self.broken("no delivery"):
            return 200, b"loopback answer", body
        if "one more word" not in str(content):
            self._deliver(body, session)
            return 200, b"loopback answer", body
        if len(content["messages"]) == 1:
            if self.broken("early delivery"):
                self._deliver(json.dumps(content, indent=1).encode())
            if self.broken("no hold"):
                self._deliver(body)
                return 200, b"loopback answer", body
            if not self.broken("not kept"):
                self.holds[session] = ("pending", body)
        else:
            status, held = self.holds[session]
            self.holds[session] = ("consumed", held)
            if self.broken("changed delivery"):
                held = held.replace(b"  ", b" ")
            if status == "pending" or self.broken("double delivery"):
                self._deliver(held)
                if self.broken("double delivery"):
                    self._deliver(held)
                return 200, b"", body
        return 402, b"tokenpak_spend_guard_blocked", body


def _rehearse(tmp_path, monkeypatch, step="", fault="", numbers=("1", "2"), old="old"):
    monkeypatch.setattr(script, "WORDS", 2)
    wheels = []
    for name, number in zip((old, "new"), numbers):
        wheel = tmp_path / name / f"tokenpak-{number}-py3-none-any.whl"
        wheel.parent.mkdir()
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr("tokenpak/__init__.py", name)
            archive.writestr("tokenpak-1.dist-info/RECORD", name)
        wheels.append(wheel)
    work = tmp_path / "work"
    work.mkdir()
    world = _World(work, step, fault)
    script.rehearse(world, *wheels)
    return {entry["check"]: entry for entry in world.checks}


@pytest.mark.parametrize("numbers", [("1", "2"), ("1", "1")])
def test_a_sound_upgrade_passes_each_check(tmp_path, monkeypatch, numbers):
    checks = _rehearse(tmp_path, monkeypatch, numbers=numbers)
    assert [e for e in checks.values() if e["result"] != "passed"] == []
    # Each check has a fault below, so that none of them can pass without a proof.
    assert set(checks) == {step for step, _ in FAULTS}


RESTART = ("no restart", "old process stays", "other package", "other version")
FAULTS = [
    (step, fault)
    for steps, faults in {
        (
            "previous: install",
            "upgrade: install the candidate",
            "downgrade: install the previous release",
            "second upgrade: install the candidate",
        ): ("no pip install",),
        ("the guard refuses other computers and port 8766",): ("open network",),
        ("previous: setup and start",): (
            "no setup",
            "other profile",
            "other port",
            "no start",
            "other package",
        ),
        ("previous: connect Claude Code, a request arrives",): ("no integrate", "no delivery"),
        ("previous: connect Aider, requests arrive",): (
            "no integrate",
            "half a route",
            "no delivery",
        ),
        ("previous: a normal request is sent and counted",): ("no delivery", "not recorded"),
        ("previous: open hold one", "previous: open hold two"): ("early delivery", "not kept"),
        ("candidate: open hold three", "candidate: open hold four"): (
            "early delivery",
            "not kept",
            "no hold",
        ),
        ("upgrade: restart", "downgrade: restart", "second upgrade: restart"): RESTART,
        ("restart with an open hold",): RESTART,
        ("hard end of the proxy and start",): ("no kill", "no start", "other package"),
        (
            "upgrade: hold one is still open",
            "restart: hold one is still open",
            "hard end: hold three is still open",
            "downgrade: hold three is still open",
        ): ("lost",),
        (
            "upgrade: yes sends hold two once, unchanged",
            "hard end: yes sends hold one once, unchanged",
            "downgrade: yes sends hold three once, unchanged",
            "second upgrade: yes sends hold four once, unchanged",
        ): ("lost", "no delivery", "double delivery", "changed delivery"),
        (
            "upgrade: a second yes does not send hold two again",
            "hard end: a second yes does not send hold one again",
            "downgrade: a second yes does not send hold three again",
            "downgrade: a late yes does not send hold one again",
            "downgrade: a late yes does not send hold two again",
            "second upgrade: a late yes does not send hold three again",
        ): ("double delivery",),
        (
            "upgrade: earlier usage records stay",
            "downgrade: earlier usage records stay",
            "second upgrade: earlier usage records stay",
        ): ("usage database erased", "no usage"),
        (
            "upgrade: client settings stay, requests arrive",
            "downgrade: client settings stay, requests arrive",
            "second upgrade: client settings stay, requests arrive",
        ): ("no delivery", "edited settings"),
        ("upgrade: older Aider settings can be repaired",): (
            "no integrate",
            "no tokenpak-repair",
            "old line",
        ),
        ("soft uninstall: client settings are as before, data stays",): (
            "no uninstall",
            "no integrate",
            "too much",
            "usage database erased",
        ),
        ("hard uninstall: only files of TokenPak are gone",): ("no uninstall", "too much"),
    }.items()
    for step in steps
    for fault in faults
]


@pytest.mark.parametrize(("step", "fault"), FAULTS)
def test_one_broken_step_fails_its_check(tmp_path, monkeypatch, step, fault):
    checks = _rehearse(tmp_path, monkeypatch, step, fault)
    first = next(name for name, entry in checks.items() if entry["result"] != "passed")
    assert first == step
    expected = "not available" if fault == "no hold" and "previous" in step else "failed"
    assert checks[step]["result"] == expected


@pytest.mark.parametrize("name", ["one", "two"])
def test_a_previous_release_without_holds_is_no_pass(tmp_path, monkeypatch, name):
    checks = _rehearse(tmp_path, monkeypatch, f"previous: open hold {name}", "no hold")
    results = {check: e["result"] for check, e in checks.items() if f"hold {name}" in check}
    assert set(results.values()) == {"not available"}
    others = [e["result"] for check, e in checks.items() if check not in results]
    assert set(others) == {"passed"}


def test_the_note_of_a_process_names_its_package(tmp_path, monkeypatch):
    site = tmp_path / "venv" / "site"
    record = site / "tokenpak-1.dist-info" / "RECORD"
    record.parent.mkdir(parents=True)
    record.write_bytes(b"files")
    (tmp_path / "started").mkdir()
    monkeypatch.setattr(script.sys, "prefix", str(tmp_path / "venv"))
    exec(script.NOTE, {"__file__": str(site / "sitecustomize.py"), "sys": script.sys})
    (note,) = (tmp_path / "started").iterdir()
    assert note.name == str(script.os.getpid())
    assert note.read_text() == hashlib.sha256(b"files").hexdigest()


def test_a_process_is_alive_until_it_ends(tmp_path):
    world = script.Rehearsal(tmp_path, 1)
    child = script.subprocess.Popen(
        [script.sys.executable, "-c", "input()"], stdin=script.subprocess.PIPE
    )
    try:
        assert world.alive(child.pid)
        world.patience = 0.0
        with pytest.raises(AssertionError, match="still runs"):
            world.ended(child.pid)
    finally:
        child.kill()
        child.wait()
    assert not world.alive(child.pid)
