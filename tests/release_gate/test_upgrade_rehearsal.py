# SPDX-License-Identifier: Apache-2.0
"""The upgrade rehearsal cannot pass without its checks. No installation, no proxy."""

from __future__ import annotations

import json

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


class _Proxy:
    """Answers as told, and sends the held body ``copies`` times."""

    def __init__(self, status=402, copies=1):
        self.status, self.copies, self.held, self.state = status, copies, b"", {}

    def request(self, session, messages):
        body = json.dumps(messages).encode()
        if len(messages) == 1:
            self.held, self.state = body, {session: "pending"}
            return self.status, b"tokenpak_spend_guard_blocked", body
        script.Provider.bodies.extend([self.held] * self.copies)
        return 200, b"", body

    def rows(self):
        return self.state


@pytest.fixture(autouse=True)
def no_bodies(monkeypatch):
    monkeypatch.setattr(script.Provider, "bodies", [])


def test_a_hold_is_approved_once_only():
    hold = script.Hold(_Proxy(), "one")
    hold.open()
    hold.approve()
    with pytest.raises(AssertionError, match="sent it again"):
        hold.once()


@pytest.mark.parametrize("copies", [0, 2])
def test_an_approval_needs_exactly_one_delivery(copies):
    hold = script.Hold(_Proxy(copies=copies), "one")
    hold.open()
    with pytest.raises(AssertionError, match=f"sent {copies} times"):
        hold.approve()


def test_a_function_that_the_previous_release_lacks_is_no_pass():
    hold = script.Hold(_Proxy(status=200), "one")
    with pytest.raises(script.NotAvailable):
        hold.open(old=True)
    for later in (hold.waits, hold.approve, hold.once):
        with pytest.raises(script.NotAvailable):
            later()
    with pytest.raises(AssertionError):
        hold.open()
    with pytest.raises(script.NotAvailable):
        script.Hold(_Proxy(), "two").waits()


@pytest.mark.parametrize("state", [{}, {"rehearsal-one": "consumed"}])
def test_a_lost_hold_is_found(state):
    proxy = _Proxy()
    hold = script.Hold(proxy, "one")
    hold.open()
    proxy.state = state
    with pytest.raises(AssertionError, match="the hold is"):
        hold.waits()
