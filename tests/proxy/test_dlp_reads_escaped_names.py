# SPDX-License-Identifier: Apache-2.0
r"""A secret in the name of a JSON field, written with escapes such as ``\u0067``.

A client can write each letter of a name like this, and the provider reads the letter. So
the scan reads the decoded names where it reads the decoded texts.
"""

from __future__ import annotations

import json
import logging
import time

import pytest

from tests.proxy.test_dlp_block_keys import SIGN_INS, _websocket, _with_sign_in
from tests.security.test_dlp import _pem
from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner

# Synthetic values, built here so that no secret scan stops at this file.
KEY = "gh" + "p_" + "aB3" * 12
AWS_SECRET = "".join(("aB3x", "Y9kQ")) * 5
PASSWORD = "hunter2" + "Xy7" * 4
CLAUDE = {"x-api-key": "example-api-cred", "anthropic-version": "2023-06-01"}
OPENAI = {"Authorization": "Bearer sk-" + "synthetic"}
GEMINI = {"x-goog-api-key": "example-api-cred"}
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:"


def _escaped(text: str, *places: int) -> str:
    """*text* with an escape for the letters at *places*, or for each letter."""
    out = ""
    for place, letter in enumerate(text):
        if places and place not in places:
            out += letter
        elif ord(letter) > 126:
            out += json.dumps(letter)[1:-1]
        else:
            out += f"\\u{ord(letter):04x}"
    return out


def _claude(tool_input: object) -> dict:
    call = {"type": "tool_use", "id": "call_1", "name": "run", "input": tool_input}
    result = {"type": "tool_result", "tool_use_id": "call_1", "content": "one\ntwo"}
    messages = [
        {"role": "user", "content": "go on"},
        {"role": "assistant", "content": [call]},
        {"role": "user", "content": [result]},
    ]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages}


def _gemini(tool_input: object) -> dict:
    call = {"functionCall": {"name": "run", "args": tool_input}}
    return {"contents": [{"role": "model", "parts": [call]}]}


def _tool(name: str) -> dict:
    """A tool as OpenAI takes it, with a parameter of this *name*."""
    parameters = {"type": "object", "properties": {name: {"type": "string"}}}
    return {"type": "function", "function": {"name": "run", "parameters": parameters}}


#: The address, the headers and the body, with the name NAME in it.
ROUTES = {
    "messages": ("/v1/messages", CLAUDE, _claude({"a": [{"b": {"NAME": 1}}]})),
    "chat": (
        "/v1/chat/completions",
        OPENAI,
        {
            "model": "gpt-4o",
            "messages": [{"role": "user", "content": "go"}],
            "tools": [_tool("NAME")],
        },
    ),
    "responses": (
        "/v1/responses",
        OPENAI,
        {"model": "gpt-4o", "input": "go", "metadata": {"NAME": "x"}},
    ),
    "gemini": (GEMINI_URL + "generateContent", GEMINI, _gemini({"NAME": "x"})),
    "gemini-stream": (GEMINI_URL + "streamGenerateContent", GEMINI, _gemini({"NAME": "x"})),
    # Without the header, the proxy counts the tokens itself and sends nothing.
    "count": (
        "/v1/messages/count_tokens",
        {**CLAUDE, "X-TokenPak-Count-Mode": "native"},
        _claude({"NAME": 1}),
    ),
    "gemini-count": (GEMINI_URL + "countTokens", GEMINI, _gemini({"NAME": "x"})),
    "embeddings": (
        "https://api.openai.com/v1/embeddings",
        OPENAI,
        {"model": "text-embedding-3-small", "input": "go", "NAME": 1},
    ),
}


@pytest.fixture(autouse=True)
def the_default(monkeypatch):
    for name in ("TOKENPAK_DLP_MODE", "TOKENPAK_DLP_ENABLED", "TOKENPAK_DLP_PII_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())  # Each test can warn.


def _rules(text: str, mode: str = "block-keys") -> set[str]:
    """The rules for which the mode refuses *text*."""
    json.loads(text)
    scanner = DLPScanner(mode)
    return {f.rule_id for f in scanner._refusals(text, scanner.scan_request_text(text))[0]}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("mode", [None, "block-keys", "block", "redact", "warn"])
def test_no_escape_hides_a_key_in_a_name(recording_proxy, monkeypatch, caplog, route, mode):
    url, headers, body = ROUTES[route]
    if mode:
        monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    for name in (_escaped(KEY, 0), _escaped(KEY, 20), _escaped(KEY)):
        monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())
        caplog.clear()
        text = json.dumps(body).replace("NAME", name)
        with caplog.at_level(logging.DEBUG):
            answer = recording_proxy.send("POST", url, text.encode(), headers)
        assert "github-token" in caplog.text
        for part in (KEY, KEY[1:], KEY[-12:], name):
            assert part not in answer.body.decode() + caplog.text
        if mode == "warn":
            assert answer.status == 200 and KEY in str(
                json.loads(recording_proxy.received[-1].content)
            )
            continue
        error = json.loads(answer.body)["error"]
        assert (answer.status, error["type"], recording_proxy.received) == (403, "dlp_block", [])
        assert error["rule_ids"] == ["github-token"]


def test_a_websocket_closes(monkeypatch):
    dumps = json.dumps
    monkeypatch.setattr(json, "dumps", lambda *a, **k: dumps(*a, **k).replace(KEY, _escaped(KEY)))
    closed, sent = _websocket(monkeypatch, _claude({KEY: "value"}))
    assert ([code for code, _ in closed], sent) == ([1008], [])


