# SPDX-License-Identifier: Apache-2.0
"""DLP scanner: linear scanning, email opt-in, JSON-aware redaction, warnings."""

from __future__ import annotations

import json
import logging
import random
import re
import time

import pytest

from tokenpak.security import dlp
from tokenpak.security.dlp import DLPScanner

WORDS = (
    "the of and to in is was for on that with as by at from it this be are have not but had "
    "they you were which or there been one all would their we when who more no if out so said "
    "what up its about into than them can only other new some could time these two may then do "
    "first any my now such like our over even most made after also did many before must through "
    "back years where much your way well down should because each just those people how too"
).split()


# A synthetic AWS-style key, built from parts so secret scanners see no key literal.
FAKE_AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
# Example addresses are written with \x40 for the same reason.


def _prose(size: int, seed: int = 1) -> str:
    rnd = random.Random(seed)
    out: list[str] = []
    total = 0
    while total < size:
        word = rnd.choice(WORDS)
        out.append(word)
        total += len(word) + 1
    return " ".join(out)[:size]


def _best_ms(fn, runs: int = 15) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - start)
    return best * 1e3


@pytest.fixture(autouse=True)
def _reset_warnings(monkeypatch):
    monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
    monkeypatch.delenv("TOKENPAK_DLP_PII_EMAIL", raising=False)
    monkeypatch.setattr(dlp, "_warn_state", type(dlp._warn_state)())


# ---------------------------------------------------------------------------
# Email is opt-in outside redact mode
# ---------------------------------------------------------------------------

EMAIL_TEXT = "Ping alice@example.com about it."


@pytest.mark.parametrize(
    "mode,env,arg,expected",
    [
        ("warn", None, None, False),
        ("block", None, None, False),
        ("redact", None, None, True),
        ("warn", "1", None, True),
        ("warn", "true", None, True),
        ("block", " ON ", None, True),
        ("redact", "0", None, False),
        ("redact", "off", None, False),
        ("warn", "maybe", None, False),
        ("redact", "maybe", None, True),
        ("warn", "", None, False),
        ("warn", "0", True, True),
        ("redact", "1", False, False),
    ],
)
def test_email_rule_follows_mode_env_and_argument(monkeypatch, mode, env, arg, expected) -> None:
    if env is not None:
        monkeypatch.setenv("TOKENPAK_DLP_PII_EMAIL", env)
    scanner = DLPScanner(mode=mode, pii_email=arg)
    assert scanner.pii_email is expected
    assert ("email" in [f.rule_id for f in scanner.scan(EMAIL_TEXT)]) is expected
    assert scanner.block_check(EMAIL_TEXT) is (not expected)


def test_default_scanner_has_every_rule_but_email() -> None:
    ids = [rule.rule_id for rule in DLPScanner()._rules]
    assert "email" not in ids
    assert ids == [rule.rule_id for rule in dlp._RULES if rule.rule_id != "email"]


# ---------------------------------------------------------------------------
# Speed: clean prose, adversarial input, long values
# ---------------------------------------------------------------------------


def test_clean_megabyte_of_prose_scans_fast_with_no_email_warning(caplog) -> None:
    """CHECK: a clean 1 MB prose scan stays near 5 ms and logs nothing.

    The literal prefilters skip every rule here with one memchr per byte, so
    the bound holds with room on a loaded machine (the measured figure is in
    the pull request). The base scanner took about 200 ms.
    """
    caplog.set_level(logging.WARNING, logger="tokenpak.security.dlp")
    text = _prose(1 << 20)
    assert len(text) == 1 << 20
    for mode in ("warn", "block"):
        scanner = DLPScanner(mode=mode)
        assert scanner.scan(text) == []
        assert scanner.block_check(text) is True
        assert dlp._warn_findings(logging.getLogger("t"), scanner.scan(text)) is False
        assert _best_ms(lambda: scanner.scan(text)) < 25.0
    assert DLPScanner(mode="redact").redact(text) == text
    assert caplog.records == []


