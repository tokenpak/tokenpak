# SPDX-License-Identifier: Apache-2.0
"""Directive round trips for coding histories and local preflight policy."""

import json

import pytest

from tokenpak.proxy.spend_guard.contracts import RiskEstimate
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig, decide
from tokenpak.proxy.spend_guard.tip_header import parse_and_strip_tip_header, parse_tip_header
from tokenpak.sdk import tip_directive


def test_plain_history_skips_json_decode(monkeypatch):
    body = json.dumps({"input": "[tool] INFO compile passed\n" * 8192}).encode()

    def unexpected(*args, **kwargs):
        pytest.fail("Plain history took the JSON parser path")

    monkeypatch.setattr(json, "loads", unexpected)
    directive, forwarded = parse_and_strip_tip_header(body)
    assert directive is None and forwarded is body


@pytest.mark.parametrize(
    "prefix", [r"\u005bTIP:", r"[t\u0069p:", r"[TIP\u003a", "[TiP:", "[TİP:", "[TıP:"]
)
def test_escaped_or_case_variant_directives_reach_parser(prefix):
    body = ('{"input":"' + prefix + ' estimate] scan"}').encode()
    directive, forwarded = parse_and_strip_tip_header(body)
    assert directive.estimate_only
    assert json.loads(forwarded) == {"input": "scan"}


@pytest.mark.parametrize(
    "code", ["    return value", "\tconsole.log(a)", "\n\n  next", "\r\n\treturn", ""]
)
def test_single_separator_preserves_code_indentation(code):
    header = tip_directive(max_cost=0.0015, max_tokens=300)
    content = header + " " + code
    directive, text = parse_tip_header(content)
    assert text == code
    assert directive.raw == header
    assert (directive.max_tokens, directive.max_cost_usd) == (300, 0.0015)
    _, raw = parse_and_strip_tip_header(content.encode())
    assert raw == code.encode()
    body = json.dumps({"messages": [{"role": "user", "content": content}]}).encode()
    _, forwarded = parse_and_strip_tip_header(body)
    assert json.loads(forwarded)["messages"][0]["content"] == code


@pytest.mark.parametrize(
    ("value", "count"),
    [
        ("1.001k_tokens", 1001),
        ("1.5m_tokens", 1500000),
        ("0.004k_token", 4),
        ("9007199254740991", 2**53 - 1),
        ("0", 0),
        ("1e2", 100),
    ],
)
def test_exact_token_ceilings(value, count):
    directive, _ = parse_tip_header(f"[TIP: max={value}]")
    assert directive.max_tokens == count
    assert not directive.unknown_keys


@pytest.mark.parametrize(
    "value",
    [
        "$-1",
        "$NaN",
        "$Infinity",
        "$1e400",
        "$1e-500",
        "-1",
        "1.3",
        "0.0011k_tokens",
        "9007199254740992",
        "NaN",
        "oops",
        "",
    ],
)
def test_invalid_ceiling_cannot_grant_unbounded_approval(value):
    directive, _ = parse_tip_header(f"[TIP: allow=session max={value}] edit")
    assert "max=parse_error" in directive.unknown_keys
    estimate = RiskEstimate("test", 0, 10, 10, 8, 0.00001, 0.0)
    decision = decide(estimate, SpendGuardConfig(), tip=directive)
    assert decision.decision == "block"
    assert decision.reason == "invalid_tip_ceiling"
    assert not decision.requires_approval


def test_directive_can_appear_earlier_than_the_last_four_kilobytes():
    code = "  def f():\n      pass\n" * 512
    body = json.dumps({"input": "[TIP: max=1024] " + code}).encode()
    directive, forwarded = parse_and_strip_tip_header(body)
    assert directive.max_tokens == 1024
    assert json.loads(forwarded)["input"] == code


def test_latest_turn_precedes_any_older_directive():
    body = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "[TIP: max=32] prior task"},
                {"role": "assistant", "content": "build passed\n" * 1024},
                {"role": "user", "content": "[TIP: max=2048] now fix the next test"},
            ]
        }
    ).encode()
    directive, forwarded = parse_and_strip_tip_header(body)
    messages = json.loads(forwarded)["messages"]
    assert directive.max_tokens == 2048
    assert messages[-1]["content"] == "now fix the next test"
    assert messages[0]["content"] == "[TIP: max=32] prior task"
