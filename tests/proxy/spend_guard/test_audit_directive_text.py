# SPDX-License-Identifier: Apache-2.0
"""The audit log keeps what a directive asks for, not unchecked text in it."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

import pytest

from tokenpak.proxy.tokenpak_guard import audit
from tokenpak.proxy.tokenpak_guard.contracts import TIPDirective
from tokenpak.proxy.tokenpak_guard.directive import parse_directive

from .test_reroute_limit_precedence import (  # noqa: F401
    _HARD_STOP,
    HARD,
    _error,
    _isolated,
    _request,
    rig,
)

SECRET = "sk-" + "ant-api03-" + "Ab3dEf6hIj9kLm2nOp5q" * 4
NAME = "ghp" + "_" + "abc" * 13 + "a"  # A secret that has the form of a field name.


def _stored(tmp_path: Any, text: str) -> tuple[str, dict[str, Any]]:
    path = str(tmp_path / "audit.db")
    tip, _ = parse_directive(text)
    audit.write_audit(path, event_type="block", session_id="s", tip=tip)
    with closing(sqlite3.connect(path)) as conn:
        (raw,) = conn.execute("SELECT tip_directive_json FROM spend_guard_audit").fetchone()
    return raw, json.loads(raw)


@pytest.mark.parametrize(
    "field",
    [
        f'note="{SECRET}"',
        f"note='{SECRET}'",
        f"note={SECRET}",
        f'note="{SECRET}',
        f"note = {SECRET}",
        SECRET,
        f"max={SECRET}",
        f"allow={SECRET}",
        f'reason="use {SECRET} here"',
        f"{NAME}=true",
        NAME,
    ],
)
def test_text_of_a_directive_is_not_stored(tmp_path, field: str):
    raw, stored = _stored(tmp_path, f"[TPK: bypass {field}] Go on.")
    for part in (SECRET, "Ab3dEf", "api03", "Op5qAb", NAME, "abcabc"):
        assert part not in raw
    assert stored["bypass"] is True


def test_wrong_value_of_a_known_function_shows_its_name(tmp_path):
    _, stored = _stored(tmp_path, f"[TPK: max=1e999 {NAME}=1 color=blue] Go on.")
    assert stored == {"raw": "[TPK: max]", "unknown_fields": 2, "unknown_keys": ["max=parse_error"]}


@pytest.mark.parametrize(
    "name",
    ["client-reason", "1-reason", "client.reason", "client:reason", "client/reason", "a|reason"],
)
def test_joined_name_is_one_unknown_field(tmp_path, name: str):
    raw, stored = _stored(tmp_path, f'[TPK: {name}="private project allow=once"] Go on.')
    assert "private" not in raw
    assert (stored["unknown_fields"], stored.get("allow_scope")) == (1, None)


@pytest.mark.parametrize(
    "text", ["cancel-now", "cancel.", "please-cancel", "cancel:now", "cancel!"]
)
def test_doubtful_cancel_cancels(text: str):
    directive, _ = parse_directive(f"[TPK: {text}] Go on.")
    assert directive is not None and directive.cancel


@pytest.mark.parametrize("text", ["no-bypass", "please-allow=once", "x.allow=once", "x:bypass"])
def test_doubtful_approval_approves_nothing(text: str):
    directive, _ = parse_directive(f"[TPK: {text}] Go on.")
    assert directive is not None
    assert not (directive.bypass or directive.allow_scope or directive.cancel)


def test_names_of_a_directive_without_text_are_not_stored(tmp_path):
    path = str(tmp_path / "audit.db")
    tip = TIPDirective(unknown_keys=["private_project", "max=parse_error"])
    audit.write_audit(path, event_type="block", session_id="s", tip=tip)
    with closing(sqlite3.connect(path)) as conn:
        (raw,) = conn.execute("SELECT tip_directive_json FROM spend_guard_audit").fetchone()
    assert json.loads(raw) == {"unknown_keys": ["max=parse_error"], "unknown_fields": 1}


def test_known_functions_and_the_reason_stay_in_the_audit(tmp_path):
    text = '[TPK: allow=once max=$8.50 max=40k_tokens reason="nightly cycle" color=blue] Go on.'
    _, stored = _stored(tmp_path, text)
    assert stored == {
        "raw": "[TPK: allow=once max=$8.50 max=40k_tokens reason]",
        "allow_scope": "once",
        "max_cost_usd": 8.5,
        "max_tokens": 40000,
        "reason": "nightly cycle",
        "unknown_fields": 1,
    }


@pytest.mark.needs_proxy
def test_refused_request_stores_no_secret_of_its_directive(
    rig,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
):
    """The directive is gone before the final scan, so the scan cannot find this one."""
    for name, value in _HARD_STOP.items():
        monkeypatch.setenv(name, value)
    r = rig()
    body = _request(f'[TPK: note="{SECRET}"] Go on.')
    assert _error(r.post(body))["type"] == HARD
    assert r.rows("spend_guard_audit", "event_type") == ["hard_block"]
    for name, data in [(p.name, p.read_bytes()) for p in r.dir.glob("guard.db*")]:
        assert SECRET.encode() not in data, name