_PEM_START = (
    "-----BEGIN " + "PRIVATE KEY-----"
)  # In two parts for the secret check of the repository.
ADVERSARIAL = {
    "password-open-quote": 'pwd="' + "x" * 200_000,
    "password-repeated": 'pwd="' * 40_000,
    "password-spaced": "password = '" * 16_000,
    "api-key-repeated": "api_key=" * 25_000,
    "api-key-long": "api_key=" + "a" * 200_000,
    "sendgrid-repeated": "SG." * 66_000,
    "sendgrid-long": "SG." + "a" * 200_000,
    "slack-repeated": "xoxb-" * 40_000,
    "pem-repeated": "-----BEGIN " * 18_000,
    "digits": "1" * 200_000,
    "digit-groups": "123-" * 50_000,
    "email-at": "a@" * 100_000,
    "email-local": "a" * 200_000 + "@b.com",
    "email-dots": "a@" + "b." * 100_000,
    "email-end-dots": "a\x40b.cc" + "." * 200_000 + "1",
    "email-end-repeated": "a@b.cc..-_1 " * 17_000,
    "email-image-dots": "a\x402x.png" + "." * 200_000,
    "email-image-long": "a@2x" + ".png" * 50_000,
    "email-image-middle": ("a@2x" + "-a.png" * 12 + "-b ") * 2_600,
    "email-image-repeated": "a@2x.png..- " * 17_000,
    "email-end-quotes": "a@b.cc." * 14_000 + "'" * 100_000 + "$",
    "akia-repeated": "AKIA" * 50_000,
    "secret-whitespace": "secret" + " " * 200_000 + "=",
    "access-token-repeated": "access_token=" * 15_000,
    "password-colon-repeated": "password:" * 22_000,
    "password-backslash": "pwd:\\" * 40_000,
    "password-joints": "password=" + "a,b" * 66_000,
    "secret-json": '"secret": "' * 18_000,
    "token-repeated": "a_token=" * 25_000,
    "bearer-repeated": "Authorization: Bearer " * 9_000,
    "bearer-long": "Authorization: Bearer " + "a" * 200_000,
    "jwt-repeated": "eyJ" * 66_000,
    "jwt-dots": "eyJaaaaaaaaaa." * 14_000,
    "jwt-long": "eyJ" + "a" * 200_000,
    "anthropic-repeated": "sk-ant-" * 28_000,
    "github-repeated": "ghp_" * 50_000,
    "github-dots": "ghp_" + "a." * 100_000,
    "url-repeated": "://" * 66_000,
    "url-colons": "://a:" * 40_000,
    "url-long": "://a:" + "b" * 200_000,
    "pem-start-repeated": _PEM_START * 7_400,
    "pem-lines": _PEM_START + ("\n" + "A" * 64) * 3_000,
    "pem-lines-no-start": _PEM_START + "\n" + "a-" * 100_000,
    "pem-dashes": _PEM_START + "-" * 200_000,
    "pem-escapes": _PEM_START + "\\n" * 100_000,
    "names-without-equals": ("pwd:" * 254 + ",") * 200,
    "names-and-joints": ("secret=" * 100 + ";") * 280,
    "field-repeated": '"password":"a1 ' * 13_000,
    "quoted-words": ('password="' + "a " * 500 + '"') * 200,
    "expression": "password=" + "(" * 200_000,
    "dashes-in-sk": "sk-" * 66_000,
    "github-long": "ghp_" + "a" * 200_000,
    "pem-in-base64-repeated": "/LS0tLS1CRUdJTi" * 13_000,
    "pem-in-base64-long": "LS0tLS1CRUdJTi" + "a" * 200_000,
    "pem-numbers": _PEM_START + "\n1" * 100_000,
    "pem-headers": _PEM_START + "\n" + "Proc-Type: 4\n" * 15_000,
}


