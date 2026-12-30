# SPDX-License-Identifier: Apache-2.0
"""The cause in the audit row of a hold, for each API format and for rows without one."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokenpak.proxy.tokenpak_guard import audit, orchestrator, usage_anchor
from tokenpak.proxy.tokenpak_guard._transition import newest_item
from tokenpak.proxy.tokenpak_guard.policy import SpendGuardConfig

ROOT = Path(__file__).resolve().parents[3]
MODEL = "claude-opus-5-5"
ASK = {"role": "user", "content": "Read the file."}
SYSTEM = {"role": "system", "content": "x"}
NOTE = {"type": "text", "text": "<system-reminder>note</system-reminder>"}
IMAGE = {"type": "image", "source": {"type": "base64", "data": "AA=="}}


def result(name):
    return {"type": "tool_result", "tool_use_id": name, "content": "ok"}


def user(*blocks):
    return {"role": "user", "content": list(blocks)}


def use(name):
    block = {"type": "tool_use", "id": name, "name": "read", "input": {}}
    return {"role": "assistant", "content": [block]}


CALL = {"type": "function_call", "call_id": "a", "name": "read", "arguments": "{}"}
OUTPUT = {"type": "function_call_output", "call_id": "a", "output": "ok"}
CHAT_RESULT = {"role": "tool", "tool_call_id": "a", "content": "ok"}
ANSWER = {"role": "assistant", "content": "Done."}
GEMINI_ASK = {"role": "user", "parts": [{"text": "Read the file."}]}
GEMINI_CALL = {"role": "model", "parts": [{"functionCall": {"name": "read"}}]}
GEMINI_RESULT = {"role": "user", "parts": [{"functionResponse": {"name": "read"}}]}


@pytest.mark.parametrize(
    "request_body,expected",
    [
        ({"messages": [ASK]}, ("question", "")),
        ({"messages": [ASK, SYSTEM]}, ("question", "")),
        ({"messages": [user({"type": "text", "text": "Look."}, IMAGE)]}, ("question", "")),
        ({"messages": [ASK, use("a"), user(result("a"))]}, ("tool_result", "a")),
        ({"messages": [ASK, use("a"), user(result("a"), NOTE)]}, ("tool_result", "a")),
        ({"messages": [ASK, use("a"), user(result("a")), user(NOTE)]}, ("tool_result", "a")),
        # The user stopped the tool and typed something else.
        (
            {"messages": [ASK, use("a"), user(result("a"), {"type": "text", "text": "Stop it"})]},
            ("question", ""),
        ),
        ({"messages": [ASK, ANSWER, CHAT_RESULT]}, ("tool_result", "a")),
        ({"messages": [ASK, {"role": "function", "content": "ok"}]}, ("tool_result", "1")),
        ({"input": "Read the file."}, ("question", "")),
        ({"input": [ASK, CALL, OUTPUT]}, ("tool_result", "a")),
        ({"previous_response_id": "r", "input": [OUTPUT]}, ("tool_result", "a")),
        ({"contents": [GEMINI_ASK]}, ("question", "")),
        ({"contents": [GEMINI_ASK, GEMINI_CALL, GEMINI_RESULT]}, ("tool_result", "2")),
        ({"messages": [ASK, ANSWER]}, ("unknown", "")),
        ({"messages": [ASK, ANSWER, user(IMAGE)]}, ("unknown", "")),
        ({"input": [ASK, CALL]}, ("unknown", "")),
        ({"messages": [ASK, "text"]}, ("unknown", "")),
        ({"messages": []}, ("unknown", "")),
        ({}, ("unknown", "")),
    ],
)
def test_the_newest_item_of_each_format(request_body, expected):
    assert newest_item(json.dumps(request_body).encode()) == expected


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    config.default_context_window_percent = 1  # 10,000 tokens
    usage_anchor.reset_for_testing()
    yield config
    usage_anchor.reset_for_testing()


BIG = user({"type": "text", "text": "x" * 80_000})


def send(cfg, *messages, session="s", headers=None):
    body = json.dumps({"model": MODEL, "max_tokens": 10, "messages": messages}).encode()
    return orchestrator.evaluate(body, MODEL, session, headers or {}, config=cfg)


def rows(cfg):
    with closing(sqlite3.connect(cfg.audit_db_path)) as conn:
        found = conn.execute("SELECT event_type, extra_json FROM spend_guard_audit ORDER BY id")
        return [(event, json.loads(extra or "{}").get("cause")) for event, extra in found]


def older(cfg):
    with closing(sqlite3.connect(cfg.audit_db_path)) as conn, conn:
        conn.execute("UPDATE pending_requests SET created_at=created_at-31")


def test_a_changed_copy_of_a_tool_result_is_a_retry_and_the_next_result_is_not(cfg):
    """The hash alone does not tell, because a client moves its cache markers."""
    first = [BIG, use("a"), user(result("a"))]
    assert send(cfg, *first).kind == "block"
    older(cfg)
    marked = user({**result("a"), "cache_control": {"type": "ephemeral"}})
    assert send(cfg, BIG, use("a"), marked).kind == "block"
    assert send(cfg, *first, use("b"), user(result("b"))).kind == "block"
    assert rows(cfg) == [
        ("block", "tool_result"),
        ("pending_waiting", "retry"),
        ("pending_waiting", "tool_result"),
    ]


def test_a_held_request_without_a_session_or_from_a_subagent_has_a_cause(cfg):
    assert send(cfg, BIG, session="").kind == "block"
    agent = {"x-claude-code-agent-id": "agent"}
    assert send(cfg, BIG, use("a"), user(result("a")), headers=agent).kind == "block"
    assert rows(cfg) == [("block", "question"), ("block", "tool_result")]


def test_a_failure_to_find_the_cause_changes_no_decision(cfg, monkeypatch):
    def broken(_body):
        raise RecursionError

    monkeypatch.setattr(orchestrator, "newest_item", broken)
    assert send(cfg, BIG).kind == "block"
    assert rows(cfg) == [("block", "unknown")]


def test_the_documented_query_shows_unknown_for_an_earlier_row(cfg):
    audit.write_audit(cfg.audit_db_path, event_type="block", session_id="s", pending_id="old")
    send(cfg, BIG)
    guide = (ROOT / "docs" / "tokenpak-guard.md").read_text(encoding="utf-8")
    (query,) = re.findall(r"-- Cause of each hold.*?;", guide, re.S)
    with closing(sqlite3.connect(cfg.audit_db_path)) as conn:
        found = conn.execute(query).fetchall()
    assert [row[-1] for row in found] == ["question", "unknown"]
