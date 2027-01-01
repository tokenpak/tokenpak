# SPDX-License-Identifier: Apache-2.0
"""A held request and its answer, for each shape of a request, each setting and each limit.

Each test compares two things: what the provider got, and what the database of the guard says.
"""

from __future__ import annotations

import http.client
import json
import sqlite3
from contextlib import closing
from typing import Any

import pytest

from tests.proxy.test_handoff_transfer import guarded_loopback_proxy  # noqa: F401
from tokenpak.proxy.tokenpak_guard import rolling_caps, usage_anchor
from tokenpak.proxy.tokenpak_guard.contracts import RiskEstimate, TIPDirective
from tokenpak.proxy.tokenpak_guard.estimator import estimate
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig, decide

pytestmark = pytest.mark.needs_proxy

LARGE = "ledger " * 22_000  # Above the limits of ``guarded_loopback_proxy``.
TASK = "Rewrite the invoice."
SKIP = "[TPK: allow=once reroute=skip] continue"
CALL = {"call_id": "call_1", "name": "read"}
TOOL = {"name": "read", "description": "Read a file.", "parameters": {"type": "object"}}

EASY = {"role": "user", "content": TASK}
CHAT_CALL = {"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}
RESPONSES = {"model": "gpt-4o", "max_output_tokens": 32}
CHAT = {"model": "gpt-4o", "max_tokens": 32}
MESSAGES = {"model": "claude-sonnet-4-6", "max_tokens": 32}

#: The path of a request, and the request. Some have their large part in the result of a tool.
SHAPES: dict[str, tuple[str, dict[str, Any]]] = {
    "responses text": ("/v1/responses", {**RESPONSES, "input": f"{LARGE}\n{TASK}"}),
    "responses list": (
        "/v1/responses",
        {
            **RESPONSES,
            "input": [
                {"type": "message", "role": "user", "content": "Read the ledger."},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": LARGE}],
                },
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": TASK}],
                },
            ],
        },
    ),
    "responses tool": (
        "/v1/responses",
        {
            **RESPONSES,
            "tools": [{"type": "function", **TOOL}],
            "input": [
                {"type": "message", "role": "user", "content": TASK},
                {"type": "function_call", **CALL, "arguments": "{}"},
                {"type": "function_call_output", "call_id": "call_1", "output": LARGE},
            ],
        },
    ),
    "responses custom tool": (
        "/v1/responses",
        {
            **RESPONSES,
            "tools": [{"type": "custom", "name": "read", "description": "Read a file."}],
            "input": [
                {"type": "message", "role": "user", "content": TASK},
                {"type": "custom_tool_call", **CALL, "input": "ledger.py"},
                {"type": "custom_tool_call_output", "call_id": "call_1", "output": LARGE},
            ],
        },
    ),
    "chat": (
        "/v1/chat/completions",
        {**CHAT, "messages": [EASY, {"role": "assistant", "content": LARGE}, EASY]},
    ),
    "chat tool": (
        "/v1/chat/completions",
        {
            **CHAT,
            "tools": [{"type": "function", "function": TOOL}],
            "messages": [
                EASY,
                {"role": "assistant", "content": None, "tool_calls": [CHAT_CALL]},
                {"role": "tool", "tool_call_id": "call_1", "content": LARGE},
            ],
        },
    ),
    "messages": (
        "/v1/messages",
        {**MESSAGES, "messages": [EASY, {"role": "assistant", "content": LARGE}, EASY]},
    ),
    "messages tool": (
        "/v1/messages",
        {
            **MESSAGES,
            "tools": [{"name": "read", "input_schema": {"type": "object"}}],
            "messages": [
                EASY,
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "t1", "name": "read", "input": {}}],
                },
                {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": LARGE}],
                },
            ],
        },
    ),
}


