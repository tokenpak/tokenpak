# SPDX-License-Identifier: Apache-2.0
"""TokenPakGuard checks a new Anthropic batch before it is sent.

A batch is a resource request: it goes out as it is, and its answer has no usage. But
each request in it costs money, so the spending limits count all of them. The cost row
comes from the estimate of the guard.
"""

from __future__ import annotations

import ast
import http.client
import inspect
import json
import sqlite3
import time
from contextlib import closing

import httpx
import pytest

from tests.proxy.test_custom_evaluate_final_bytes import _delegate
from tests.proxy.test_named_provider_routes import (
    _CLAUDE,
    _configure,
    _custom,
    _holds,
    _rows,
    proxy,
)
from tokenpak.proxy import execution_ledger, monitor, server
from tokenpak.proxy.provider_paths import _is_guarded_target, is_model_inference_target
from tokenpak.proxy.tokenpak_guard import rolling_caps
from tokenpak.proxy.tokenpak_guard.block_response import estimate_only
from tokenpak.proxy.tokenpak_guard.estimator import _CREATES_BATCH, estimate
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


@pytest.fixture
def batch_path():
    """The estimate reads the requests of a batch only on the path of a batch."""
    token = _CREATES_BATCH.set(True)
    yield
    _CREATES_BATCH.reset(token)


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


def _cost_rows(proxy, tmp_path) -> list[tuple]:
    assert monitor._stop_db_write_queue(timeout=3)
    if not (tmp_path / "monitor.db").exists():
        return []
    with closing(sqlite3.connect(tmp_path / "monitor.db")) as connection:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'requests'").fetchall():
            return []
        return connection.execute(
            "SELECT model, input_tokens, output_tokens, round(estimated_cost, 6), cost_basis "
            "FROM requests ORDER BY id"
        ).fetchall()


def _later(monkeypatch, seconds: float) -> None:
    now = time.time
    monkeypatch.setattr(time, "time", lambda: now() + seconds)


def _forget(monkeypatch) -> None:
    """What the guard has in memory is gone, as after a restart."""
    for name in ("_INFLIGHT", "_SESSION_AGENT", "_USAGE_CACHE"):
        monkeypatch.setattr(rolling_caps, name, {})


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
    # The approval was for one send.
    status, error = _send(proxy, _batch(_params("word " * 96_001, 16_000)))
    assert (status, len(proxy.received)) == (402, 1) and error["pending_id"]
    assert proxy.session["requests"] == len(_cost_rows(proxy, tmp_path)) == 1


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


