# SPDX-License-Identifier: Apache-2.0
"""The start of a proxy reports the lost requests, not those of another live proxy.

The other proxies are real processes on the same ledger. Containers can share a ledger
and have the same process ID, so some of them say that they have the number of another.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest

from tokenpak.proxy import execution_ledger as el
from tokenpak.proxy import server

PROXY = """
import os, sys
from tokenpak.proxy import execution_ledger as el
number, plan = int(sys.argv[1]), sys.argv[2]
if number:
    os.getpid = lambda: number
print(",".join(p["tip_plan_id"] for p in el.recover_orphaned_plans()))
if plan:
    el.begin_plan(plan, request_id="r")
print("ready", flush=True)
sys.stdin.read()
"""


class Proxy:
    """A process that does what a proxy does at its start and with one request."""

    def __init__(self, plan="", number=0):
        command = [sys.executable, "-c", PROXY, str(number), plan]
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.reported = self.process.stdout.readline().strip()
        assert self.process.stdout.readline().strip() == "ready"

    def kill(self):
        self.process.kill()
        self.process.communicate(timeout=20)


@pytest.fixture
def proxy(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_ENABLED", "1")
    started = []

    def start(*args, **kwargs):
        started.append(Proxy(*args, **kwargs))
        return started[-1]

    yield start
    for item in started:
        item.kill()


def reported():
    """What a start in this process reports."""
    return [plan["tip_plan_id"] for plan in el.recover_orphaned_plans()]


def status(plan):
    return el.lookup_plan(plan)["status"]


def test_a_second_proxy_leaves_the_request_of_a_live_one(proxy):
    first = proxy("live")
    assert reported() == [] and status("live") == "in_flight"
    first.kill()
    assert reported() == ["live"]
    assert el.check_restart_recovered_failure("live") is not None


def test_only_the_lost_request_is_reported_while_another_proxy_is_alive(proxy):
    lost = proxy("lost")
    proxy("live")
    lost.kill()
    assert reported() == ["lost"]
    assert (status("lost"), status("live")) == ("failed", "in_flight")


def test_the_same_process_id_in_two_containers(proxy):
    first = proxy("one", number=7)
    second = proxy("two", number=7)
    assert second.reported == ""
    first.kill()
    assert reported() == ["one"] and status("two") == "in_flight"
    second.kill()
    assert reported() == ["two"]


def test_a_process_id_that_is_used_again_does_not_hide_a_lost_request(proxy):
    proxy("lost", number=7).kill()
    again = proxy("live", number=7)
    assert again.reported == "lost"
    assert reported() == [] and status("live") == "in_flight"


def test_a_live_process_that_is_no_proxy_does_not_hide_a_lost_request(proxy):
    proxy("lost", number=os.getppid()).kill()
    assert reported() == ["lost"]


def test_rows_without_a_process_id_are_reported(proxy, tmp_path):
    for plan in ("a", "b"):
        el.begin_plan(plan)
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        conn.execute("UPDATE execution_plans SET pid=0")
    assert reported() == ["a", "b"]


def test_a_second_server_in_one_process_leaves_its_requests(proxy):
    assert reported() == []
    el.begin_plan("live")
    assert reported() == [] and status("live") == "in_flight"
    assert proxy().reported == "" and status("live") == "in_flight"


def test_without_locks_every_open_request_is_reported(proxy, monkeypatch):
    """A lost request must not stay hidden, so doubt counts as lost."""
    proxy("live")

    def refuse(*_):
        raise OSError(95, "not supported")

    if sys.platform == "win32":
        import msvcrt

        monkeypatch.setattr(msvcrt, "locking", refuse)
    else:
        import fcntl

        monkeypatch.setattr(fcntl, "lockf", refuse)
    assert reported() == ["live"]


def test_a_request_that_ends_meanwhile_is_not_reported(proxy, monkeypatch):
    proxy("plan", number=7).kill()
    real = el._gone

    def gone(path, numbers):
        found = real(path, numbers)
        el.fail_plan("plan", reason="other")
        return found

    monkeypatch.setattr(el, "_gone", gone)
    assert reported() == []
    assert el.lookup_plan("plan")["failure_reason"] == "other"


def lost_without_a_lock(tmp_path, plan):
    """An open request of a proxy of an older version, which holds no lock."""
    el.begin_plan(plan)
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        conn.execute("UPDATE execution_plans SET pid=7 WHERE tip_plan_id=?", (plan,))


def test_a_lock_file_that_cannot_be_opened_does_not_stop_the_recovery(proxy, tmp_path):
    proxy("lost").kill()
    (tmp_path / "ledger.db.lock").unlink()
    (tmp_path / "ledger.db.lock").mkdir()
    assert reported() == ["lost"]
    el.begin_plan("next")
    assert status("next") == "in_flight"


@pytest.mark.parametrize("fails", [False, True])
def test_a_later_lost_request_of_the_same_owner_is_reported(proxy, tmp_path, fails):
    """This process stays alive, so it must give the lock of the lost owner back."""
    lost_without_a_lock(tmp_path, "first")
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        if fails:
            conn.execute(
                "CREATE TRIGGER full BEFORE UPDATE ON execution_plans "
                "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
            )
    assert reported() == ([] if fails else ["first"])
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        conn.execute("DROP TRIGGER IF EXISTS full")
    lost_without_a_lock(tmp_path, "later")
    el.begin_plan("live")
    assert proxy().reported == ("first,later" if fails else "later")
    assert status("live") == "in_flight"


def test_a_failed_start_with_the_same_process_id_does_not_hide_a_lost_request(proxy, tmp_path):
    proxy("lost", number=7).kill()
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        conn.execute(
            "CREATE TRIGGER full BEFORE UPDATE ON execution_plans "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END"
        )
    assert proxy(number=7).reported == ""
    with closing(sqlite3.connect(tmp_path / "ledger.db")) as conn, conn:
        conn.execute("DROP TRIGGER full")
    assert reported() == ["lost"]


def test_a_live_plan_of_another_proxy_is_answered_until_it_ends(proxy):
    first = proxy("plan")
    assert reported() == []
    before = el.lookup_plan("plan")
    for _ in range(2):
        assert el.check_restart_recovered_failure("plan")["live"] is True
        assert el.begin_plan("plan", request_id="again") is False
    assert el.lookup_plan("plan") == before
    first.kill()  # Now it is lost: one answer, and then the client may send it again.
    assert el.check_restart_recovered_failure("plan")["live"] is False
    assert el.check_restart_recovered_failure("plan") is None
    assert el.begin_plan("plan") is True and status("plan") == "in_flight"


def test_a_plan_of_this_proxy_can_be_sent_again(proxy):
    assert reported() == []
    assert el.begin_plan("plan", request_id="one") is True
    assert el.check_restart_recovered_failure("plan") is None
    assert el.begin_plan("plan", request_id="two") is True
    assert el.lookup_plan("plan")["request_id"] == "two"


@pytest.mark.parametrize("late", [False, True], ids=["at-ingress", "before-the-send"])
def test_a_retry_through_the_second_proxy_is_not_sent(proxy, recording_proxy, monkeypatch, late):
    proxy("shared-1")
    assert reported() == []
    if late:  # The other proxy began it while this one still worked on the request.
        monkeypatch.setattr(
            server, "_execution_ledger_check_restart_recovered_failure", lambda plan: None
        )
    body = {
        "model": "claude-sonnet-4-6",
        "max_tokens": 9,
        "messages": [{"role": "user", "content": "Hello"}],
    }

    headers = {"x-api-key": "k", "anthropic-version": "2023-06-01"}

    def send(plan):
        return recording_proxy.send("POST", "/v1/messages", body, headers | {"X-TIP-Plan-ID": plan})

    answer = send("shared-1")
    error = json.loads(answer.body)["error"]
    assert answer.status == 502 and error["type"] == "proxy_restart_detected"
    assert error["retryable"] is False and error["tip_plan_id"] == "shared-1"
    assert "Another TokenPak proxy" in error["message"]
    assert recording_proxy.received == [] and status("shared-1") == "in_flight"
    assert send("other").status == 200 and len(recording_proxy.received) == 1


def test_an_answer_does_not_hide_other_requests_of_the_same_owner(proxy, tmp_path):
    assert reported() == []
    for plan in ("asked", "other"):
        lost_without_a_lock(tmp_path, plan)
    assert el.check_restart_recovered_failure("asked")["live"] is False
    assert proxy().reported == "other"


def test_two_paths_to_one_ledger_have_one_lock(proxy, tmp_path, monkeypatch):
    first = proxy("live")
    try:
        (tmp_path / "alias.db").symlink_to(tmp_path / "ledger.db")
    except OSError:
        pytest.skip("this user may make no links")
    monkeypatch.setenv("TOKENPAK_EXECUTION_LEDGER_DB", str(tmp_path / "alias.db"))
    assert reported() == [] and status("live") == "in_flight"
    first.kill()
    assert reported() == ["live"]
