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
    batch = json.dumps({"requests": [{"custom_id": "a", "params": REQUEST}] * 2}).encode()
    token = estimator._CREATES_BATCH.set(True)
    try:
        assert projected(tmp_path, batch, "s") == 200
    finally:
        estimator._CREATES_BATCH.reset(token)


def test_a_count_ends_with_the_process(tmp_path):
    """A second process with the same home stands for the proxy after a restart."""
    script = (
        "import sys\n"
        "from tokenpak.proxy.tokenpak_guard import usage_anchor as anchors\n"
        "body, model = sys.argv[1].encode(), sys.argv[2]\n"
        "print(anchors.projection_floor(body, model, 's'))\n"
        "anchors.record_completed(\n"
        "    body, model, 's', {'input_tokens': 9000}, provider='anthropic', started_at=1.0\n"
        ")\n"
        "print(anchors.projection_floor(body, model, 's'))\n"
    )
    home = {name: str(tmp_path) for name in ("TOKENPAK_HOME", "TOKENPAK_COMPANION_JOURNAL_DIR")}
    for _ in range(2):
        done = subprocess.run(
            [sys.executable, "-c", script, BODY.decode(), MODEL],
            env={**os.environ, **home},
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        assert done.stdout.split() == ["0", "9000"]