def test_the_cost_row_has_the_input_of_all_requests(proxy, tmp_path):
    """Each at the rates of its model. An answer to a batch has no usage to read."""
    usage = {"input_tokens": 4_000_000, "output_tokens": 9}
    proxy.answer = lambda request: httpx.Response(200, json={"id": "b", "usage": usage})
    cached = [{"type": "text", "text": "word " * 800, "cache_control": {"type": "ephemeral"}}]
    mixed = _batch(_params(cached), _params("word " * 800, model=OPUS))
    single = _batch(_params("word " * 800))
    assert [_send(proxy, body)[0] for body in (mixed, single)] == [200, 200]
    # Another name below the messages has no cost row.
    assert _send(proxy, _params("word " * 800), "/v1/messages/a-new-name")[0] == 200
    assert _send(proxy, SMALL, "/v1/messages/a-new-name")[0] == 200
    # 1,000 tokens at 3 dollars, and 1,000 at 5. The output is not known. But 1.38.0
    # counted a quarter of the bytes at 3 dollars, and the row has the larger number.
    large, small = (len(body) // 4 for body in (mixed, single))
    assert 2_000 < large < 2_600 and 1_000 < small < 1_300
    price = round(small * 3 / 1_000_000, 6)
    basis = "local_usage_rate_estimate"
    assert proxy.session["requests"] == 2 and proxy.session["output_tokens"] == 0
    assert proxy.session["cost"] == pytest.approx(0.008 + price, abs=1e-6)
    assert _cost_rows(proxy, tmp_path) == [
        ("unknown", large, 0, 0.008, basis),
        (SONNET, small, 0, price, basis),
    ]


@pytest.mark.parametrize(
    ("cap", "limit"), [("ROLLING_PER_FLEET_TOKENS", "20000"), ("ROLLING_PER_FLEET_COST_USD", "0.1")]
)
@pytest.mark.parametrize("model", [HAIKU, SONNET, OPUS])
def test_a_sent_batch_counts_at_least_as_in_1_38(proxy, monkeypatch, model, cap, limit):
    """Text of another script has more bytes than characters."""
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv(f"TOKENPAK_GUARD_{cap}", limit)
    _forget(monkeypatch)
    requests = [
        {"custom_id": f"r{n}", "params": _params("文" * 200, model=model)} for n in range(100)
    ]
    body = json.dumps({"requests": requests}, ensure_ascii=False).encode()
    assert _send(proxy, body)[0] == 200
    assert proxy.monitor.flush()
    _forget(monkeypatch)
    assert _send(proxy, body.replace(b"r0", b"s0"))[0] == 402
    assert len(proxy.received) == 1


def _plan() -> str | None:
    return (execution_ledger.lookup_plan("tip-plan-batch-42") or {}).get("status")


@pytest.mark.parametrize("path", [BATCHES, "/v1/messages/a-new-name", "/v1/messages"])
def test_a_retry_after_a_restart_is_not_sent_twice(proxy, monkeypatch, path):
    headers = {**_CLAUDE, "X-Request-ID": "batch-42"}
    during = []

    def answer(request):
        during.append(_plan())
        return httpx.Response(200, json={})

    proxy.answer = answer
    body = SMALL if path == BATCHES else _params()
    # The proxy ends before it can store the outcome.
    with monkeypatch.context() as crash:
        crash.setattr(server, "_execution_ledger_complete_plan", lambda plan: False)
        crash.setattr(server, "_execution_ledger_fail_plan", lambda plan, reason: None)
        assert _send(proxy, body, path, headers)[0] == 200
    assert execution_ledger.recover_orphaned_plans()
    status, error = _send(proxy, body, path, headers)
    assert (status, error["type"], len(proxy.received)) == (502, "proxy_restart_detected", 1)
    # The client was told once. It decides, and a request that ended is not stopped.
    for sent in (2, 3):
        assert _send(proxy, body, path, headers)[0] == 200
        assert (_plan(), len(proxy.received)) == ("completed", sent)
        assert not execution_ledger.recover_orphaned_plans()
    assert during == ["in_flight"] * 3


@pytest.mark.parametrize("status", [200, 400, 502])
def test_the_plan_of_a_batch_ends_with_its_answer(proxy, status):
    proxy.answer = lambda request: httpx.Response(status, json={})
    assert _send(proxy, SMALL, headers={**_CLAUDE, "X-Request-ID": "batch-42"})[0] == status
    # Behind a gateway error the batch can exist.
    assert _plan() == ("failed" if status == 502 else "completed")


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", BATCHES + "/mb_1/cancel"),
        ("POST", "/v1/messages/count_tokens"),
        ("GET", BATCHES),
        ("GET", BATCHES + "/mb_1"),
        ("GET", BATCHES + "/mb_1/results"),
    ],
)
def test_a_free_request_has_no_plan(proxy, method, path):
    headers = {**_CLAUDE, "X-Request-ID": "batch-42"}
    body = _params() if method == "POST" else None
    assert proxy.send(method, path, body, headers).status == 200
    assert _plan() is None


@pytest.mark.parametrize(
    ("answer", "sends"),
    [(429, 3), (503, 3), (500, 1), (502, 1), (504, 1), (529, 1)]
    + [(httpx.ConnectError, 3), (httpx.ReadTimeout, 1), (httpx.ReadError, 1)],
)
def test_a_batch_is_sent_again_only_when_the_provider_did_not_take_it(
    proxy, monkeypatch, answer, sends
):
    """The same sends as in 1.38.0."""
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRY_BASE_WAIT", "0.01")

    def fail(request):
        if isinstance(answer, int):
            return httpx.Response(answer, json={})
        raise answer("no answer")

    proxy.answer = fail
    assert _send(proxy, SMALL)[0] == (answer if isinstance(answer, int) else 502)
    assert len(proxy.received) == sends


