# SPDX-License-Identifier: Apache-2.0
"""Tests for tokenpak.security.dlp — DLP gitleaks-pattern scanner.

Covers:
- All pattern types (AWS keys, API keys, passwords, secrets, SSN, email
  (opt-in outside redact mode), phone, private key block, GitHub token, Slack token, Stripe key,
  SendGrid key, access token)
- Three modes: warn, redact, block
- Redaction format: [REDACTED:<rule_id>]
- Each secret format in plain text, in JSON and in JSON inside JSON
- Private keys with and without their last line
- Clean-text negative cases (no false positives)
- Multi-finding text
- DLPBlockError content
"""

import base64
import json
import random
import string

import pytest

from tokenpak.security.dlp import DLPBlockError, DLPScanner

# ---------------------------------------------------------------------------
# Helper fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def scanner_warn():
    return DLPScanner(mode="warn")


@pytest.fixture
def scanner_redact():
    return DLPScanner(mode="redact")


@pytest.fixture
def scanner_block():
    return DLPScanner(mode="block")


# ---------------------------------------------------------------------------
# Pattern detection tests (one per rule)
# ---------------------------------------------------------------------------


class TestPatternDetection:
    """Verify each pattern type is detected by scan()."""

    def test_aws_access_key_detected(self, scanner_warn):
        text = "export AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "aws-access-key" in rule_ids

    def test_aws_secret_key_detected(self, scanner_warn):
        text = "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "aws-secret-key" in rule_ids

    def test_generic_api_key_detected(self, scanner_warn):
        text = 'api_key = "sk-1234567890abcdefghijklmnop"'
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "generic-api-key" in rule_ids

    def test_password_detected(self, scanner_warn):
        text = "password = 'hunter2password!'"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "password" in rule_ids

    def test_generic_secret_detected(self, scanner_warn):
        text = 'client_secret = "abcdef1234567890xyz"'
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "generic-secret" in rule_ids

    def test_ssn_detected(self, scanner_warn):
        text = "SSN: 123-45-6789"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "ssn" in rule_ids

    def test_email_detected_when_opted_in(self):
        text = "Contact us at alice@example.com for help."
        findings = DLPScanner(mode="warn", pii_email=True).scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "email" in rule_ids

    def test_email_not_detected_by_default_in_warn_mode(self, scanner_warn):
        text = "Contact us at alice@example.com for help."
        assert [f.rule_id for f in scanner_warn.scan(text)] == []

    def test_phone_detected(self, scanner_warn):
        text = "Call us at 555-867-5309"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "phone" in rule_ids

    def test_private_key_block_detected(self, scanner_warn):
        text = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "private-key-block" in rule_ids

    def test_github_token_detected(self, scanner_warn):
        text = "token = ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "github-token" in rule_ids

    def test_slack_token_detected(self, scanner_warn):
        text = "SLACK_TOKEN=xoxb-12345678901-12345678901-abcdefghijklmnop"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "slack-token" in rule_ids

    def test_stripe_secret_key_detected(self, scanner_warn):
        text = "STRIPE_KEY=sk_live_abcdefghijklmnopqrstuvwx"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "stripe-secret-key" in rule_ids

    def test_sendgrid_key_detected(self, scanner_warn):
        text = "SENDGRID_API_KEY=SG.abcdefghijklmnopqrstuv.WXYZ1234567890abcdefghij"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "sendgrid-key" in rule_ids

    def test_access_token_detected(self, scanner_warn):
        text = 'access_token = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload"'
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "access-token" in rule_ids

    def test_clean_text_returns_empty(self, scanner_warn):
        text = "The quick brown fox jumps over the lazy dog."
        findings = scanner_warn.scan(text)
        assert findings == []

    def test_multiple_findings_in_one_text(self):
        text = (
            "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE\n"
            "password = 'supersecret123!'\n"
            "Contact: user@example.com\n"
        )
        findings = DLPScanner(mode="warn", pii_email=True).scan(text)
        assert len(findings) >= 3
        rule_ids = [f.rule_id for f in findings]
        assert "aws-access-key" in rule_ids
        assert "password" in rule_ids
        assert "email" in rule_ids


# ---------------------------------------------------------------------------
# DLPMatch structure
# ---------------------------------------------------------------------------


class TestDLPMatchStructure:
    def test_finding_has_expected_fields(self, scanner_warn):
        text = "AKIAIOSFODNN7EXAMPLE"
        findings = scanner_warn.scan(text)
        assert len(findings) >= 1
        f = findings[0]
        assert f.rule_id == "aws-access-key"
        assert "AKIA" in f.match_text
        assert f.severity == "critical"
        assert isinstance(f.start, int)
        assert isinstance(f.end, int)
        assert f.end > f.start


# ---------------------------------------------------------------------------
# Warn mode
# ---------------------------------------------------------------------------


class TestWarnMode:
    def test_warn_scan_returns_findings(self, scanner_warn):
        text = "AKIAIOSFODNN7EXAMPLE"
        findings = scanner_warn.scan(text)
        assert len(findings) >= 1

    def test_warn_redact_does_not_modify_text(self, scanner_warn):
        """scan() in warn mode should not modify the source text."""
        text = "AKIAIOSFODNN7EXAMPLE is my key"
        scanner_warn.scan(text)  # side-effect-free
        # text is unchanged (Python strings are immutable; this verifies no mutation)
        assert text == "AKIAIOSFODNN7EXAMPLE is my key"

    def test_warn_block_check_true_on_clean(self, scanner_warn):
        assert scanner_warn.block_check("Hello world") is True

    def test_warn_block_check_false_on_secret(self, scanner_warn):
        assert scanner_warn.block_check("AKIAIOSFODNN7EXAMPLE") is False


# ---------------------------------------------------------------------------
# Redact mode
# ---------------------------------------------------------------------------


