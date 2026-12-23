# SPDX-License-Identifier: Apache-2.0
"""A gateway for Google gets the Google key of a Gemini request, and no other host does."""

from __future__ import annotations

import http.client
import json

import pytest

_KEY = "synthetic-" + "google-key"
_GEMINI = "/v1beta/models/gemini-2.5-pro:generateContent"
_BODY = {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]}
_GOOGLE = ["TOKENPAK_UPSTREAM_GOOGLE_GENERATIVE_AI", "TOKENPAK_UPSTREAM_GOOGLE"]


def _send(proxy, path: str, headers: dict[str, str], body=_BODY) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        connection.request(
            "POST", path, json.dumps(body), {"Content-Type": "application/json", **headers}
        )
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


@pytest.fixture
def proxy(monkeypatch, request):
    """``proxy(NAME=address)`` starts a proxy with these upstream settings."""
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")

    def start(**upstreams):
        for name, address in upstreams.items():
            monkeypatch.setenv(name, address)
        return request.getfixturevalue("recording_proxy")

    return start


@pytest.mark.parametrize("base", ["https://gw.example.com", "https://gw.example.com/google/"])
@pytest.mark.parametrize("in_url", [False, True], ids=["header", "query"])
@pytest.mark.parametrize("name", _GOOGLE)
def test_the_gateway_for_google_gets_the_key(proxy, name, in_url, base):
    server = proxy(**{name: base})
    path = f"{_GEMINI}?key={_KEY}" if in_url else _GEMINI
    assert _send(server, path, {} if in_url else {"x-goog-api-key": _KEY}) == 200
    (sent,) = server.received
    assert str(sent.url) == base.rstrip("/") + _GEMINI
    assert sent.headers["x-goog-api-key"] == _KEY


def test_a_request_without_a_key_is_still_refused(proxy):
    server = proxy(TOKENPAK_UPSTREAM_GOOGLE="https://gw.example.com")
    assert _send(server, _GEMINI, {}) == 401
    assert server.received == []


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/v1/messages", {"model": "claude-sonnet-4-6", "messages": []}),
        ("/v1/chat/completions", {"model": "gpt-4o", "messages": []}),
    ],
)
def test_a_google_key_does_not_fit_another_api_of_the_same_gateway(proxy, path, body):
    gateway = "https://gw.example.com"
    server = proxy(
        TOKENPAK_UPSTREAM_GOOGLE=gateway,
        TOKENPAK_UPSTREAM_ANTHROPIC=gateway,
        TOKENPAK_UPSTREAM_OPENAI=gateway,
    )
    assert _send(server, path, {"x-goog-api-key": _KEY}, body) == 401
    assert server.received == []


@pytest.mark.parametrize(
    ("google", "url"),
    [
        # Another vendor as the address for Google, and hosts that only look alike.
        ("https://api.openai.com", f"https://api.openai.com{_GEMINI}"),
        ("https://api.anthropic.com", f"https://api.anthropic.com{_GEMINI}"),
        ("https://gw.example.com", f"https://gw.example.com.other.example{_GEMINI}"),
        ("https://gw.example.com", f"https://gw.example.com:8443{_GEMINI}"),
        ("https://gw.example.com/google", f"https://gw.example.com/other{_GEMINI}"),
        ("https://gw.example.com/google", f"https://gw.example.com/google/../other{_GEMINI}"),
        ("https://gw.example.com/google", f"https://gw.example.com/google/%2e%2e/other{_GEMINI}"),
        # A path that is not one of Gemini. The key alone does not show the API.
        ("https://gw.example.com", "https://gw.example.com/v2/messages"),
        ("https://gw.example.com", "https://gw.example.com/vendor/other/responses"),
    ],
)
def test_the_key_goes_to_no_other_address(proxy, google, url):
    server = proxy(TOKENPAK_UPSTREAM_GOOGLE=google)
    server._intercept_hosts = {url.split("/")[2].split(":")[0]}
    assert _send(server, url, {"x-goog-api-key": _KEY}) in (400, 401)
    assert _send(server, f"{url}?key={_KEY}", {}) in (400, 401)
    assert server.received == []
