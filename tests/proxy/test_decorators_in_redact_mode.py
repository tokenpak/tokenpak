# SPDX-License-Identifier: Apache-2.0
"""Redact mode sends ordinary code unchanged, and still stops a real e-mail address."""

from __future__ import annotations

import json

import pytest

_URL = "https://api.anthropic.com/v1/messages"
# Put together from parts, so that no secret scanner takes them for real keys.
_SIGN_IN = {"Authorization": "Bearer sk-ant-" + "oat01-example-not-real-0000"}
_ROUTES = {
    "subscription": _SIGN_IN,
    "claude-code": {**_SIGN_IN, "User-Agent": "claude-cli/2.0.0", "X-Claude-Code-Session-Id": "s1"},
    "api-key": {"x-api-key": "sk-ant-" + "api03-example-not-real-0000"},
}
_CODE = {
    "file": "import pytest\n@pytest.fixture\ndef a():\n    return 1\n",
    "method": "class A:\n    @functools.cached_property\n    def b(self): ...\n",
    "diff": "@@ -1,3 +1,3 @@\n+@pytest.fixture\n-@pytest.mark.slow\n+    @app.get('/x')\n @app.put\n",
    "windows": "x = 1\r\n@app.route('/')\r\n+\t@app.post\r\n",
}


def _body(text: str) -> bytes:
    message = {"role": "user", "content": text}
    return json.dumps(
        {"model": "claude-sonnet-4-5", "max_tokens": 5, "messages": [message]}
    ).encode()


@pytest.fixture(autouse=True)
def _redact(monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "1")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.delenv("TOKENPAK_DLP_PII_EMAIL", raising=False)


@pytest.mark.parametrize("code", list(_CODE.values()), ids=list(_CODE))
@pytest.mark.parametrize("route", list(_ROUTES))
def test_code_with_decorators_is_sent_unchanged(recording_proxy, route, code):
    response = recording_proxy.send("POST", _URL, _body(code), _ROUTES[route])
    assert response.status == 200
    [request] = recording_proxy.received
    assert json.loads(request.content)["messages"][0]["content"] == code


@pytest.mark.parametrize(
    "text",
    [
        "jane@example.com",
        "a\njane@example.com",
        "+jane@example.com",
        "jane-@example.com",
        "jane.b_@example.com",
    ],
)
@pytest.mark.parametrize("route", list(_ROUTES))
def test_a_real_address_does_not_leave(recording_proxy, route, text):
    response = recording_proxy.send("POST", _URL, _body(text), _ROUTES[route])
    if route == "api-key":
        assert response.status == 200
        assert b"jane" not in recording_proxy.received[0].content
    else:
        assert response.status == 403
        assert json.loads(response.body)["error"]["type"] == "dlp_block_byte_exact"
        assert recording_proxy.received == []