@pytest.mark.timeout(60)
@pytest.mark.parametrize("text", list(ADVERSARIAL.values()), ids=list(ADVERSARIAL))
def test_adversarial_input_scans_in_linear_time(text: str) -> None:
    """Each 200 KB input finishes; twice the text takes about twice the time."""
    scanner = DLPScanner(mode="redact")
    start = time.perf_counter()
    scanner.scan(text)
    scanner.redact(text)
    assert time.perf_counter() - start < 20.0
    # A quarter with the same end: without its "=" or "@", a rule does not look at a text.
    quarter = text[: len(text) // 4 - 8] + text[-8:]
    for _ in range(3):  # A busy computer disturbs one measurement, not each of them.
        once = _best_ms(lambda: scanner.scan(quarter), runs=2)
        whole = _best_ms(lambda: scanner.scan(text), runs=2)
        if whole < 50.0 or whole < once * 10:  # 4 when linear, 16 when quadratic
            return
    pytest.fail(f"{whole:.1f} ms for the text and {once:.1f} ms for a quarter of it")


LONG_VALUES = {
    "api-key": ("api_key={}", "a"),
    "password": ("DB_PASSWORD={}", "a1"),
    "password-symbols": ("DB_PASSWORD={}", "a,1)b;2" + "a1" * 2000),
    "password-json": ('"password": "{}"', "a1"),
    "session-token": ("AWS_SESSION_TOKEN={}", "Iq7+/"),
    "session-token-json": ('"SessionToken": "{}"', "Iq7+/"),
    "refresh-token": ('"refresh_token": "{}"', "a-1_"),
    "client-secret": ("client_secret = '{}'", "a1"),
    "bearer": ("Authorization: Bearer {}", "a1"),
    "sendgrid": ("{}", "SG.a1"),
    "github": ("{}", "ghs_" + "a1" * 20),
}


@pytest.mark.parametrize("size", [1000, 1024, 1025, 5000, 60_000])
@pytest.mark.parametrize(("text", "part"), list(LONG_VALUES.values()), ids=list(LONG_VALUES))
def test_no_part_of_a_long_value_is_left(text: str, part: str, size: int) -> None:
    value = (part * size)[:size]
    redacted = DLPScanner(mode="redact").redact(f"first {text.replace('{}', value)} last")
    assert redacted.startswith("first ") and redacted.endswith(" last")
    assert len(redacted) < 100, redacted[:200]


# ---------------------------------------------------------------------------
# Same findings as the base regexes on ordinary input
# ---------------------------------------------------------------------------

#: The rules of 1.36.1. What they found is still found and redacted. The finding
#: of a value after a name is now only the value (``value`` here).
BASE_PATTERNS = {
    "aws-access-key": r"\bAKIA[0-9A-Z]{16}\b",
    "aws-secret-key": (
        r"(?i)(?:aws_secret(?:_access)?_key|secret_access_key)\s*[=:]\s*['\"]?"
        r"(?P<value>[0-9a-zA-Z/+=]{40})['\"]?"
    ),
    "generic-api-key": r"(?i)api[_-]?key\s*[=:]\s*['\"]?(?P<value>[0-9a-zA-Z_\-]{20,})['\"]?",
    "password": r"(?i)(?:password|passwd|pwd)\s*[=:]\s*['\"](?P<value>[^'\"]{8,})['\"]",
    "generic-secret": (
        r"(?i)(?:secret|api_secret|client_secret)\s*[=:]\s*['\"](?P<value>[^'\"]{8,})['\"]"
    ),
    "ssn": r"\b(?!000|666|9\d{2})\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b",
    "phone": r"\b\d{3}[-. ]\d{3}[-. ]\d{4}\b",
    "private-key-block": r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----",
    "github-token": r"\bghp_[A-Za-z0-9]{36}\b",
    "slack-token": r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b",
    "stripe-secret-key": r"\bsk_live_[0-9a-zA-Z]{24}\b",
    "sendgrid-key": r"\bSG\.[0-9A-Za-z._\-]{22,}\b",
    "access-token": (
        r"(?i)(?:access_token|auth_token|bearer_token)\s*[=:]\s*['\"]?"
        r"(?P<value>[0-9a-zA-Z._\-]{20,})['\"]?"
    ),
}
FRAGMENTS = [
    "AKIA", "ABCDEFGHIJKLMNOP", "api_key", "API-KEY", "apikey", " = ", "=", ":", "'", '"',
    "password", "PWD", "passwd", "secret", "client_secret", "api_secret",
    "aws_secret_access_key", "secret_access_key", "123", "-", "45", "6789", "555", ".",
    "1234", " ", "x", "ghp_", "a" * 36, "xoxb-", "xoxp", "-abc", "sk_live_", "Z" * 24, "SG.",
    "q" * 22, "access_token", "Auth_Token", "bearer_token", "_", "-----BEGIN ", "RSA ",
    "PRIVATE KEY-----", "9", "0", "\n", "\t",
]  # fmt: skip


@pytest.mark.timeout(120)
def test_nothing_that_the_base_patterns_found_is_lost() -> None:
    """Random ASCII made of the rules' parts. Some rules find the same, others more.

    Three kinds of values can be missing: words alone (``password``, ``api_secret``),
    code (``name::other``, ``name==other``, ``name.other``), and the text between two texts (``"Password: ", x="``).
    """
    words = re.compile(
        r"(?i)(?:api|access|auth|bearer|client|key|passwd|password|pwd|secret|token|[-_ .])+"
    )
    base = {rule_id: re.compile(pattern) for rule_id, pattern in BASE_PATTERNS.items()}
    same = {"ssn", "phone"}
    scanner = DLPScanner(mode="warn")
    rnd = random.Random(7)
    compared = 0
    for _ in range(4000):
        text = "".join(rnd.choice(FRAGMENTS) for _ in range(rnd.randint(1, 40)))
        found = scanner.scan(text)
        covered = {n for f in found for n in range(f.start, f.end)}
        for rule_id, pattern in base.items():
            spans = [m.span(m.lastgroup or 0) for m in pattern.finditer(text)]
            if rule_id in same:
                assert [(f.start, f.end) for f in found if f.rule_id == rule_id] == spans, text
            for start, end in spans:
                after_a_text = re.match(r"[,;)\]}+]{0,4}\s", text[start:end])
                code = not re.search(r"\d", text[start:end]) and (
                    "." in text[start:end] or text.startswith(("::", "=="), end)
                )
                if not (words.fullmatch(text, start, end) or after_a_text or code):
                    compared += 1
                    missed = set(range(start, end)) - covered
                    assert not missed, (text, rule_id, text[start:end])
    assert compared > 500


# ---------------------------------------------------------------------------
# Text that UTF-8 cannot encode and other input shapes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "\ud800",
        "key=\ud800" + FAKE_AWS_KEY,
        "AKIA\ud800" + FAKE_AWS_KEY[4:],
        "caf\u00e9 \U0001d11e api_key=" + "\u00e9" * 30,
        "api_\u212aey=" + "a" * 30,  # the Kelvin sign does not fold to k
        "pa\u017f\u017fword='hunter2hunter2'",  # long s does not fold to s
    ],
    ids=[
        "empty",
        "surrogate",
        "surrogate-before",
        "surrogate-inside",
        "non-ascii",
        "kelvin",
        "long-s",
    ],
)
def test_text_outside_ascii_is_scanned_without_error(text: str) -> None:
    scanner = DLPScanner(mode="redact")
    found = scanner.scan(text)
    if text == "key=\ud800" + FAKE_AWS_KEY:
        assert [(f.rule_id, f.start) for f in found] == [("aws-access-key", 5)]
        assert scanner.redact(text) == "key=\ud800[REDACTED:aws-access-key]"
    else:
        assert found == []
        assert scanner.redact(text) == text


