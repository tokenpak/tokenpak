# SPDX-License-Identifier: Apache-2.0
"""``redact`` reads the bytes that it wants to send again.

It changes the texts of a JSON request, but not the names of its fields. A secret in a
name must not go out, so such a request is refused, as on a route that changes no body.
What only reads like an address in a name: test_redact_leaves_addresses_in_names.py.
"""

from __future__ import annotations

import json
import logging
import time

import pytest

from tests.proxy.test_dlp_block_keys import _async_server, _websocket
from tests.security.test_dlp import _jwt
from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner
from tokenpak.security.retention_policy import check_transfer_allowed

# Synthetic values, built here so that no secret scan stops at this file.
KEY = "gh" + "p_" + "aB3" * 12
AWS_KEY = "AKIA" + "Q7" * 8
PASSWORD = "hunter2" + "Xy7" * 4
EMAIL = "jane" + "@" + "example.com"
#: Next to a placeholder, the rest of these reads as another secret.
BESIDE = [
    "password" + f": {AWS_KEY}|{EMAIL}:team/app.git",
    "secret" + f"={KEY}|https://user:" + PASSWORD + "@" + "example.com/x.git ",
]
CLAUDE = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}
GEMINI = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:"
#: The secret, the name of the field with it, and the rule.
NAMES = {
    "key": (KEY, KEY, "github-token"),
    "password": (PASSWORD, f"password = '{PASSWORD}'", "password"),
}


@pytest.fixture(autouse=True)
def _redact(monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_PII_EMAIL", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())  # Each test can warn.


def _claude(tool_input: object, text: str = "clean", **fields) -> dict:
    call = {"type": "tool_use", "id": "call_1", "name": "run", "input": tool_input}
    result = {"type": "tool_result", "tool_use_id": "call_1", "content": text}
    messages = [
        {"role": "user", "content": "go on"},
        {"role": "assistant", "content": [call]},
        {"role": "user", "content": [result]},
    ]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages, **fields}


def _gemini(tool_input: object) -> dict:
    call = {"functionCall": {"name": "run", "args": tool_input}}
    return {
        "contents": [
            {"role": "user", "parts": [{"text": "go on"}]},
            {"role": "model", "parts": [call]},
        ]
    }


def _refused(proxy, answer, *secrets: str, rule: str, log: str) -> dict:
    error = json.loads(answer.body)["error"]
    assert (answer.status, error["type"], proxy.received) == (403, "dlp_block", [])
    assert set(error["rule_ids"]) == {rule}
    for part in ("name of a JSON field", "Nothing was sent"):
        assert part in error["message"]
    for secret in secrets:
        assert secret not in answer.body.decode() + log
        assert secret[-12:] not in answer.body.decode() + log
    return error


@pytest.mark.parametrize("other", ["clean", f"use {AWS_KEY} here"], ids=["alone", "and-a-value"])
@pytest.mark.parametrize("name", NAMES)
def test_a_secret_in_the_name_of_a_field_is_refused(recording_proxy, caplog, name, other):
    secret, field, rule = NAMES[name]
    body = _claude({field: "value"}, other)
    with caplog.at_level(logging.DEBUG):
        answer = recording_proxy.send("POST", "/v1/messages", body, CLAUDE)
    error = _refused(recording_proxy, answer, secret, AWS_KEY, rule=rule, log=caplog.text)
    assert error["recovery"] == ["rewind", "new_session", "change_mode"]
    assert "1 secret(s) detected in a place that redaction does not change" in error["message"]
    assert "request blocked" in caplog.text and rule in caplog.text


@pytest.mark.parametrize("method", ["generateContent", "streamGenerateContent"])
def test_the_same_for_gemini(recording_proxy, caplog, method):
    headers = {"x-goog-api-key": "example-api-cred"}
    answer = recording_proxy.send("POST", GEMINI + method, _gemini({KEY: "value"}), headers)
    _refused(recording_proxy, answer, KEY, rule="github-token", log=caplog.text)


@pytest.mark.parametrize("place", ["name", "repeated-name", "value-with-a-repeated-name"])
def test_an_escape_hides_no_secret(recording_proxy, caplog, place):
    """JSON with a repeated name is redacted as text, where an escape hides a value."""
    hidden = f"\\u{ord(KEY[0]):04x}{KEY[1:]}"
    tool_input = {"SECRET": "value"} if "value" not in place else {"command": "echo SECRET"}
    body = json.dumps(_claude(tool_input)).replace("SECRET", hidden)
    if "repeated" in place:
        body = body[:-1] + ', "max_tokens": 16}'
    answer = recording_proxy.send("POST", "/v1/messages", body.encode(), CLAUDE)
    _refused(recording_proxy, answer, KEY, KEY[1:], rule="github-token", log=caplog.text)


#: JSON that is redacted as text, because writing it again would change it.
AS_TEXT = {
    "repeated-name": '"max_tokens": 16, "max_tokens": 16',
    "repeated-name-below": '"metadata": {"a": 1, "a": 2}',
    "no-number": '"temperature": NaN',
    "large-number": '"temperature": 1e400',
}


def _as_text(kind: str, body: dict) -> str:
    return json.dumps(body)[:-1] + f", {AS_TEXT[kind]}}}"


@pytest.mark.parametrize("kind", AS_TEXT)
@pytest.mark.parametrize("name", NAMES)
def test_json_that_is_redacted_as_text_keeps_no_other_name(recording_proxy, caplog, name, kind):
    """The replacement in the text would change the name, and the request would go out."""
    secret, field, rule = NAMES[name]
    body = _as_text(kind, _claude({field: "value"})).encode()
    answer = recording_proxy.send("POST", "/v1/messages", body, CLAUDE)
    _refused(recording_proxy, answer, secret, rule=rule, log=caplog.text)


