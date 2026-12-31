# SPDX-License-Identifier: Apache-2.0
"""``redact`` never sends a complete key for which ``block-keys`` refuses the request.

It replaces the key, or it refuses too. The secret key of AWS has no form of its own: only
the name of the field in front of it shows it, so the value alone is not enough.
"""

from __future__ import annotations

import json
import random

import pytest

from tests.proxy.test_dlp_block_keys import KEYS, _async_server, _websocket
from tests.proxy.test_redact_reads_the_result_again import CLAUDE, EMAIL, KEY
from tests.security.test_dlp import _ALNUM, _key
from tokenpak.proxy import server as proxy_server
from tokenpak.security import dlp
from tokenpak.security.dlp import _FIXED_KEY_RULES, DLPScanner
from tokenpak.security.retention_policy import check_transfer_allowed

# Synthetic, built here so that no secret scan stops at this file.
SECRET = _key(40, _ALNUM + "+/")
MARK = "[REDACTED:aws-secret-key]"
AWS_NAMES = (
    "aws_secret_" + "access_key",
    "AWS_SECRET_" + "ACCESS_KEY",
    "aws_secret" + "_key",
    "Secret" + "AccessKey",
    "backup_secret_" + "access_key",
)
#: For each rule: the name of a field, its value, and the part that must not go out.
SAMPLES = [
    *{rule: ("command", text, key or text.split()[-4]) for text, key, rule in KEYS}.values(),
    *((name, SECRET, SECRET) for name in AWS_NAMES),
]
ENCODINGS = ("utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-32", "utf-32-be")


