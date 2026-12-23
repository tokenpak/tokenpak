# SPDX-License-Identifier: Apache-2.0
"""A model in the URL decides the price and the limits, whatever the body says."""

from __future__ import annotations

import json
import sqlite3
import time
from urllib.parse import quote

import httpx
import pytest

from tokenpak.models import get_rates, get_registry
from tokenpak.proxy import tokenpak_guard
from tokenpak.proxy.router import request_model
from tokenpak.proxy.tokenpak_guard import get_model_max_context, orchestrator
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

_GOOGLE = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent"
_VERTEX = (
    "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1"
    "/publishers/google/models/%s:streamGenerateContent?alt=sse"
)
_AZURE = "https://example.openai.azure.com/openai/deployments/%s/chat/completions?api-version=1"
_GEMINI = {
    "contents": [{"role": "user", "parts": [{"text": "word " * 100}]}],
    "generationConfig": {"maxOutputTokens": 4096},
}
_CHAT = {"messages": [{"role": "user", "content": "word " * 100}], "max_tokens": 4096}
_CASES = pytest.mark.parametrize(
    ("url", "body", "model", "cheap"),
    [
        (_GOOGLE, _GEMINI, "gemini-2.5-pro", "gemini-2.5-flash"),
        (_VERTEX, _GEMINI, "gemini-2.5-pro", "gemini-2.5-flash"),
        (_AZURE, _CHAT, "gpt-4o", "gpt-4o-mini"),
    ],
    ids=["gemini", "vertex", "azure"],
)


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy):
    recording_proxy._intercept_hosts = {
        "generativelanguage.googleapis.com",
        "us-central1-aiplatform.googleapis.com",
        "example.openai.azure.com",
        "api.openai.com",
    }
    recording_proxy.answer = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(b"{}"), headers={"Content-Type": "application/json"}
    )
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    return recording_proxy


@pytest.fixture
def estimates(monkeypatch) -> list[tuple[str, float]]:
    found: list[tuple[str, float]] = []
    original = orchestrator._estimate_anchored

    def spy(body, model, *args, **kwargs):
        result = original(body, model, *args, **kwargs)
        found.append((result.model, result.projected_cost_usd))
        return result

    monkeypatch.setattr(orchestrator, "_estimate_anchored", spy)
    return found


def _send(proxy, url, body, session="url-session"):
    headers = {"Authorization": "Bearer sk-" + "synthetic", "X-TokenPak-Session": session}
    return proxy.send("POST", url, body, headers)


@_CASES
def test_a_cheaper_model_in_the_body_does_not_pass_a_hard_limit(
    monkeypatch, proxy, estimates, url, body, model, cheap
):
    _send(proxy, url % model, body, "first")
    _send(proxy, url % cheap, body, "second")
    (_, price), (_, cheap_price) = estimates
    assert cheap_price < price
    proxy.received.clear()
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", str((price + cheap_price) / 2))
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", str((price + cheap_price) / 2))
    response = _send(proxy, url % model, {"model": cheap, **body}, "third")
    assert (response.status, proxy.received) == (402, [])
    assert estimates[2][0] == model
    # The other direction: an expensive name in the body does not stop a cheap model.
    assert _send(proxy, url % cheap, {"model": model, **body}, "fourth").status == 200


@_CASES
def test_admission_receipts_and_billing_name_the_model_of_the_url(
    monkeypatch, tmp_path, proxy, url, body, model, cheap
):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    names: list[str] = []
    for name, index in (("admit", 2), ("price_usage", None)):
        original = getattr(RequestAccounting, name)

        def spy(*args, _original=original, _index=index, **kwargs):
            names.append(args[_index] if _index else kwargs["model"])
            return _original(*args, **kwargs)

        monkeypatch.setattr(RequestAccounting, name, spy)
    sent = {"model": cheap, **body}
    assert _send(proxy, url % model, sent).status == 200
    assert json.loads(proxy.received[0].content) == sent
    deadline = time.monotonic() + 10
    while len(names) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert names == [model, model]
    assert proxy.monitor.flush(timeout=5)
    connection = sqlite3.connect(tmp_path / "monitor.db")
    try:
        assert connection.execute("SELECT model FROM requests").fetchall() == [(model,)]
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("deployment", "body_model", "expected"),
    [
        ("gpt-4o", "gpt-4o-mini", "gpt-4o"),
        ("gpt%2D4o", "", "gpt-4o"),
        ("gpt-5-nano", "gpt-4o", "gpt-5-nano"),
        ("gpt-4o-20241120", "gpt-4o-mini", "gpt-4o"),
        ("gpt-4o-2024-11-20", "gpt-4o-mini", "gpt-4o"),
        # Not a date, so the name can be any model.
        ("gpt-4o-mini-20241335", "gpt-4o", "gpt-4o"),
        ("gpt-4o-mini-2024-1120", "gpt-4o", "gpt-4o"),
        # A name that only starts like a model can be any model.
        ("gpt-4o-mini-west", "gpt-4o", "gpt-4o"),
        ("gpt-4o-west", "gpt-4o-mini", "gpt-4o-mini"),
        ("production", "gpt-4o-mini", "gpt-4o-mini"),
        ("production", "claude-opus-4-1", "claude-opus-4-1"),
        ("production", "", ""),
    ],
)
def test_the_model_of_an_azure_deployment(deployment, body_model, expected):
    assert request_model(_AZURE % deployment, body_model) == expected