class TestRedactMode:
    def test_redact_replaces_aws_key(self, scanner_redact):
        text = "key=AKIAIOSFODNN7EXAMPLE"
        result = scanner_redact.redact(text)
        assert "AKIAIOSFODNN7EXAMPLE" not in result
        assert "[REDACTED:aws-access-key]" in result

    def test_redact_replaces_password(self, scanner_redact):
        text = "password = 'hunter2password!'"
        result = scanner_redact.redact(text)
        assert "[REDACTED:password]" in result
        assert "hunter2password!" not in result

    def test_redact_replaces_email(self, scanner_redact):
        text = "Send to alice@example.com please"
        result = scanner_redact.redact(text)
        assert "[REDACTED:email]" in result
        assert "alice@example.com" not in result

    def test_redact_clean_text_unchanged(self, scanner_redact):
        text = "No secrets here at all."
        result = scanner_redact.redact(text)
        assert result == text

    def test_redact_multiple_secrets(self, scanner_redact):
        text = "AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE password='secret123!'"
        result = scanner_redact.redact(text)
        assert "AKIAIOSFODNN7EXAMPLE" not in result
        assert "secret123!" not in result
        assert "[REDACTED:" in result

    def test_redact_format_uses_rule_id(self, scanner_redact):
        text = "AKIAIOSFODNN7EXAMPLE"
        result = scanner_redact.redact(text)
        assert result == "[REDACTED:aws-access-key]"


# ---------------------------------------------------------------------------
# Block mode
# ---------------------------------------------------------------------------


class TestBlockMode:
    def test_block_check_returns_true_on_clean(self, scanner_block):
        assert scanner_block.block_check("totally clean text") is True

    def test_block_check_returns_false_on_secret(self, scanner_block):
        assert scanner_block.block_check("AKIAIOSFODNN7EXAMPLE") is False

    def test_dlp_block_error_carries_findings(self):
        text = "AKIAIOSFODNN7EXAMPLE"
        scanner = DLPScanner(mode="block")
        findings = scanner.scan(text)
        error = DLPBlockError(findings)
        assert len(error.findings) >= 1
        assert "aws-access-key" in [f.rule_id for f in error.findings]
        assert "DLP block" in str(error)


# ---------------------------------------------------------------------------
# No false positives
# ---------------------------------------------------------------------------


class TestNoFalsePositives:
    def test_email_variable_name_not_flagged(self, scanner_warn):
        # A variable *named* email_address should not trigger the email rule
        text = "email_address = None"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "email" not in rule_ids

    def test_short_alphanumeric_not_api_key(self, scanner_warn):
        # Short strings should not match 20+ char api_key rule
        text = "api_key = 'short'"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "generic-api-key" not in rule_ids

    def test_plain_number_sequence_not_ssn(self, scanner_warn):
        # Bare digits without hyphens should not match SSN
        text = "count: 1234567890"
        findings = scanner_warn.scan(text)
        rule_ids = [f.rule_id for f in findings]
        assert "ssn" not in rule_ids


# ---------------------------------------------------------------------------
# Mode configuration via env var
# ---------------------------------------------------------------------------


class TestModeConfiguration:
    def test_default_mode_is_block_keys(self, monkeypatch):
        monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
        scanner = DLPScanner()
        assert scanner.mode == "block-keys"

    def test_mode_from_env_var(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "redact")
        scanner = DLPScanner()
        assert scanner.mode == "redact"

    def test_explicit_mode_overrides_env(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "block")
        scanner = DLPScanner(mode="warn")
        assert scanner.mode == "warn"

    def test_mode_case_and_whitespace_normalized(self, monkeypatch):
        monkeypatch.setenv("TOKENPAK_DLP_MODE", "  ReDaCt  ")
        assert DLPScanner().mode == "redact"
        assert DLPScanner(mode="  WARN ").mode == "warn"
        assert DLPScanner(mode=" BLOCK\t").mode == "block"

    @pytest.mark.parametrize("bad_mode", ["invalid-mode", "off", "disabled", "", "   ", "allow"])
    def test_invalid_mode_rejected_fail_closed(self, monkeypatch, bad_mode):
        monkeypatch.delenv("TOKENPAK_DLP_MODE", raising=False)
        message = "Unknown DLP mode" if bad_mode.strip() else "is empty"
        with pytest.raises(ValueError, match=message):
            DLPScanner(mode=bad_mode)
        monkeypatch.setenv("TOKENPAK_DLP_MODE", bad_mode)
        with pytest.raises(ValueError, match=message):
            DLPScanner()


# ---------------------------------------------------------------------------
# Formats of today, in each form a request or a support file can have
# ---------------------------------------------------------------------------

_ALNUM = string.ascii_letters + string.digits
_UPPER = string.ascii_uppercase + string.digits
_AWS_KINDS = ("AKIA", "ASIA", "ABIA", "ACCA")


def _key(size: int, chars: str = _ALNUM) -> str:
    """A made-up value with a digit and a letter. No key literal stands in this file."""
    rnd = random.Random(f"{size}{chars}")
    return "".join(rnd.choice(chars) for _ in range(size - 2)) + "7Q"


def _jwt() -> str:
    parts = ({"alg": "HS256", "typ": "JWT"}, {"sub": "1234567890"})
    encoded = [base64.urlsafe_b64encode(json.dumps(p).encode()).decode() for p in parts]
    return ".".join([*(part.rstrip("=") for part in encoded), _key(43)])


def _pem(label: str, eol: str = "\n", lines: int = 8) -> str:
    body = [_key(64, _ALNUM + "+/")[:: -1 if n % 2 else 1] for n in range(lines)]
    edge = "-" * 5
    start, end = f"{edge}BEGIN {label}{edge}", f"{edge}END {label}{edge}"
    return eol.join([start, *body, _key(22) + "==", end])


_PASSWORD = "hunter2" + _key(8)
_BASIC = base64.b64encode(f"user:{_PASSWORD}".encode()).decode()