class _Client:
    def __init__(self, server: Any, shape: str = "messages") -> None:
        usage_anchor.reset_for_testing()  # The count of an answer in an earlier test.
        self.server = server
        self.path, self.request = SHAPES[shape]
        self.items = "input" if "input" in self.request else "messages"

    def send(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=20)
        headers = {"Content-Type": "application/json", "X-Claude-Code-Session-Id": "one"}
        if self.path == "/v1/messages":
            headers["x-api-key"] = "synthetic"
        else:
            headers["Authorization"] = "Bearer sk" + "-synthetic"
        connection.request("POST", self.path, json.dumps(request), headers)
        response = connection.getresponse()
        answer = response.status, json.loads(response.read())
        connection.close()
        return answer

    def answer(self, words: str) -> tuple[int, dict[str, Any]]:
        """The answer of the user behind the whole conversation."""
        before = self.request[self.items]
        if isinstance(before, str):
            return self.send({**self.request, "input": words})
        item = {"type": "message"} if self.items == "input" else {}
        more = [
            {**item, "role": "assistant", "content": "The request is held."},
            {**item, "role": "user", "content": words},
        ]
        return self.send({**self.request, self.items: [*before, *more]})

    def held(self) -> list[str]:
        """The state of each hold, the oldest first."""
        if not self.server.audit_db.exists():
            return []
        with closing(sqlite3.connect(self.server.audit_db)) as conn:
            rows = conn.execute("SELECT status FROM pending_requests ORDER BY created_at")
            return [status for (status,) in rows]

    def sent(self) -> list[Any]:
        """Each large request that the provider got."""
        bodies = [json.loads(request.content) for request in self.server.received]
        return [body for body in bodies if "ledger ledger" in json.dumps(body)]


@pytest.mark.parametrize("words", ["yes", "no", "[TPK: allow=once]", "[TPK: cancel]"])
@pytest.mark.parametrize("shape", SHAPES)
def test_each_shape_of_a_request_is_sent_once_or_never(
    guarded_loopback_proxy,  # noqa: F811
    shape,
    words,
):
    client = _Client(guarded_loopback_proxy, shape)
    status, body = client.send(client.request)
    assert (status, client.held(), client.sent()) == (402, ["pending"], [])
    assert body["error"]["pending_id"]
    approved = words in ("yes", "[TPK: allow=once]")
    wanted = [client.request] if approved else []
    assert client.answer(words)[0] == 200
    assert (client.held(), client.sent()) == (["consumed" if approved else "discarded"], wanted)
    client.answer(words)  # The same answer once more.
    assert client.sent() == wanted


#: What applies for each written preference.
PREFERENCES = {None: "", "advise": "advise", "confirm": "confirm", "auto": "confirm"}
PREFERENCES["always"] = "advise"  # Not a known one.


@pytest.mark.parametrize("words", ["yes", "no"])
@pytest.mark.parametrize("preference", PREFERENCES)
@pytest.mark.parametrize("policy", [None, "off", "advise", "enforce"])
def test_no_setting_of_the_handoff_sends_a_request_twice(
    guarded_loopback_proxy,  # noqa: F811
    tmp_path,
    policy,
    preference,
    words,
):
    path = tmp_path / "config.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    names = {"mode": policy, "handoff_mode": preference}
    settings["reroute"] = {name: value for name, value in names.items() if value}
    path.write_text(json.dumps(settings), encoding="utf-8")
    client = _Client(guarded_loopback_proxy)
    status, body = client.send(client.request)
    assert (status, client.sent()) == (402, [])
    if policy == "enforce":  # A pause and no hold: an answer in words sends nothing.
        assert (body["error"]["type"], client.held()) == ("tokenpak_reroute_recommended", [])
        assert client.answer(words)[0] == 402 and client.sent() == []
        return
    applies = "" if policy == "off" else PREFERENCES[preference]
    assert body["error"].get("handoff", {}).get("effective", "") == applies
    assert client.held() == ["pending"]
    assert client.answer(words)[0] == 200
    sent = [client.request] if words == "yes" else []
    assert (client.held(), client.sent()) == (["consumed" if sent else "discarded"], sent)
    assert client.answer(words)[0] == 402
    assert (client.held()[1:], client.sent()) == (["pending"], sent)


# ---------------------------------------------------------------------------
# One below, at and one above each limit of tokens. The dollars have tests of their own
# in tests/proxy/spend_guard/test_money_at_limits.py.
# ---------------------------------------------------------------------------