# Each step of the proxy that only inference requests have, by its first statement, and
# why a batch does without it. A step that protects money or data asks ``_is_guarded``.
_ONLY_INFERENCE = {
    "_is_batch = _is_guarded and (not is_model_request)": "names the others",
    "_is_unbounded_dlp_target = ": "a batch is in is_dlp_scanned_target",
    "is_streaming = _url_is_streaming": "how the answer is read",
    "_raw_spool_started = True": "how the answer is read",
    "sse_buffer += chunk": "usage of a stream, a batch has none",
    "sse_observation_buffer = sse_buffer": "usage of a stream, a batch has none",
    "from .streaming import IncrementalUsageTracker": "usage of a stream, a batch has none",
    "if _inflight_tracker is not None:": "usage of a stream, a batch has none",
    "from .inflight_registry import mark_ttfb": "display",
    "body_for_metrics = ": "usage of an answer, a batch has none",
    "if not _charge_unknown:": "cost row from the usage, see _record_batch",
    "trace = PipelineTrace(": "display",
    "import logging as _logging": "display",
    "_ph = _compute_stable_prefix_hash(body)": "display",
    "ps.compression_stats.record_compression(": "display",
    "_rr_failure = ''": "optimization: advice to start a new session",
    "try: from tokenpak.proxy.cache_invalidator import": "optimization: a log of cache changes",
    "try: from tokenpak.proxy.request_pipeline import": "optimization: a forecast in the answer",
    "_cb_provider = ": "health of the provider, a refused request is free",
    "if get_rate_limit_registry().is_open(_cb_provider):": "health of the provider",
    "_record_upstream_limit(": "health of the provider",
    "if body:": "schema of one message, not of a batch",
    "auth_err = validate_auth(": "the provider refuses a request without a key",
}


def test_each_step_for_inference_only_has_a_decision_about_batches():
    tree = ast.parse(inspect.getsource(server))
    statements = [node for node in ast.walk(tree) if isinstance(node, (ast.If, ast.Assign))]
    found = set()
    for node in statements:
        asked = node.test if isinstance(node, ast.If) else node.value
        if "is_model_request" in {n.id for n in ast.walk(asked) if isinstance(n, ast.Name)}:
            text = ast.unparse(node.body[0] if isinstance(node, ast.If) else node)
            found.add(" ".join(text.split()))
    names = [n for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id == "is_model_request"]
    known = {step for step in found if step.startswith(tuple(_ONLY_INFERENCE))}
    assert found == known, "Decide: does this step protect the money or the data of a batch?"
    assert all(any(step.startswith(name) for step in found) for name in _ONLY_INFERENCE)
    assert len(names) == 25, "A new use of is_model_request: decide about batches above."


@pytest.mark.parametrize("status", [400, 429, 500, 502])
def test_a_refused_batch_has_no_cost_row(proxy, monkeypatch, tmp_path, status):
    monkeypatch.setenv("TOKENPAK_UPSTREAM_RETRIES", "0")
    proxy.answer = lambda request: httpx.Response(status, json={})
    assert _send(proxy, SMALL)[0] == status
    assert _cost_rows(proxy, tmp_path) == [] and proxy.session["requests"] == 0


def test_requests_that_fit_alone_are_not_too_large_together(proxy, monkeypatch, batch_path):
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
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
    for body in (b"", b"{}"):
        assert _send(proxy, body, prefix + BATCHES + "/msgbatch_1/cancel")[0] == 200
    assert proxy.send("GET", prefix + BATCHES, None, _CLAUDE).status == 200


def test_openai_batches_are_as_before(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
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


def test_the_token_limit_of_1_38_stays(proxy, monkeypatch):
    """It read the batch as one request to a model with no known context window."""
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_TOKENS", "2048")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_TOKENS", "4096")
    status, error = _send(proxy, _batch(_params(max_tokens=8192)))
    assert (status, error["reason"]) == (402, "projected_tokens_exceed_hard_block")