# ---------------------------------------------------------------------------
# Redact mode keeps JSON valid and thinking signatures intact
# ---------------------------------------------------------------------------

SECRET = FAKE_AWS_KEY


def _request(**extra: object) -> dict:
    request = {
        "model": "claude-opus-4-8",
        "max_tokens": 1024,
        "system": f"deploy key {SECRET}",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": f"use {SECRET} please"}]},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "thinking",
                        "thinking": f"they pasted {SECRET}",
                        "signature": "sig+/=",
                    },
                    {"type": "redacted_thinking", "data": f"opaque {SECRET} data"},
                    {"type": "text", "text": "ok"},
                ],
            },
        ],
    }
    request.update(extra)
    return request


def test_redact_keeps_request_json_valid_and_thinking_blocks_untouched() -> None:
    """CHECK: redact mode yields valid JSON and keeps thinking signatures."""
    scanner = DLPScanner(mode="redact")
    body = json.dumps(_request())
    out = scanner._redact_request_text(body)
    parsed = json.loads(out)
    assert parsed["system"] == "deploy key [REDACTED:aws-access-key]"
    assert parsed["messages"][0]["content"][0]["text"] == "use [REDACTED:aws-access-key] please"
    assistant = parsed["messages"][1]["content"]
    assert assistant[0] == _request()["messages"][1]["content"][0]
    assert assistant[1] == _request()["messages"][1]["content"][1]
    assert parsed["max_tokens"] == 1024
    # The plain-text redactor would have broken the JSON on a quoted secret.
    quoted = json.dumps({"system": 'password="hunter2hunter2"', "n": 1})
    assert json.loads(scanner._redact_request_text(quoted)) == {
        "system": 'password="[REDACTED:password]"',
        "n": 1,
    }


def test_redact_keeps_the_sign_in_of_a_server_that_the_provider_calls() -> None:
    """The provider signs in to the MCP server with it. A tool result has no such field."""
    scanner = DLPScanner(mode="redact")
    body = {
        "mcp_servers": [{"type": "url", "url": "https://a.example", "authorization_token": SECRET}],
        "tools": [
            {"type": "mcp", "authorization": SECRET, "headers": {"X-Key": SECRET}},
            {"type": "function", "authorization": SECRET, "headers": {"X-Key": SECRET}},
        ],
    }
    redacted = json.loads(scanner._redact_request_text(json.dumps(body)))
    assert redacted["mcp_servers"] == body["mcp_servers"]
    assert redacted["tools"][0] == body["tools"][0]
    assert SECRET not in json.dumps(redacted["tools"][1])


@pytest.mark.parametrize(
    "arguments",
    [
        {"api_key": "a1" * 16, "region": "x"},
        {"SecretAccessKey": "a1" * 20, "region": "x"},
        {"password": 12345678, "region": "x"},
        {"password": "hunter2hunter2", "token": "a1" * 20, "region": "x"},
        {"headers": {"Authorization": "Bearer " + "a1" * 20}, "region": "x"},
        {"url": "postgres://a:hunter2hunter2@db/x", "region": "x"},
        {"env": [{"name": "DB_PASSWORD", "value": "hunter2hunter2"}], "region": "x"},
    ],
    ids=["api-key", "aws", "number", "password", "header", "url", "list"],
)
def test_redact_keeps_the_arguments_of_a_tool_call_valid(arguments: dict) -> None:
    scanner = DLPScanner(mode="redact")
    body = {"tool_calls": [{"function": {"name": "f", "arguments": json.dumps(arguments)}}]}
    out = json.loads(scanner._redact_request_text(json.dumps(body)))
    kept = json.loads(out["tool_calls"][0]["function"]["arguments"])
    assert kept["region"] == "x" and list(kept) == list(arguments)
    secret = not isinstance(arguments.get("password"), int)
    assert ("[REDACTED:" in json.dumps(kept)) is secret
    # A body with a repeated key is redacted as text. Its arguments stay valid too.
    text = scanner.redact(json.dumps(body))
    json.loads(json.loads(text)["tool_calls"][0]["function"]["arguments"])


def test_redact_leaves_a_clean_request_byte_for_byte() -> None:
    scanner = DLPScanner(mode="redact")
    body = '{"model":"m",  "messages":[{"role":"user","content":"hi"}], "x": 1.50}'
    assert scanner._redact_request_text(body) is body


def test_redact_does_not_change_keys_numbers_or_literals() -> None:
    scanner = DLPScanner(mode="redact")
    body = json.dumps(
        {f"api_key={'k' * 20}": [True, None, 3, -1.5, 10**30], "v": f"api_key={'v' * 20}"}
    )
    parsed = json.loads(scanner._redact_request_text(body))
    assert parsed == {
        f"api_key={'k' * 20}": [True, None, 3, -1.5, 10**30],
        "v": "api_key=[REDACTED:generic-api-key]",
    }