def _risk(model: str, tokens: int) -> RiskEstimate:
    return RiskEstimate(
        model=model,
        current_context_tokens=0,
        request_tokens=tokens,
        projected_input_tokens=tokens,
        projected_output_tokens=0,
        projected_cost_usd=0.0,
        cache_hit_ratio=0.0,
    )


AROUND = pytest.mark.parametrize("more", [-1, 0, 1], ids=["below", "at", "above"])
OFF = {"block_tokens": 900_000, "hard_block_tokens": 900_000}
GPT, WINDOW = "gpt-6.3-astra", 100_000


@AROUND
@pytest.mark.parametrize(
    "limits, model, window, answer",
    [
        ({"default_context_window_percent": 1}, MESSAGES["model"], WINDOW, "block"),
        ({"hard_stop_context_window_percent": 1}, MESSAGES["model"], WINDOW, "hard_block"),
        ({"block_tokens": 1_000}, "unknown", None, "block"),
        ({"hard_block_tokens": 1_000}, "unknown", None, "hard_block"),
        ({"user_block_tokens": 1_000}, GPT, WINDOW, "block"),
        ({"user_hard_block_tokens": 1_000}, GPT, WINDOW, "hard_block"),
    ],
    ids=["hold", "stop", "hold-tokens", "stop-tokens", "own-hold", "own-stop"],
)
def test_a_limit_of_tokens_is_reached_at_the_limit(limits, model, window, answer, more):
    risk = _risk(model, 1_000 + more)
    config = SpendGuardConfig(**{"warn_tokens": 900_000, **OFF, **limits})
    decision = decide(risk, config, model_max_context_tokens=window)
    assert decision.decision == ("allow" if more < 0 else answer)
    assert decision.requires_approval == (more >= 0 and answer == "block")
    # An approval lifts a hold, and never a stop.
    approved = decide(
        risk, config, TIPDirective(allow_scope="once"), model_max_context_tokens=window
    )
    stopped = more >= 0 and answer == "hard_block"
    assert (approved.decision == "hard_block") == stopped
    assert (approved.decision in ("allow", "warn")) == (not stopped)


@AROUND
def test_the_tokens_of_a_directive_allow_its_number(more):
    risk = _risk("unknown", 1_000 + more)
    decision = decide(risk, SpendGuardConfig(**OFF), TIPDirective(max_tokens=1_000))
    assert (decision.reason == "projected_exceeds_tip_ceiling") == (more > 0)


@AROUND
@pytest.mark.parametrize("scope", ["agent", "fleet"])
def test_a_rolling_cap_of_tokens_allows_the_cap(tmp_monitor_db, scope, more):
    config = rolling_caps.RollingCapsConfig(**{f"per_{scope}_max_tokens_total": 1_000})
    rolling_caps.record_session_agent("s", "a")
    rolling_caps.admit_pending_spend("a", 0.0, 600, 0)
    breach = rolling_caps.check_rolling_caps("a", 0.0, 300 + more, 100, 0, config)
    assert (breach is not None) == (more > 0)


@AROUND
@pytest.mark.parametrize("answer", ["hold", "stop"])
def test_a_request_around_a_limit_is_sent_held_or_refused(
    guarded_loopback_proxy,  # noqa: F811
    monkeypatch,
    answer,
    more,
):
    """1% of the window of the model is 2,000 tokens. The request has one more or one less."""
    stop = "100" if answer == "hold" else "1"
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", stop)
    client = _Client(guarded_loopback_proxy)
    client.request = {**MESSAGES, "model": "claude-sonnet-4-5"}
    for words in range(1, 3_000):
        client.request["messages"] = [{"role": "user", "content": "ledger ledger" + "aaaa" * words}]
        found = estimate(json.dumps(client.request).encode(), "claude-sonnet-4-5")
        if found.projected_input_tokens >= 2_000 + more:
            break
    assert found.projected_input_tokens == 2_000 + more
    status, body = client.send(client.request)
    held = more >= 0 and answer == "hold"
    assert status == (200 if more < 0 else 402), found
    assert (len(client.sent()), client.held()) == (more < 0, ["pending"] if held else [])
    client.answer("yes")  # It is a few tokens longer than the request.
    assert client.sent() == ([client.request] if more < 0 or held else [])