@pytest.mark.parametrize("name", ["gpt-5.6", "gpt-4o", "gpt-5-nano"])
@pytest.mark.parametrize("date", ["-20261201", "-2026-12-01"])
def test_a_dated_deployment_has_the_price_of_its_catalog_entry(name, date):
    model = request_model(_AZURE % (name + date), "")
    assert get_rates(model) == get_rates(name)


def test_no_catalog_name_loses_its_context_window_or_price():
    registry = get_registry()
    registry._ensure_loaded()
    names = [*registry._models, *registry._aliases]
    assert "gemini-2.0-flash" in names
    for name in names:
        entry = registry._aliases.get(name, name)
        window = get_model_max_context(name) or get_model_max_context(entry)
        rates = get_rates(name)
        for deployment in (name, f"{name}-20261201", f"{name}-2026-12-01"):
            model = request_model(_AZURE % quote(deployment, safe=""), "")
            found = get_model_max_context(model), get_rates(model)
            assert found == (window, rates), deployment


def test_a_deployment_with_the_name_of_an_alias_keeps_its_context_limit(monkeypatch, proxy):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    messages = [{"role": "user", "content": "word " * 11_000}]
    body = {**_CHAT, "model": "gemini-2.0-flash", "messages": messages}
    assert _send(proxy, _AZURE % "gemini-2.0-flash", body).status == 402
    assert proxy.received == []


@pytest.mark.parametrize("text", [";x", "%3Bx"])
def test_a_parameter_in_the_path_does_not_hide_a_model_request(monkeypatch, proxy, text):
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.0001")
    url = (_GOOGLE % "gemini-2.5-pro").replace(":generate", f"{text}:generate")
    assert _send(proxy, url, _GEMINI).status == 402
    assert proxy.received == []


def test_a_dated_deployment_has_the_hard_limit_of_its_model(monkeypatch, proxy, estimates):
    """The date must not lead to the price of a shorter name, here ``gpt-5``."""
    body = {**_CHAT, "model": "gpt-5.6"}
    _send(proxy, _AZURE % "gpt-5.6", body, "first")
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", str(estimates[0][1] * 0.6))
    proxy.received.clear()
    assert _send(proxy, _AZURE % "gpt-5.6-2026-12-01", body, "second").status == 402
    assert proxy.received == []


@pytest.mark.parametrize("colon", [":", "%3A", "%3a"])
@pytest.mark.parametrize("operation", ["generateContent", "streamGenerateContent?alt=sse"])
def test_an_estimate_has_the_format_of_the_operation_in_every_spelling(proxy, colon, operation):
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro{colon}{operation}"
    )
    body = {"contents": [{"role": "user", "parts": [{"text": "[TPK: estimate=on] hello"}]}]}
    response = _send(proxy, url, body)
    assert (response.status, proxy.received) == (200, [])
    assert b"candidates" in response.body
    assert response.body.startswith(b"data: ") == ("sse" in operation)


@pytest.mark.parametrize(
    ("path", "guarded"),
    [
        ("/v1/files?next=%2Fv1%2Fresponses", False),
        ("/v1/chat%2Fcompletions?next=%2Fv1", True),
    ],
)
def test_only_the_path_is_decoded_to_find_a_model_request(monkeypatch, proxy, path, guarded):
    seen = []
    original = tokenpak_guard.prepare_inbound

    def spy(*args, **kwargs):
        seen.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(tokenpak_guard, "prepare_inbound", spy)
    body = {**_CHAT, "model": "gpt-4o"}
    assert _send(proxy, "https://api.openai.com" + path, body).status == 200
    assert seen == (["gpt-4o"] if guarded else [])


def test_a_url_without_a_model_leaves_the_body_in_charge():
    assert request_model("https://api.openai.com/v1/chat/completions", "gpt-4o") == "gpt-4o"
    assert request_model("https://api.openai.com/v1/chat/completions", "") == ""


