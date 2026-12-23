# SPDX-License-Identifier: Apache-2.0
"""The address of a Gemini request chooses the model, so it also chooses the price.

Limits: hold at $0.005, hard block at $0.02. The request costs about $0.010 with
Gemini 2.5 Flash and about $0.031 with Gemini 2.5 Pro.
"""

from __future__ import annotations

import http.client
import json

import httpx
import pytest

from tokenpak.proxy import circuit_breaker, server

_FLASH, _PRO = "gemini-2.5-flash", "gemini-2.5-pro"
_URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:{}"
_HELD, _HARD = "tokenpak_spend_guard_blocked", "tokenpak_spend_guard_hard_blocked"


@pytest.fixture
def ask(tmp_path, monkeypatch):
    """``ask(address_model, text, body_model)`` gives the error type, ``ask.sent`` the sends."""
    monkeypatch.setattr(circuit_breaker, "_registry", circuit_breaker.CircuitBreakerRegistry())
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TOKENPAK_CREDS_ROUTER_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_DOLLAR_CAP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_BLOCK_COST_USD", "0.005")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_HARD_BLOCK_COST_USD", "0.02")
    monkeypatch.setattr("tokenpak.proxy.config.MONITOR_DB", str(tmp_path / "monitor.db"))
    sent: list[str] = []

    def provider(request):
        sent.append(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, json={})

    proxy = server.ProxyServer(host="127.0.0.1", port=0)
    monkeypatch.setattr(
        proxy._connection_pool,
        "_make_client",
        lambda *_a, **_k: httpx.Client(transport=httpx.MockTransport(provider), trust_env=False),
    )
    proxy.start(blocking=False)

    def send(model, text, body_model=None, action="generateContent"):
        body = {
            "contents": [{"role": "user", "parts": [{"text": text}]}],
            "generationConfig": {"maxOutputTokens": 4096},
        }
        if body_model:
            body["model"] = body_model
        connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
        connection.request(
            "POST",
            _URL.format(model, action),
            json.dumps(body),
            {
                "Content-Type": "application/json",
                "x-goog-api-key": "synthetic-key",
                "X-TokenPak-Session": "s1",
            },
        )
        answer = json.loads(connection.getresponse().read())
        connection.close()
        return answer.get("error", {}).get("type", "")

    send.sent = sent
    yield send
    proxy.stop()


@pytest.mark.parametrize("action", ["generateContent", "streamGenerateContent"])
@pytest.mark.parametrize("body_model", [None, _FLASH, _PRO, "models/" + _FLASH])
def test_the_address_decides_the_price(ask, body_model, action):
    assert ask(_PRO, "word " * 100, body_model, action) == _HARD
    assert ask(_PRO, "yes", body_model, action) == _HARD
    assert ask.sent == []


def test_a_cheap_address_is_held_and_not_refused(ask):
    assert ask(_FLASH, "word " * 100, _PRO) == _HELD
    assert ask.sent == []


def test_a_hold_is_not_approved_through_the_address_of_a_dearer_model(ask):
    assert ask(_FLASH, "word " * 100, _FLASH) == _HELD
    assert ask(_PRO, "yes", _FLASH) == _HARD
    assert ask.sent == []
    # The hold stays, and its own address still approves it.
    assert ask(_FLASH, "yes", _FLASH) == ""
    assert ask.sent == [f"{_FLASH}:generateContent"]