#: The text, its secret part and the rule. ``{}`` is the place of the secret.
FORMATS = [
    ("{}", "sk-ant-" + "api03-" + _key(93), "anthropic-api-key"),
    ("{}", "sk-ant-" + "oat01-" + _key(50) + "_-" + _key(20), "anthropic-api-key"),
    ("{}", "sk-" + "proj-" + _key(70) + "-" + _key(40), "openai-api-key"),
    ("{}", "sk-" + "svcacct-" + _key(60), "openai-api-key"),
    ("{}", "sk-" + "admin-" + _key(40), "openai-api-key"),
    ("{}", "sk-" + _key(48), "openai-api-key"),
    ("{}", "sk-" + _key(32), "openai-api-key"),
    *(("{}", f"gh{kind}_" + _key(36), "github-token") for kind in "pousr"),
    ("{}", "ghs_" + _jwt(), "github-token"),
    ("{}", "github_pat_" + _key(22) + "_" + _key(59), "github-token"),
    ("{}", "AI" + "za" + _key(35, _ALNUM + "_-"), "google-api-key"),
    *(("{}", kind + _key(16, _UPPER), "aws-access-key") for kind in _AWS_KINDS),
    ("{}", "sk_" + "live_" + _key(24), "stripe-secret-key"),
    ("{}", "sk_" + "live_" + _key(99), "stripe-secret-key"),
    ("{}", "rk_" + "live_" + _key(40), "stripe-secret-key"),
    ("{}", "wh" + "sec_" + _key(32), "stripe-secret-key"),
    ("{}", "xo" + "xb-123456789012-" + _key(24), "slack-token"),
    ("{}", "xa" + "pp-1-A1B2C3-" + _key(40), "slack-token"),
    ("{}", "xo" + "xe-" + _key(40), "slack-token"),
    ("{}", "SG." + _key(22) + "." + _key(43), "sendgrid-key"),
    ("{}", "sk-" + "or-v1-" + _key(64), "openai-api-key"),
    ("{}", "sk-" + "live-" + _key(30), "openai-api-key"),
    ("{}", "gl" + "pat-" + _key(20), "service-token"),
    ("{}", "np" + "m_" + _key(36), "service-token"),
    ("{}", "py" + "pi-AgE" + _key(80), "service-token"),
    ("{}", "h" + "f_" + _key(34), "service-token"),
    ("{}", "do" + "p_v1_" + "0a1b2c3d" * 8, "service-token"),
    ("{}", "GOC" + "SPX-" + _key(28), "service-token"),
    ("{}", "ya" + "29." + _key(80), "service-token"),
    ("{}", "xa" + "i-" + _key(80), "service-token"),
    ("{}", "gs" + "k_" + _key(52), "service-token"),
    ("{}", _jwt(), "jwt-token"),
    ("{}", "ey" + "J" + ".".join([_key(20), "", _key(16), _key(40), _key(22)]), "jwt-token"),
    ("Authorization: Bearer {}", _key(40), "http-auth-header"),
    ("authorization:bearer {}", _key(40), "http-auth-header"),
    ("Authorization:\tBearer\t{}", _key(40), "http-auth-header"),
    ("Authorization: Basic {}", _BASIC, "http-auth-header"),
    ('"Authorization": "Bearer {}"', _key(40), "http-auth-header"),
    ("curl -H 'Authorization: Bearer {}' x", _key(40), "http-auth-header"),
    ("Authorization: Bearer {}", "abcdefghij" * 4, "http-auth-header"),
    ("Authorization: Bearer {}", _key(16), "http-auth-header"),
    ("Authorization: token {}", _key(40), "http-auth-header"),
    ("Authorization: ApiKey {}", _key(40), "http-auth-header"),
    ('"Authorization": ["Bearer {}"]', _key(40), "http-auth-header"),
    ('{"name": "Authorization", "value": "Bearer {}"}', _key(40), "http-auth-header"),
    ("headers: {Authorization: `Bearer {}`}", _key(40), "http-auth-header"),
    ("postgresql://app:{}@db.example.com:5432/x", _PASSWORD, "url-password"),
    ("mongodb+srv://app:{}@c0.example.net", _PASSWORD, "url-password"),
    ("redis://:{}@cache:6379/0", _PASSWORD, "url-password"),
    ("redis://:{}@cache:6379/0", _key(200), "url-password"),
    ("mysql://root:{}@localhost", "p:a?ss%40" + _PASSWORD, "url-password"),
    ("https://user:{}@example.com/x.git", _PASSWORD, "url-password"),
    ("DB_PASSWORD={}", _PASSWORD, "password"),
    ("DB_PASSWORD={}", "correct-horse-battery", "password"),
    ("DB_PASSWORD={} ", "p@ss,w0rd;x)y", "password"),
    ("DB_PASS={}", _PASSWORD, "password"),
    ("DB_PASSWORD={}", _key(8), "password"),
    ("DB_PASSWORD={}", "$tr0ng" + _key(8), "password"),
    ("DB_PASSWORD={}", "<3ab" + _key(8), "password"),
    ("DB_PASSWORD={}", "%ab1" + _key(6) + "%", "password"),
    ("DB_PASSWORD={}", "{ab1" + _key(6), "password"),
    ("SSH_PASSPHRASE={}", _PASSWORD, "password"),
    ("- name: DB_PASSWORD\n  value: {}", _PASSWORD, "password"),
    ('- name: DB_PASSWORD\n  value: "{}"', _PASSWORD, "password"),
    ('{"name": "DB_PASSWORD", "value": "{}"}', _PASSWORD, "password"),
    ("<password>{}</password>", _PASSWORD, "password"),
    ('password := "{}"', _PASSWORD, "password"),
    ('password: str = "{}"', _PASSWORD, "password"),
    ('"password": "{}"', "abcd efgh ijkl mnop", "password"),
    ('"password": "{}"', _key(10) + " x", "password"),
    ("db_password: {}", _PASSWORD, "password"),
    ("password={}", _PASSWORD, "password"),
    ("'password': '{}'", _PASSWORD, "password"),
    ("'password' => '{}'", _PASSWORD, "password"),
    ("$password = '{}'", _PASSWORD, "password"),
    ('"password":"{}"', _PASSWORD, "password"),
    ('password = "{}"', "three words here", "password"),
    ("mysql --password {} db", _PASSWORD, "password"),
    ("mysql --password={} db", _PASSWORD, "password"),
    ("mysql --password '{}' db", _PASSWORD, "password"),
    ("tool --token {} x", _key(40), "access-token"),
    ("SECRET_KEY_BASE={}", _key(64), "generic-secret"),
    ('api_key = "{}"', _key(32), "generic-api-key"),
    ('"api_key": "{}"', _key(32), "generic-api-key"),
    ('"x-api-key": "{}"', _key(32), "generic-api-key"),
    ("CLIENT_SECRET={}", _key(32), "generic-secret"),
    ("export JWT_SECRET={}", _key(40), "generic-secret"),
    ("secret_key: {}", "key-" + _key(30), "generic-secret"),
    ('"clientSecret": "{}"', _key(20), "generic-secret"),
    ("GITLAB_TOKEN={}", "glpat-" + _key(20), "access-token"),
    ('password = "{}"', _key(8), "password"),
    ("VAULT_TOKEN={}", "hvs." + "CAES" + _key(90), "access-token"),
    ("BOT_TOKEN={}", f"MT{_key(22)}.G{_key(5)}.{_key(38)}", "access-token"),
    ('"mapToken": "{}"', f"sk.ey{_key(60)}.{_key(22)}", "access-token"),
    ("POSTMARK_SERVER_TOKEN={}", "abcd12f2-46da-4fdb-b8d5-fbd4c466928f", "access-token"),
    ('"api_token": "{}"', "abcd12f2-46da-4fdb-b8d5-fbd4c466928f", "access-token"),
    ('"DB_PASSWORD": {}', _PASSWORD, "password"),
    ('"password": "{}"', "!9Xk" + "29mmQ", "password"),
    ('"password": "{}"', "Ab12|" + "xyz!9", "password"),
    ("refresh_token={}", _key(40), "access-token"),
    ('"accessToken": "{}"', _key(40), "access-token"),
    ("?token={}&x=1", _key(40), "access-token"),
    ("aws_secret_access_key = {}", _key(40, _ALNUM + "+/"), "aws-secret-key"),
    ('"SecretAccessKey": "{}"', _key(40, _ALNUM + "+/"), "aws-secret-key"),
]


