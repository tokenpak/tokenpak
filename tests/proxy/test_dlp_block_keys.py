# SPDX-License-Identifier: Apache-2.0
"""The default scanner mode ``block-keys``.

It refuses a request with a complete key of a provider or a private key block. Every
other finding gives a warning, and the request goes out as it is.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from types import SimpleNamespace

import pytest

from tests.proxy.test_custom_evaluate_final_bytes import (
    _chat,
    _delegate,
    _grant,
    _guard_rows,
    _hold,
    _post,
    bodies,
    proxy,
)
from tests.security.test_dlp import _UPPER, FORMATS, _jwt, _key, _pem
from tokenpak.config import check as config_check
from tokenpak.core import config_loader
from tokenpak.core.route_plan import Transform
from tokenpak.proxy import websocket
from tokenpak.security import dlp
from tokenpak.security.dlp import _AWS_EXAMPLES, _FIXED_KEY_RULES, DLPScanner

_FIXTURES = (bodies, proxy)
HEADERS = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}
AWS_ID, AWS_SECRET = "AKIA" + _key(16, _UPPER), _key(40)
ANTHROPIC, GITHUB = "sk-ant-" + "api03-" + _key(93), "gh" + "p_" + _key(36)
EXAMPLE_ID, EXAMPLE_SECRET = _AWS_EXAMPLES
PASSWORD = "hunter2" + _key(8)

KEYS = [(form.replace("{}", key), key, rule) for form, key, rule in FORMATS] + [
    (_pem(kind + "PRIVATE KEY", eol), "", "private-key-block")
    for kind in ("", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED ")
    for eol in ("\n", "\r\n")
]
KEYS = [item for item in KEYS if item[2] in _FIXED_KEY_RULES]
#: Text, the secret in it, and a rule that reports it.
ONLY_WARN = {
    "password": (f"password = '{PASSWORD}'", PASSWORD, "password"),
    "phone": ("Call 415-555-0134 today", "415-555-0134", "phone"),
    "ssn": ("SSN 123-45-6789", "123-45-6789", "ssn"),
    "bearer": (f"Authorization: Bearer {_key(40)}", _key(40), "http-auth-header"),
    "jwt": (_jwt(), _jwt(), "jwt-token"),
    "url": (f"postgresql://app:{PASSWORD}@db.example.com/x", PASSWORD, "url-password"),
    "api-key": (f"api_key={_key(30)}", _key(30), "generic-api-key"),
    "aws-example-id": (f"AWS_ACCESS_KEY_ID={EXAMPLE_ID}", EXAMPLE_ID, "aws-access-key"),
    "aws-example-secret": (
        f"AWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET}\n",
        EXAMPLE_SECRET,
        "aws-secret-key",
    ),
}


@pytest.fixture(autouse=True)
def the_default(monkeypatch):
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())  # Each test can warn.


def _claude(text: str, **fields) -> dict:
    messages = [{"role": "user", "content": text}]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages, **fields}


def _refusals(body: str, mode: str | None = None) -> set[str]:
    """The rules for which the mode refuses *body*."""
    scanner = DLPScanner(mode)
    return {f.rule_id for f in scanner._refusals(body, scanner.scan_request_text(body))[0]}


def _refused(text: str) -> set[str]:
    """The rules for which the default refuses *text*, as it is and in a JSON body."""
    rules = [_refusals(form) for form in (text, json.dumps(_claude(text)))]
    assert rules[0] == rules[1]
    return rules[0]


@pytest.mark.parametrize("mode", [None, "block-keys", " Block-Keys "])
@pytest.mark.parametrize("stream", [False, True])
def test_a_key_is_refused_and_nothing_is_sent(recording_proxy, monkeypatch, caplog, mode, stream):
    if mode:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    text = f"use {ANTHROPIC} and password = '{PASSWORD}', or call 415-555-0134"
    with caplog.at_level(logging.DEBUG):
        answer = recording_proxy.send("POST", "/v1/messages", _claude(text, stream=stream), HEADERS)
    error = json.loads(answer.body)["error"]
    assert (answer.status, error["type"], recording_proxy.received) == (403, "dlp_block", [])
    # Only the finding that refuses is in the answer, not the ones that would only warn.
    assert error["rule_ids"] == ["anthropic-api-key"]
    for part in (
        "anthropic-api-key",
        "Nothing was sent",
        "stays in the conversation",
        "Remove the key",
        "start a new conversation",
        "TOKENPAK_DLP_MODE=redact",
        "TOKENPAK_DLP_MODE=warn",
        "security.dlp_mode",
    ):
        assert part in error["message"]
    assert "request blocked" in caplog.text
    for secret in (ANTHROPIC, ANTHROPIC[-12:], PASSWORD, "415-555-0134"):
        assert secret not in answer.body.decode() + caplog.text


@pytest.mark.parametrize("name", ONLY_WARN)
def test_every_other_finding_is_sent_with_a_warning(recording_proxy, monkeypatch, caplog, name):
    text, secret, rule = ONLY_WARN[name]
    body = json.dumps(_claude(text)).encode()
    with caplog.at_level(logging.DEBUG):
        assert recording_proxy.send("POST", "/v1/messages", body, HEADERS).status == 200
    [request] = recording_proxy.received
    assert json.loads(request.content)["messages"] == json.loads(body)["messages"]
    [warning] = [r.getMessage() for r in caplog.records if "secret(s) detected" in r.getMessage()]
    assert rule in warning and "TOKENPAK_DLP_MODE=block-keys refuses only" in warning
    assert secret not in caplog.text
    # ``block`` stays as strict as before.
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    answer = recording_proxy.send("POST", "/v1/messages", body, HEADERS)
    assert (answer.status, len(recording_proxy.received)) == (403, 1)
    assert "Remove secrets before retrying" in json.loads(answer.body)["error"]["message"]


@pytest.mark.parametrize(
    ("url", "payload"),
    [
        ("/v1/messages/count_tokens", _claude(ANTHROPIC)),
        ("/v1/embeddings", {"input": [ANTHROPIC]}),
        ("/v1beta/models/m:countTokens", {"contents": [{"parts": [{"text": ANTHROPIC}]}]}),
    ],
)
def test_other_requests_get_the_same_answer(recording_proxy, url, payload):
    # Without this, the proxy counts the tokens itself and sends nothing.
    headers = {**HEADERS, "X-TokenPak-Count-Mode": "native"}
    assert recording_proxy.send("POST", url, payload, headers).status == 403
    assert recording_proxy.received == []
    payload = json.loads(json.dumps(payload).replace(ANTHROPIC, "SSN 123-45-6789"))
    assert recording_proxy.send("POST", url, payload, headers).status == 200
    assert len(recording_proxy.received) == 1


@pytest.mark.parametrize(("text", "key", "rule"), KEYS)
def test_each_complete_key_refuses(text, key, rule):
    assert rule in _refused(text)
    assert rule in _refused(f"first line\n{text}\nlast line")


@pytest.mark.parametrize(
    "form",
    [
        "Authorization: Bearer {}",
        "curl -H 'Authorization: token {}' x",
        "https://user:{}@example.com/x.git",
        "https://example.com/x?key={}&n=1",
        "https://example.com/x?next=%3D{}",
        "api_key={}",
        'API_KEY = "{}"',
        "password: {}",
        "secret={}",
        "--token {}",
    ],
)
@pytest.mark.parametrize("key", [ANTHROPIC, GITHUB, AWS_ID], ids=["anthropic", "github", "aws"])
def test_a_key_in_a_header_an_address_or_a_setting_refuses(form, key):
    """Also when another rule, which only warns, finds the same text."""
    assert _refused(form.replace("{}", key))


def test_a_long_run_after_the_start_of_a_key_is_decided_fast():
    """The words of a name are only looked for in a text of the length of a name."""
    for start in ("sk-" + "proj-", "gh" + "p_", "sk-" + "ant-", "xox" + "b-"):
        assert _refused(start * 20_000)
    assert _refused("sk-" + "proj-my-name-of-a-file-in-a-folder") == set()


@pytest.mark.parametrize("key", [ANTHROPIC, AWS_ID, f"aws_secret_access_key={AWS_SECRET}"])
def test_an_aws_example_does_not_hide_a_key(recording_proxy, key):
    text = f"{EXAMPLE_ID}\nAWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET}\n"
    assert _refused(text) == set()
    assert _refused(text + key) and _refused(f"{key}\n{text}")
    answer = recording_proxy.send("POST", "/v1/messages", _claude(text + key), HEADERS)
    assert (answer.status, recording_proxy.received) == (403, [])


@pytest.mark.parametrize(
    "text",
    [
        EXAMPLE_ID[:-1] + "F",
        "ASIA" + EXAMPLE_ID[4:],
        f"AWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET[:-1]}Z",
        f"AWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET.replace('/', '+')}",
        # The rule takes 40 characters, so what comes after them counts too.
        f"AWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET}7Q",
        f"AWS_SECRET_ACCESS_KEY={EXAMPLE_SECRET}=",
        f'AWS_SECRET_ACCESS_KEY="x{EXAMPLE_SECRET}"',
    ],
)
def test_a_near_copy_of_an_aws_example_is_refused(text):
    assert _refused(text)


@pytest.mark.parametrize("may_redact", [True, False])
def test_the_scan_after_a_transform(recording_proxy, monkeypatch, caplog, may_redact):
    if not may_redact:
        _grant(monkeypatch, Transform.CAPSULE)
    monkeypatch.setenv("TOKENPAK_REROUTE_ENABLED", "0")
    clean = {"model": "gpt-4o", "messages": [{"role": "user", "content": "clean"}]}
    openai = {"Authorization": "Bearer sk-" + "synthetic"}
    for text, status in ((f"password = '{PASSWORD}'", 200), (GITHUB, 403)):
        changed = _chat(text)
        recording_proxy.request_hook = lambda body, model, trace, new=changed: (new, 5, 5, 0)
        answer = recording_proxy.send("POST", "/v1/chat/completions", clean, openai)
        assert answer.status == status
    [request] = recording_proxy.received
    assert PASSWORD in request.content.decode()
    error = json.loads(answer.body)["error"]
    assert error["rule_ids"] == ["github-token"] and "Nothing was sent" in error["message"]
    assert GITHUB not in answer.body.decode() + caplog.text


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_held_request_with_a_key_keeps_its_hold(monkeypatch, bodies, proxy, tmp_path, wrapped):
    if wrapped:
        _delegate(monkeypatch)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    held = _hold(monkeypatch, proxy, f"key={GITHUB} ")
    monkeypatch.delenv("TOKENPAK_DLP_MODE")
    status, answer = _post(proxy, _chat("yes"))
    assert (status, bodies) == (403, []) and _guard_rows(tmp_path) == (["pending"], 0)
    assert "github-token" in answer["error"]["message"]
    assert GITHUB not in json.dumps(answer)
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "warn")
    assert _post(proxy, _chat("yes"))[0] == 200 and bodies == [held]


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_held_request_with_a_password_is_sent_unchanged(monkeypatch, bodies, proxy, wrapped):
    if wrapped:
        _delegate(monkeypatch)
    monkeypatch.delenv("TOKENPAK_DLP_MODE")
    held = _hold(monkeypatch, proxy, f"password = '{PASSWORD}' ")
    assert _post(proxy, _chat("yes"))[0] == 200 and bodies == [held]


def test_a_scan_that_fails_refuses(recording_proxy, monkeypatch):
    def fail(self, text):
        raise RuntimeError(text)

    monkeypatch.setattr(DLPScanner, "scan_request_text", fail)
    answer = recording_proxy.send("POST", "/v1/messages", _claude("clean"), HEADERS)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert json.loads(answer.body)["error"]["type"] == "dlp_scan_error"


def test_an_empty_mode_is_refused_and_named(recording_proxy, monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "")
    answer = recording_proxy.send("POST", "/v1/messages", _claude("clean"), HEADERS)
    error = json.loads(answer.body)["error"]
    assert (answer.status, error["type"], recording_proxy.received) == (403, "dlp_invalid_mode", [])
    assert "An empty value is not valid" in error["message"] and "block-keys" in error["message"]


@pytest.mark.parametrize("text", ["security:\n  dlp_mode:\n", "security:\n  dlp_mode: null\n"])
def test_an_empty_setting_is_refused_like_an_empty_variable(
    recording_proxy, monkeypatch, tmp_path, text
):
    config = tmp_path / "empty.yaml"
    config.write_text(text)
    monkeypatch.setenv("TOKENPAK_CONFIG", str(config))
    monkeypatch.setattr(config_loader, "_config", None)
    named = "The DLP mode in security.dlp_mode is empty"
    data = {"security": {"dlp_mode": None}}
    for read in (
        lambda: dlp.resolve_dlp_mode(read_config_file=True),
        lambda: dlp.resolve_dlp_mode(env={}, config=data),
        lambda: config_loader.get("security.dlp_mode", "block-keys", "TOKENPAK_DLP_MODE", str),
    ):
        with pytest.raises(ValueError, match=named):
            read()
    assert [p.name for p in config_check.check_settings(data) if p.error] == ["security.dlp_mode"]
    answer = recording_proxy.send("POST", "/v1/messages", _claude("clean"), HEADERS)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert "security.dlp_mode" in json.loads(answer.body)["error"]["message"]
    # Without the name, the default is in effect.
    for other in ({}, {"security": None}, {"security": {}}):
        assert dlp.resolve_dlp_mode(env={}, config=other) == "block-keys"
        assert not [p for p in config_check.check_settings(other) if p.error]
    config.write_text("port: 8766\n")
    monkeypatch.setattr(config_loader, "_config", None)
    assert dlp.resolve_dlp_mode(read_config_file=True) == "block-keys"
    assert config_loader.get("security.dlp_mode", None, "TOKENPAK_DLP_MODE", str) is None


def _websocket(monkeypatch, body: dict | str | bytes) -> tuple[list, list]:
    """The closes of the socket and the bodies for the provider."""
    closed: list[tuple[int, str]] = []
    sent: list[bytes] = []

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, method, path, body=b"", headers=None):
            sent.append(body)
            raise OSError("no provider here")

    class Socket:
        request = SimpleNamespace(path="/ws", headers=dict(HEADERS))

        async def recv(self):
            return json.dumps(body) if isinstance(body, dict) else body

        async def send(self, _data):
            raise AssertionError("nothing to send")

        async def close(self, code=1000, reason=""):
            closed.append((code, reason))

    monkeypatch.setattr(websocket.http.client, "HTTPSConnection", Connection)
    asyncio.run(websocket._ws_handler(Socket(), lambda body: (body, 0, 0, 0)))
    return closed, sent


def test_websocket(monkeypatch, caplog):
    for text, _key_text, rule in KEYS:
        [(code, reason)], sent = _websocket(monkeypatch, _claude(text))
        assert (code, sent) == (1008, []) and rule in reason and "TOKENPAK_DLP_MODE" in reason
        assert len(reason.encode()) <= 123  # A longer reason breaks the close frame.
        assert text not in reason
    for text, secret, rule in ONLY_WARN.values():
        [(code, _reason)], [body] = _websocket(monkeypatch, _claude(text))
        assert code == 1011 and json.loads(body)["messages"] == _claude(text)["messages"]
        assert rule in caplog.text and secret not in caplog.text


def _async_server(
    monkeypatch, body: dict | bytes, headers: dict | None = None, path: str = "/v1/messages"
) -> tuple:
    """The answer, if the async server refuses, and the bodies for the provider."""
    from starlette.requests import Request

    from tokenpak.proxy import server_async

    sent: list[bytes] = []

    class Client:
        def stream(self, _method, _url, content=b"", **_kwargs):
            sent.append(content)
            raise RuntimeError("no provider here")

    async def receive():
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        return {"type": "http.request", "body": data}

    monkeypatch.setattr(server_async, "_client", Client)
    monkeypatch.setattr(server_async, "_record_telemetry", lambda *a, **k: None)
    scope = {"type": "http", "method": "POST", "path": path, "query_string": b""}
    given = {"content-type": "application/json", **(headers or {})}
    raw = [(name.lower().encode(), value.encode()) for name, value in given.items()]
    request = Request({**scope, "headers": raw}, receive)
    state = SimpleNamespace(
        request_hook=None, telemetry_events=[], session={}, traces=[], monitor=None
    )
    monkeypatch.setattr(server_async, "_ps", lambda: state)
    answer = None
    # The provider is not there. What it would get is what counts.
    with contextlib.suppress(Exception):
        answer = asyncio.run(
            server_async._forward_request(request, f"https://api.anthropic.com{path}")
        )
    return answer, sent[:1]


def test_async_server(monkeypatch, caplog):
    text, secret, _rule = ONLY_WARN["password"]
    answer, sent = _async_server(monkeypatch, _claude(f"{ANTHROPIC} {text}"))
    error = json.loads(answer.body)["error"]
    assert (answer.status_code, error["rule_ids"], sent) == (403, ["anthropic-api-key"], [])
    assert "Nothing was sent" in error["message"]
    _answer, [body] = _async_server(monkeypatch, _claude(text))
    assert secret in body.decode()
    assert "refuses only complete provider keys" in caplog.text
    assert ANTHROPIC not in caplog.text + answer.body.decode() and secret not in caplog.text


#: The list, the fields of the entry, and the name that the warning shows.
SIGN_INS = {
    "claude": (
        "mcp_servers",
        {"type": "url", "authorization_token": GITHUB},
        "authorization_token",
    ),
    "openai": ("tools", {"type": "mcp", "authorization": GITHUB}, "authorization"),
    "headers": (
        "tools",
        {"type": "mcp", "headers": {"Authorization": f"Bearer {GITHUB}"}},
        "headers",
    ),
}


def _with_sign_in(name: str, text: str = "clean", *, first: bool = False) -> dict:
    place, entry, _field = SIGN_INS[name]
    server = {"name": "s", "url": "https://mcp.example.com/sse", **entry}
    body = _claude(text)
    return {place: [server], **body} if first else {**body, place: [server]}


@pytest.mark.parametrize("name", SIGN_INS)
def test_a_key_for_the_sign_in_of_an_mcp_server_is_sent(recording_proxy, monkeypatch, caplog, name):
    body = _with_sign_in(name)
    assert recording_proxy.send("POST", "/v1/messages", body, HEADERS).status == 200
    [request] = recording_proxy.received
    place, entry, field = SIGN_INS[name]
    assert json.loads(request.content)[place][0][field] == entry[field]
    assert f"a key in {place}[].{field} is permitted for the sign-in there" in caplog.text
    # The scan is not the last check, and ``redact`` leaves this field as it is.
    assert "sent" not in caplog.text and "redact replaces" not in caplog.text
    assert GITHUB not in caplog.text and "mcp.example.com" not in caplog.text
    # The strict mode refuses it, as before.
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
    assert recording_proxy.send("POST", "/v1/messages", body, HEADERS).status == 403
    assert len(recording_proxy.received) == 1


def _elsewhere(name: str, first: bool) -> list[dict]:
    """The body with the same key also in a message, a tool result, and so on."""
    place, entry, field = SIGN_INS[name]
    result = {"type": "tool_result", "tool_use_id": "t", "content": GITHUB}
    call = {"type": "tool_use", "id": "t", "name": "n", "input": {"mcp_servers": [entry]}}
    bodies = [_with_sign_in(name, GITHUB, first=first)]
    for block in (result, call):
        bodies.append(_with_sign_in(name, first=first))
        bodies[-1]["messages"][0]["content"] = [block]
    in_url = _with_sign_in(name, first=first)
    in_url[place][0]["url"] = f"https://mcp.example.com/?key={GITHUB}"
    return [*bodies, in_url]


@pytest.mark.parametrize("first", [True, False], ids=["field-first", "field-last"])
@pytest.mark.parametrize("name", SIGN_INS)
def test_the_same_key_in_another_place_is_refused(recording_proxy, name, first):
    for body in _elsewhere(name, first):
        answer = recording_proxy.send("POST", "/v1/messages", body, HEADERS)
        assert (answer.status, recording_proxy.received) == (403, []), body
        assert json.loads(answer.body)["error"]["rule_ids"] == ["github-token"]
        assert GITHUB not in answer.body.decode()


@pytest.mark.parametrize("name", SIGN_INS)
def test_the_field_in_another_place_is_refused(name):
    place, entry, field = SIGN_INS[name]
    value = entry[field]
    for body in (
        {field: value},
        {"metadata": {field: value}},
        {"metadata": {place: [entry]}},
        {place: entry},  # Not a list.
        {place: [[entry]]},
        {place: [{**entry, "type": "function"}]},
        {place: [{field: value}]},
        {place: [{"type": entry["type"], "token": value}]},
        {place: [{"type": entry["type"], "configuration": {field: value}}]},
        {"requests": [{"params": {place: [entry]}}]},
        [{place: [entry]}],
    ):
        assert _refusals(json.dumps(body)) == {"github-token"}, body
    assert _refusals(json.dumps({place: [entry]})) == set()


@pytest.mark.parametrize("name", SIGN_INS)
def test_a_body_that_cannot_be_read_is_refused(recording_proxy, name):
    text = json.dumps(_with_sign_in(name))
    place = SIGN_INS[name][0]
    broken = [
        text[:-1],
        text + "}",
        text.replace('"max_tokens": 16', '"max_tokens": NaN'),
        # Two values for one name: the provider can read the other one.
        text[:-1] + f', "{place}": []}}',
        text.replace('"type": "', '"type": "x", "type": "'),
        text + "\n" + text,
        "[" * 100_000 + text,
    ]
    for body in broken:
        assert _refusals(body) == {"github-token"}, body[:80]
    for body in broken[:2]:
        answer = recording_proxy.send("POST", "/v1/messages", body.encode(), HEADERS)
        assert (answer.status, recording_proxy.received) == (403, [])


@pytest.mark.parametrize("name", SIGN_INS)
@pytest.mark.parametrize("key", [ANTHROPIC, GITHUB], ids=["other-key", "same-key"])
def test_a_key_that_only_the_first_scan_finds_is_refused(recording_proxy, name, key):
    """After the escape of a letter: written again, the text is `Agh…`, which no rule finds."""
    text = json.dumps(_with_sign_in(name, "PLACE")).replace("PLACE", "\\u0041" + key)
    assert json.loads(text)["messages"][0]["content"] == "A" + key
    assert _refusals(text)
    answer = recording_proxy.send("POST", "/v1/messages", text.encode(), HEADERS)
    assert (answer.status, recording_proxy.received) == (403, [])


def _spellings(body: dict, key: str) -> list[str]:
    """The same request as different clients can write it."""
    text, plain = json.dumps(body), json.dumps(key)[1:-1]
    texts = [
        text,
        json.dumps(body, ensure_ascii=False),
        json.dumps(body, indent=2),
        "\n " + json.dumps(body, separators=(" , ", " : ")) + " \n",
        text.replace("/", "\\/"),
        text.replace("\\n", "\\u000a"),
    ]
    for at in (0, 40, 60, len(plain) - 1):
        if plain[at - 1] != "\\" != plain[at]:
            escaped = f"{plain[:at]}\\u{ord(plain[at]):04x}{plain[at + 1 :]}"
            texts.append(text.replace(plain, escaped))
    assert all(json.loads(text) == body for text in texts) and len(set(texts)) >= 7
    return texts


@pytest.mark.parametrize("name", SIGN_INS)
@pytest.mark.parametrize(
    ("key", "rule"),
    [(_pem("PRIVATE KEY"), "private-key-block"), (ANTHROPIC, "anthropic-api-key")],
    ids=["private-key", "anthropic"],
)
def test_the_spelling_of_the_json_does_not_change_the_decision(recording_proxy, name, key, rule):
    place, _entry, field = SIGN_INS[name]
    for text, status in (("caf\u00e9", 200), (f"caf\u00e9 {key}", 403)):
        body = _with_sign_in(name, text)
        body[place][0][field] = {"X-Key": key} if field == "headers" else key
        for spelling in _spellings(body, key):
            assert _refusals(spelling) == ({rule} if status == 403 else set()), spelling
            answer = recording_proxy.send("POST", "/v1/messages", spelling.encode(), HEADERS)
            assert answer.status == status


@pytest.mark.parametrize("name", SIGN_INS)
def test_a_field_does_not_account_for_a_key_that_the_scan_did_not_count(name):
    """The key is escaped in the field, and another letter hides it in the message."""
    text = json.dumps(_with_sign_in(name, "PLACE")).replace(GITHUB, "\\u0067" + GITHUB[1:])
    assert _refusals(text) == set()
    assert _refusals(text.replace("PLACE", "\\u0041" + GITHUB)) == {"github-token"}


def test_a_key_in_several_sign_ins_is_accounted_for():
    entries = [entry for _place, entry, _field in SIGN_INS.values()]
    pem = {"type": "mcp", "headers": {"X-Key": _pem("PRIVATE KEY")}}
    body = _claude("clean", tools=[*entries, *entries, pem, pem], mcp_servers=entries)
    for text in (json.dumps(body), json.dumps(body, indent=2), json.dumps(body, sort_keys=True)):
        assert _refusals(text) == set()


def test_redact_and_block_keys_read_one_list(monkeypatch):
    texts = [json.dumps(_with_sign_in(name)) for name in SIGN_INS]
    redact = DLPScanner("redact", pii_email=False)
    assert [redact._redact_request_text(text) for text in texts] == texts
    assert [_refusals(text) for text in texts] == [set()] * 3
    monkeypatch.setattr(dlp, "_MCP_SERVER_FIELDS", frozenset({"other"}))
    assert not [text for text in texts if GITHUB in redact._redact_request_text(text)]
    assert [_refusals(text) for text in texts] == [{"github-token"}] * 3


@pytest.mark.parametrize("name", SIGN_INS)
def test_a_sign_in_after_a_transform_and_in_a_held_request(monkeypatch, bodies, proxy, name):
    place, entry, _field = SIGN_INS[name]
    monkeypatch.delenv("TOKENPAK_DLP_MODE")
    held = _hold(monkeypatch, proxy, **{place: [entry]})
    assert _post(proxy, _chat("yes"))[0] == 200
    assert [json.loads(body) for body in bodies] == [json.loads(held)]  # The proxy sorts tools.
    monkeypatch.setenv("TOKENPAK_GUARD_ENABLED", "0")
    for text, status in (("other", 200), (GITHUB, 403)):
        changed = _chat(text, **{place: [entry]})
        proxy.request_hook = lambda body, model, trace, new=changed: (new, 5, 5, 0)
        assert _post(proxy, _chat("clean"))[0] == status
    assert len(bodies) == 2 and GITHUB in bodies[1].decode()


def test_a_sign_in_on_the_other_paths(recording_proxy, monkeypatch):
    count = {**HEADERS, "X-TokenPak-Count-Mode": "native"}
    for name in SIGN_INS:
        for body, sent in ((_with_sign_in(name), 1), (_with_sign_in(name, GITHUB), 0)):
            recording_proxy.received.clear()
            answer = recording_proxy.send("POST", "/v1/messages/count_tokens", body, count)
            assert (answer.status, len(recording_proxy.received)) == (200 if sent else 403, sent)
            assert len(_websocket(monkeypatch, body)[1]) == sent
            assert len(_async_server(monkeypatch, body)[1]) == sent


def test_the_look_for_words_reads_only_short_texts(monkeypatch):
    """It is slow for a start of a key that repeats, so a long text counts as a key."""
    read = []

    class Form:
        def search(self, text):
            read.append(len(text))

    monkeypatch.setattr(dlp, "_KEY_FORMS", dict.fromkeys(dlp._KEY_FORMS, Form()))
    for start in ("sk-" + "proj-", "gh" + "p_", "sk-" + "ant-", "xox" + "b-", "gl" + "pat-"):
        for size in (100, 250, 300, 2_000, 5_000):
            DLPScanner().scan(f"{start * (size // len(start))} ")
    assert len(read) == 10 and max(read) <= 255


def test_a_large_body_with_many_sign_ins_is_decided_fast():
    """One more scan of the body, not one for each field."""
    _place, entry, _field = SIGN_INS["headers"]
    body = _claude("word " * 200_000, tools=[entry] * 2_000)
    scans = []

    class Counting(DLPScanner):
        def scan(self, text):
            scans.append(len(text))
            return super().scan(text)

    scanner, text = Counting(), json.dumps(body)
    findings = scanner.scan_request_text(text)
    first = sum(scans)
    assert scanner._refusals(text, findings)[0] == []
    assert sum(scans) < 4 * first
