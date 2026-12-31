# SPDX-License-Identifier: Apache-2.0
"""What the scan skips for the provider, it skips only where the provider puts it.

A signed thinking block, encrypted content: a change breaks them. The input or the result of
a tool can have an object with the same names. A secret in it is like any other.
"""

from __future__ import annotations

import json

import pytest

from tests.security.test_dlp import _jwt
from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner

# Synthetic, built here so that no secret scan stops at this file.
KEY = "gh" + "p_" + "aB3" * 12
#: How a JSON text can write it. The scan of the text as it is does not find this.
ESCAPED = f"\\u{ord(KEY[0]):04x}{KEY[1:]}"
#: A secret, but no complete key: ``block-keys`` only warns about it.
TOKEN = _jwt()
MARK = "[REDACTED:github-token]"
CLAUDE = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}

#: KEY stands for the secret.
THINKING = {"type": "thinking", "thinking": "about KEY", "signature": "c2ln"}
REDACTED = {"type": "redacted_thinking", "data": "KEY"}
OPAQUE = {"type": "reasoning", "encrypted_content": "KEY"}
BLOCKS = {"thinking": THINKING, "redacted": REDACTED, "encrypted": OPAQUE}


def _claude(*blocks: object, role: str = "assistant", **fields: object) -> dict:
    messages = [{"role": "user", "content": "go on"}, {"role": role, "content": list(blocks)}]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages, **fields}


def _call(tool_input: object) -> dict:
    return {"type": "tool_use", "id": "call_1", "name": "run", "input": tool_input}


def _result(content: object) -> dict:
    return {"type": "tool_result", "tool_use_id": "call_1", "content": content}


#: Where no provider puts such a block.
ELSEWHERE = {
    "tool-input": lambda block: _claude(_call(block)),
    "deep-in-tool-input": lambda block: _claude(_call({"messages": _claude(block)["messages"]})),
    "tool-result": lambda block: _claude(_result([block]), role="user"),
    "metadata": lambda block: _claude("text", metadata={"a": [block]}),
    "message-of-the-user": lambda block: _claude(block, role="user"),
    "field-of-the-request": lambda block: _claude("text", reasoning=block),
    "message-of-another-list": lambda block: _claude("text", input=_claude(block)["messages"]),
}
CASES = [
    pytest.param(place(block), id=f"{name}-{kind}")
    for name, place in ELSEWHERE.items()
    for kind, block in BLOCKS.items()
    if (name, kind) != ("message-of-another-list", "encrypted")
] + [
    pytest.param(_claude({**THINKING, "signature": ""}), id="no-signature"),
    pytest.param(_claude({"type": "thinking", "thinking": "KEY"}), id="no-signature-field"),
    pytest.param(_claude({**THINKING, "signature": ["c2ln"]}), id="signature-is-a-list"),
    pytest.param(_claude({**THINKING, "thinking": {"a": "KEY"}}), id="thinking-is-an-object"),
    pytest.param(_claude({**REDACTED, "data": ["KEY"]}), id="data-is-a-list"),
    pytest.param(_claude({**THINKING, "thinking": "a", "note": "KEY"}), id="another-field"),
    pytest.param(_claude({**THINKING, "type": ["thinking"]}), id="type-is-a-list"),
    pytest.param(_claude({"type": "mcp_tool_result", "content": [OPAQUE]}), id="mcp-result"),
]


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())


def _body(request: dict, key: str) -> bytes:
    return json.dumps(request).replace("KEY", key).encode()


@pytest.mark.parametrize("mode", ["block-keys", "block"])
@pytest.mark.parametrize("request_", CASES)
def test_an_escaped_key_in_another_place_is_refused(recording_proxy, monkeypatch, request_, mode):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    body = _body(request_, ESCAPED)
    answer = recording_proxy.send("POST", "/v1/messages", body, CLAUDE)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert json.loads(answer.body)["error"]["rule_ids"] == ["github-token"]


