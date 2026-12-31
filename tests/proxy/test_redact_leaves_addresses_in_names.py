# SPDX-License-Identifier: Apache-2.0
"""``redact`` does not refuse a request for an address in the name of a JSON field.

It cannot replace a name, only refuse. The names that a coding client sends are often paths,
and many read as an address. Only a complete key or another secret in a name refuses.
"""

from __future__ import annotations

import json

import pytest

from tests.proxy.test_dlp_block_keys import _async_server, _websocket
from tests.proxy.test_redact_reads_the_result_again import (
    AWS_KEY,
    CLAUDE,
    EMAIL,
    KEY,
    PASSWORD,
    _as_text,
    _claude,
)
from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner
from tokenpak.security.retention_policy import check_transfer_allowed

PHONE = "-".join(("415", "555", "0134"))
#: Names that read as personal data. "{at}" stands for "@", so that no scan stops at this file.
PERSONAL = {
    "formula": "Formula/p/python{at}3.12.rb",
    "package": "vendor/lodash{at}4.17.21.tgz",
    "patch": ".yarn/patches/chalk-npm-5.3.0{at}patch.diff",
    "component": "src/icon{at}2x.tsx",
    "unit": "etc/systemd/system/getty{at}tty1.service",
    "remote": "git{at}github.com:org/repo.git",
    "url": "https://jane{at}example.com/repo.git",
    "mail": "Maildir/new/17.M1.host{at}mail.example.org",
    "address": "Jane <jane{at}example.com>",
    "phone": f"logs/{PHONE}.log",
    "number": "scan-" + "-".join(("123", "45", "6789")) + ".pdf",
}
#: Names that start like a key.
STARTS = {
    "anthropic": "sk-" + "ant-example-of-a-file-name-here.md",
    "openai": "sk-" + "proj-my-very-long-project-name-in-words",
    "sendgrid": "SG" + ".Contracts.Messages.Events.OrderCreated.cs",
    "slack": "xox" + "o-gossip-episode-list-2024.txt",
    "gitlab": "glpat" + "-rotation-guide-for-admins.md",
    "block": "-----BEGIN " + "RSA PRIVATE" + " KEY-----",
}
NAMES = {name: text.replace("{at}", "@") for name, text in {**PERSONAL, **STARTS}.items()}
SECRETS = {
    "key": (KEY, "github-token"),
    "key-in-a-path": (f"backup/{AWS_KEY}.txt", "aws-access-key"),
    "url": (f"https://bot:{PASSWORD}@" + "example.com/x.git", "url-password"),
    "password": (f"password = '{PASSWORD}'", "password"),
}
FORMS = ("plain", "escaped", "repeated-name", "no-number")


