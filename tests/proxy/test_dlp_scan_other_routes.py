# SPDX-License-Identifier: Apache-2.0
"""Requests that are not for a model get the secret scan of the model requests.

Each test sends a request through the real handler. The provider is a stand-in
inside the process (``recording_proxy``).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

# Built at runtime, so that no key-shaped literal is in this file.
SECRET = "AKIA" + "Q3EXAMPLE7KEYZ2W"
ANTHROPIC = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}
OPENAI = {"Authorization": "Bearer " + "sk-" + "example-not-a-key"}
GOOGLE = {"x-goog-api-key": "example-goog-cred"}
MARK = "[REDACTED:aws-access-key]"
_PART = {"parts": [{"text": SECRET}]}
_OTHERS = {
    "completions": ("POST", "/v1/completions", OPENAI, {"prompt": SECRET}),
    "embeddings": ("POST", "/v1/embeddings", OPENAI, {"input": [SECRET]}),
    "moderations": ("POST", "/v1/moderations", OPENAI, {"input": SECRET}),
    "images": ("POST", "/v1/images/generations", OPENAI, {"prompt": SECRET}),
    "anthropic-complete": ("POST", "/v1/complete", ANTHROPIC, {"prompt": SECRET}),
    "google-count": ("POST", "/v1beta/models/m:countTokens", GOOGLE, {"contents": [_PART]}),
    "google-embed": ("POST", "/v1beta/models/m:embedContent", GOOGLE, {"content": _PART}),
    "google-cache": ("PATCH", "/v1beta/cachedContents/a", GOOGLE, {"contents": [_PART]}),
}


@pytest.mark.parametrize("name", _OTHERS)
@pytest.mark.parametrize("compilation", ["hybrid", "transparent"])
def test_other_requests_are_scanned(recording_proxy, monkeypatch, name, compilation) -> None:
    method, url, credential, payload = _OTHERS[name]
    recording_proxy.compilation_mode = compilation

    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    answer = recording_proxy.send(method, url, payload, credential)
    error = json.loads(answer.body)["error"]
    assert (answer.status, error["type"]) == (403, "dlp_block")
    assert "Remove secrets" in error["message"] and SECRET not in error["message"]
    assert recording_proxy.received == []

    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    answer = recording_proxy.send(method, url, payload, credential)
    if compilation == "transparent":  # The bytes of the client, or nothing.
        error = json.loads(answer.body)["error"]
        assert (answer.status, error["type"]) == (403, "dlp_block_byte_exact")
        assert "TOKENPAK_DLP_MODE=warn" in error["message"]
        assert recording_proxy.received == []
    else:
        assert answer.status == 200
        [request] = recording_proxy.received
        assert json.loads(request.content) == json.loads(json.dumps(payload).replace(SECRET, MARK))
        assert int(request.headers["content-length"]) == len(request.content)


@pytest.mark.parametrize("mode", ["redact", "block", "warn"])
def test_a_host_that_is_not_a_provider_is_scanned(recording_proxy, monkeypatch, mode) -> None:
    monkeypatch.setenv("TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS", "llm.example.com")
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    url = "https://llm.example.com/v1/chat/completions"
    status = recording_proxy.send("POST", url, {"input": SECRET}, OPENAI).status
    assert (status, len(recording_proxy.received)) == ((200, 1) if mode == "warn" else (403, 0))


def test_warn_and_off_send_the_same_bytes(recording_proxy, monkeypatch, caplog) -> None:
    from tokenpak.security import dlp

    dlp._warn_state.clear()
    body = b'{"input" :  "' + SECRET.encode() + b'"}'
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert recording_proxy.send("POST", "/v1/embeddings", body, OPENAI).status == 200
    assert "aws-access-key" in caplog.text and SECRET not in caplog.text
    caplog.clear()
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    assert recording_proxy.send("POST", "/v1/embeddings", body, OPENAI).status == 200
    assert "tokenpak.dlp" not in caplog.text
    assert [request.content for request in recording_proxy.received] == [body, body]


_LINE = b'{"input": "%s"}\n'
_TEXTS = {
    "jsonl": ("application/x-ndjson", _LINE + b'{"id": 1}\n'),
    "csv": ("text/csv", b"id,key\r\n1,%s\r\n"),
    "form": (
        "multipart/form-data; boundary=B",
        b'--B\r\nContent-Disposition: form-data; name="f"\r\n\r\n%s\r\n--B--\r\n',
    ),
}


@pytest.mark.parametrize("name", _TEXTS)
def test_redact_mode_refuses_a_text_file_and_says_why(recording_proxy, monkeypatch, name) -> None:
    kind, body = _TEXTS[name]
    headers = {**OPENAI, "Content-Type": kind}
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    answer = recording_proxy.send("POST", "/v1/files", body % SECRET.encode(), headers)
    message = json.loads(answer.body)["error"]["message"]
    assert answer.status == 403 and recording_proxy.received == []
    assert "not one JSON object" in message and "TOKENPAK_DLP_MODE=warn" in message
    assert recording_proxy.send("POST", "/v1/files", body % b"hello", headers).status == 200
    assert recording_proxy.received[0].content == body % b"hello"


@pytest.mark.parametrize("mode", ["redact", "block"])
@pytest.mark.parametrize("content", [b"\x89PNG\xff ", b"RIFF\0\0"], ids=["png", "wave"])
def test_a_binary_file_goes_out_unchanged(recording_proxy, monkeypatch, mode, content) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", "1")
    body = content + b" a@example.org "
    assert recording_proxy.send("POST", "/v1/files", body, OPENAI).status == 200
    assert recording_proxy.received[0].content == body


def test_a_body_above_the_limit_is_not_scanned_and_the_log_says_it(
    recording_proxy, monkeypatch, caplog
) -> None:
    from tokenpak.proxy import server

    body = json.dumps({"input": SECRET}).encode()
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    monkeypatch.setattr(server, "_DLP_MAX_OTHER_BODY", len(body))
    assert recording_proxy.send("POST", "/v1/embeddings", body, OPENAI).status == 403
    monkeypatch.setattr(server, "_DLP_MAX_OTHER_BODY", len(body) - 1)
    assert recording_proxy.send("POST", "/v1/embeddings", body, OPENAI).status == 200
    assert recording_proxy.received[0].content == body
    assert f"a body of {len(body)} bytes is too long to scan" in caplog.text
    # The limit is not for model requests.
    assert recording_proxy.send("POST", "/v1/messages", body, ANTHROPIC).status == 403


@pytest.mark.parametrize("url", ["/v1/messages", "/v1/embeddings"])
@pytest.mark.parametrize("value", [" REDACT ", "Redact", "Block", " block"])
def test_a_mode_with_other_case_or_spaces_works(recording_proxy, monkeypatch, url, value) -> None:
    monkeypatch.setenv("TOKENPAK_DLP_MODE", value)
    status = recording_proxy.send("POST", url, {"input": SECRET}, ANTHROPIC).status
    assert status == (200 if "red" in value.lower() else 403)
    assert all(MARK.encode() in request.content for request in recording_proxy.received)


@pytest.mark.parametrize("value", [" REDACT ", "Block"])
def test_a_websocket_mode_with_other_case_or_spaces_works(monkeypatch, value) -> None:
    from tokenpak.proxy import websocket

    sent: list[bytes] = []
    closed: list[int] = []

    class Answer:
        status = 200
        read = staticmethod(lambda size=0: b"")

    class Connection:
        def __init__(self, *args: object, **kwargs: object) -> None: ...

        def request(self, method, path, body, headers) -> None:
            sent.append(body)

        def getresponse(self) -> Answer:
            return Answer()

        def close(self) -> None: ...

    class Socket:
        request = SimpleNamespace(path="/ws", headers=dict(ANTHROPIC))

        async def recv(self) -> str:
            return json.dumps({"model": "claude-sonnet-4-6", "messages": [{"content": SECRET}]})

        async def send(self, data: object) -> None: ...

        async def close(self, code: int = 1000, reason: str = "") -> None:
            closed.append(code)

    monkeypatch.setenv("TOKENPAK_DLP_MODE", value)
    monkeypatch.setattr(websocket.http.client, "HTTPSConnection", Connection)
    asyncio.run(websocket._ws_handler(Socket(), lambda body: (body, 0, 0, 0)))
    if value == "Block":
        assert (sent, closed) == ([], [1008])
    else:
        assert MARK.encode() in sent[0] and SECRET.encode() not in sent[0]


@pytest.mark.parametrize("url", ["/v1/messages", "/v1/embeddings"])
@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-be", "utf-32", "utf-32-le"])
def test_utf_16_and_utf_32_are_decoded_for_the_scan(
    recording_proxy, monkeypatch, url, encoding
) -> None:
    clean, secret = (json.dumps({"input": t}).encode(encoding) for t in ("caf\u00e9", SECRET))
    for mode in ("block", "redact"):
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
        recording_proxy.received.clear()
        assert recording_proxy.send("POST", url, clean, ANTHROPIC).status == 200
        assert recording_proxy.received[0].content == clean
        status = recording_proxy.send("POST", url, secret, ANTHROPIC).status
        assert status == (403 if mode == "block" else 200)
    assert json.loads(recording_proxy.received[1].content) == {"input": MARK}


def test_wide_first_bytes_do_not_hide_a_secret(recording_proxy, monkeypatch) -> None:
    """A model request that only starts like UTF-16 is scanned as it was."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    body = b"{\0" + SECRET.encode()
    assert recording_proxy.send("POST", "/v1/messages", body, ANTHROPIC).status == 403