@pytest.mark.parametrize(
    "body",
    [
        "not json " + SECRET,
        '"' + SECRET + '"',
        "12",
        "null",
        "[" * 100_000 + '"' + SECRET + '"' + "]" * 100_000,
    ],
    ids=["text", "json-string", "number", "null", "too-deep"],
)
def test_redact_falls_back_to_text_for_anything_but_an_object_or_list(body: str) -> None:
    scanner = DLPScanner(mode="redact")
    assert scanner._redact_request_text(body) == scanner.redact(body)


def test_redact_keeps_a_lone_surrogate_as_its_json_escape() -> None:
    scanner = DLPScanner(mode="redact")
    body = '{"system": "\\ud800 ' + SECRET + '", "t": "caf\u00e9"}'
    out = scanner._redact_request_text(body)
    out.encode("utf-8")  # writable as UTF-8
    assert json.loads(out) == {"system": "\ud800 [REDACTED:aws-access-key]", "t": "caf\u00e9"}
    # Without a surrogate, non-ASCII text stays as it was written.
    out = scanner._redact_request_text('{"system": "caf\u00e9 ' + SECRET + '"}')
    assert out == '{"system": "caf\u00e9 [REDACTED:aws-access-key]"}'


@pytest.mark.parametrize("kind", [["thinking"], {"t": 1}, 5, None, "Thinking"])
def test_only_text_thinking_types_are_skipped(kind: object) -> None:
    scanner = DLPScanner(mode="redact")
    body = json.dumps([{"type": kind, "thinking": SECRET}])
    assert json.loads(scanner._redact_request_text(body)) == [
        {"type": kind, "thinking": "[REDACTED:aws-access-key]"}
    ]


# ---------------------------------------------------------------------------
# Warnings are deduplicated and rate limited, and never hold matched text
# ---------------------------------------------------------------------------


def _findings(text: str) -> list:
    return DLPScanner(mode="warn").scan(text)


def test_warning_names_rules_and_counts_not_the_secret(caplog) -> None:
    caplog.set_level(logging.WARNING)
    log = logging.getLogger("dlp-test")
    found = _findings(f"{SECRET} and {SECRET[:-1]}Z and ghp_{'a' * 36}")
    assert dlp._warn_findings(log, found, hint=" (hint)", now=100.0) is True
    assert [r.getMessage() for r in caplog.records] == [
        "tokenpak.dlp: 3 secret(s) detected in outbound request: "
        "aws-access-key x2, github-token (hint)"
    ]
    assert SECRET not in caplog.text and "ghp_" not in caplog.text


def test_repeated_warnings_are_suppressed_for_a_minute_and_counted(caplog) -> None:
    caplog.set_level(logging.WARNING)
    log = logging.getLogger("dlp-test")
    aws, github = _findings(SECRET), _findings(f"ghp_{'a' * 36}")
    assert dlp._warn_findings(log, aws, now=100.0) is True
    for moment in (100.0, 130.0, 159.9):
        assert dlp._warn_findings(log, aws, now=moment) is False
    # Another set of rules, or another action, has its own window.
    assert dlp._warn_findings(log, github, now=101.0) is True
    assert dlp._warn_findings(log, aws, action="detected; request blocked", now=101.0) is True
    assert dlp._warn_findings(log, aws, now=160.0) is True
    assert dlp._warn_findings(log, [], now=500.0) is False
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 4
    assert messages[-1].endswith("(3 similar warning(s) suppressed in the last minute)")
    # A clock that moves back does not hide a warning.
    assert dlp._warn_findings(log, aws, now=10.0) is True


def test_warning_state_is_bounded() -> None:
    log = logging.getLogger("dlp-test")
    aws = _findings(SECRET)
    for i in range(dlp._WARN_KEYS_MAX * 3):
        dlp._warn_findings(log, aws, action=f"action-{i}", now=1.0)
    assert len(dlp._warn_state) == dlp._WARN_KEYS_MAX


# ---------------------------------------------------------------------------
# Decorators are no e-mail addresses
# ---------------------------------------------------------------------------

_DECORATORS = ("@pytest.fixture", "@app.route('/x')", "@dataclasses.dataclass(frozen=True)")


@pytest.mark.parametrize("indent", ["", " ", "    ", "\t"], ids=["none", "one", "four", "tab"])
@pytest.mark.parametrize("marker", ["", "+", "-", " "], ids=["code", "plus", "minus", "context"])
@pytest.mark.parametrize("before", ["", "\n", "\r\n", "x = 1\n\n", "@@ -1,2 +1,3 @@\n"])
def test_a_decorator_is_no_email_address(before: str, marker: str, indent: str) -> None:
    code = before + "".join(f"{marker}{indent}{name}\n" for name in _DECORATORS)
    scanner = DLPScanner(mode="redact")
    body = json.dumps({"content": code})
    for text in (code, body, json.dumps({"arguments": body})):
        assert scanner.scan_request_text(text) == []
        assert scanner.redact(text) == text


