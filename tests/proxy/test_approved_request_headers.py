# SPDX-License-Identifier: Apache-2.0
"""A request that Spend Guard held goes out with its own headers, each one time."""

from __future__ import annotations

import http.client
import json
from typing import Any

import httpx
import pytest

_LONG = "word " * 16_000
# Put together from parts, so that no secret scanner takes them for real keys.
_KEY = {"x-api-key": "sk-ant-" + "api03-synthetic"}
_SIGN_IN = {"Authorization": "Bearer sk-ant-" + "oat01-synthetic"}


@pytest.fixture
def proxy(monkeypatch, tmp_path, recording_proxy):
    recording_proxy._intercept_hosts = {"api.anthropic.com"}
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_AUDIT_DB", str(tmp_path / "guard.db"))
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_HARD_STOP_CONTEXT_WINDOW_PERCENT", "99")
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    recording_proxy.answer = lambda request: httpx.Response(
        200, stream=httpx.ByteStream(b"{}"), headers={"Content-Type": "application/json"}
    )
    return recording_proxy


def _body(text: str, stream: bool) -> dict[str, Any]:
    message = {"role": "user", "content": text}
    return {"model": "claude-sonnet-4-6", "max_tokens": 64, "stream": stream, "messages": [message]}


def _post(proxy, body: dict[str, Any], lines: list[tuple[str, str]]) -> int:
    """Send with these header lines, which a mapping cannot repeat."""
    data = json.dumps(body).encode()
    connection = http.client.HTTPConnection("127.0.0.1", proxy.port, timeout=15)
    try:
        connection.putrequest("POST", "https://api.anthropic.com/v1/messages")
        for name, value in [*lines, ("Content-Length", str(len(data)))]:
            connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        response.read()
        return response.status
    finally:
        connection.close()


@pytest.mark.parametrize("same_flags", [True, False], ids=["same-flags", "other-flags"])
@pytest.mark.parametrize("credential", [_KEY, _SIGN_IN], ids=["key", "sign-in"])
@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
@pytest.mark.parametrize(
    "betas",
    [["claude-code-20250219,oauth-2025-04-20"], ["oauth-2025-04-20", "claude-code-20250219"]],
    ids=["one-line", "two-lines"],
)
def test_an_approved_request_has_each_held_header_once(
    monkeypatch, proxy, betas, stream, credential, same_flags
):
    lines = [
        ("Content-Type", "application/json"),
        ("X-Claude-Code-Session-Id", "s1"),
        ("anthropic-version", "2023-06-01"),
        ("User-Agent", "claude-cli/2.0.0 (external, cli)"),
        ("X-Stainless-Lang", "js"),
        *credential.items(),
        *(("anthropic-beta", value) for value in betas),
    ]
    approval = lines
    if not same_flags:
        other = [("anthropic-beta", "other-2025-01-01"), ("X-Stainless-Lang", "python")]
        approval = [
            line for line in lines if line[0] not in ("anthropic-beta", "X-Stainless-Lang")
        ] + other
    held = _body(_LONG, stream)
    assert _post(proxy, held, lines) == 402
    assert proxy.received == []
    assert _post(proxy, _body("yes", stream), approval) == 200
    # The same request without the guard shows what the provider must get.
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    assert _post(proxy, held, lines) == 200
    approved, direct = (
        sorted((k.lower(), v) for k, v in request.headers.multi_items() if k != "x-request-id")
        for request in proxy.received
    )
    assert json.loads(proxy.received[0].content) == held
    assert ("anthropic-beta", ",".join(betas)) in direct
    assert approved == direct