def test_a_key_after_a_colour_code_or_an_escape_of_a_url_is_found(scanner_redact):
    key = "sk-ant-" + "api03-" + _key(93)
    for before in ("\x1b[32m", "\x1b[0;31m", "\x1b[1m", "a%3D", "a%22", "key=", "("):
        assert key[-20:] not in scanner_redact.redact(f"{before}{key}"), before
    assert scanner_redact.redact(f"prefix{key}") == f"prefix{key}"


def test_a_private_key_in_base64_is_found_and_a_certificate_is_not(scanner_redact):
    for name in ("RSA PRIVATE KEY", "PRIVATE KEY", "OPENSSH PRIVATE KEY", "ENCRYPTED PRIVATE KEY"):
        coded = base64.b64encode(_pem(name).encode()).decode()
        for text in (f"    client-key-data: {coded}", json.dumps({"tls.key": coded})):
            assert coded[-40:] not in scanner_redact.redact(text)
            assert coded[:40] not in scanner_redact.redact(text)
    text = "client-certificate-data: " + base64.b64encode(_pem("CERTIFICATE").encode()).decode()
    assert scanner_redact.redact(text) == text


_DICE = random.Random(7)


def _random(size: int) -> str:
    return "".join(_DICE.choice(_ALNUM + "-_") for _ in range(size))


@pytest.mark.parametrize(
    "shape",
    [
        lambda: "hvs." + "CAES" + _random(90),
        lambda: f"MT{_random(22)}.G{_random(5)}.{_random(38)}",
        lambda: f"sk.ey{_random(60)}.{_random(22)}",
        lambda: f"dp.st.prd.{_random(43)}",
    ],
    ids=["vault", "discord", "mapbox", "doppler"],
)
def test_a_token_with_dots_is_not_read_as_code(shape, scanner_redact):
    """A random token often has a piece such as `a` or `env`, as code has."""
    tokens = [shape() for _ in range(300)]
    for text in ("SERVICE_TOKEN={}", 'service_token = "{}"', '{"service_token": "{}"}'):
        left = [t for t in tokens if t[-12:] in scanner_redact.redact(text.replace("{}", t))]
        assert len(left) <= 1, left


def test_the_fields_of_an_mcp_server_have_no_exception_elsewhere(scanner_redact):
    """`test_dlp_linear.py` has the test for the servers themselves."""
    aws = "AKIA" + _key(16, _UPPER)
    for kind in ("url", "mcp"):
        for name in ("headers", "authorization", "authorization_token"):
            call = {"type": "tool_use", "input": {"type": kind, name: {"X-Key": aws}}}
            for body in (
                {"messages": [{"content": [call]}]},
                {"contents": [{"parts": [{"functionCall": {"args": call["input"]}}]}]},
                {"mcp_servers": [{"type": "url", "note": call["input"]}]},
                [call["input"]],
            ):
                assert aws not in scanner_redact._redact_request_text(json.dumps(body)), body


def _places(text: str):
    """The text as it can stand in a file or in the body of a request."""
    yield text
    yield f"first line\n{text}\nlast line"
    yield f"`{text}`"
    yield f"\u9375\u306f{text}\u3067\u3059"
    once = json.dumps({"content": f"first line\n{text}\nlast line"})
    yield once
    yield json.dumps({"content": f"\u00e9{text}"})
    yield json.dumps({"arguments": once})


