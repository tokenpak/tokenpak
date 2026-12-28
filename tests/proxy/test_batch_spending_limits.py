# SPDX-License-Identifier: Apache-2.0
"""TokenPakGuard checks a new Anthropic batch before it is sent.

A batch is a resource request: it goes out as it is, and the answer gives no cost row.
But each request in it costs money, so the spending limits count all of them.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

import httpx
import pytest

from tests.proxy.test_custom_evaluate_final_bytes import _delegate
from tests.proxy.test_named_provider_routes import _CLAUDE, _configure, _custom, _holds, proxy
from tokenpak.proxy import monitor
from tokenpak.proxy.provider_paths import _is_guarded_target, is_model_inference_target
from tokenpak.proxy.tokenpak_guard import rolling_caps
from tokenpak.proxy.tokenpak_guard.estimator import estimate
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig, decide

_FIXTURES = (proxy,)
BATCHES = "/v1/messages/batches"
SONNET, HAIKU, OPUS = "claude-sonnet-4-6", "claude-haiku-4-5", "claude-opus-4-8"
YES = {"messages": [{"role": "user", "content": "yes"}]}
KEY = "gh" + "p_" + "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1dF3hJ5"


@pytest.fixture(autouse=True)
def limits(monkeypatch, proxy):
    """A question from 0.50 dollars, and a hard stop at 5 dollars."""
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "80")
    monkeypatch.setenv("TOKENPAK_GUARD_DOLLAR_CAP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.5")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "5")


def _params(text: str = "hi", max_tokens: int = 16, model: str = SONNET, **fields) -> dict:
    messages = [{"role": "user", "content": text}]
    return {"model": model, "max_tokens": max_tokens, "messages": messages, **fields}


def _batch(*params: dict) -> bytes:
    """With spaces and an order of names that no JSON writer of the proxy gives."""
    requests = [{"params": one, "custom_id": f"r{n}"} for n, one in enumerate(params)]
    return json.dumps({"requests": requests}, indent=1).encode()


LARGE = _batch(_params("word " * 96_000, 16_000))  # 0.60 dollars
MANY = _batch(*[_params("word " * 40, 1_000)] * 40)  # 40 requests of 0.015 dollars
HUGE = _batch(*[_params("hi", 64_000)] * 6)
SMALL = _batch(_params(), _params())


def _send(proxy, body, path: str = BATCHES, headers=_CLAUDE) -> tuple[int, dict]:
    answer = proxy.send("POST", path, body, {"X-TokenPak-Session": "batch", **headers})
    return answer.status, json.loads(answer.body).get("error", {})


def _cost_rows(proxy, tmp_path) -> int:
    assert monitor._stop_db_write_queue(timeout=3)
    if not (tmp_path / "monitor.db").exists():
        return 0
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'requests'").fetchall():
            return 0
        return connection.execute("SELECT count(*) FROM requests").fetchone()[0]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("body", [LARGE, MANY], ids=["one-large", "many-small"])
def test_a_batch_over_the_limit_waits_for_an_approval(proxy, monkeypatch, tmp_path, body, wrapped):
    if wrapped:
        _delegate(monkeypatch)
    status, error = _send(proxy, body)
    assert (status, error["reason"], proxy.received) == (402, "projected_cost_exceeded", [])
    assert error["projected_cost_usd"] >= 0.5 and error["pending_id"]
    # As in 1.38.0, a reply to the same address sends the held batch, once.
    assert _send(proxy, YES)[0] == 200
    [request] = proxy.received
    assert request.content == body
    assert str(request.url) == "https://api.anthropic.com" + BATCHES
    assert _holds(tmp_path) == ["consumed"]
    assert proxy.session["requests"] == 0 and proxy.session["cost"] == 0.0
    assert _cost_rows(proxy, tmp_path) == 0
    # The approval was for one send.
    status, error = _send(proxy, _batch(_params("word " * 96_001, 16_000)))
    assert (status, len(proxy.received)) == (402, 1) and error["pending_id"]


def test_a_no_cancels_the_held_batch(proxy, tmp_path):
    assert _send(proxy, LARGE)[0] == 402
    _send(proxy, {"messages": [{"role": "user", "content": "no"}]})
    assert (proxy.received, _holds(tmp_path)) == ([], ["discarded"])


def test_no_approval_passes_the_hard_limit(proxy, tmp_path):
    status, error = _send(proxy, HUGE)
    assert (status, error["type"]) == (402, "tokenpak_spend_guard_hard_blocked")
    assert error["reason"] == "projected_cost_exceeds_hard_block"
    _send(proxy, YES)
    assert all(b"requests" not in request.content for request in proxy.received)


def test_a_batch_under_the_limits_is_sent_unchanged(proxy, tmp_path):
    proxy.request_hook = lambda *a: pytest.fail("a batch gets no transform")
    assert _send(proxy, SMALL)[0] == 200
    assert [request.content for request in proxy.received] == [SMALL]
    assert _cost_rows(proxy, tmp_path) == 0 and proxy.session["requests"] == 0


def test_requests_that_fit_alone_are_not_too_large_together(proxy, monkeypatch):
    """Each request has a context window of its own. Without a limit on the cost it is sent."""
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0")
    together = _batch(*[_params("word " * 8_000, model=m) for m in (HAIKU, "new-model")] * 60)
    assert estimate(together, "").projected_input_tokens > 1_000_000
    assert _send(proxy, together) == (200, {})
    # One request that is too large for its model asks, as on its own.
    status, error = _send(proxy, _batch(_params(), _params("word " * 135_000, model=HAIKU)))
    assert (status, error["reason"]) == (402, "projected_exceeds_context_window_percent")


@pytest.mark.parametrize(
    "path",
    [
        BATCHES,
        BATCHES + "?beta=true",
        BATCHES + "/",
        "/v1/messages/%62atches",
        "/p/anthropic" + BATCHES,
        "/p/mine" + BATCHES,
        "https://api.anthropic.com" + BATCHES,
        "https://api.anthropic.com/v1/x/../messages/batches",
        "https://api.anthropic.com/v1/messages%2Fbatches",
        "https://api.anthropic.com/v1/messages%252Fbatches",
        "/v1/messages/a-new-name",
    ],
)
def test_no_spelling_of_the_path_passes_the_limits(proxy, path):
    _configure(proxy, _custom("mine", "https://claude.example.com/api", wire="anthropic-messages"))
    for body in (MANY, HUGE):
        status, _error = _send(proxy, body, path)
        # The proxy refuses some spellings before it reads them.
        assert status in (402, 404) and proxy.received == [], path
    if path.startswith("/p/") or path == BATCHES:
        assert status == 402
        assert _send(proxy, SMALL, path, {**_CLAUDE, "X-TokenPak-Session": "b"})[0] == 200


def test_the_gateway_has_no_batches(proxy):
    assert _send(proxy, HUGE, "/gateway" + BATCHES)[0] == 404
    assert proxy.received == []


@pytest.mark.parametrize("prefix", ["", "/p/anthropic", "https://api.anthropic.com"])
def test_to_cancel_a_batch_needs_no_approval(proxy, monkeypatch, prefix):
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
    for body in (b"", b"{}"):
        assert _send(proxy, body, prefix + BATCHES + "/msgbatch_1/cancel")[0] == 200
    assert proxy.send("GET", prefix + BATCHES, None, _CLAUDE).status == 200


def test_openai_batches_are_as_before(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
    body = {"input_file_id": "file-1", "endpoint": "/v1/responses", "completion_window": "24h"}
    openai = {"Authorization": "Bearer sk-" + "synthetic"}
    assert _send(proxy, body, "/v1/batches", openai)[0] == 200


@pytest.mark.parametrize(
    ("body", "limit"),
    [(b'{"requests": [', "0.05"), ({"x": 1}, "0.05"), ({"requests": []}, "0.05"), (SMALL, "0.05")],
    ids=["broken", "no-requests", "empty", "small"],
)
def test_the_estimate_is_not_lower_than_in_1_38(proxy, monkeypatch, body, limit):
    """It was one answer of 4,096 tokens, whatever the batch held."""
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", limit)
    status, error = _send(proxy, body)
    assert (status, error["projected_output_tokens"], proxy.received) == (402, 4096, [])
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "5")
    assert _send(proxy, body)[0] == 200


def test_a_key_in_a_batch_is_refused_before_the_guard_asks(proxy, tmp_path):
    answer = proxy.send("POST", BATCHES, _batch(_params("word " * 96_000 + KEY)), _CLAUDE)
    assert (answer.status, proxy.received) == (403, [])
    assert json.loads(answer.body)["error"]["type"] == "dlp_block"


@pytest.mark.parametrize(("status", "waits"), [(200, True), (400, False)])
def test_the_rolling_cap_counts_a_batch_that_the_provider_took(proxy, monkeypatch, status, waits):
    monkeypatch.setattr(rolling_caps, "_INFLIGHT", {})
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.7")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    proxy.answer = lambda request: httpx.Response(status, json={})
    assert _send(proxy, LARGE)[0] == status
    second, _error = _send(proxy, LARGE)
    assert (second, len(proxy.received)) == ((402, 1) if waits else (400, 2))


@pytest.mark.parametrize("answer", [200, 400])
def test_a_reservation_counts_all_requests(proxy, monkeypatch, answer):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "1.5")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    agent = {**_CLAUDE, "X-TokenPak-Agent": "a"}
    proxy.answer = lambda request: httpx.Response(answer, json={})
    status, error = _send(proxy, HUGE.replace(b"64000", b"20000"), headers=agent)
    assert (status, proxy.received) == (402, []), error
    assert _send(proxy, SMALL, headers=agent)[0] == answer


def test_each_request_counts_at_the_rates_of_its_model():
    parts = [_params("word " * 9_000, 700, m) for m in (OPUS, HAIKU, SONNET)]
    alone = [estimate(json.dumps(part).encode(), part["model"]) for part in parts]
    together = estimate(_batch(*parts, *parts), "")
    assert together.projected_input_tokens == 2 * sum(e.projected_input_tokens for e in alone)
    assert together.projected_output_tokens == max(4_096, 6 * 700)
    assert together.projected_cost_usd == pytest.approx(
        2 * sum(e.projected_cost_usd for e in alone), abs=1e-5
    )
    # A number that no provider takes makes the others not cheaper.
    odd = estimate(_batch(*parts, _params(max_tokens=-1_000_000)), "")
    assert odd.projected_cost_usd >= sum(e.projected_cost_usd for e in alone)


def test_a_ceiling_of_the_user_counts_the_whole_batch():
    from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective

    risk = estimate(MANY, "")
    config = SpendGuardConfig()
    assert decide(risk, config, TIPDirective(max_tokens=50_000)).decision == "allow"
    assert decide(risk, config, TIPDirective(max_tokens=30_000)).threshold_hit == "tip_ceiling"


@pytest.mark.parametrize(
    ("path", "guarded"),
    [
        (BATCHES, True),
        ("/v1/messages/other/name", True),
        ("https://gw.example.com/team/v1/messages/batches", True),
        (BATCHES + "/mb_1/other", True),
        (BATCHES + "%3Fx/mb_1/cancel", True),
        (BATCHES + "/mb_1/cancel", False),
        (BATCHES + "/mb_1/cancel/", False),
        ("/v1/messages/count_tokens", False),
        ("/v1/threads/t_1/messages/m_1", False),
        ("/v1/chat/completions/c_1/messages/m", False),
        ("/v1/batches", False),
        ("/v1/files", False),
    ],
)
def test_what_the_guard_checks_besides_inference(path, guarded):
    assert _is_guarded_target("POST", path) is guarded
    assert not _is_guarded_target("GET", path) and not is_model_inference_target("POST", path)
