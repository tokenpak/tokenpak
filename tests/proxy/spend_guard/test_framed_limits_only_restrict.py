"""A limit in words of Claude Code only restricts, whatever the ordinary words approve.

Each ordinary directive goes out with each limit in words of the client and with the same
words without the limit, at each threshold. The first one never sends or holds open more.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from tokenpak.proxy.tokenpak_guard import _context_window, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

from .test_framed_like_plain import blocks
from .test_framed_replies import MODEL, wire
from .test_reroute_limit_precedence import _isolated  # noqa: F401

LONG = "word " * 2_000
GPT = "gpt-6.3-astra"  # Fixed limits of the user count beside its window.
#: The settings, the model and the known window. The request is above each of these limits.
THRESHOLDS = {
    "none": ({}, MODEL, 100_000),
    "soft-context": ({"default_context_window_percent": 1}, MODEL, 100_000),
    "soft-tokens": ({"block_tokens": 100, "hard_block_tokens": 900_000}, MODEL, None),
    "soft-dollars": ({"block_cost_usd": 0.001}, MODEL, 100_000),
    "soft-both": (
        {"default_context_window_percent": 1, "block_cost_usd": 0.001},
        MODEL,
        100_000,
    ),
    "user-tokens": ({"user_block_tokens": 100}, GPT, 100_000),
    "session-dollars": ({"session_block_cost_usd": 0.001}, MODEL, 100_000),
    "hard-context": ({"hard_stop_context_window_percent": 1}, MODEL, 100_000),
    "hard-tokens": ({"hard_block_tokens": 100}, MODEL, None),
    "hard-dollars": ({"hard_block_cost_usd": 0.001}, MODEL, 100_000),
    "user-hard-tokens": ({"user_hard_block_tokens": 100}, GPT, 100_000),
}
ORDINARY = [
    "",
    "allow=once",
    "allow=once max=$5",
    "allow=once max=500k_tokens",
    "allow=15m",
    "allow=session",
    "allow=session max=$5",
    "bypass",
    "bypass max=$5",
    "bypass allow=once",
    "bypass allow=session",
    "bypass reroute=skip",
    "max=$5",
    "max=500k_tokens",
    "max=$0.0001",
    "reroute=skip",
    "reason=test",
    "estimate",
    # Two ordinary texts.
    "bypass + max=$5",
    "max=$5 + bypass",
]
#: Lower and higher than the ordinary one, and lower than the request.
LIMITS = ["max=$9", "max=$3", "max=$0.0001", "max=900k_tokens", "max=400k_tokens", "max=1_tokens"]
#: The question is new, an open hold has it, or its hold expired. And whether the words of
#: the client stand in front of the ordinary ones, which must be the last ones for a reply.
STATES = (("new", False), ("new", True), ("held", True), ("expired", True))


def openness(folder, name, threshold, state, directive, limit, front) -> list[int]:
    """How far the request goes, and the next one: 2 is sent, 1 can still be approved."""
    settings, model, _ = THRESHOLDS[threshold]
    config = SpendGuardConfig()
    config.audit_db_path = str(folder / f"{name}.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 90
    for key, value in settings.items():
        assert hasattr(config, key)
        setattr(config, key, value)
    usage_anchor.reset_for_testing()

    def send(body: bytes) -> int:
        kind = orchestrator.evaluate(body, model, "s", {}, config=config).kind
        if kind.startswith("forward") or kind == "replay":
            return 2
        hold = PendingStore(config.audit_db_path).latest_hold("s", model=model, headers={})
        return int(hold is not None and hold.status == "pending")

    question = blocks((LONG,), "plain")
    if state != "new":
        send(wire(question))
    if state == "expired":
        with sqlite3.connect(config.audit_db_path) as conn:
            conn.execute("UPDATE pending_requests SET expires_at = 1")
        conn.close()
    said = [f"[TPK: {one}] go" for one in directive.split(" + ")] if directive else ["yes"]
    typed = [{"type": "text", "text": text} for text in said]
    client = blocks((f"[TPK: {limit}] Check" if limit else "Check",), "queued")[1:]
    turn = [*question, *client, *typed] if front else [*question, *typed, *client]
    if state == "new" and not front:  # The directive is in the first text of the message.
        turn = [question[0], *typed, question[1], *client]
    first = json.loads(wire(turn))
    reached = [send(json.dumps(first).encode())]
    if "15m" in directive or "session" in directive:
        first["messages"] += [
            {"role": "assistant", "content": "Done."},
            {"role": "user", "content": "And now the next one."},
        ]
        reached.append(send(json.dumps(first).encode()))
    return reached


def known(monkeypatch, threshold: str) -> None:
    window = THRESHOLDS[threshold][2]
    monkeypatch.setattr(_context_window, "get_model_max_context", lambda *_a, **_k: window)


@pytest.mark.parametrize("threshold", THRESHOLDS)
def test_the_request_is_above_each_threshold(tmp_path, monkeypatch, threshold):
    known(monkeypatch, threshold)
    soft = threshold.startswith(("soft", "user-tokens"))
    reached = [2, 2] if threshold == "none" else [1, 2] if soft else [0, 0]
    for directive, expected in zip(("reroute=skip", "allow=once"), reached):
        case = (tmp_path, directive, threshold, "new", directive, "", False)
        assert openness(*case) == [expected]


def test_a_bypass_keeps_its_own_scope_beside_a_limit(tmp_path, monkeypatch):
    known(monkeypatch, "soft-context")
    for state, front in STATES:
        if (state, front) == ("new", True):
            continue  # A directive in the last text of a new question is no approval.
        for limit in LIMITS:
            case = (tmp_path, state + limit[4:], "soft-context", state, "bypass", limit, front)
            below = limit in ("max=$0.0001", "max=1_tokens")
            assert openness(*case) == [1 if below else 2], (state, limit)


@pytest.mark.parametrize("directive", ORDINARY)
@pytest.mark.parametrize("threshold", THRESHOLDS)
def test_a_limit_in_words_of_the_client_opens_nothing(tmp_path, monkeypatch, threshold, directive):
    known(monkeypatch, threshold)
    soft = threshold.startswith(("soft", "user-tokens"))
    for state, front in STATES if soft else STATES[:2]:
        case = (threshold, state, directive)
        without = openness(tmp_path, f"{state}{front}", *case, "", front)
        for number, limit in enumerate(LIMITS):
            found = openness(tmp_path, f"{state}{front}{number}", *case, limit, front)
            assert all(a <= b for a, b in zip(found, without)), (state, front, limit)
