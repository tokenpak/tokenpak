"""A limit that arrives between the decision about an approval and its send stops that send."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time

import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.approvals import ContextApprovals, scope_key
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue
from tokenpak.proxy.tokenpak_guard.pending import PendingStore

from .test_framed_replies import cfg  # noqa: F401
from .test_limits_since_the_question import BIG, Client

APPROVALS = ("yes", "[TPK: allow=once]", "[TPK: allow=session] go", "[TPK: max=$5] yes")
#: What the other request says, and whether an approval can send the held request after it.
OTHERS = {
    "[TPK: max=0_tokens]": False,
    "[TPK: max=$0.0001]": False,
    "[TPK: max=1k]": True,
    "[TPK: estimate]": True,
    "[TPK: max=$4]": True,
}
#: The other request, in a process of its own.
OTHER = """
import sys
from tokenpak.proxy.tokenpak_guard import orchestrator
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

path, model, body = sys.argv[1:]
config = SpendGuardConfig()
config.audit_db_path, config.rolling_caps_enabled = path, False
config.default_context_window_percent = 1
outcome = orchestrator.evaluate(body.encode(), model, "s", {}, config=config)
print(outcome.kind, outcome.body)
"""


@pytest.fixture(params=["open", "expired"])
def approve(request, cfg, monkeypatch):  # noqa: F811
    """Reads an approval of a held request, runs something else, and only then admits it."""
    client = Client(cfg, form="one message")
    held = client.ask()

    def run(reply, between):
        if run.late:
            real = time.time
            monkeypatch.setattr(time, "time", lambda: real() + 700)
        body = client.body([("user", (BIG, reply))])
        read = orchestrator.prepare_inbound(body, client.model, "s", {}, config=cfg).context
        assert read is not None and (read.scope_replay or read.late_pending)
        between()
        # The proxy sends the held bytes, or the request that came with a late approval.
        final = read.scope_replay.raw_request_blob if read.scope_replay else read.forward_body
        return orchestrator.admit_final(read, final, client.model)

    run.client, run.hold, run.late = client, held.pending_id, request.param == "expired"
    return run


def status(cfg, hold):  # noqa: F811
    return PendingStore(cfg.audit_db_path).get_by_id(hold).status


@pytest.mark.parametrize("other", OTHERS)
@pytest.mark.parametrize("reply", APPROVALS)
def test_a_limit_during_an_approval_stops_the_send(cfg, approve, reply, other):  # noqa: F811
    client = approve.client
    if approve.late and other == "[TPK: max=$4]":
        pytest.skip("without an open hold, a limit alone approves its own request")

    def limit():
        answer = client.send([("user", (BIG, other))])
        assert answer.body is None and answer.kind != "cancel"

    outcome = approve(reply, limit)
    assert (outcome.kind, outcome.body) == ("block", None)
    assert outcome.pending_id == approve.hold
    if approve.late and other != "[TPK: estimate]":
        # A request with a limit takes the place of an expired hold.
        assert status(cfg, approve.hold) == "discarded"
        return
    assert status(cfg, approve.hold) in ("pending", "expired")
    key = scope_key("s", client.model, {})
    assert not ContextApprovals(PendingStore(cfg.audit_db_path).path).active(key)
    # The answer names what works now, and only that.
    error = json.loads(outcome.response_body)["error"]
    offered = re.findall(r"^Reply '(.+?)' to send ", error["message"], re.MULTILINE)
    assert bool(offered) is OTHERS[other]
    if other == "[TPK: estimate]":
        assert "yes" not in offered
    if offered:
        client.said = [other, reply]
        assert client.say(offered[0]).body is not None
        assert status(cfg, approve.hold) == "consumed"
    assert flush_audit_queue()
    usage_anchor.reset_for_testing()


@pytest.mark.parametrize("reply", APPROVALS)
def test_nothing_new_during_an_approval_stops_nothing(cfg, approve, reply):  # noqa: F811
    """A limit that the decision used, and one that another request repeats, are not new."""
    client = approve.client
    client.send([("user", (BIG, "[TPK: max=$5]"))])

    def repeat():
        if not approve.late:  # It would take the place of an expired hold.
            assert client.send([("user", (BIG, "[TPK: max=$5]"))]).body is None

    outcome = approve(reply, repeat)
    assert outcome.body is not None
    assert status(cfg, approve.hold) == "consumed"


@pytest.mark.parametrize("other", ["[TPK: max=0_tokens]", "[TPK: estimate]"])
def test_the_limit_comes_from_another_process(cfg, approve, other):  # noqa: F811
    client = approve.client
    # Only the newest text: a complete history is too long for a command line.
    body = client.body([("user", (other,))]).decode()
    shown = []

    def run():
        done = subprocess.run(
            [sys.executable, "-c", OTHER, cfg.audit_db_path, client.model, body],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))},
            capture_output=True,
            text=True,
            timeout=120,
        )
        shown.append(done.stdout.split())
        assert done.returncode == 0, done.stderr[-500:]

    outcome = approve("yes", run)
    if approve.late:  # That process has the real time, in which the hold is still open.
        assert shown[0][1] == "None"
    assert (outcome.kind, outcome.body) == ("block", None), shown
    assert status(cfg, approve.hold) in ("pending", "expired")