def _assert_gone(text: str, parts: list[str], rule_id: str) -> None:
    scanner = DLPScanner(mode="redact")
    for place in _places(text):
        assert rule_id in {found.rule_id for found in scanner.scan(place)}, place
        assert scanner.block_check(place) is False
        redacted = scanner.redact(place)
        for part in parts:
            for left in (part, part[-12:], json.dumps(part)[1:-1]):
                assert left not in redacted, (place, redacted)
        assert scanner.redact(redacted) == redacted
    body = json.dumps({"messages": [{"role": "user", "content": f"see\n{text}\nnow"}], "n": 1})
    content = json.loads(scanner._redact_request_text(body))["messages"][0]["content"]
    assert content.startswith("see\n") and content.endswith("\nnow")
    assert "[REDACTED:" in content and not [part for part in parts if part in content]


@pytest.mark.parametrize(("text", "secret", "rule_id"), FORMATS)
def test_each_format_is_found_in_text_and_in_json(text, secret, rule_id):
    _assert_gone(text.replace("{}", secret), [secret], rule_id)


@pytest.mark.parametrize("eol", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize(
    "label",
    [
        "PRIVATE KEY",
        "RSA PRIVATE KEY",
        "EC PRIVATE KEY",
        "DSA PRIVATE KEY",
        "OPENSSH PRIVATE KEY",
        "ENCRYPTED PRIVATE KEY",
        "PGP PRIVATE KEY BLOCK",
    ],
)
def test_no_part_of_a_private_key_is_left(label, eol):
    whole = _pem(label, eol)
    body = whole.split(eol)[1:-1]
    _assert_gone(whole, body, "private-key-block")
    cut = whole.split(eol + "-----END")[0]
    _assert_gone(cut, body, "private-key-block")
    # Cut in the middle of a line, and as a listing or a quotation shows it.
    _assert_gone(cut[:-40], body[:-2], "private-key-block")
    lines = cut.split(eol)
    _assert_gone(
        eol.join(f"{n:6}\t{line}" for n, line in enumerate(lines, 1)), body, "private-key-block"
    )
    _assert_gone(eol.join(f"> {line}" for line in lines), body, "private-key-block")
    # Each line after the name of a file, a time, a mark, a colour, or in code.
    long_lines = [line for line in body if len(line) >= 40]
    for before, after in (
        ("certs/key.pem:{n}:", ""),
        ("2026-12-19T10:00:{n:02}Z ", ""),
        ("web-1  | ", ""),
        ("// ", ""),
        ("+", ""),
        ("\x1b[32m", "\x1b[0m"),
        ("", "<br>"),
        ("  '", "' +"),
    ):
        text = eol.join(f"{before.format(n=n)}{line}{after}" for n, line in enumerate(lines))
        _assert_gone(text, long_lines, "private-key-block")
    # PHP and some others write `\/` in JSON.
    redacted = DLPScanner(mode="redact").redact(json.dumps(cut).replace("/", "\\/"))
    assert not [line for line in body if line.replace("/", "\\/")[-12:] in redacted]
    headers = f"Proc-Type: 4,ENCRYPTED{eol}DEK-Info: AES-128-CBC,{_key(32, _UPPER)}{eol}{eol}"
    _assert_gone(cut.replace(eol, eol + headers, 1), body, "private-key-block")


@pytest.mark.parametrize("prefix, size", [("ghp_", 36), ("gho_", 36), ("sk-", 48), ("hf_", 34)])
@pytest.mark.parametrize("before", ["-", "|-", "token-", "--- a/x\n+++ b/x\n@@ -1 +1 @@\n-"])
def test_a_token_after_a_dash_is_found(prefix, size, before):
    """As in the removed line of a diff."""
    key = prefix + _key(size)
    for after in ("", "\n+new", " old", '"', "\\n"):
        redacted = DLPScanner(mode="redact").redact(f"{before}{key}{after}")
        assert redacted.startswith(f"{before}[REDACTED:") and redacted.endswith(f"]{after}")


@pytest.mark.parametrize("after", ["_old", "-old", "-", "_"])
def test_a_token_of_hugging_face_is_found_before_other_letters(after):
    key = "hf_" + _key(34)
    for before in ("", "copy of ", '"', "/"):
        assert key not in DLPScanner(mode="redact").redact(f"{before}{key}{after}")


@pytest.mark.parametrize("name", ["access_token", "auth_token", "bearer_token"])
def test_an_access_token_can_be_a_number(name):
    """A price such as `"input_cost_per_token": 1.25e-06` is none."""
    for value in ("12345678901234567890123456789012", "1234567890.1234567890"):
        for text in (f"{name}={value}", f"curl 'https://a.example/v1?{name}={value}'"):
            redacted = DLPScanner(mode="redact").redact(text)
            assert value not in redacted and redacted.startswith(text.split(value)[0])
            assert DLPScanner(mode="block").block_check(text) is False


@pytest.mark.parametrize("after", ["}", "]", ",", "},", "]}", ")", ";"])
def test_a_private_key_that_was_cut_before_a_bracket_is_gone(after):
    scanner = DLPScanner(mode="redact")
    head = _pem("PRIVATE KEY").split("\n")[0]
    rows = [_key(64) for _ in range(25)]
    for text in (
        f"{{key: {head}\n{''.join(rows)}{after}",
        f"{{key: {head}\n" + "\n".join(rows) + after,
        f"[{head}, " + ", ".join(rows) + after,
    ):
        redacted = scanner.redact(text)
        assert "[REDACTED:private-key-block]" in redacted
        assert not [row for row in rows if row[-16:] in redacted]


@pytest.mark.parametrize("size", [64, 60, 12, 5])
def test_json_after_a_private_key_that_was_cut_stays(size):
    """The arguments of a tool: a part of a key, then the next name or a number."""
    scanner = DLPScanner(mode="redact")
    cut = "\n".join(_pem("RSA PRIVATE KEY").split("\n")[:4]) + "\n" + _key(size)
    names = ("filePath", "new_string", "newString", "replaceAllOfTheseInTheFile", "n1")
    names += ("API-KEY", "HTTP-Referer", "s3-bucket", "k8s-app", "x1.y", "A B", "X1$", "2", "")
    names += ("Abcd1234" * 6, "X1\u00e9", "1\u65e5\u672c", "\u00c9T\u00c9")
    for call in (
        *({"oldString": cut, name: "a"} for name in names),
        {"oldString": cut, "newString": "", "filePath": "a.pem"},
        {"lines": [cut, 12345678, True], "n": 1234567890123456},
        {"lines": [cut, 1234567890123456]},
        {"lines": [[cut, 1234567890123456], 7]},
        *({"lines": [cut, n, n]} for n in (1234.5, -12.25, 1e-07, 1.5e-07, -3e20, 0.1 + 0.2)),
    ):
        forms = {"indent": 2}, {"separators": (",", ":")}, {}
        for text in (json.dumps(call, **form) for form in forms):
            inner = json.loads(scanner.redact(json.dumps({"arguments": text})))["arguments"]
            for redacted in (scanner.redact(text), inner):
                assert "[REDACTED:private-key-block]" in redacted
                after = json.loads(redacted)
                assert list(after) == list(call)
                assert cut[-5:] not in redacted
                for name, value in call.items():
                    if not isinstance(value, list) and value != cut:
                        assert after[name] == value


@pytest.mark.parametrize("levels", [0, 1, 2])
def test_json_with_private_keys_that_were_cut_stays_valid(levels):
    """Keys of any length beside other values, also when the JSON is a text in JSON."""
    scanner = DLPScanner(mode="redact")
    keys = [
        _pem("EC PRIVATE KEY").split("\n-----END")[0][: 31 + n] for n in (0, 9, 30, 64, 97, 190)
    ]
    others = [0.8859220129594517, 1234567890123456, 1e-07, None, "README", "", "a\nb", "x-y"]
    others += [
        "\u540d\u524d",
        ["README"],
        {"\u540d\u524d": 1},
        {"API-KEY": keys[3]},
        [[keys[0], 7]],
    ]
    for key in keys:
        for other in others:
            for call in (
                {"a": [key, other], "b": 1},
                {"a": key, "\u540d\u524d": other},
                {"a": {"c": [key]}, "\u540d\u524d": other},
            ):
                for form in ({"indent": 2}, {"indent": "\t"}, {}, {"ensure_ascii": False}):
                    text = json.dumps(call, **form)
                    for _ in range(levels):
                        text = json.dumps({"arguments": text})
                    redacted = scanner.redact(text)
                    for _ in range(levels):
                        redacted = json.loads(redacted)["arguments"]
                    assert list(json.loads(redacted)) == list(call)
                    assert key[31:][:60] not in redacted or len(key) < 48


def test_a_private_key_with_escaped_signs_is_gone_when_it_was_cut():
    """Some programs write `+`, `/` and `=` as escapes in JSON."""
    rows = ["+" + _key(30) + "/" + _key(32) for _ in range(5)]
    text = json.dumps("\n".join([_pem("PRIVATE KEY").split("\n")[0], *rows]) + "=")
    for sign in "+/=":
        text = text.replace(sign, f"\\u{ord(sign):04x}")
    assert DLPScanner(mode="redact").redact(text) == '"[REDACTED:private-key-block]"'


@pytest.mark.parametrize(
    "line",
    [
        '    "{}\\n" +',
        'echo "{}" >> key.pem',
        'key += "{}\\n"',
        "'{}',",
        '  "{}",',
        '<span class="line">{}</span>',
        'time="10:00" msg={}',
        "certs/key.pem:3:{}",
    ],
)
def test_a_private_key_that_was_cut_in_source_code_or_a_log_is_gone(line):
    rows = [_pem("PRIVATE KEY").split("\n")[0], *(_key(64) for _ in range(5))]
    redacted = DLPScanner(mode="redact").redact("\n".join(map(line.format, rows)))
    assert "[REDACTED:private-key-block]" in redacted
    assert not [row for row in rows[1:] if row[-16:] in redacted]


def test_a_private_key_with_line_breaks_as_escapes_is_gone_when_it_was_cut():
    rows = [_pem("PRIVATE KEY").split("\n")[0], *(_key(64) for _ in range(5))]
    for end in ("\\u000a", "\\u000D\\u000A", "\\r\\n"):
        redacted = DLPScanner(mode="redact").redact('"' + end.join(rows) + '"')
        assert redacted == '"[REDACTED:private-key-block]"'


def test_text_around_a_private_key_stays():
    redact = DLPScanner(mode="redact").redact
    gone = "[REDACTED:private-key-block]"
    key = _pem("RSA PRIVATE KEY")
    assert redact(f"a\n{key}\nb\n{key}\nc") == f"a\n{gone}\nb\n{gone}\nc"
    cut = key.split("\n-----END")[0]
    assert redact(f"{cut}\n\nThis key is for the test server.") == (
        f"{gone}\n\nThis key is for the test server."
    )
    assert redact(f"{cut}\n{key}") == f"{gone}\n{gone}"
    after_key = ("DB_HOST=db1", "ValueError: bad key", "see https://example.com/a", "f(x)")
    after_key += ("restoreTheOldCertificate(x)", "ROWS1234ROWS1234[0] = x")
    for after in after_key:
        assert redact(f"{cut}\n{after}\n") == f"{gone}\n{after}\n"
    # The next line of a file that is shown with the numbers of its lines.
    assert redact(f'{cut}\n   13\t"API-KEY": 1').endswith('"API-KEY": 1')
    assert redact(f"{key}\n" * 3) == f"{gone}\n" * 3
    public = key.replace("RSA PRIVATE", "PUBLIC")
    assert redact(public) == public


#: Passwords in quotes that look like a reference, a mask or words at first sight.
QUOTED = """
$tr0ngPassw0rd
$ecretPassw0rd
<3mypassw0rd
<Xk3!9fjW2>
{ab12cd34ef
{abc123def456
[[Xy8!kk22
%ab12cd34%
P@ssw0rd...
/home/5f8Jq!!
orange-key-battery-staple
secret-horse-battery
redacted-tiger-99
Password12
Passw0rd
correct horse battery staple
""".strip().splitlines()


@pytest.mark.parametrize("name", ["password", "client_secret", "DB_PASSWORD", "jwt_secret"])
@pytest.mark.parametrize("value", QUOTED)
def test_a_password_in_quotes_is_found_also_when_it_starts_like_a_reference(value, name):
    rule = "password" if "password" in name.lower() else "generic-secret"
    for quote in ("'", '"'):
        _assert_gone(f"{name} = {quote}{value}{quote}", [value], rule)


# `¦` is removed: without it, the secret check of the repository takes some lines for keys.
CLEAN = (
    """
data = {"username": username1, "password": password1}
"password": TEST_PASSWORD_1,
"password": E2E_USER_PASSWORD,
"secret_key": s3_secret_key,
"client_secret": oauth2_client_secret,
"password": sha256_hex,
${DB_PASSWORD}
DB_PASSWORD=$DB_PASSWORD
DB_PASSWORD=${DB_PASSWORD:-default}
DB_PASSWORD=<your-password>
DB_PASSWORD=your-password-here
PASSWORD=changeme
PASSWORD=change-me-please
password: [REDACTED:password]
password: "********"
password: "${DB_PASSWORD}"
password: REQUIRED
password: {{ vault_password }}
password: ENV[DATABASE_PASSWORD]
password=os.environ["DB_PASSWORD"]
password = os.getenv("DB_PASSWORD")
password=self.password, user=self.user
password: process.env.DB_PASSWORD,
password: str = field(default=None)
def login(username: str, password: str) -> None:
const password = document.getElementById('password').value
if password == other_password:
password_hash = bcrypt.hash(password)
password_file: /run/secrets/db_password1
--password-file /run/secrets/db_password1
PWD=/home/user/project7
OLDPWD=/data/build/agent7/work
The password is required for login.
Password: must be at least 8 characters
secret: Optional[str] = None
secretKeyRef: name
secret_name=db-credentials-7
client_secret=settings.CLIENT_SECRET
docs/secret-scanning/about-secret-scanning
import secrets; secrets.token_hex(16)
token = get_token(user1)
next_page_token=CAUQAA12345678
max_tokens: 4096
total_tokens: 1234567890
csrf_token: {{ csrf_token }}
"tokenizer": "tiktoken:cl100k_base"
sk-ant-...
sk-ant-xxxxxxxxxxxxxxxxxxxxxxxx
risk-assessment-and-task-management-for-everyone-in-the-team
ghp_xxxx
Authorization: Bearer <token>
Authorization: Bearer $TOKEN
Authorization: Bearer YOUR_API_KEY
"Authorization": f"Bearer {token}"
the Authorization: Basic scheme uses base64
https://example.com:8080/path?x=1@2
http://localhost:3000/@user/post
git@github.com:org/repo.git
postgresql://user:password@localhost/db
postgresql://${USER}:${PASS}@host/db
postgresql://{user}:{password}@{host}/db
-----BEGIN CERTIFICATE-----
eyJ is the start of a JWT
TOKENPAK_PORT=8766
const password = credentials?.password;
hasPassword: !!user.password,
setShowPassword(!showPassword)
if (password===confirmPassword) {
password:string|null
password: str|None = None
password.length>=8 && password.length<=64
h.password=null,v.at(-1)
r.password=c=>(c.style=1)
color:!0,password:!0,range:!0
'password' => $request->password,
"password": "required|min:8|confirmed"
const password = passwordRef.current?.value;
password: values.password1,
password = getpass.getpass(prompt="Password: ", stream=None)
password = models.CharField(max_length=128)
password: *default_password
password: %DB_PASSWORD%
password: vault://kv/data/app1
password = "/run/secrets/db_password1"
password = "op://vault/db/password1"
second_pass = 1793525400
optimize_pass = "constant_folding"
"password": "Enter your new password"
{"password": 12345678, "port": 5432}
secret: db-credentials-v2
secret: projects/1234/secrets/db-login/versions/1
"secret": "projects/app-1/secrets/db-login/versions/latest"
arn:aws:secretsmanager:us-east-1:1234:secret:prod-AbCd12
docker://alpine:3.19@sha256:c5b1261d6d3e43071626931fc004f70149baeba2c8ec672bd4f27761f8e1ad6b
"unk_token": "<|unk_0|>"
Unexpected token: "export default function App1"
<input name="csrf_token" value="a1b2c3d4e5f6a7b8c9d0e1f2">
https://b.s3.amazonaws.com/k?X-Amz-Credential=ASIA¦1234567890ABCDEF%2F20261219&X-Amz-Security-Token=IQoJ¦b3JpZ2luX2VjEJ7abcdefgh
const secretKey = this.#reader1
password==form1.x
password: Config1::get
password: form1?.x
password: 0x0000001f
password: form1->x2
password: form1&&x2
password: a1==b2c3d4
DB_PASSWORD=abc1234
QUJD-ghp_¦0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f-QUJD
"input_cost_per_token": 1.25e-06,
"input_cost_per_token":0.00000125,"mode":"chat"
"output_cost_per_token": 2.1875E-05}
cost_per_token=1.25e-06
"first_secret": 1.25e-06
"has_password":[1,2e4,null]
time_to_first_token=812.45ms
time_to_first_token: 1234.56us
"time_to_first_token": "1234.56ms"
bytes_per_token: 1.5625KiB
ms_per_token: 28.4031ms/tok
"last_token": "2026-05-01T10:00:00.123Z"
last_token=2026-05-01T10:00:00+02:00
{host:e,password:n1+o2+p3q,port:5432}
DB_PASSWORD=read_login1("db")
apiKey => validateApiKeyAgainstStore(apiKey)
api_key: your-openai-api-key-goes-here
"password": "Passwort eingeben"
"password": "8+ Zeichen"
password = "{% raw %}"
password = "[[ vault_db ]]"
password = "{{ vault_db }}"
password = "{db_main}"
password = "%(db_main)s"
password = "<your db login>"
password = "abcdef..."
password = "***REDACTED***"
Authorization: Basic authentication
Authorization: Bearer authentication-scheme
Authorization: Bearer abc123def456
https://a.example:443?x=1@2
Unexpected token: a1b2c3d4
my_token: 123456789012345678901234
my_token: some-long-name-without-any-number
my_token: vault://kv/app1
cancel_token: source2.token
token: oauth2Client.credentials.access_token
"password": config.db1.password,
"password": "string|undefined"
"password": "getPassword1()"
"password": 1234567890
password:!0||form1.password2
"password": "user1&&user1.password2 is set"
"password": "option1||option2 as before"
"password": "8chars or more"
"ChangeToken": "abcd12f2¦-46da-4fdb-b8d5-fbd4c466928f"
"accessToken": "response.token1"
label_token: hello-world~again
-eyJhbGciOiJub25lIn0aaaa.¦eyJzdWIiOiIxIn0aaaa.
"ClientRequestToken": "abcd12f2¦-46da-4fdb-b8d5-fbd4c466928f"
access_token = response.data.access_token
first-sk-0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d-sk-0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d-QUJD
QUJD-hf_0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f-QUJD
sk-0a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5
""".replace("¦", "")
    .strip()
    .splitlines()
)


@pytest.mark.parametrize("line", CLEAN)
def test_references_placeholders_and_code_are_no_secrets(line, scanner_warn):
    for text in (line, json.dumps({"content": f"first line\n{line}\nlast line"})):
        assert [(f.rule_id, f.match_text) for f in scanner_warn.scan(text)] == []


def test_the_members_of_usual_objects_are_no_secrets(scanner_warn):
    names = (
        "args cfg conf config context creds ctx data env environ exports input opts options os "
        "params process props req request res response self settings state this user vars"
    )
    for name in names.split():
        assert scanner_warn.scan(f"password: {name}.db1") == [], name
    assert scanner_warn.scan("password:\n  db1_main:\n    x: 1\n") == []
    for name in (
        "next",
        "nextPage",
        "continuation",
        "tik",
        "request",
        "csrf",
        "xsrf_",
        "authenticity_",
    ):
        assert scanner_warn.scan(f"{name}Token={_key(30)}") == [], name
    assert scanner_warn.scan(f"myToken={_key(30)}") != []


def test_the_finding_of_a_vendor_takes_the_rest_of_the_value(scanner_redact):
    key = "AKIA" + _key(16, _UPPER)
    assert (
        scanner_redact.redact(f"DB_PASSWORD={key}-tail9x")
        == "DB_PASSWORD=[REDACTED:aws-access-key]"
    )


def test_only_the_value_after_a_name_is_replaced(scanner_redact):
    text = f"DB_HOST=db1\nDB_PASSWORD={_PASSWORD}\nDB_PORT=5432"
    assert (
        scanner_redact.redact(text) == "DB_HOST=db1\nDB_PASSWORD=[REDACTED:password]\nDB_PORT=5432"
    )
    text = f"postgresql://app:{_PASSWORD}@db/x"
    assert scanner_redact.redact(text) == "postgresql://app:[REDACTED:url-password]@db/x"
    text = json.dumps({"password": _PASSWORD, "next": "a"})
    assert json.loads(scanner_redact.redact(text)) == {
        "password": "[REDACTED:password]",
        "next": "a",
    }
    text = json.dumps({"c": json.dumps({"client_secret": _key(20)}), "n": 1})
    inner = json.loads(scanner_redact.redact(text))["c"]
    assert json.loads(inner) == {"client_secret": "[REDACTED:generic-secret]"}


def test_the_placeholder_has_the_name_of_the_vendor(scanner_redact):
    key = "sk-ant-" + "api03-" + _key(93)
    for text in (f"ANTHROPIC_API_KEY={key}", f'api_key = "{key}"', f"Authorization: Bearer {key}"):
        assert key not in scanner_redact.redact(text)
    assert scanner_redact.redact(f"ANTHROPIC_AUTH_TOKEN={key}").endswith(
        "=[REDACTED:anthropic-api-key]"
    )


@pytest.fixture
def scanned(monkeypatch):
    """The texts that were scanned, in order."""
    texts = []
    scan = DLPScanner.scan
    monkeypatch.setattr(
        DLPScanner, "scan", lambda self, text: texts.append(text) or scan(self, text)
    )
    return texts


def test_a_repeated_text_of_a_request_is_scanned_once(scanner_warn, scanned):
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    hidden = key.replace("A", "\\u0041")
    message = f'{{"type":"text","text":"a\\nb","password":"a\\nb","name":"{hidden}"}}'
    body = f'{{"messages":[{message},{message},{message}]}}'

    findings = scanner_warn.scan_request_text(body)

    assert [(f.rule_id, f.match_text, f.start) for f in findings] == [("aws-access-key", key, 0)]
    assert scanned.count("text") == scanned.count("a\nb") == 1
    # The scanner itself keeps no text of a request.
    scanned.clear()
    assert scanner_warn.scan_request_text(body) == findings
    assert scanned.count("a\nb") == 1


def test_scans_that_share_their_clean_texts_report_the_same_findings(scanned):
    key = "AKIA" + "IOSFODNN7EXAMPLE"
    first = json.dumps({"a": "one\n", "b": key + "\n", "c": "two\n"})
    second = json.dumps({"a": "one\n", "b": key + "\n", "c": f"two\n{key}", "d": "three"})
    expected = [DLPScanner("warn").scan_request_text(body) for body in (first, second)]
    scanned.clear()

    clean = set()
    found = []
    for body in (first, second):
        scanner = DLPScanner("warn")
        scanner._clean = clean
        found.append(scanner.scan_request_text(body))

    assert found == expected
    assert clean == {"one\n", "two\n", "three"}
    assert scanned.count("one\n") == 1
    assert scanned.count(key + "\n") == 2
    assert scanned.count(f"two\n{key}") == 1
