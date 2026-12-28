# SPDX-License-Identifier: Apache-2.0
"""Only a directive that approves its request counts as an approval in the audit."""

import json

import httpx
import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import (
    _isolated,  # noqa: F401
    _Rig,
)

pytestmark = pytest.mark.needs_proxy


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    made = _Rig(tmp_path)
    yield made
    made.close()


def _post(rig: _Rig, content: object, *later: dict) -> None:
    messages = [{"role": "user", "content": content}, *later]
    assert rig.post({"model": "gpt-4o", "messages": messages}).status_code == 200


def _counts(rig: _Rig) -> dict[str, int]:
    url = f"http://127.0.0.1:{rig.proxy.port}/v1/guard/summary"
    return httpx.get(url, trust_env=False).json()["counts"]


@pytest.mark.parametrize("words", ["allow=once", "allow=15m", "bypass", "max=90k_tokens"])
def test_a_directive_that_approves_counts_as_an_approval(rig, words):
    _post(rig, f"[TPK: {words}] go")
    assert rig.audits == ["tip_bypass"]
    assert rig.rows("spend_guard_audit", "reason") == ["tip_bypass:tip_bypass_within_ceiling"]
    assert _counts(rig)["approvals"] == 1


@pytest.mark.parametrize(
    "words",
    ["bogus=123 allow=forever max=notanumber", "allow=forever", "", "bypass=off", "reason=test"],
)
def test_a_directive_that_approves_nothing_is_no_approval(rig, words):
    """The request goes on without it, and the audit keeps what the user wrote."""
    _post(rig, f"[TPK: {words}] go")
    assert json.loads(rig.sent[0])["messages"] == [{"role": "user", "content": "go"}]
    assert rig.audits == ["allow"]
    assert rig.rows("spend_guard_audit", "reason") == ["under_thresholds"]
    assert rig.rows("spend_guard_audit", "tip_directive_json") != [""]
    counts = _counts(rig)
    assert (counts["approvals"], counts["total"]) == (0, 1)


def test_a_refused_directive_is_no_approval(rig):
    """A used directive, and one with other text behind it than before, approve nothing."""
    first = {"type": "text", "text": "[TPK: allow=once] go"}
    _post(rig, [first])
    _post(rig, [first], {"role": "assistant", "content": "ok"})
    _post(rig, [first, {"type": "text", "text": "and more"}])
    assert len(rig.sent) == 3
    assert rig.audits.count("tip_bypass") == 1
    assert _counts(rig)["approvals"] == 1


def test_a_directive_of_a_subagent_is_no_approval(rig):
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": "[TPK: allow=15m] go"}]}
    assert rig.post(body, X_Claude_Code_Agent_Id="a1").status_code == 200
    assert rig.audits == ["allow"]
    assert _counts(rig)["approvals"] == 0


def test_no_directive_writes_no_row(rig):
    _post(rig, "go")
    assert rig.audits == []
    assert _counts(rig)["approvals"] == 0