@pytest.mark.parametrize("spelling", [str, lambda name: _escaped(name, 1), _escaped])
def test_a_name_is_read_like_a_text(spelling):
    def rules(name: str, mode: str = "block-keys") -> set[str]:
        return _rules('{"a": {"NAME": 1}}'.replace("NAME", spelling(name)), mode)

    for name in (KEY, f"use {KEY} here", f"token={KEY}&n=1", f"https://user:{KEY}@example.com/"):
        assert rules(name) == {"github-token"}
    assert rules(f"password = '{PASSWORD}'") == set()
    assert rules(f"password = '{PASSWORD}'", "block") == {"password"}
    # A secret that is split over several strings is not found, as the security guide says.
    first, second = spelling(KEY[:20]), spelling(KEY[20:])
    assert _rules(f'{{"{first}": 1, "{second}": "x"}}', "block") == set()


def test_no_control_sign_before_a_key_hides_it():
    """Written as JSON, the sign is ``\\u0007``, and the key seems to go on before its start."""
    assert _rules(json.dumps({"\x07" + KEY: 1})) == {"github-token"}
    pem = _pem("PRIVATE KEY")
    assert _rules(json.dumps({pem: 1})) == {"private-key-block"}
    assert _rules(json.dumps({"NAME": 1}).replace("NAME", _escaped(pem))) == {"private-key-block"}


@pytest.mark.parametrize("schema", ["{}", '{"properties": {"%s": {"type": "string"}}}'])
@pytest.mark.parametrize(
    ("name", "value", "mode", "rule"),
    [
        ("aws_secret_access_key", AWS_SECRET, "block-keys", "aws-secret-key"),
        ("password", PASSWORD, "block", "password"),
    ],
)
def test_a_name_with_an_escape_still_names_the_secret_after_it(schema, name, value, mode, rule):
    """Also if the same name is in the request without the escape."""
    schema = schema.replace("%s", name)
    for spelling in (name, _escaped(name, 5), _escaped(name)):
        text = f'{{"tools": [{schema}], "input": [{{"{spelling}": "{value}"}}]}}'
        assert _rules(text, mode) == {rule}, spelling
    split = f'{{"name": "{name}", "{_escaped("value", 1)}": "{value}"}}'
    assert _rules(split, "block") == _rules(split.replace("\\u0061", "a"), "block")


@pytest.mark.parametrize("name", SIGN_INS)
def test_the_sign_in_of_an_mcp_server_still_goes_out(name):
    field = SIGN_INS[name][2]
    text = json.dumps(_with_sign_in(name))
    for plain in (field, "max_tokens"):
        assert _rules(text.replace(f'"{plain}"', f'"{_escaped(plain, 2)}"')) == set()
    # The same key next to it is refused, as without the escape.
    assert _rules(text[:-1] + f', "{_escaped(KEY)}": 1}}') == {"github-token"}


@pytest.mark.parametrize(
    "name",
    [
        "^\\d+$",
        "C:\\Temp\\password.txt",
        "caf\u00e9",
        'the "password" field',
        "password",
        "api_key",
        "first line\nsecond line",
        "a/b",
        "\U0001f600",
        "",
    ],
)
def test_an_ordinary_name_is_no_finding(name):
    body = _claude({name: "text", "properties": {name: {"type": "string", "description": name}}})
    body["tools"] = [{"name": "run", "input_schema": {"patternProperties": {name: {}}}}]
    text = json.dumps(body)
    for spelling in (text, json.dumps(body, ensure_ascii=False)):
        assert DLPScanner("block", pii_email=True).scan_request_text(spelling) == []
    text = text.replace(json.dumps(name), f'"{_escaped(name)}"')
    assert json.loads(text) == body
    assert DLPScanner("block", pii_email=True).scan_request_text(text) == []


@pytest.fixture
def scanned(monkeypatch):
    """The texts that were scanned, in order."""
    texts: list[str] = []
    scan = DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: texts.append(text) or scan(self, text)
    )
    return texts


def test_only_a_name_with_an_escape_costs_a_scan(scanned):
    inner = json.dumps({"a": json.dumps({'say "b"': 1})})
    # Escapes in texts alone, also right before a quote and a colon.
    text = json.dumps({"one": "x\ny", "two": inner, "three": 'z\\":', "four": ': "', "five": "\\"})
    DLPScanner().scan_request_text(text)
    assert scanned[0] == text and set(scanned[1:]) == set(json.loads(text).values())
    scanned.clear()
    text = text.replace("three", _escaped("three", 2))
    DLPScanner().scan_request_text(text)
    assert "three" in scanned and not {"one", "two", "four", "five"} & set(scanned)
    assert len(scanned) == 8  # The request, five texts, the name, and one time all together.


@pytest.mark.parametrize("spelling", [str, lambda name: _escaped(name, 0)])
def test_the_scan_of_many_names_is_linear(spelling):
    def seconds(count: int) -> float:
        name = spelling("name")
        text = "{" + ", ".join(f'"{name}_{n}": "a\\nb"' for n in range(count)) + "}"
        best = 60.0
        for _ in range(3):
            start = time.perf_counter()
            assert DLPScanner().scan_request_text(text) == []
            best = min(best, time.perf_counter() - start)
        return best

    assert seconds(8000) < 16 * seconds(1000)
