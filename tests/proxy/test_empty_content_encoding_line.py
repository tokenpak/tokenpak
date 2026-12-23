# SPDX-License-Identifier: Apache-2.0
"""An empty Content-Encoding line does not hide a compressed body from the secret scan."""

from __future__ import annotations

import gzip
import http.client
import json

import pytest

# Put together from parts, so that no secret scanner takes them for real keys.
_SECRET = "AKIA" + "IOSFODNN7EXAMPLE"
_ROUTES = {
    "openai": (
        "https://api.openai.com/v1/chat/completions",
        "gpt-4o",
        {"Authorization": "Bearer sk-" + "proj-example-not-real-000000"},
    ),
    "anthropic-key": (
        "https://api.anthropic.com/v1/messages",
        "claude-sonnet-4-5",
        {"x-api-key": "sk-ant-" + "api03-example-not-real-0000"},
    ),
    "claude-subscription": (
        "https://api.anthropic.com/v1/messages",
        "claude-sonnet-4-5",
        {"Authorization": "Bearer sk-ant-" + "oat01-example-not-real-0000"},
    ),
}
_LINES = {
    "empty-first": ["", "gzip"],
    "spaces-first": ["  ", "gzip"],
    "empty-last": ["gzip", ""],
    "only-gzip": ["gzip"],
}


def _send(proxy, route: str, text: str, lines: list[str]):
    url, model, headers = _ROUTES[route]
    body = {"model": model, "max_tokens": 5, "messages": [{"role": "user", "content": text}]}
    data = gzip.compress(json.dumps(body).encode())
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=20)
    connection.putrequest("POST", url)
    for name, value in {"Content-Type": "application/json", **headers}.items():
        connection.putheader(name, value)
    for value in lines:
        connection.putheader("Content-Encoding", value)
    connection.putheader("Content-Length", str(len(data)))
    connection.endheaders(data)
    response = connection.getresponse()
    response.read()
    connection.close()
    return response.status, body


def _plain(request) -> bytes:
    data = request.content
    return gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data


@pytest.mark.parametrize("lines", list(_LINES.values()), ids=list(_LINES))
@pytest.mark.parametrize("route", list(_ROUTES))
@pytest.mark.parametrize("mode", ["redact", "block"])
def test_a_secret_in_a_compressed_body_is_not_sent(
    monkeypatch, recording_proxy, mode, route, lines
):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    status, _ = _send(recording_proxy, route, f"key={_SECRET}", lines)
    refused = mode == "block" or route == "claude-subscription"
    assert status == (403 if refused else 200)
    assert len(recording_proxy.received) == (0 if refused else 1)
    assert not any(_SECRET.encode() in _plain(r) for r in recording_proxy.received)


@pytest.mark.parametrize("lines", list(_LINES.values()), ids=list(_LINES))
@pytest.mark.parametrize("route", list(_ROUTES))
def test_a_clean_compressed_body_arrives_readable(monkeypatch, recording_proxy, route, lines):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    status, body = _send(recording_proxy, route, "hello", lines)
    assert status == 200
    [request] = recording_proxy.received
    compressed = request.content[:2] == b"\x1f\x8b"
    assert (request.headers.get("content-encoding") == "gzip") is compressed
    assert json.loads(_plain(request))["messages"] == body["messages"]