@pytest.fixture(autouse=True)
def _redact(monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_PII_EMAIL", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())


def _claude(call: dict, result: str) -> dict:
    messages = [
        {
            "role": "assistant",
            "content": [{"type": "tool_use", "id": "c", "name": "run", "input": call}],
        },
        {
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": "c", "content": result}],
        },
    ]
    return {"model": "claude-sonnet-4-6", "max_tokens": 16, "messages": messages}


def _chat(call: dict, result: str) -> dict:
    function = {"name": "run", "arguments": json.dumps(call)}
    messages = [
        {
            "role": "assistant",
            "tool_calls": [{"id": "c", "type": "function", "function": function}],
        },
        {"role": "tool", "tool_call_id": "c", "content": result},
    ]
    return {"model": "gpt-4o", "messages": messages}


def _responses(call: dict, result: str) -> dict:
    items = [
        {"type": "function_call", "call_id": "c", "name": "run", "arguments": json.dumps(call)},
        {"type": "function_call_output", "call_id": "c", "output": result},
    ]
    return {"model": "gpt-4o", "input": items}


def _gemini(call: dict, result: str) -> dict:
    parts = [
        {"functionCall": {"name": "run", "args": call}},
        {"functionResponse": {"name": "run", "response": {"result": result}}},
    ]
    return {
        "contents": [{"role": "model", "parts": parts[:1]}, {"role": "user", "parts": parts[1:]}]
    }


CLIENTS = {"claude": _claude, "chat": _chat, "responses": _responses, "gemini": _gemini}
#: Where the key is. Each makes a body from the function of a client.
PLACES = {
    "value": lambda new, name, value: new({name: value}, "clean"),
    "below": lambda new, name, value: new({"env": [{"a": {name: value}}]}, "clean"),
    "beside-an-address": lambda new, name, value: new({name: value, "to": EMAIL}, "clean"),
    "list": lambda new, name, value: new({name: [value, "clean"]}, "clean"),
    "pair": lambda new, name, value: new({"name": name, "value": value}, "clean"),
    "name": lambda new, name, value: new({value: name}, "clean"),
    "result": lambda new, name, value: new({}, f"{name}={value}"),
    "result-json": lambda new, name, value: new({}, json.dumps({name: value})),
    "metadata": lambda new, name, value: {**new({}, "clean"), "metadata": {name: value}},
    "top": lambda new, name, value: {**new({}, "clean"), name: value},
}


def _escaped(text: str) -> str:
    """The same JSON, with each letter in it as an escape."""

    def hide(node: object) -> str:
        if isinstance(node, dict):
            return "{" + ", ".join(f"{hide(k)}: {hide(v)}" for k, v in node.items()) + "}"
        if isinstance(node, list):
            return "[" + ", ".join(map(hide, node)) + "]"
        if isinstance(node, str):
            return '"' + "".join(f"\\u{ord(char):04x}" for char in node) + '"'
        return json.dumps(node)

    return hide(json.loads(text))


FORMS = {
    "plain": lambda text: text,
    "escaped": _escaped,
    "repeated-name": lambda text: text[:-1] + ', "n": 1, "n": 1}',
    "no-number": lambda text: text[:-1] + ', "n": NaN}',
}


def _goes_out(monkeypatch, mode: str, body: bytes, may_redact: bool = True) -> bytes | None:
    """What the HTTP proxy would send in the *mode*, or ``None`` if it refuses."""
    monkeypatch.setenv("TOKENPAK_DLP_MODE", mode)
    result = proxy_server._dlp_scan(body, set(), may_redact=may_redact)
    return None if result.refused else result.redacted or body


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("client", CLIENTS)
def test_no_key_goes_out(monkeypatch, client, place):
    refused = set()
    for name, value, key in SAMPLES:
        text = json.dumps(PLACES[place](CLIENTS[client], name, value))
        for form, change in FORMS.items():
            for encoding in ("utf-8", "utf-8-sig", "utf-16"):
                body = change(text).encode(encoding)
                if _goes_out(monkeypatch, "block-keys", body) is not None:
                    continue
                refused.add((name, value))
                assert _goes_out(monkeypatch, "redact", body, may_redact=False) is None
                sent = _goes_out(monkeypatch, "redact", body)
                if sent is None:
                    continue
                assert sent != body, (name, form, encoding)
                assert key not in json.dumps(json.loads(sent)), (name, form, encoding)
                assert _goes_out(monkeypatch, "block-keys", sent) == sent
    if place not in ("list", "pair", "name"):  # There, the name of the field shows no key.
        assert refused == {sample[:2] for sample in SAMPLES}
    assert {rule for _text, _key_text, rule in KEYS} == _FIXED_KEY_RULES


@pytest.mark.parametrize("encoding", ENCODINGS)
@pytest.mark.parametrize("route", ["http", "async", "websocket"])
def test_the_key_after_its_name_is_replaced(monkeypatch, recording_proxy, route, encoding):
    """The request goes out with all the rest of it."""
    for name in AWS_NAMES:
        for place in ("value", "below", "beside-an-address", "result-json", "metadata", "top"):
            body = json.dumps(PLACES[place](_claude, name, SECRET))
            expected = json.loads(body.replace(SECRET, MARK).replace(EMAIL, "[REDACTED:email]"))
            data = body.encode(encoding)
            if route == "http":
                recording_proxy.received.clear()
                recording_proxy.send("POST", "/v1/messages", data, CLAUDE)
                sent = [request.content for request in recording_proxy.received]
            else:
                run = {"async": _async_server, "websocket": _websocket}[route]
                _answer, sent = run(monkeypatch, data)
            if route == "websocket":
                expected["stream"] = True
            assert [json.loads(content) for content in sent] == [expected], (name, place)


@pytest.mark.parametrize("may_change", [True, False])
@pytest.mark.parametrize("route", ["http", "async", "websocket"])
def test_a_key_that_the_provider_needs_unchanged_is_refused(
    monkeypatch, recording_proxy, route, may_change
):
    """``redact`` keeps the text of a signed thinking block, so the key would go out."""
    if not may_change:
        monkeypatch.setenv("TOKENPAK_COMPILATION_MODE", "transparent")
    for text in (f"about {KEY}", f"{AWS_NAMES[0]}={SECRET}"):
        body = _claude({}, "clean")
        thinking = {"type": "thinking", "thinking": text, "signature": "c2ln"}
        body["messages"][0]["content"].insert(0, thinking)
        data = json.dumps(body).encode()
        assert _goes_out(monkeypatch, "block-keys", data) is None
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
        if route == "http":
            answer = recording_proxy.send("POST", "/v1/messages", data, CLAUDE)
            sent = recording_proxy.received
            assert (answer.status, text in answer.body.decode()) == (403, False)
        else:
            run = {"async": _async_server, "websocket": _websocket}[route]
            _answer, sent = run(monkeypatch, data)
        assert sent == []


def test_what_the_redaction_misses_is_refused(monkeypatch, recording_proxy, caplog):
    """The last look reads the whole text with the rules of ``block-keys``."""
    monkeypatch.setattr(dlp, "_redact_by_name", lambda name, value: value)
    body = _claude({AWS_NAMES[0]: SECRET, "to": EMAIL}, "clean")
    answer = recording_proxy.send("POST", "/v1/messages", body, CLAUDE)
    assert (answer.status, recording_proxy.received) == (403, [])
    assert json.loads(answer.body)["error"]["rule_ids"] == ["aws-secret-key"]
    assert SECRET not in answer.body.decode() + caplog.text


def test_only_a_complete_key_is_taken_from_its_name():
    """An example of AWS, a word and a password stay, as before."""
    example = dlp._AWS_EXAMPLES[1]
    fields = {
        AWS_NAMES[0]: example,
        AWS_NAMES[1]: "see the vault",
        AWS_NAMES[2]: SECRET[:39],
        AWS_NAMES[3]: "a" * 40,
        "password": "hunter2" + "Xy7" * 4,
        "commit": "0a1b2c3d" * 5,
    }
    body = json.dumps(_claude(fields, "clean"))
    assert DLPScanner("redact")._redact_and_check(body) == (body, [])
    longer = json.dumps(_claude({AWS_NAMES[0]: f"{SECRET} and {KEY}"}, "clean"))
    text, left = DLPScanner("redact")._redact_and_check(longer)
    assert left == [] and f"{MARK} and [REDACTED:github-token]" in text


def test_an_export_with_such_a_field_is_held_as_before():
    body = json.dumps(_claude({AWS_NAMES[0]: SECRET}, "clean"))
    decision = check_transfer_allowed(
        body, destination="a", recipient_scope="export", mode="redact", may_redact=True
    )
    assert (decision.allowed, decision.rule_ids) == (False, ("aws-secret-key",))


def test_random_bodies(monkeypatch):
    """Whatever ``block-keys`` refuses, ``redact`` refuses or sends without the key."""
    rnd = random.Random(141)
    keys = [value for _name, value, _key_text in SAMPLES]
    words = ["clean", "a b", "", EMAIL, '"', "\\", "x: ", "=", "caf\u00e9", "\n", *AWS_NAMES]

    def text() -> str:
        return "".join(rnd.choice(keys if rnd.random() < 0.2 else words) for _ in range(3))

    def node(depth: int) -> object:
        kind = rnd.random()
        if depth and kind < 0.5:
            names = [rnd.choice([*AWS_NAMES, "a", "b", text()]) for _ in range(3)]
            return {name: node(depth - 1) for name in names}
        if depth and kind < 0.65:
            return [node(depth - 1) for _ in range(2)]
        return rnd.choice(keys) if kind < 0.8 else text()

    counts = {"replaced": 0, "refused": 0}
    for _ in range(400):
        new = CLIENTS[rnd.choice(list(CLIENTS))]
        body = json.dumps(new({"a": node(3)}, text()), ensure_ascii=rnd.random() < 0.5)
        data = FORMS[rnd.choice(list(FORMS))](body).encode(rnd.choice(ENCODINGS))
        if _goes_out(monkeypatch, "block-keys", data) is not None:
            continue
        sent = _goes_out(monkeypatch, "redact", data)
        counts["refused" if sent is None else "replaced"] += 1
        assert sent is None or _goes_out(monkeypatch, "block-keys", sent) == sent
    assert min(counts.values()) > 20, counts


def test_the_walk_through_the_names_finds_the_same_as_a_search():
    text = json.dumps([{f"name {n}": f"value {n}", "a:b": {"c": "d: e"}} for n in range(20)])
    rnd = random.Random(141)
    names = [found.span() for found in dlp._JSON_STRING.finditer(text) if found[1]]
    starts = (rnd.randrange(len(text)) for _ in range(400))
    spans = [(start, start + rnd.randrange(1, 12)) for start in starts]
    spans = sorted(spans[:200]) + sorted(spans[200:])  # The findings of two rules.
    expected = [any(a <= start and end <= b for a, b in names) for start, end in spans]
    assert dlp._in_a_name(text, spans) == expected and {True, False} <= set(expected)