@pytest.mark.parametrize("indent", ["", " ", "    ", "\t"], ids=["none", "one", "four", "tab"])
@pytest.mark.parametrize("marker", ["", "+", "-", " "], ids=["code", "plus", "minus", "context"])
@pytest.mark.parametrize("before", ["", "\n", "\r\n", "mail ", "<", "(", "\u2500"])
@pytest.mark.parametrize(
    "name", ["bob", "n", "u", "jane.doe", "a+b", "x_", "7", "team-", "a.b_", "n.", "a+", "n%", "-a"]
)
def test_an_email_address_is_still_found(before: str, marker: str, indent: str, name: str) -> None:
    text = f"{before}{marker}{indent}{name}@mail.example.com\n"
    scanner = DLPScanner(mode="redact")
    assert "email" in [found.rule_id for found in scanner.scan(text)]
    assert "@mail.example.com" not in scanner.redact(text)
    body = json.dumps({"content": text})
    assert "email" in [found.rule_id for found in scanner.scan_request_text(body)]
    assert "@mail.example.com" not in scanner._redact_request_text(body)


@pytest.mark.parametrize("name", ["bob", "nina", "u", "u12", "n.b", "team-", "n1+", "_"])
def test_an_email_address_after_a_backslash_is_found(name: str) -> None:
    r"""Only a complete JSON escape such as ``\n`` is no name, not a name that starts with n."""
    scanner = DLPScanner(mode="redact")
    assert "@mail" not in scanner.redact(f"DOMAIN\\{name}@mail.example.com")


_AFTER_AN_ADDRESS = [
    *(".", ",", ";", ":", "!", "?", ")", ">", "]", '"', "'", "`", "\u201d", "\u00bb", "\u3002"),
    *("", "\n", "\r\n", "...", "...\n", ".)", ".]", ".>", '."', ".'", '.")', '.",', '."}', ".`"),
    *(".\n", ". ", ".\u201d", ".\u3002", "**", "*", " - "),
]


@pytest.mark.parametrize("after", _AFTER_AN_ADDRESS)
@pytest.mark.parametrize(
    "before",
    [
        "Ask ",
        "Escribe a ",
        "\u041f\u0438\u0448\u0438\u0442\u0435 \u043d\u0430 ",
        "\u8bf7\u53d1\u7ed9",
    ],
)
def test_an_address_before_punctuation_is_found(before: str, after: str) -> None:
    scanner = DLPScanner(mode="redact")
    found = f"{before}[REDACTED:email]{after}"
    assert scanner.redact(f"{before}jane\x40mail.example.com{after}") == found
    assert (
        scanner.redact(f"{before}jane\x40mail.example.com{after} \u0438 more")
        == f"{found} \u0438 more"
    )
    body = json.dumps({"content": f"{before}jane\x40mail.example.com{after}"})
    assert json.loads(scanner._redact_request_text(body)) == {"content": found}


@pytest.mark.parametrize("between", [" ", ",", ", ", ";", "\n", ". ", ".\n", "> <"])
def test_two_addresses_in_a_row_are_found(between: str) -> None:
    text = f"jane\x40example.com{between}bob\x40example.org."
    expected = f"[REDACTED:email]{between}[REDACTED:email]."
    assert DLPScanner(mode="redact").redact(text) == expected


@pytest.mark.parametrize("after", ["", ".", ". Next", "...", "-", "_", ")"])
@pytest.mark.parametrize(
    "text",
    [
        "Install lodash@4.17.21",
        "Install react@18.3.0-beta.2",
        "Install tool@1.0.0-beta.rc.1",
        "Install @types/node",
        "Install @types/node@20.1.0",
        "Pin actions/checkout@v4",
        "Pin actions/checkout@v4.1.x",
        "Run ssh deploy@build-host",
        "Run ssh root@192.0.2.10",
        "Run git clone git@build-host:team/app.git",
        "Run git show HEAD@{1}",
        "Use @pytest.fixture",
        "Use @app.route",
        "Open docs/a@b/file.py",
        "Open icons/logo@2x",
    ],
)
def test_text_that_is_no_address_is_not_changed(text: str, after: str) -> None:
    scanner = DLPScanner(mode="redact")
    assert scanner.redact(text + after) == text + after


@pytest.mark.parametrize(
    "text",
    ["git\x40example.com:team/app.git", "ssh deploy\x40example.com ls", "tool\x40example.com.1"],
)
def test_a_login_with_a_full_host_name_reads_as_before(text: str) -> None:
    """It has the form of an address, so the rule finds it, but not with a number at the end."""
    changed = text.replace("git\x40example.com", "[REDACTED:email]")
    changed = changed.replace("deploy\x40example.com", "[REDACTED:email]")
    assert DLPScanner(mode="redact").redact(text) == changed


_TEMPLATES = ["${VAR}", "$VAR", "{{var}}", "%VAR%", "<version>", "$(cmd)", "`cmd`", '"$VAR"']
_TEMPLATES += ["*", "**", "?", "*'", "?'", "'*", "!(x)", "{a,b}", "[0-9]", ",b}", "|x", "^", "~1"]
_TEMPLATES += ["'+var", "\\n", "/x", "=1", "&x", "#1", "+1", "+@x.org", "@x.org"]


