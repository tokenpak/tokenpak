# SPDX-License-Identifier: Apache-2.0
"""How often a user is asked again after an approval, in one fixed and synthetic run.

The numbers belong to this script and say nothing about real work. They change when the guard
asks more often or less often than before, and that is what the test is for.
"""

from __future__ import annotations

import random
from collections import Counter
from typing import Any

import httpx
import pytest

from tokenpak.proxy.tokenpak_guard import orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import reset_schema_cache_for_testing

pytestmark = pytest.mark.needs_proxy

SESSIONS = 5
QUESTIONS = 2  # In each session.
STEPS = 5  # Tool calls of the agent behind each question.
#: About 2,900 tokens. The limit is 1% of the window, 2,000 tokens.
TEXT = " ".join(f"{random.Random(n).getrandbits(32):08x}" for n in range(1_300))


class _Agent:
    """A coding client: it sends its whole conversation, and runs the tools of an answer."""

    def __init__(self, proxy: Any, session: str, words: str, held: Counter) -> None:
        self.proxy, self.session, self.words, self.held = proxy, session, words, held
        self.messages: list[dict[str, Any]] = [
            {"role": "user", "content": "Read the report."},
            {"role": "assistant", "content": TEXT},
        ]

    def send(self) -> Any:
        body = {"model": "claude-sonnet-4-5", "max_tokens": 32, "messages": self.messages}
        headers = {"x-api-key": "synthetic", "X-Claude-Code-Session-Id": self.session}
        return self.proxy.send("POST", "/v1/messages", body, headers)

    def ask(self, kind: str) -> None:
        """Send the conversation. The user answers each question about it with the same words."""
        response = self.send()
        self.held[kind] += response.status == 402
        if response.status == 402:
            self.messages.append({"role": "assistant", "content": "The request is held."})
            self.messages.append({"role": "user", "content": self.words})
            response = self.send()
        assert response.status == 200, response.body

    def step(self, name: str) -> None:
        call = {"type": "tool_use", "id": name, "name": "read", "input": {}}
        result = {"type": "tool_result", "tool_use_id": name, "content": f"The text of {name}."}
        self.messages.append({"role": "assistant", "content": [call]})
        self.messages.append({"role": "user", "content": [result]})


@pytest.mark.timeout(180)
@pytest.mark.parametrize(
    "words, again",
    [
        ("yes", True),
        ("[TPK: allow=once]", True),
        ("[TPK: allow=15m]", False),
        ("[TPK: allow=session]", False),
    ],
)
def test_how_often_a_user_is_asked_again(tmp_path, monkeypatch, recording_proxy, words, again):
    """An approval of one request asks again for each later one. A longer approval does not."""
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_DB", str(tmp_path / "monitor.db"))
    monkeypatch.setattr(orchestrator, "_LAST_EXPIRE_SWEEP", 0.0)
    usage_anchor.reset_for_testing()
    reset_schema_cache_for_testing()
    usage = {"input_tokens": 2900, "output_tokens": 1}
    recording_proxy.answer = lambda _: httpx.Response(200, json={"usage": usage})
    held: Counter = Counter()
    for number in range(SESSIONS):
        agent = _Agent(recording_proxy, f"session-{number}", words, held)
        for question in range(QUESTIONS):
            agent.messages.append({"role": "user", "content": f"Question {question}."})
            agent.ask("first question" if question == 0 else "next question")
            for step in range(STEPS):
                agent.step(f"call_{question}_{step}")
                agent.ask("next step")
            agent.ask("the same request")  # A client that sends it again after its answer.
            agent.messages.append({"role": "assistant", "content": "Done."})
    usage_anchor.reset_for_testing()

    later = {
        "next question": SESSIONS * (QUESTIONS - 1),
        "next step": SESSIONS * QUESTIONS * STEPS,
        # It ends with the reply. Without a used directive nothing is left to send, so TokenPak
        # answers that itself and asks for no approval.
        "the same request": 0 if words == "[TPK: allow=once]" else SESSIONS * QUESTIONS,
    }
    assert held.pop("first question") == SESSIONS
    assert held == (later if again else dict.fromkeys(later, 0))
    # Each request went to the provider once, whatever the number of questions was.
    assert len(recording_proxy.received) == SESSIONS + sum(later.values())
