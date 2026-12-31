# SPDX-License-Identifier: Apache-2.0
"""The forecast of the main conversation beside its sub-agents.

The usage database keeps both under one session, and the mark says which is which. So the
latest row of the session can be that of a sub-agent, with another size, model and cache state.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Optional

import httpx
import pytest

from tests.proxy.spend_guard.test_reroute_limit_precedence import _error, _isolated  # noqa: F401
from tests.proxy.spend_guard.test_reroute_subagents import AGENTS, _headers, client  # noqa: F401
from tests.proxy.spend_guard.test_thread_holds import _CHUNK, LEAD, SMALL, _Client
from tokenpak.proxy.reroute import RerouteConfig, decompose_request_tokens, evaluate_reroute

pytestmark = pytest.mark.needs_proxy

KINDS = ["codex_responses", "codex_chat", "claude"]
STATE = "X-TokenPak-Reroute-Cache-State"


def _row(
    c: _Client,
    tokens: int,
    minutes: int,
    *,
    apart: bool = False,
    model: str = "",
    mark: Optional[int] = None,
) -> None:
    """An answered request that used the cache. *apart*: the count is without the cached part."""
    counts = (10, tokens - 10, 0) if apart else (tokens, tokens - 10, 0)
    with closing(sqlite3.connect(c.rig.dir / "monitor.db")) as conn, conn:
        conn.execute(
            "INSERT INTO requests (timestamp, model, session_id, output_tokens, status_code, "
            "input_tokens, cache_read_tokens, cache_creation_tokens, is_subagent) "
            "VALUES (datetime('now', ?), ?, ?, 600, 200, ?, ?, ?, ?)",
            (f"-{minutes} minutes", model or c.body("")["model"], LEAD, *counts, mark),
        )


def _size(c: _Client) -> int:
    system, history, _, _ = decompose_request_tokens(c.body(SMALL, large="ledger"))
    assert history > 12_000
    return system + history


def _large(c: _Client) -> httpx.Response:
    return c.ask(LEAD, SMALL, large="ledger")


@pytest.mark.parametrize("known", [0, None])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("share", [0.1, 1, 5])
def test_a_sub_agent_does_not_hide_the_expired_cache_of_the_lead(client, kind, share, known):  # noqa: F811
    c = client(kind)
    own = _size(c)
    _row(c, own, 60, mark=known)
    alone = _error(_large(c))
    assert alone["cache_state"] == "expired"
    _row(c, int(own * share), 0, mark=1)
    error = _error(_large(c))
    assert error["cache_state"] == "expired" and "cache_expired_rewrite_penalty" in str(error)
    assert error["tokens_shed"] == alone["tokens_shed"]
    # The latest row of the lead counts, not the oldest.
    _row(c, own, 0, mark=known)
    _row(c, own, 60, mark=1)
    assert _state(_large(c)) == "warm"


@pytest.mark.parametrize("mark", [0, 1, None])
@pytest.mark.parametrize("kind", KINDS)
def test_in_a_session_without_two_kinds_of_rows_the_latest_one_counts(client, kind, mark):  # noqa: F811
    c = client(kind)
    own = _size(c)
    _row(c, own, 0, mark=mark)
    _row(c, own // 10, 60, mark=mark)
    assert _state(_large(c)) == "expired"
    _row(c, own // 10, 0, mark=mark)
    assert _state(_large(c)) == "warm"


def _state(response: httpx.Response) -> Any:
    return (
        _error(response)["cache_state"] if response.status_code == 402 else response.headers[STATE]
    )


def _text(tokens: int) -> str:
    """Text of about this many tokens. The count of a text depends on the installed tokenizer."""
    turns = [{"role": "user", "content": _CHUNK * 100}, {"role": "user", "content": "Next"}]
    _, counted, _, _ = decompose_request_tokens({"messages": turns})
    return _CHUNK * round(100 * tokens / counted)


def _with_an_image(c: _Client) -> dict[str, Any]:
    """A request with 55,000 tokens of text, and an image that no estimate counts."""
    data = "iVBORw0KGgo="
    url = f"data:image/png;base64,{data}"
    source = {"type": "base64", "media_type": "image/png", "data": data}
    image: dict[str, Any] = {
        "claude": {"type": "image", "source": source},
        "codex_responses": {"type": "input_image", "image_url": url},
        "codex_chat": {"type": "image_url", "image_url": {"url": url}},
    }[c.kind]
    body = c.body(SMALL, large="ledger")
    turns = body["input" if c.kind == "codex_responses" else "messages"]
    turns[0]["content"], turns[1]["content"] = [image], _text(35_000)
    system = _text(20_000)
    if c.kind == "codex_chat":
        turns.insert(0, {"role": "system", "content": system})
    else:
        body["system" if c.kind == "claude" else "instructions"] = system
    if c.kind != "claude":
        body["model"] = "gpt-5.4"  # Its cached input is cheap, so a warm cache is worth it.
    return body


@pytest.mark.parametrize("apart", [False, True])
@pytest.mark.parametrize("kind", KINDS)
def test_a_row_with_images_is_larger_than_the_text_and_still_counts(client, kind, apart):  # noqa: F811
    """The provider counts images and documents, and the forecast does not see their size."""
    c = client(kind)
    body = _with_an_image(c)
    system, history, _, _ = decompose_request_tokens(body)
    assert 50_000 < system + history < 60_000
    _row(c, 50_000, 60, apart=apart, model=body["model"])
    alone = _error(c.post(body, c.headers(LEAD)))
    assert alone["cache_state"] == "expired"
    for _ in range(2):
        _row(c, 135_000, 0, apart=apart, model=body["model"])
    response = c.post(body, c.headers(LEAD))
    assert response.status_code == 200, response.text[:300]
    assert (_state(response), response.headers["X-TokenPak-Reroute"]) == ("warm", "continue")


@pytest.mark.parametrize("model", ["", "other-model"])
@pytest.mark.parametrize("kind", KINDS)
def test_the_size_of_a_large_sub_agent_is_not_that_of_a_small_lead(client, kind, model):  # noqa: F811
    c = client(kind)
    _row(c, 85_000, 60, model=model)
    response = c.ask(LEAD, "Next step")
    assert response.status_code == 200, response.text[:300]
    assert response.headers["X-TokenPak-Reroute"] == "continue" and len(c.sent) == 1


@pytest.mark.parametrize("name", ["previous_response_id", "conversation"])
def test_history_that_the_provider_keeps_still_counts(client, name):  # noqa: F811
    c = client("codex_responses")
    _row(c, 85_000, 60)
    response = c.post({**c.body("Next step"), name: "resp_1"}, c.headers(LEAD))
    assert _error(response)["tokens_shed"] > 50_000 and c.sent == []


REFERENCES = [{"type": "item_reference", "id": "msg_1"}, {"id": "msg_1"}]


@pytest.mark.parametrize("reference", REFERENCES)
def test_an_item_that_the_provider_stored_is_history(client, reference):  # noqa: F811
    """The items carry the earlier conversation, and the request does not show their size."""
    c = client("codex_responses")
    _row(c, 85_000, 60)
    body = {**c.body("Next step"), "store": True}
    # To store the answer says nothing about earlier messages.
    response = c.post(body, c.headers(LEAD))
    assert (response.status_code, response.headers["X-TokenPak-Reroute"]) == (200, "continue")
    assert c.rig.proxy.monitor.flush()
    _row(c, 85_000, 60)
    body["input"] = [reference, {**reference, "id": "msg_2"}, *body["input"]]
    error = _error(c.post(body, c.headers(LEAD)))
    assert error["tokens_shed"] > 50_000 and error["cache_state"] == "expired"
    assert len(c.sent) == 1


@pytest.mark.parametrize("kind", ["compaction", "compaction_summary", "context_compaction"])
def test_after_a_compaction_the_size_before_it_does_not_count(client, kind):  # noqa: F811
    c = client("codex_responses")
    _row(c, 85_000, 60)
    body = c.body("Next step")
    body["input"].insert(0, {"type": kind, "id": "cmp_1", "encrypted_content": "opaque"})
    response = c.post(body, c.headers(LEAD))
    assert (response.status_code, response.headers["X-TokenPak-Reroute"]) == (200, "continue")


def _preview(c: _Client, body: dict[str, Any], headers: list[tuple[str, str]]) -> dict[str, Any]:
    url = f"http://127.0.0.1:{c.rig.proxy.port}/v1/messages/reroute"
    with httpx.Client(timeout=30) as http:
        response = http.post(url, json=body, headers=headers)
    assert response.status_code == 200, response.text[:300]
    return response.json()


@pytest.mark.parametrize("kind, mark", AGENTS)
def test_the_preview_knows_a_sub_agent_as_the_real_path_does(client, kind, mark):  # noqa: F811
    c = client(kind)
    small, large = c.body("Next step"), c.body(SMALL, large="ledger")
    alone = _preview(c, large, _headers(c, mark))
    _row(c, 85_000, 60)
    # A question of the user has only the session to go by.
    asked = _preview(c, small, c.headers(LEAD))
    assert asked["cache_state"] == "expired" and asked["tokens"]["history"] > 50_000
    answer = _preview(c, small, _headers(c, mark))
    assert (answer["action"], answer["tokens"]["history"]) == ("continue", 0)
    assert answer["session_id"] == LEAD and answer["seconds_since_last_turn"] is None
    answer = _preview(c, large, _headers(c, mark))
    assert answer["cache_state"] == alone["cache_state"] != "expired"
    assert answer["session_id"] == LEAD and answer["seed_prompt"]
    assert answer["handoff_pak_path"] is None  # The saved handoff of the session stays.
    # What the caller names wins, and it can ask for no handoff.
    named = {**large, "cache_state": "expired", "include_handoff": False}
    answer = _preview(c, named, _headers(c, mark))
    assert answer["cache_state"] == "expired" and answer["seed_prompt"] is None


def test_the_preview_of_the_lead_uses_its_own_row(client):  # noqa: F811
    c = client("claude")
    own = _size(c)
    _row(c, own, 60)
    _row(c, own // 10, 0, mark=1)
    answer = _preview(c, c.body(SMALL, large="ledger"), c.headers(LEAD))
    assert answer["cache_state"] == "expired"


def test_the_model_is_that_of_the_request(client):  # noqa: F811
    c = client("claude")
    _row(c, 85_000, 0, model="other-model")
    decision = evaluate_reroute(
        c.body(SMALL, large="ledger"),
        db_path=c.rig.dir / "monitor.db",
        session_id=LEAD,
        config=RerouteConfig(write_handoff_pak=False),
    )
    assert (decision.model, decision.cache_state) == ("claude-sonnet-4-5", "cold")