@pytest.mark.parametrize("run", [".", "..", "-", "_", ".-", "..."])
@pytest.mark.parametrize("name", ["tool\x401.0.0-beta.rc", "x\x40a.bc", "jane\x40example.com"])
@pytest.mark.parametrize("after", _TEMPLATES)
def test_a_template_after_a_version_reads_as_before(name: str, run: str, after: str) -> None:
    text = f'npm install "{name}{run}{after}"'
    assert _spans(_EMAIL, text) == _spans(_EARLIER_EMAIL, text)
    if name == "tool\x401.0.0-beta.rc" and not after.endswith("x.org"):
        assert DLPScanner(mode="redact").redact(text) == text


_CODE_LINES = [
    # Shell and Git: wildcards, prefixes, ranges, parameter expansion.
    "git tag --list 'tool@1.0.0-beta.rc.*'",
    "git tag -l tool@1.0.0-beta.rc.* tool@1.0.0-beta.rc.?",
    "git for-each-ref refs/tags/tool@1.0.0-beta.rc.*",
    "git log tool@1.0.0-beta.rc..",
    "find . -name 'logo@2x.png.*'",
    "ls logo@2x.png.*",
    "ls logo@2x.png.?",
    "ls logo@2x.png.!(map)",
    "cp {logo@2x.png.,x.}map out",
    "grep '^tool@1.0.0-beta.rc.' tags.txt",
    'grep "tool@1.0.0-beta.rc." tags.txt',
    "PREFIX=tool@1.0.0-beta.rc.\ngit tag",
    "PREFIX=tool@1.0.0-beta.rc.; git tag",
    "echo ${TAG#tool@1.0.0-beta.rc.}",
    "sed 's/tool@1.0.0-beta.rc.//'",
    "case $t in tool@1.0.0-beta.rc.*) ;; esac",
    # npm, YAML, JSON
    "npm view tool@1.0.0-beta.rc.x",
    "tags: ['tool@1.0.0-beta.rc.*', \"tool@1.0.0-beta.rc.**\"]",
    '{"prefix": "tool@1.0.0-beta.rc.", "next": 1}',
    # Python and JavaScript
    'tag.startswith("tool@1.0.0-beta.rc.")',
    "tag.startsWith('refs/tags/tool@1.0.0-beta.rc.')",
    '"tool@1.0.0-beta.rc." + build',
    "`tool@1.0.0-beta.rc.${build}`",
    'f"tool@1.0.0-beta.rc.{build}"',
    '"tool@1.0.0-beta.rc.%s" % build',
    "y = (X@self.coef_)",
    "y = X@self.coef_ + b",
    "y = x@self.proj_\n",
    "y = X@self.coef__",
    # CSS and Markdown
    "Tags such as `tool@1.0.0-beta.rc.`",
]


@pytest.mark.parametrize("line", _CODE_LINES)
def test_a_usual_line_of_code_reads_as_before(line: str) -> None:
    assert _spans(_EMAIL, line) == _spans(_EARLIER_EMAIL, line)
    assert DLPScanner(mode="redact").redact(line) == line


@pytest.mark.parametrize(
    "text",
    [
        "**Ask jane@example.com.**",
        "_Ask jane@example.com_",
        '"jane@example.com."',
        "`jane@example.com.`",
        "to=jane@example.com.",
        "Ask jane/bob@example.com.",
        "jane@example.com..",
        "jane@example.com.,",
        "<p>jane@example.com.</p>",
    ],
)
def test_the_known_limits_of_the_rule(text: str) -> None:
    """These look like a wildcard, a prefix, a range or an attribute, so they stay a miss."""
    assert _spans(_EMAIL, text) == _spans(_EARLIER_EMAIL, text) == set()


@pytest.mark.parametrize("before", ['"', "'", "`", "="])
def test_an_address_that_starts_a_quoted_sentence_is_found(before: str) -> None:
    text = f"{before}jane@example.com. Thanks"
    assert DLPScanner(mode="redact").redact(text) == f"{before}[REDACTED:email]. Thanks"


_EMAIL = next(rule.pattern for rule in dlp._RULES if rule.rule_id == "email")
# The rule of 1.40: no dot, hyphen or underscore after the address.
_EARLIER_EMAIL = re.compile(
    r"(?<![A-Za-z0-9_.\-])(?!(?<=\\)(?:[nrtbf]|u[0-9A-Fa-f]{4})[.%+\-]{0,64}@)"
    r"(?=[.%+\-]{0,63}[A-Za-z0-9_])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,63}"
    r"(?![A-Za-z0-9_.\-])"
)


def _spans(pattern: "re.Pattern[str]", text: str) -> set[tuple[int, int]]:
    return {match.span() for match in pattern.finditer(text)}