@pytest.mark.parametrize("kind", ["repeated-name", "repeated-name-below"])
def test_its_values_are_replaced(recording_proxy, kind):
    body = _as_text(kind, _claude({"command": f"echo {KEY}"}))
    assert recording_proxy.send("POST", "/v1/messages", body.encode(), CLAUDE).status == 200
    [request] = recording_proxy.received
    assert request.content.decode() == body.replace(KEY, "[REDACTED:github-token]")


def test_a_finding_that_goes_on_into_a_name_is_refused(recording_proxy, caplog):
    """The replacement would remove the end of the value and the start of the name."""
    first, last = (f"-----{word} " + "RSA PRIVATE" + " KEY-----" for word in ("BEGIN", "END"))
    body = _as_text("repeated-name", _claude({"a": first, last: "value"}))
    answer = recording_proxy.send("POST", "/v1/messages", body.encode(), CLAUDE)
    _refused(recording_proxy, answer, rule="private-key-block", log=caplog.text)


@pytest.mark.parametrize("url", ["/v1/messages", "/v1/files"])
@pytest.mark.parametrize("place", ["name", "value"])
def test_without_json_a_name_cannot_be_told_from_a_value(recording_proxy, url, place):
    tool_input = {KEY: "value"} if place == "name" else {"command": KEY}
    body = json.dumps(_claude(tool_input))[:-1]
    answer = recording_proxy.send("POST", url, body.encode(), CLAUDE)
    assert (answer.status, recording_proxy.received) == (403, [])
    error = json.loads(answer.body)["error"]
    assert error["rule_ids"] == ["github-token"]
    assert "not one JSON object" in error["message"] and KEY not in error["message"]


@pytest.mark.parametrize("kind", AS_TEXT)
def test_the_same_in_the_async_server_and_a_transfer(monkeypatch, kind):
    text = _as_text(kind, _claude({KEY: "value"}))
    for scope in ("export", "external_provider"):
        decision = check_transfer_allowed(
            text, destination="a", recipient_scope=scope, mode="redact", may_redact=True
        )
        assert (decision.allowed, decision.rule_ids) == (False, ("github-token",))
        assert decision.redacted_text is None
    answer, sent = _async_server(monkeypatch, text.encode())
    assert (answer.status_code, sent) == (403, [])


def test_a_name_that_a_transform_adds_is_refused(recording_proxy, caplog):
    changed = json.dumps(_claude({KEY: "value"})).encode()
    recording_proxy.request_hook = lambda body, model, trace: (changed, 5, 5, 0)
    answer = recording_proxy.send("POST", "/v1/messages", _claude({"a": "value"}), CLAUDE)
    _refused(recording_proxy, answer, KEY, rule="github-token", log=caplog.text)


def test_a_websocket_closes(monkeypatch, caplog):
    closed, sent = _websocket(monkeypatch, _claude({KEY: "value"}))
    assert (closed, sent) == ([(1008, "Blocked by DLP policy")], [])
    assert KEY not in caplog.text


def _kept_values() -> dict:
    """What ``redact`` keeps, as the security guide says.

    A complete key in a thinking block or in encrypted content refuses the request:
    test_redact_is_as_strict_as_block_keys.py.
    """
    body = _claude(
        {"password": PASSWORD},  # Known only by the name of its field.
        mcp_servers=[
            {"type": "url", "url": "https://a.example", "name": "a", "authorization_token": KEY}
        ],
        tools=[{"type": "mcp", "headers": {KEY: KEY}}],
        input=[{"type": "reasoning", "encrypted_content": _jwt()}],
    )
    thinking = {"type": "thinking", "thinking": f"password = '{PASSWORD}'", "signature": "c2ln"}
    body["messages"][1]["content"].insert(0, thinking)
    return body


@pytest.mark.parametrize(
    ("body", "changed"),
    [
        (_claude({"command": "ls", "a b": [1, None, 2.5]}), False),
        (_claude({"command": f"echo {KEY}"}, f"password = '{PASSWORD}'"), True),
        (_kept_values(), False),
        (_claude({"a": BESIDE[0]}), True),
        (_claude({"a": BESIDE[1]}), True),
    ],
    ids=["clean", "values", "kept", "beside-a-placeholder", "beside-a-placeholder-2"],
)
def test_all_else_goes_out(recording_proxy, body, changed):
    data = json.dumps(body).encode()
    assert recording_proxy.send("POST", "/v1/messages", data, CLAUDE).status == 200
    [request] = recording_proxy.received
    sent = request.content.decode()
    assert ("[REDACTED:" in sent) is changed
    for secret in (KEY, AWS_KEY, PASSWORD, EMAIL):
        assert sent.count(secret) == (0 if changed else data.decode().count(secret))
    # The client sends its history again, also a text that has a placeholder already.
    assert recording_proxy.send("POST", "/v1/messages", request.content, CLAUDE).status == 200
    assert recording_proxy.received[-1].content.count(b"REDACTED") == sent.count("REDACTED")


def test_the_scan_of_the_names_is_linear():
    def seconds(count: int) -> float:
        body = json.dumps(_claude({f"name_{n}": "x" for n in range(count)}, KEY))
        best = 60.0
        for _ in range(3):
            start = time.perf_counter()
            text, left = DLPScanner("redact")._redact_and_check(body)
            best = min(best, time.perf_counter() - start)
            assert left == [] and KEY not in text
        return best

    assert seconds(8000) < 32 * seconds(1000)