@pytest.fixture(autouse=True)
def _redact(monkeypatch):
    monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
    monkeypatch.delenv("TOKENPAK_DLP_ENABLED", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_PII_EMAIL", raising=False)


def _body(name: str, form: str, value: object = "modified") -> str:
    """A request with the *name* in the input of a tool."""
    body = _claude({"files": {name: value}})
    text = json.dumps(body) if form in ("plain", "escaped") else _as_text(form, body)
    if form == "escaped":
        quoted = json.dumps(name)
        hidden = "".join(f"\\u{ord(char):04x}" for char in name)
        assert text.count(quoted) == 1
        text = text.replace(quoted, f'"{hidden}"')
    return text


def _sent(monkeypatch, recording_proxy, server: str, text: str) -> str | None:
    """What the provider gets, or ``None`` if the request was refused."""
    if server == "http":
        answer = recording_proxy.send("POST", "/v1/messages", text.encode(), CLAUDE)
        assert answer.status == (200 if recording_proxy.received else 403)
        return "".join(r.content.decode() for r in recording_proxy.received) or None
    run = {"async": _async_server, "websocket": _websocket}[server]
    _answer, sent = run(monkeypatch, text.encode())
    return sent[0].decode() if sent else None


def _files(text: str) -> dict:
    return json.loads(text)["messages"][1]["content"][0]["input"]["files"]


@pytest.mark.parametrize("server", ["http", "async", "websocket"])
@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("name", NAMES)
def test_the_name_stays_and_a_value_is_replaced(monkeypatch, recording_proxy, name, form, server):
    field = NAMES[name]
    assert DLPScanner("redact").scan(field)  # In a value, it is a finding.
    text = _body(field, form, [EMAIL, "modified"])
    sent = _sent(monkeypatch, recording_proxy, server, text)
    assert sent is not None and _files(sent) == {field: ["[REDACTED:email]", "modified"]}


@pytest.mark.parametrize("form", FORMS)
def test_a_request_with_only_such_a_name_is_not_changed(recording_proxy, form):
    text = _body(NAMES["formula"], form)
    assert recording_proxy.send("POST", "/v1/messages", text.encode(), CLAUDE).status == 200
    assert recording_proxy.received[0].content.decode() == text


@pytest.mark.parametrize("path", ["/v1/messages", "/v1/messages/count_tokens"])
@pytest.mark.parametrize("form", FORMS)
def test_where_nothing_may_change_such_a_name_refuses(monkeypatch, recording_proxy, form, path):
    """Claude Code sends this header. All servers give the same answer."""
    headers = {
        **CLAUDE,
        "X-Claude-Code-Session-Id": "session-1",
        "X-TokenPak-Count-Mode": "native",  # Else the proxy counts and sends nothing.
    }
    data = _body(NAMES["address"], "plain" if form == "escaped" else form).encode()
    answer = recording_proxy.send("POST", path, data, headers)
    assert (answer.status, recording_proxy.received) == (403, [])
    answer, sent = _async_server(monkeypatch, data, headers, path)
    assert (answer.status_code, sent) == (403, [])
    assert json.loads(answer.body)["error"]["rule_ids"] == ["email"]
    _answer, sent = _async_server(monkeypatch, data, CLAUDE, path)
    assert sent == [data]


@pytest.mark.parametrize("form", ["plain", "repeated-name"])
@pytest.mark.parametrize("name", PERSONAL)
def test_the_same_text_as_a_value_is_replaced(name, form):
    """The scan of the names must not mark the text as clean."""
    field = NAMES[name]
    text, left = DLPScanner("redact")._redact_and_check(_body(field, form, [field]))
    [(sent_name, [value])] = _files(text).items()
    assert left == [] and sent_name == field and "[REDACTED:" in value


@pytest.mark.parametrize("server", ["http", "async", "websocket"])
@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("secret", SECRETS)
def test_a_secret_in_a_name_refuses(monkeypatch, recording_proxy, secret, form, server):
    """Also next to a name that stays."""
    field, rule = SECRETS[secret]
    text = _body(field, form, {NAMES["formula"]: "modified"})
    assert _sent(monkeypatch, recording_proxy, server, text) is None
    _text, left = DLPScanner("redact")._redact_and_check(text)
    assert {finding.rule_id for finding in left} == {rule}


@pytest.mark.parametrize("mode", ["block", "warn", "block-keys", "redact"])
@pytest.mark.parametrize("name", NAMES)
def test_an_escape_in_the_name_adds_no_finding(monkeypatch, mode, name):
    """Where no text can change, a name counts as the client wrote it."""
    monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", "1")
    scanner = DLPScanner(mode)
    assert scanner.scan_request_text(_body(NAMES[name], "plain"))
    assert scanner.scan_request_text(_body(NAMES[name], "escaped")) == []
    assert scanner.scan_request_text(_body(KEY, "escaped"))


@pytest.mark.parametrize("scope", ["export", "external_provider"])
def test_an_export_holds_an_address_in_a_name_as_before(scope):
    """It goes to a file or to a person, so it reads its text once more as a whole."""

    def decide(text: str):
        return check_transfer_allowed(
            text,
            destination="a",
            recipient_scope=scope,
            privacy_class="public",
            mode="redact",
            may_redact=True,
        )

    decision = decide(_body(NAMES["address"], "plain", EMAIL))
    assert (decision.allowed, decision.rule_ids) == (False, ("email",))
    assert decide(_body("README.md", "plain", EMAIL)).action == "redact"
    as_text = decide(_body(NAMES["address"], "repeated-name", EMAIL))
    assert as_text.action == "redact" and EMAIL not in as_text.redacted_text
    escaped = _body(NAMES["address"], "escaped")
    assert (decide(escaped).action, decide(escaped).redacted_text) == ("allow", None)


def test_each_rule_is_for_a_secret_or_for_personal_data():
    """A new rule for personal data needs the mark, or it refuses names."""
    assert dlp._PERSONAL_RULES == {"ssn", "email", "phone"}
    assert dlp._PERSONAL_RULES.isdisjoint(dlp._FIXED_KEY_RULES)
