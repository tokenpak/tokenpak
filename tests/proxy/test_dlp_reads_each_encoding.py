# SPDX-License-Identifier: Apache-2.0
"""The scan reads a body in the encoding in which its reader takes it.

JSON with a byte order mark at the start is JSON for ``json.loads`` of the bytes and for a
provider, but not for ``json.loads`` of the text with the mark in it.
"""

from __future__ import annotations

import json

import pytest

from tests.proxy.test_dlp_block_keys import _async_server, _websocket
from tokenpak.core import shared_json
from tokenpak.security import dlp

# Synthetic, built here so that no secret scan stops at this file.
KEY = "gh" + "p_" + "aB3" * 12
ESCAPED = f"\\u{ord(KEY[0]):04x}{KEY[1:]}"
MARK = "[REDACTED:github-token]"
CLAUDE = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}
#: TokenPak changes no byte of a request of Claude Code.
CLAUDE_CODE = {**CLAUDE, "X-Claude-Code-Session-Id": "session-1"}
ENCODINGS = [
    "utf-8",
    "utf-8-sig",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "utf-32",
    "utf-32-le",
    "utf-32-be",
]


def _text(place: str, key: str = ESCAPED) -> str:
    tool_input = {"NAME": 1} if place == "name" else {"command": "caf\u00e9 NAME"}
    call = {"type": "tool_use", "id": "call_1", "name": "run", "input": tool_input}
    messages = [{"role": "user", "content": "go"}, {"role": "assistant", "content": [call]}]
    body = {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages}
    return json.dumps(body, ensure_ascii=False).replace("NAME", key)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("mode", ["block-keys", "block", "redact"])
@pytest.mark.parametrize("place", ["name", "value"])
@pytest.mark.parametrize("url", ["/v1/messages", "/v1/messages/batches"])
def test_an_escaped_key_is_refused(recording_proxy, monkeypatch, encoding, mode, place, url):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    body = _text(place).encode(encoding)
    answer = recording_proxy.send("POST", url, body, CLAUDE_CODE)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert json.loads(answer.body)["error"]["rule_ids"] == ["github-token"]


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("key", [KEY, ESCAPED], ids=["plain", "escaped"])
def test_redact_sends_utf_8_without_a_mark(recording_proxy, monkeypatch, encoding, key):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    body = _text("value", key).encode(encoding)
    assert recording_proxy.send("POST", "/v1/messages", body, CLAUDE).status == 200
    [sent] = recording_proxy.received
    assert json.loads(sent.content.decode("utf-8")) == json.loads(_text("value", MARK))


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("mode", ["block-keys", "block", "redact"])
def test_a_clean_body_goes_out_byte_for_byte(recording_proxy, monkeypatch, encoding, mode):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    body = _text("value", "a\\u0062c").encode(encoding)
    assert recording_proxy.send("POST", "/v1/messages", body, CLAUDE_CODE).status == 200
    assert recording_proxy.received[0].content == body


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("mode", ["block-keys", "block", "redact"])
@pytest.mark.parametrize("place", ["name", "value"])
def test_the_other_servers_read_it_too(monkeypatch, encoding, mode, place):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    body = _text(place).encode(encoding)
    closed, sent = _websocket(monkeypatch, body)
    answer, sent_by_async = _async_server(monkeypatch, body)
    if mode == "redact" and place == "value":
        for content in (*sent, *sent_by_async):
            assert MARK in str(json.loads(content)) and KEY not in str(json.loads(content))
        assert (len(sent), len(sent_by_async)) == (1, 1)
    else:
        assert ([code for code, _ in closed], sent) == ([1008], [])
        assert (answer.status_code, sent_by_async) == (403, [])


@pytest.mark.parametrize(
    ("body", "encoding"),
    [
        (b"", "utf-8"),
        (b"text", "utf-8"),
        (b"\xef\xbb\xbftext", "utf-8-sig"),
        (b"\xff\xfe\x00\x01", "utf-8"),  # Not JSON: a binary file can start like this.
        ('"text"'.encode("utf-16"), "utf-8"),
        ("[1]".encode("utf-16-be"), "utf-16-be"),
    ],
)
def test_the_encoding_of_a_body(body, encoding):
    assert shared_json.encoding(body) == encoding


def test_a_binary_file_with_the_mark_stays_binary():
    from tokenpak.proxy.server import _is_scanned_text

    assert _is_scanned_text(b"\xef\xbb\xbfid,key")
    assert not _is_scanned_text(b"\xef\xbb\xbf\x00\x01")
    assert not _is_scanned_text(b"\xef\xbb\xbf\xff")
