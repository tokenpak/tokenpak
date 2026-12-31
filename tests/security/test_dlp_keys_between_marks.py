# SPDX-License-Identifier: Apache-2.0
"""``block-keys`` refuses a complete key also with the marks that people put around it.

``_`` and ``-`` are letters of some keys too, so the end of such a key is hard to see.
"""

from __future__ import annotations

import json
import time

import pytest

from tests.security.test_dlp import FORMATS, _key, _pem
from tokenpak.security.dlp import _FIXED_KEY_RULES, DLPScanner

KEYS = [(form, key, rule) for form, key, rule in FORMATS if rule in _FIXED_KEY_RULES]
KEYS.append(("{}", _pem("PRIVATE" + " KEY"), "private-key-block"))
#: The alphabet of these has "_" and "-", so the key can end in one.
KEYS += [
    (form, key[: -len(end)] + end, rule)
    for form, key, rule in list(KEYS)
    if rule in ("anthropic-api-key", "google-api-key", "sendgrid-key")
    for end in ("_", "-", "__", "--", "-_", "_-")
]
IDS = [f"{rule}-{number}" for number, (_form, _secret, rule) in enumerate(KEYS)]
AFTER = ["", "_", "__", "___", "-", "--", "---", "*", "**", "_**", "**_", "`", "```", "~~"]
AFTER += ["'", '"', "]", ")", "}", ">", ".", ",", "_.", "-,", "_\n"]
BEFORE = ["*", "**", "`", "```", "~~", "'", '"', "[", "(", "{", "<"]


def _findings(text: str) -> list:
    """What refuses a request with this *text* in ``block-keys``."""
    body = json.dumps({"messages": [{"role": "user", "content": text}]})
    scanner = DLPScanner("block-keys")
    return scanner._refusals(body, scanner.scan_request_text(body))[0]


def test_each_key_rule_is_here():
    assert {rule for _form, _secret, rule in KEYS} == _FIXED_KEY_RULES


@pytest.mark.parametrize(("form", "secret", "rule"), KEYS, ids=IDS)
def test_marks_after_a_key_do_not_hide_it(form, secret, rule):
    for mark in AFTER:
        for text in (secret + mark, f"see {form.replace('{}', secret + mark)} now"):
            text = text if text.startswith("see") else form.replace("{}", text)
            assert rule in {found.rule_id for found in _findings(text)}, mark


@pytest.mark.parametrize(("form", "secret", "rule"), KEYS, ids=IDS)
def test_marks_around_a_key_do_not_hide_it(form, secret, rule):
    if rule == "aws-secret-key":
        pytest.skip("It is known by the name before it, and no mark can stand between them.")
    for before in BEFORE:
        for after in AFTER:
            text = form.replace("{}", before + secret + after)
            assert rule in {found.rule_id for found in _findings(text)}, (before, after)


SENDGRID = "SG." + _key(22) + "." + _key(42)


@pytest.mark.parametrize("end", ["-", "_", "a"])
def test_redact_takes_the_whole_key_and_leaves_the_mark(end):
    scanner = DLPScanner("redact")
    for mark in ("", "_", "-", "*"):
        text = f"a {SENDGRID}{end}{mark} b"
        assert scanner.redact(text) == f"a [REDACTED:sendgrid-key]{mark} b"
    # More text after a dot goes too, as before.
    assert scanner.redact(f"{SENDGRID}{end}.more") == "[REDACTED:sendgrid-key]"


@pytest.mark.parametrize("more", ["a", "_a", "-a", "__a", "---a", "____", "-_-_"])
def test_a_longer_word_is_no_key_of_a_known_length(more):
    google = next(secret for _form, secret, rule in KEYS if rule == "google-api-key")
    for text in (google + more, SENDGRID + "a" + more):
        assert _findings(text) == []
    aws = next(secret for _form, secret, rule in KEYS if rule == "aws-access-key")
    assert _findings(aws + more.replace("-", "_")) == []


@pytest.mark.parametrize("part", ["_", "-", "_-", "a", "SG.", "AI" + "za", "AK" + "IA"])
def test_long_runs_are_read_in_linear_time(part):
    def seconds(size: int) -> float:
        text = "".join((SENDGRID, part * (size // len(part)), " ")) * 2
        best = 60.0
        for _ in range(3):
            start = time.perf_counter()
            DLPScanner("block-keys").scan(text)
            best = min(best, time.perf_counter() - start)
        return best

    # 8 times the text. With a quadratic scan it takes 64 times as long.
    assert seconds(400_000) < 32 * max(seconds(50_000), 0.002)