@pytest.mark.parametrize("key", [KEY, ESCAPED], ids=["plain", "escaped"])
@pytest.mark.parametrize("request_", CASES)
def test_redact_replaces_it_there(recording_proxy, monkeypatch, request_, key):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    body = _body(request_, key)
    assert recording_proxy.send("POST", "/v1/messages", body, CLAUDE).status == 200
    [sent] = recording_proxy.received
    assert json.loads(sent.content) == json.loads(_body(request_, MARK))


@pytest.mark.parametrize("mode", ["block-keys", "block", "redact"])
@pytest.mark.parametrize("block", BLOCKS.values(), ids=list(BLOCKS))
def test_a_name_beside_the_type_is_refused(recording_proxy, monkeypatch, block, mode):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    clean = json.loads(json.dumps(block).replace("KEY", "a"))
    for request in (_claude(_call({**clean, "KEY": 1})), _claude({**clean, "KEY": 1})):
        body = _body(request, ESCAPED)
        answer = recording_proxy.send("POST", "/v1/messages", body, CLAUDE)
        assert (answer.status, recording_proxy.received) == (403, [])


SEARCH = {"type": "web_search_result", "url": "https://a.example", "encrypted_content": "KEY"}
ADVICE = {"type": "advisor_redacted_result", "encrypted_content": "KEY"}
IN_PLACE = {
    "thinking": ("/v1/messages", _claude(THINKING, REDACTED)),
    "no-text": ("/v1/messages", _claude({**THINKING, "thinking": "", "signature": "KEY"})),
    "compaction": (
        "/v1/messages",
        _claude({"type": "compaction", "content": "a", "encrypted_content": "KEY"}),
    ),
    "web-search": (
        "/v1/messages",
        _claude({"type": "web_search_tool_result", "tool_use_id": "s", "content": [SEARCH]}),
    ),
    "advisor": (
        "/v1/messages",
        _claude({"type": "advisor_tool_result", "tool_use_id": "s", "content": ADVICE}),
    ),
    "batch": (
        "/v1/messages/batches",
        {"requests": [{"custom_id": "a", "params": _claude(THINKING, REDACTED)}]},
    ),
}


@pytest.mark.parametrize("key", [TOKEN, ESCAPED], ids=["token", "escaped-key"])
@pytest.mark.parametrize("name", IN_PLACE)
def test_redact_keeps_it_where_the_provider_puts_it(recording_proxy, monkeypatch, name, key):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    url, request = IN_PLACE[name]
    body = _body(request, key)
    assert recording_proxy.send("POST", url, body, CLAUDE).status == 200
    [sent] = recording_proxy.received
    assert sent.content == body


@pytest.mark.parametrize("mode", ["block-keys", "redact"])
@pytest.mark.parametrize("name", IN_PLACE)
def test_a_complete_key_there_is_refused(recording_proxy, monkeypatch, name, mode):
    """``redact`` cannot replace it, and it is not weaker than ``block-keys``."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    url, request = IN_PLACE[name]
    answer = recording_proxy.send("POST", url, _body(request, KEY), CLAUDE)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert set(json.loads(answer.body)["error"]["rule_ids"]) == {"github-token"}


@pytest.mark.parametrize("key", [TOKEN, ESCAPED], ids=["token", "escaped-key"])
def test_redact_keeps_encrypted_content_of_openai(key):
    items = [OPAQUE, {"type": "message", "content": [OPAQUE]}]
    body = _body({"model": "gpt-5", "input": items}, key).decode()
    assert DLPScanner("redact")._redact_and_check(body) == (body, [])
    assert DLPScanner("redact").scan(TOKEN)  # In another place, it is replaced.


@pytest.mark.parametrize(("again", "found"), [("thinking", True), ("model", False)])
def test_a_repeated_field_does_not_stay(again, found):
    """A reader can take the first or the last of the two. The other fields stay."""
    body = json.dumps(_claude(THINKING)).replace(f'"{again}":', f'"{again}": "a", "{again}":')
    body = body.replace("KEY", ESCAPED)
    assert bool(DLPScanner("block").scan_request_text(body)) is found
    assert bool(DLPScanner("redact")._redact_and_check(body)[1]) is found