def test_an_image_does_not_lower_the_hard_limit(proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.06")
    image = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
    status, error = _send(proxy, _batch(_params([image])))
    assert (status, error["type"]) == (402, "tokenpak_spend_guard_hard_blocked")


def test_a_batch_that_costs_exactly_the_hard_limit_is_refused(proxy, monkeypatch):
    """Without the image allowance it costs 0.50 dollars. The average rate rounds."""
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.5")
    image = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
    content = [{"type": "text", "text": "a" * 1_000}, image]
    models = [OPUS] * 19 + [SONNET] * 10
    status, error = _send(proxy, _batch(*[_params(content, 750, model) for model in models]))
    assert (status, error["reason"]) == (402, "projected_cost_exceeds_hard_block")


def test_the_rolling_cap_counts_a_small_batch_as_1_38_did(proxy, monkeypatch):
    _forget(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.06")
    assert _send(proxy, SMALL)[0] == 402


def _batches(proxy) -> list[bytes]:
    return [request.content for request in proxy.received]


def _first_hold_expires(proxy, monkeypatch) -> str:
    status, error = _send(proxy, LARGE)
    assert status == 402
    assert _send(proxy, SMALL)[0] == 402  # The question waits.
    _later(monkeypatch, 100_000)
    return error["pending_id"]


def test_an_expired_hold_does_not_stop_a_batch_that_needs_no_question(proxy, monkeypatch):
    _first_hold_expires(proxy, monkeypatch)
    for _ in range(2):
        assert _send(proxy, SMALL)[0] == 200
    assert _batches(proxy) == [SMALL, SMALL]


@pytest.mark.parametrize("before", [(), (MANY,), (SMALL,), (SMALL, MANY)])
@pytest.mark.parametrize("reply", ["yes", "no"])
def test_a_late_reply_never_sends_another_batch(proxy, monkeypatch, tmp_path, before, reply):
    """The user saw one question. The reply to it comes after the batches in *before*."""
    first = _first_hold_expires(proxy, monkeypatch)
    for body in before:
        status, error = _send(proxy, body)
        # A batch with a question of its own gets the first question again.
        assert status == 200 if body == SMALL else error["pending_id"] == first
    sent = [body for body in before if body == SMALL]
    answer = {"messages": [{"role": "user", "content": reply}]}
    assert _send(proxy, answer)[0] == 402 and _holds(tmp_path) == ["discarded"]
    assert _batches(proxy) == sent
    # The way out: now the other batch has its own question, and a yes sends it.
    status, error = _send(proxy, MANY)
    assert status == 402 and error["pending_id"] != first
    assert _batches(proxy) == sent
    if reply == "yes":  # A used reply approves nothing more.
        assert _send(proxy, YES)[0] == 402 and _batches(proxy) == sent
    assert _send(proxy, {"messages": [{"role": "user", "content": "ok"}]})[0] == 200
    assert _batches(proxy) == [*sent, MANY]


TEXT, BLOCKS = "yes", [{"type": "text", "text": "yes"}]


def _yes(proxy, content, **headers) -> int:
    body = {"messages": [{"role": "user", "content": content}]}
    return _send(proxy, body, headers={**_CLAUDE, **headers})[0]


@pytest.mark.parametrize("forms", [(TEXT, BLOCKS), (BLOCKS, TEXT), (TEXT, TEXT)])
def test_the_reply_to_an_expired_hold_counts_once_in_each_form(proxy, monkeypatch, forms):
    _first_hold_expires(proxy, monkeypatch)
    assert _yes(proxy, forms[0]) == 402
    assert _send(proxy, MANY)[0] == 402
    assert _yes(proxy, forms[1]) == 402 and proxy.received == []


@pytest.mark.parametrize("path", [BATCHES, "/v1/messages"])
def test_another_agent_does_not_remove_an_expired_hold(proxy, monkeypatch, path):
    one, two = ({**_CLAUDE, "X-TokenPak-Agent": name} for name in ("a", "b"))
    assert _send(proxy, LARGE, headers=one)[0] == 402
    _later(monkeypatch, 100_000)
    other = SMALL if path == BATCHES else json.dumps(_params()).encode()
    assert _send(proxy, other, path, headers=two)[0] == 200
    assert _send(proxy, MANY, headers=one)[0] == 402
    assert _yes(proxy, TEXT, **{"X-TokenPak-Agent": "a"}) == 402
    assert _batches(proxy) == [other]


def test_the_path_of_a_gateway_does_not_hide_a_batch(proxy):
    gateway = "https://gw.example.com/v1/batches"
    _configure(proxy, _custom("mine", gateway, wire="anthropic-messages"))
    assert _send(proxy, HUGE, "/p/mine" + BATCHES)[0] == 402 and proxy.received == []
    address = "https://api.anthropic.com/v1/batches" + BATCHES
    assert _send(proxy, HUGE, address)[0] == 402 and proxy.received == []
    assert _send(proxy, b"{}", "/p/mine" + BATCHES + "/mb_1/cancel")[0] == 200


def test_another_name_below_the_messages_has_the_limits_too(proxy):
    body = _params("word " * 96_000, 16_000)
    assert _send(proxy, body, "/v1/messages/a-new-name")[0] == 402
    assert _send(proxy, {**YES, "model": SONNET}, "/v1/messages/a-new-name")[0] == 200
    assert [json.loads(request.content) for request in proxy.received] == [body]


def test_only_the_path_makes_a_batch(proxy):
    """An ordinary request keeps its estimate when it has a field with that name."""
    body = {**_params("word " * 900), "requests": json.loads(HUGE)["requests"]}
    assert _send(proxy, HUGE)[0] == 402
    assert _send(proxy, body, "/v1/messages", {"X-TokenPak-Session": "other", **_CLAUDE})[0] == 200


def test_an_estimate_shows_no_internal_fields(batch_path):
    shown = json.loads(estimate_only(estimate(MANY, "")))["spend_guard"]["estimate"]
    assert shown["projected_output_tokens"] == 40_000
    assert not [name for name in shown if name.startswith("_")]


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


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("cap", ["session", "fleet", "agent", "reserved"])
def test_a_sent_batch_counts_for_the_whole_window(proxy, monkeypatch, cap, restart):
    _forget(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    if cap == "session":
        monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.7")
    else:
        name = "FLEET" if cap == "fleet" else "AGENT"
        monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
        # A reservation counts the highest rates of the model.
        limit = "1.2" if cap == "reserved" else "0.9"
        monkeypatch.setenv(f"TOKENPAK_GUARD_ROLLING_PER_{name}_COST_USD", limit)
    if cap == "reserved":
        monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    headers = {**_CLAUDE, **({"X-TokenPak-Agent": "a"} if cap in ("agent", "reserved") else {})}
    assert _send(proxy, LARGE, headers=headers)[0] == 200
    assert proxy.monitor.flush()
    # Past the 10 minutes that a request without a cost row counts.
    _later(monkeypatch, 700)
    if restart:
        _forget(monkeypatch)
    assert _send(proxy, LARGE, headers=headers)[0] == 402
    assert len(proxy.received) == 1
    if cap != "session":
        _later(monkeypatch, 3_600)
        assert _send(proxy, LARGE, headers=headers)[0] == 200


def test_a_batch_without_a_session_counts_for_its_agent(proxy, monkeypatch):
    _forget(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD", "0.9")
    headers = {**_CLAUDE, "X-TokenPak-Agent": "a", "X-TokenPak-Session": ""}
    assert _send(proxy, LARGE, headers=headers)[0] == 200
    assert proxy.monitor.flush()
    with closing(sqlite3.connect(proxy.monitor.db_path)) as connection:
        assert connection.execute("SELECT session_id FROM requests").fetchall() == [("",)]
    _forget(monkeypatch)  # Only the row knows it now.
    assert _send(proxy, LARGE, headers=headers)[0] == 402
    assert len(proxy.received) == 1


def test_a_refused_batch_holds_nothing_when_the_client_reads_the_answer(proxy, monkeypatch):
    _forget(monkeypatch)
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_CAPS_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_ROLLING_PER_FLEET_COST_USD", "0.7")
    held = []

    def answer(request):
        held.append(len(rolling_caps._INFLIGHT))
        return httpx.Response(400, json={})

    def gone(self, status, *args):
        held.append(len(rolling_caps._INFLIGHT))
        raise BrokenPipeError("the client is gone")

    proxy.answer = answer
    monkeypatch.setattr(server._ProxyHandler, "send_response", gone)
    with pytest.raises((OSError, http.client.HTTPException)):
        _send(proxy, SMALL)
    assert held[:2] == [1, 0]


class _Cut(httpx.SyncByteStream):
    def __iter__(self):
        yield b'{"id": '
        raise httpx.ReadError("the connection broke")


@pytest.mark.parametrize("path", [BATCHES, BATCHES + "?alt=sse"])
@pytest.mark.parametrize("fault", ["client", "cut", "broken"])
def test_an_accepted_batch_counts_whatever_happens_to_the_answer(
    proxy, monkeypatch, tmp_path, path, fault
):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_SESSION_BLOCK_COST_USD", "0.7")
    monkeypatch.setattr(rolling_caps, "_INFLIGHT", {})
    json_type = {"Content-Type": "application/json"}
    if fault == "cut":
        proxy.answer = lambda request: httpx.Response(200, headers=json_type, content=b'{"id": ')
    if fault == "broken":
        proxy.answer = lambda request: httpx.Response(200, headers=json_type, stream=_Cut())
    with monkeypatch.context() as gone:
        if fault == "client":

            def leave(self, *args):
                raise BrokenPipeError("the client is gone")

            gone.setattr(server._ProxyHandler, "send_response", leave)
        try:
            _send(proxy, LARGE, path)
        except (OSError, ValueError, http.client.HTTPException):
            pass
    assert proxy.monitor.flush()
    assert _send(proxy, LARGE, path)[0] == 402
    assert len(proxy.received) == 1 and rolling_caps._INFLIGHT == {}
    assert len(_cost_rows(proxy, tmp_path)) == proxy.session["requests"] == 1


@pytest.mark.parametrize("status", [307, 400])
def test_a_refused_batch_ends_its_reservation(proxy, monkeypatch, tmp_path, status):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    proxy.answer = lambda request: httpx.Response(status, json={})
    assert _send(proxy, SMALL)[0] == status
    assert _rows(tmp_path, "SELECT status FROM budget_reservations") == ["released"]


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


def test_each_request_counts_at_the_rates_of_its_model(batch_path):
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


def test_a_ceiling_of_the_user_counts_the_whole_batch(batch_path):
    from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective

    risk = estimate(MANY, "")
    config = SpendGuardConfig()
    assert decide(risk, config, TIPDirective(max_tokens=50_000)).decision == "allow"
    assert decide(risk, config, TIPDirective(max_tokens=30_000)).threshold_hit == "tip_ceiling"


_NAMES = [
    ("/batches", True),
    ("/a-new-name", True),
    ("/batches/mb_1/cancel", False),
    ("/count_tokens", False),
]


@pytest.mark.parametrize(("name", "guarded"), _NAMES)
@pytest.mark.parametrize("prefix", ["", "/messages", "/v1/batches", "/v1/messages"])
@pytest.mark.parametrize("form", ["named", "absolute"])
def test_a_gateway_in_front_changes_no_limit(proxy, monkeypatch, form, prefix, name, guarded):
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
    path = "/v1/messages" + name
    if form == "named":
        gateway = "https://gw.example.com" + prefix
        _configure(proxy, _custom("mine", gateway, wire="anthropic-messages"))
        path = "/p/mine" + path
    else:
        path = "https://api.anthropic.com" + prefix + path
    assert _send(proxy, _params(), path)[0] == (402 if guarded else 200)


def test_a_long_path_is_read_once():
    path = "/v1/threads" + "/messages" * 7_000
    started = time.perf_counter()
    _is_guarded_target("POST", path)
    assert time.perf_counter() - started < 2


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
        ("/v1/files/messages/v1/messages/batches/mb_1/cancel", False),
        ("/v1/messages/x/messages/a-new-name", True),
        ("/v1/threads/t_1/messages/m_1", False),
        ("/v1/chat/completions/c_1/messages/m", False),
        ("https://gw.example.com/v1/batches/v1/messages/batches", True),
        ("https://gw.example.com/v1/batches/v1/messages%2Fbatches%3Fx", True),
        ("/v1/batches", False),
        ("/v1/files", False),
    ],
)
def test_what_the_guard_checks_besides_inference(path, guarded):
    assert _is_guarded_target("POST", path) is guarded
    assert not _is_guarded_target("GET", path) and not is_model_inference_target("POST", path)