_IMAGE_LINES = [
    "Optimize assets/logo@2x.png. Keep it.",
    "Open assets/logo\x402x.png now",
    "Open logo\x402x.png, please",
    "Open logo\x402x.png",
    'Open "logo@2x.png."',
    "See (logo\x403x.jpg).",
    "Use hero\x401.5x.webp, HERO\x402X.PNG and hero\x4010x.jpeg.",
    "Use a\x402x.gif; b\x403x.svg: c\x404x.avif!",
    '<img srcset="logo.png 1x, logo\x402x.png 2x, img/logo\x403x.png 3x">',
    "background: url(logo\x402x.png) no-repeat; mask: url('img/logo\x402x.svg');",
    "![Logo](img/logo\x402x.png)",
    "git mv icons/a\x402x.png icons/b\x402x.png",
    "background: url(logo\x402x.png.webp)",
    "[icon](img/logo\x402x.png.webp)",
]
_IMAGE_NAMES = [
    "logo\x402x.png",
    "logo\x402x-dark.png",
    "logo\x402x.png.webp",
    "logo\x401.5x.min.svg",
]
_IMAGE_NAMES += [
    "Logo\x403X.ICO",
    "a\x402x.bmp",
    "a\x402x.tif",
    "a\x402x.tiff",
    "a\x402x.heic",
    "a\x40100x.a-b.jpeg",
]


@pytest.mark.parametrize("name", _IMAGE_NAMES)
@pytest.mark.parametrize("end", ["", ". Keep it.", ".", " now", ", please", ")", '."', "..."])
def test_an_image_name_is_no_address_with_any_end(name: str, end: str) -> None:
    text = f"Optimize assets/{name}{end}"
    assert DLPScanner(mode="redact").redact(text) == text


@pytest.mark.parametrize("name", ["logo\x402x.png.bak", "logo\x402x.png.map", "logo\x401000x.png"])
def test_the_known_limits_for_image_names(name: str) -> None:
    """Another ending, or more than three digits in the ratio, reads as before."""
    text = f"Copy {name} here"
    assert _spans(_EMAIL, text) == _spans(_EARLIER_EMAIL, text) != set()


@pytest.mark.parametrize("line", _IMAGE_LINES)
def test_an_image_name_with_a_pixel_ratio_is_no_address(line: str) -> None:
    scanner = DLPScanner(mode="redact")
    assert scanner.redact(line) == line
    body = json.dumps({"content": line})
    assert scanner.scan_request_text(body) == [] and scanner._redact_request_text(body) == body


@pytest.mark.parametrize(
    "domain",
    [
        *("2x.example.com", "2x.png.example.com", "2x.png-host.example.com", "x.png", "2x.com"),
        *("2x-dark.example.com", "2x.min.svg.example.com"),
        *("a2x.png", "2x.pngs", "cdn.2x.png"),
    ],
)
@pytest.mark.parametrize("end", ["", ".", ", please"])
def test_a_domain_that_only_resembles_an_image_name_is_found(domain: str, end: str) -> None:
    text = f"Ask jane@{domain}{end}"
    assert DLPScanner(mode="redact").redact(text) == f"Ask [REDACTED:email]{end}"


# The only addresses of the earlier rule that are lost, on purpose. Before "@", "+" or "%"
# the image name can be part of the next address, so there it reads as before.
_IMAGE_NAME = re.compile(
    r"[^@]+@[0-9]{1,3}(\.[0-9]{1,3})?x[a-z0-9.\-]{0,63}"
    r"\.(png|jpg|jpeg|gif|webp|svg|avif|ico|bmp|tif|tiff|heic)(?![a-z0-9@+%])",
    re.IGNORECASE,
)


def _is_image(text: str, start: int, end: int) -> bool:
    match = _IMAGE_NAME.match(text, start)
    return match is not None and match.end() == end


def test_each_earlier_address_is_still_found_and_a_new_one_ends_a_word() -> None:
    parts = [
        "a",
        "x1",
        "jane",
        "example",
        ".com",
        ".bc",
        "@",
        "@",
        "@",
        ".",
        ".",
        "-",
        "_",
        "+",
        "%",
    ]
    parts += [
        *" \n,;:!?*)]}>\"'`$({<\\/=&#",
        "\u3002",
        "\u201d",
        "\u0436",
        "${",
        "@a.bc",
        "x@a.bc.",
    ]
    parts += [
        "a\x402x.png",
        "\x401.5x.JPG",
        "\x402x",
        "\x402x-dark",
        "\x401000x",
        ".webp",
        "x.svg",
        ".tiff",
    ]
    rng, new, images = random.Random(141), 0, 0
    for _ in range(100_000):
        text = "".join(rng.choices(parts, k=rng.randint(3, 14)))
        found, earlier = _spans(_EMAIL, text), _spans(_EARLIER_EMAIL, text)
        lost = {span for span in earlier if _is_image(text, *span)}
        assert earlier - found == lost, text
        images += len(lost)
        for start, end in found - earlier:
            rest = text[end:]
            dots = len(rest) - len(rest.lstrip("."))
            assert dots in (1, 3), text
            rest = rest[dots:]
            quotes = len(rest) - len(rest.lstrip("\"'`"))
            after = rest[quotes : quotes + 1]
            if start and text[start - 1] in "\"'`=^/":
                assert (quotes, after) == (0, " "), text
            else:
                ends = not after or after.isspace() or after in ")]>" or after > "\x7f"
                assert quotes <= 3 and (ends or (quotes and after in ",;:}")), text
            new += 1
    assert new > 1_000 and images > 1_000
