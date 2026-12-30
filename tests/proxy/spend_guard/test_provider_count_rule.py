# SPDX-License-Identifier: Apache-2.0
"""When the guard only estimates: "Provider counts and estimates" in docs/tokenpak-guard.md."""

import json
import os
import subprocess
import sys

import pytest

from tokenpak.proxy.tokenpak_guard import estimator, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

MODEL = "claude-opus-5-5"
REQUEST = {
    "model": MODEL,
    "max_tokens": 10,
    "messages": [{"role": "user", "content": "x" * 400}],
}
BODY = json.dumps(REQUEST).encode()


@pytest.fixture(autouse=True)
def _no_anchors():
    usage_anchor.reset_for_testing()
    yield
    usage_anchor.reset_for_testing()


def count(session: str) -> None:
    usage_anchor.record_completed(
        BODY, MODEL, session, {"input_tokens": 9_000}, provider="anthropic", started_at=1.0
    )


def projected(tmp_path, body: bytes, session: str) -> int:
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    outcome = orchestrator.evaluate(body, MODEL, session, {}, config=config)
    assert outcome.kind == "forward"
    return outcome.decision.risk.projected_input_tokens


@pytest.mark.parametrize("session, tokens", [("s", 9_000), ("", 100)])
def test_a_count_needs_a_session_id(tmp_path, session, tokens):
    count(session)
    assert projected(tmp_path, BODY, session) == tokens


def test_a_batch_only_has_estimates(tmp_path):
    count("s")
    requests = [{"custom_id": name, "params": REQUEST} for name in ("a", "b")]
    batch = json.dumps({"requests": requests}).encode()
    token = estimator._CREATES_BATCH.set(True)
    try:
        assert projected(tmp_path, batch, "s") == 200
    finally:
        estimator._CREATES_BATCH.reset(token)


# Starts and stops a real proxy without a request. Only this PC can be reached.
RUN = """
import socket, sys
lookup, connect = socket.getaddrinfo, socket.socket.connect
def local(host):
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise OSError("no request leaves this PC")
def getaddrinfo(host, *args, **kwargs):
    local(host)
    return lookup(host, *args, **kwargs)
def guarded(self, address):
    local(address[0])
    return connect(self, address)
socket.getaddrinfo, socket.socket.connect = getaddrinfo, guarded
from tokenpak.proxy.server import ProxyServer
from tokenpak.proxy.tokenpak_guard import usage_anchor as anchors
body, model = sys.argv[1].encode(), sys.argv[2]
proxy = ProxyServer(port=0)
proxy.start(blocking=False)
try:
    print("held", anchors.projection_floor(body, model, "s"))
    usage = {"input_tokens": 9000}
    anchors.record_completed(body, model, "s", usage, provider="anthropic", started_at=1.0)
    print("held", anchors.projection_floor(body, model, "s"))
finally:
    proxy.stop()
"""


def test_a_count_ends_with_a_restart_of_the_proxy(tmp_path):
    home = {name: str(tmp_path) for name in ("TOKENPAK_HOME", "TOKENPAK_COMPANION_JOURNAL_DIR")}
    for _ in range(2):
        done = subprocess.run(
            [sys.executable, "-c", RUN, BODY.decode(), MODEL],
            env={**os.environ, **home},
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert done.returncode == 0, done.stderr
        held = [line for line in done.stdout.splitlines() if line.startswith("held")]
        assert held == ["held 0", "held 9000"]
