# SPDX-License-Identifier: Apache-2.0
"""``reroute.mode: enforce`` in a sub-agent, in which nobody can answer a pause.

Text of an agent is no decision of the user, so it skips no pause there. The refusal names
only ways out that work, and ``reroute.subagents: advise`` lets the request go instead.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import (
    HARD,
    _error,
    _isolated,  # noqa: F401
    _Rig,
)
from tests.proxy.spend_guard.test_thread_holds import LEAD, SMALL, A, _Client
from tokenpak.proxy import tokenpak_guard as guard
from tokenpak.proxy.reroute import (
    ERR_REROUTE_RECOMMENDED,
    RerouteConfig,
    _evaluate_subagent,
    evaluate_reroute,
)
from tokenpak.proxy.tokenpak_guard.audit import flush_audit_queue, query_recent

pytestmark = pytest.mark.needs_proxy

MARK = "x-openai-subagent"
#: The client, and the marker that Codex sends for the kind of sub-agent.
AGENTS = [("codex_responses", "collab_spawn"), ("codex_chat", "review"), ("claude", "")]
WORDS = ["[TPK: reroute=skip]", "[TPK: allow=once]", "[TPK: allow=15m]", "[TPK: bypass]"]
SETTING = "TOKENPAK_REROUTE_SUBAGENTS"
MODE = "X-TokenPak-Reroute-Mode"


@pytest.fixture
def client(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(SETTING, raising=False)
    # The guard itself has no question here, so each 402 is of Session Reroute or a hard limit.
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "90")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "100")
    made: list[_Client] = []

    def make(kind: str) -> _Client:
        made.append(_Client(_Rig(tmp_path), kind))
        return made[-1]

    yield make
    for c in made:
        c.http.close()
        c.rig.close()


def _headers(c: _Client, mark: str) -> list[tuple[str, str]]:
    return [*c.headers(A), *([(MARK, mark)] if mark else [])]


def _ask(c: _Client, mark: str, words: str = "") -> Any:
    return c.post(c.body(f"{words} {SMALL}".strip(), large="ledger"), _headers(c, mark))


def _rows(c: _Client) -> list[dict[str, Any]]:
    """The rows of Session Reroute in the audit log, the newest one first."""
    assert flush_audit_queue()
    found = query_recent(str(c.rig.dir / "guard.db"))
    return [row for row in found if row["event_type"].startswith("reroute")]


@pytest.mark.parametrize("guard_on", ["1", "0"], ids=["guard", "no_guard"])
@pytest.mark.parametrize("words", ["", *WORDS])
@pytest.mark.parametrize("kind, mark", AGENTS)
def test_no_text_of_a_sub_agent_skips_the_pause(client, monkeypatch, kind, mark, words, guard_on):
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", guard_on)
    c = client(kind)
    response = _ask(c, mark, words)
    error = _error(response)
    assert error["type"] == ERR_REROUTE_RECOMMENDED and c.sent == []
    assert "X-TokenPak-Reroute-Bypassed" not in response.headers
    # The text names what works in a sub-agent, and no directive that does not.
    assert "[TPK:" not in error["message"] and "prepend" not in error["message"]
    for part in ("Nobody can answer", "new subagent", "smaller task", "reroute.subagents: advise"):
        assert part in error["message"], part
    assert (error["bypass_directive"], error["retryable"]) == (None, False)
    # The lead agent sees only the message, so it names no other field of the answer.
    assert error["seed_prompt"] and "seed_prompt" not in error["message"]
    assert "with a short summary of the work so far" in error["message"]
    (row,) = _rows(c)
    assert (row["event_type"], row["decision"]) == ("reroute_pause", "block")
    assert row["session_id"] == LEAD and row["projected_tokens"] > 10_000
    extra = json.loads(row["extra_json"])
    assert extra["subagent"] == A and extra["savings_usd"] > 0


@pytest.mark.parametrize("words", ["", *WORDS])
@pytest.mark.parametrize("kind, mark", AGENTS)
def test_the_setting_lets_a_sub_agent_go_and_records_it(client, monkeypatch, kind, mark, words):
    monkeypatch.setenv(SETTING, "advise")
    c = client(kind)
    response = _ask(c, mark, words)
    assert response.status_code == 200 and len(c.sent) == 1
    assert "[TPK:" not in c.sent[0]
    assert response.headers["X-TokenPak-Reroute"] == "reroute"
    assert response.headers[MODE] == "advise"
    assert "X-TokenPak-Reroute-Bypassed" not in response.headers
    assert [(r["event_type"], r["decision"]) for r in _rows(c)] == [("reroute_advice", "allow")]
    # The main conversation is still paused, and its pause is as before.
    error = _error(c.ask(LEAD, SMALL, large="ledger"))
    assert error["bypass_directive"] == "[TPK: reroute=skip]" and len(c.sent) == 1


@pytest.mark.parametrize("setting", [None, "enforce", "advise"])
@pytest.mark.parametrize("kind", ["codex_responses", "codex_chat", "claude"])
@pytest.mark.parametrize("extra", [[], [(MARK, "compact")], [("X-Claude-Code-Agent-Id", "")]])
def test_a_request_without_a_known_marker_is_the_main_conversation(
    client, monkeypatch, kind, extra, setting
):
    """No header, a value that Codex may send later, and an empty name of an agent."""
    if setting:
        monkeypatch.setenv(SETTING, setting)
    c = client(kind)
    headers = [*c.headers(LEAD), *extra]
    paused = c.post(c.body(SMALL, large="ledger"), headers)
    error = _error(paused)
    assert error["type"] == ERR_REROUTE_RECOMMENDED
    assert "'[TPK: reroute=skip]' / '[TPK: allow=once]'" in error["message"]
    assert (error["bypass_directive"], error["retryable"]) == ("[TPK: reroute=skip]", True)
    assert error["seed_prompt"] and "seed_prompt" not in error["message"]
    assert paused.headers[MODE] == "enforce"
    for number, words in enumerate(WORDS, 1):
        response = c.post(c.body(f"{words} {number} {SMALL}", large="ledger"), headers)
        assert response.status_code == 200, (words, response.text[:300])
        assert response.headers["X-TokenPak-Reroute-Bypassed"] == "true"
        assert len(c.sent) == number
    assert _rows(c) == []


@pytest.mark.parametrize("setting", ["enforce", "advise"])
@pytest.mark.parametrize("kind, mark", AGENTS)
def test_a_hard_limit_still_answers_a_sub_agent(client, monkeypatch, kind, mark, setting):
    monkeypatch.setenv(SETTING, setting)
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.01")
    c = client(kind)
    for words in ("", *WORDS):
        assert _error(_ask(c, mark, words))["type"] == HARD
    assert c.sent == [] and _rows(c) == []


@pytest.mark.parametrize("mode", ["advise", "off"])
def test_the_other_modes_stay_as_they_are(client, monkeypatch, mode):
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    c = client("codex_responses")
    response = _ask(c, "collab_spawn", WORDS[0])
    assert response.status_code == 200 and _rows(c) == []
    bypassed = response.headers.get("X-TokenPak-Reroute-Bypassed")
    assert bypassed == ("true" if mode == "advise" else None)


def test_a_small_request_of_a_sub_agent_goes_on(client):
    c = client("codex_responses")
    response = c.post(c.body(SMALL), _headers(c, "collab_spawn"))
    assert response.status_code == 200 and _rows(c) == []


def test_each_repeat_of_a_paused_request_has_a_row(client):
    c = client("codex_responses")
    for _ in range(3):
        _error(_ask(c, "collab_spawn"))
    assert [row["event_type"] for row in _rows(c)] == ["reroute_pause"] * 3


def test_the_setting_of_the_file_counts_without_a_restart(client, tmp_path):
    c = client("claude")
    _error(_ask(c, ""))
    path = tmp_path / "home" / "config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text("reroute: {subagents: advise}\n")
    assert _ask(c, "").status_code == 200


@pytest.mark.parametrize("setting, status", [("enforce", 402), ("advise", 200)])
def test_a_replaced_evaluator_changes_nothing(client, monkeypatch, setting, status):
    monkeypatch.setenv(SETTING, setting)
    builtin = guard.evaluate
    monkeypatch.setattr(guard, "evaluate", lambda *args, **kw: builtin(*args, **kw))
    c = client("codex_responses")
    response = _ask(c, "collab_spawn", WORDS[1])
    assert (response.status_code, len(c.sent)) == (status, int(status == 200))
    assert len(_rows(c)) == 1


def _lead_row(c: _Client, minutes: int = 60, model: str = "", reported: str = "") -> None:
    """A large answered request of the lead, with a cache that has expired after an hour."""
    model = model or c.body("")["model"]
    with closing(sqlite3.connect(c.rig.dir / "monitor.db")) as conn, conn:
        conn.execute(
            "INSERT INTO requests (timestamp, model, session_id, input_tokens, output_tokens, "
            "cache_read_tokens, cache_creation_tokens, ttl_attribution, status_code) "
            "VALUES (datetime('now', ?), ?, ?, 85000, 600, 84000, 0, ?, 200)",
            (f"-{minutes} minutes", model, LEAD, reported or None),
        )


@pytest.mark.parametrize("mode, setting", [("enforce", ""), ("enforce", "advise"), ("advise", "")])
@pytest.mark.parametrize("kind, mark", AGENTS)
def test_a_large_lead_does_not_count_for_a_new_sub_agent(
    client, monkeypatch, kind, mark, mode, setting
):
    """Else the way out of the pause, a new sub-agent, gets the same pause again."""
    monkeypatch.setenv("TOKENPAK_REROUTE_MODE", mode)
    if setting:
        monkeypatch.setenv(SETTING, setting)
    c = client(kind)
    _lead_row(c)
    for number, text in enumerate((SMALL, "Next step"), 1):
        response = c.post(c.body(text), _headers(c, mark))
        assert response.status_code == 200, response.text[:300]
        assert response.headers["X-TokenPak-Reroute"] == "continue"
        assert response.headers["X-TokenPak-Reroute-Cache-State"] == "cold"
        assert len(c.sent) == number
    assert _rows(c) == []


@pytest.mark.parametrize("kind", ["codex_responses", "codex_chat", "claude"])
def test_the_history_of_the_session_still_counts_for_the_lead(client, kind):
    c = client(kind)
    _lead_row(c)
    response = c.ask(LEAD, "Next step", large="ledger")
    assert _error(response)["cache_state"] == "expired" and c.sent == []


@pytest.mark.parametrize("kind, mark", AGENTS)
def test_a_sub_agent_that_is_large_itself_is_still_paused(client, kind, mark):
    """Its forecast is the same with each row that the lead can have."""
    c = client(kind)
    alone = _ask(c, mark)
    assert _error(alone)["type"] == ERR_REROUTE_RECOMMENDED
    # Only the providers that cache without a marker have the earlier turn in the cache.
    assert _error(alone)["cache_state"] == ("cold" if kind == "claude" else "warm")
    for row in ({"minutes": 60}, {"minutes": 0}, {"model": "other-model"}, {"reported": "1h"}):
        _lead_row(c, **row)
        response = _ask(c, mark)
        error = _error(response)
        assert error["cache_state"] == _error(alone)["cache_state"], row
        assert error["tokens_shed"] == _error(alone)["tokens_shed"], row
    assert c.sent == []


def test_a_request_without_a_model_does_not_get_the_model_of_the_lead(client):
    c = client("codex_chat")
    _lead_row(c, model="gpt-4o-mini")
    body = {"messages": [{"role": "user", "content": SMALL}]}
    found = {
        "db_path": c.rig.dir / "monitor.db",
        "session_id": LEAD,
        "config": RerouteConfig(write_handoff_pak=False),
    }
    assert evaluate_reroute(body, **found).model == "gpt-4o-mini"  # The lead does.
    decision = _evaluate_subagent(body, **found)
    assert (decision.model, decision.session_id, decision.history_tokens) == ("", LEAD, 0)
    assert decision.seconds_since_last_turn is None


def test_a_failed_record_changes_no_answer(client, monkeypatch):
    def broken(*_args: Any, **_kw: Any) -> None:
        raise OSError("no space")

    monkeypatch.setattr("tokenpak.proxy.tokenpak_guard.audit.write_audit", broken)
    c = client("codex_responses")
    assert _error(_ask(c, "collab_spawn"))["type"] == ERR_REROUTE_RECOMMENDED