@pytest.mark.parametrize(
    ("url", "model", "cheap"),
    [
        (_GOOGLE.replace("/models/", "/%6dodels/"), "gemini-2.5-pro", "gemini-2.5-flash"),
        (_GOOGLE.replace(":gen", "%3Agen"), "gemini-2.5-pro", "gemini-2.5-flash"),
        (_GOOGLE + "/", "gemini-2.5-pro", "gemini-2.5-flash"),
        (_GOOGLE.replace("/models/", "/x/../models/"), "gemini-2.5-pro", "gemini-2.5-flash"),
        (_AZURE.replace("/deployments/", "/%64eployments/"), "gpt-4o", "gpt-4o-mini"),
        (_AZURE.replace("completions?", "completions/?"), "gpt-4o", "gpt-4o-mini"),
    ],
    ids=["encoded", "separator", "slash", "dots", "azure-encoded", "azure-slash"],
)
def test_another_spelling_of_the_url_has_the_same_limit(monkeypatch, proxy, url, model, cheap):
    body = _GEMINI if "gemini" in model else _CHAT
    monkeypatch.setenv("TOKENPAK_GUARD_HARD_BLOCK_COST_USD", "0.02")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "0.02")
    response = _send(proxy, url.replace("%s", model), {"model": cheap, **body})
    assert (response.status, proxy.received) == (402, [])


@pytest.mark.parametrize(
    "url",
    [
        "https://generativelanguage.googleapis.com/v1beta/tunedModels/mine:generateContent",
        "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/l/endpoints/1"
        ":generateContent",
    ],
)
def test_a_url_with_the_name_of_a_customer_leaves_the_body_in_charge(url):
    assert request_model(url, "gemini-2.5-pro") == "gemini-2.5-pro"


def test_a_deployment_with_a_free_name_has_the_context_limit_of_its_model(monkeypatch, proxy):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "50")
    monkeypatch.setenv("TOKENPAK_GUARD_BLOCK_COST_USD", "1000")
    body = {**_CHAT, "model": "gpt-4o", "messages": [{"role": "user", "content": "word " * 80_000}]}
    assert _send(proxy, _AZURE % "production", body).status == 402
    assert proxy.received == []


def test_reroute_gets_the_model_of_the_url_when_the_body_has_none(monkeypatch, proxy):
    from tokenpak.proxy import reroute

    seen = []
    original = reroute.evaluate_reroute

    def spy(payload, **kwargs):
        seen.append(payload.get("model"))
        return original(payload, **kwargs)

    monkeypatch.setattr(reroute, "evaluate_reroute", spy)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "1")
    for body in (_CHAT, {**_CHAT, "model": "gpt-4o-mini"}):
        assert _send(proxy, _AZURE % "gpt-4o", body).status == 200
        assert json.loads(proxy.received[-1].content) == body
    assert _send(proxy, _AZURE % "production", _CHAT).status == 200
    assert seen == ["gpt-4o", "gpt-4o", None]


@_CASES
def test_the_charge_and_the_receipt_have_the_price_of_the_url_model(
    monkeypatch, tmp_path, proxy, estimates, url, body, model, cheap
):
    monkeypatch.setenv("TOKENPAK_GUARD_RESERVATIONS_ENABLED", "1")
    if "contents" in body:
        usage = {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}],
            "usageMetadata": {
                "promptTokenCount": 1000,
                "candidatesTokenCount": 500,
                "cachedContentTokenCount": 0,
            },
        }
    else:
        usage = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
        }
    streams = "stream" in url
    data = json.dumps(usage).encode()
    proxy.answer = lambda request: httpx.Response(
        200,
        stream=httpx.ByteStream(b"data: " + data + b"\n\n" if streams else data),
        headers={"Content-Type": "text/event-stream" if streams else "application/json"},
    )
    receipts = []
    original = RequestAccounting.price_usage

    def spy(*args, **kwargs):
        receipts.append(original(*args, **kwargs))
        return receipts[-1]

    monkeypatch.setattr(RequestAccounting, "price_usage", spy)
    assert _send(proxy, url % model, {"model": cheap, **body}).status == 200
    deadline = time.monotonic() + 10
    while not receipts and time.monotonic() < deadline:
        time.sleep(0.01)
    assert proxy.monitor.flush(timeout=5)
    connection = sqlite3.connect(tmp_path / "monitor.db")
    ((name, sent, received, charge, reservation),) = connection.execute(
        "SELECT model, input_tokens, output_tokens, estimated_cost, guard_reservation_id"
        " FROM requests"
    )
    connection.close()
    rates, cheap_rates = get_rates(model), get_rates(cheap)
    assert (name, received) == (model, 500)
    if "contents" in body:
        assert sent == 1000
    assert charge == pytest.approx((sent * rates["input"] + 500 * rates["output"]) / 1_000_000)
    assert charge > (sent * cheap_rates["input"] + 500 * cheap_rates["output"]) / 1_000_000
    # The charge belongs to this reservation, which has the same model's price.
    connection = sqlite3.connect(tmp_path / "guard.db")
    ((key, reserved),) = connection.execute(
        "SELECT reservation_id, reserved_cost_usd FROM budget_reservations"
    )
    connection.close()
    assert key == reservation
    assert estimates == [(model, pytest.approx(reserved, abs=1e-6))]
    # An exact price receipt exists only for the native routes of two providers.
    assert receipts == [None]
