# SPDX-License-Identifier: Apache-2.0
"""The proxy parses the body of a request a few times, and changes only its own copy."""

from __future__ import annotations

import copy
import gc
import json

import httpx
import pytest

from tokenpak.core import shared_json
from tokenpak.proxy import cache_poison, spend_guard, upstream_retry
from tokenpak.proxy.spend_guard import estimator, tip_header

MARK = "a key that no other object has"
STAMP = "2026-03-09T17:00:00Z"


def _ask(proxy, headers, stream):
    body = {
        "model": "claude-opus-5-5",
        "max_tokens": 5,
        "stream": stream,
        "metadata": {MARK: []},
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "hello"}],
    }
    headers = {"x-api-key": "k", "anthropic-version": "2023-06-01", **headers}
    return body, proxy.send("POST", "/v1/messages", body, headers)


@pytest.mark.parametrize("guard", [True, False])
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("claude_code", [True, False])
def test_a_request_parses_its_body_once_before_the_send(
    recording_proxy, monkeypatch, tmp_path, guard, stream, claude_code
):
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": {"enabled": guard}}))
    parsed, held = [], []
    original = json.loads

    def loads(body, *args, **kwargs):
        if MARK in (body if isinstance(body, str) else bytes(body).decode("utf-8", "replace")):
            parsed.append(body)
        return original(body, *args, **kwargs)

    def answer(request):
        gc.collect()
        held.append((len(parsed), sum(_marked(item) for item in gc.get_objects())))
        return httpx.Response(200, json={"usage": {"input_tokens": 9, "output_tokens": 2}})

    def _marked(item):
        return type(item) is dict and MARK in item

    recording_proxy.answer = answer
    monkeypatch.setattr(shared_json.json, "loads", loads)
    session = {"X-Claude-Code-Session-Id": "s"} if claude_code else {}
    sent, response = _ask(recording_proxy, session, stream)
    assert response.status == 200
    if claude_code:
        assert original(recording_proxy.received[0].content) == sent
    # One parse for all readers. Other clients get cache markers: one more parse for the copy
    # that gets them, and one of the new body. No parsed body stays in memory while the
    # provider answers. The one object is the body in this test.
    assert held == [(1 if claude_code else 3, 1)]


TIP_BODIES = [
    {"messages": [{"role": "user", "content": "[TIP: allow=once] go"}]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "[TIP: allow=once] go"}]}]},
    {
        "messages": [
            {"role": "user", "content": "[TIP: allow=once] an old one"},
            {"role": "assistant", "content": "ok"},
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "t", "content": "[TIP: allow=once] no"},
                    {"type": "text", "text": "[TIP: max=$5] go"},
                    {"type": "text", "text": "[TIP: cancel]"},
                ],
            },
        ]
    },
    {"input": "[TIP: allow=once] go"},
    {"input": [{"role": "user", "content": "[TIP: allow=once] go"}, {"type": "reasoning"}]},
    {
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "[TIP: allow=once] go"}]}
        ]
    },
]
POISONED = [
    {"messages": [{"role": "user", "content": f"now {STAMP}"}, {"role": "user"}, "text"]},
    {"messages": [{"role": "user", "content": [{"type": "text", "text": "Heartbeat #7"}, 3]}]},
    {"system": f"now {STAMP}", "messages": []},
    {"system": [{"type": "text", "text": f"now {STAMP}"}, {"type": "text"}]},
]


@pytest.mark.parametrize(
    ("change", "body"),
    [(lambda raw: tip_header.parse_and_strip_tip_header(raw)[1], body) for body in TIP_BODIES]
    + [(cache_poison.strip_cache_poisons, body) for body in POISONED],
)
def test_a_changed_body_is_a_new_one(change, body):
    raw = json.dumps(body).encode()
    before = copy.deepcopy(body)
    with shared_json.shared():
        value = shared_json.read(raw)
        changed = change(raw)
        assert json.loads(changed) != before and shared_json.read(raw) is value
        assert value == before
        assert change(changed) is changed  # nothing left to change
    assert change(raw) == changed


def test_a_list_is_no_request_to_clean():
    body = json.dumps([["system", f"now {STAMP}"]]).encode()
    assert cache_poison.strip_cache_poisons(body) is body


def test_an_input_behind_a_message_without_a_directive_does_not_count():
    body = {"messages": [{"role": "user", "content": "go"}], "input": "[TIP: allow=once] go"}
    raw = json.dumps(body).encode()
    assert tip_header.parse_and_strip_tip_header(raw) == (None, raw)


@pytest.mark.parametrize("kind", [bytes, bytearray])
def test_a_broken_body_still_has_a_size(kind):
    body = kind(b'{"messages": "' + b"word " * 1_000)
    assert estimator.estimate(body, "claude-opus-5-5").projected_input_tokens > 500


def test_a_body_with_a_wrong_byte_is_read_by_the_guard_and_is_not_valid(
    recording_proxy, monkeypatch, tmp_path
):
    """The guard reads what it can. The check of the JSON text does not accept it."""
    (tmp_path / "config.json").write_text(json.dumps({"spend_guard": {"enabled": True}}))
    seen = []
    evaluate = spend_guard.evaluate
    monkeypatch.setattr(
        spend_guard,
        "evaluate",
        lambda *facts, **more: seen.append(facts) or evaluate(*facts, **more),
    )
    body = b'{"model": "claude-opus-5-5", "messages": [{"role": "user", "content": "\xff"}]}'
    recording_proxy.send("POST", "/v1/messages", body, {"x-api-key": "k"})
    assert [model for _, model, *_ in seen] == ["claude-opus-5-5"]
    assert not upstream_retry.local_json_body_is_valid(body)
