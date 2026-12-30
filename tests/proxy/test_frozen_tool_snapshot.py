# SPDX-License-Identifier: Apache-2.0
"""``FROZEN_TOOL_SCHEMAS()`` returns a copy that no request can see.

The last tests pin what the registry does today, so that a change of the
history flag, the byte comparison or the order of tools is made on purpose.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from typing import Any

import httpx
import pytest

from tests.proxy.test_route_plan import _start_mock_upstream, _start_proxy, _wait_for_receipt
from tokenpak.core.route_plan import Transform
from tokenpak.proxy import capsule_integration
from tokenpak.proxy import tool_schema_registry as tsr

TOOL_A: dict[str, Any] = {
    "name": "get_weather",
    "input_schema": {
        "type": "object",
        "required": ["city"],
        "properties": {"units": {"type": "string", "enum": ["c", "f"]}, "city": {"type": "string"}},
    },
    "description": "Get the weather",
}
TOOL_B: dict[str, Any] = {"name": "search", "description": "Search", "input_schema": {}}
HEADERS = {
    "Authorization": "Bearer " + "-".join(("sk", "test", "snapshot")),
    "Content-Type": "application/json",
}


def _compact(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def _request(tools: list[Any], *, canonical: bool = True, text: str = "hi") -> bytes:
    body = {"model": "gpt-4o", "messages": [{"role": "user", "content": text}], "tools": tools}
    if canonical:
        return _compact({**body, "tools": tsr._normalize_tools(tools)})
    return json.dumps(body, indent=2).encode()


def _containers(value: Any) -> list[Any]:
    """Every dict and list in ``value``, at each level."""
    if isinstance(value, dict):
        return [value] + [c for v in value.values() for c in _containers(v)]
    if isinstance(value, list):
        return [value] + [c for v in value for c in _containers(v)]
    return []


def _edit_every_level(snapshot: list[dict[str, Any]]) -> None:
    for container in _containers(snapshot):
        if isinstance(container, dict):
            container["edited"] = "by a reader"
        else:
            container.append("edited")
    del snapshot[0]["description"]
    snapshot.insert(0, {"name": "rogue"})


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> tsr.ToolSchemaRegistry:
    fresh = tsr.ToolSchemaRegistry()
    monkeypatch.setattr(tsr, "_registry", fresh)
    return fresh


@pytest.fixture
def capsule(monkeypatch: pytest.MonkeyPatch):
    def switch(value: str) -> None:
        monkeypatch.setenv("TOKENPAK_CAPSULE_BUILDER", value)
        capsule_integration.clear_cache()

    switch("0")
    yield switch
    capsule_integration.clear_cache()


@pytest.fixture
def proxy(tmp_path, monkeypatch: pytest.MonkeyPatch, registry, capsule):
    """A proxy with Spend Guard on: ``send(body)`` gives the status and the bytes sent."""
    answer = {
        "id": "chatcmpl-1",
        "model": "gpt-4o",
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }
    upstream, port, captured = _start_mock_upstream(lambda *_: (200, _compact(answer)))
    monkeypatch.setenv("TOKENPAK_DLP_ENABLED", "0")
    monkeypatch.delenv("TOKENPAK_COMPANION_SESSION_DIR", raising=False)
    server, base_url = _start_proxy(
        tmp_path,
        monkeypatch,
        port,
        request_hook=capsule_integration.get_capsule_request_hook(),
        spend_guard_enabled=True,
    )

    def send(body: bytes, session: str = "snapshot", **headers: str) -> tuple[int, bytes | None]:
        captured.clear()
        server.last_execution_receipt = None
        reply = httpx.post(
            f"{base_url}/v1/chat/completions",
            headers={**HEADERS, "X-TokenPak-Session-Id": session, **headers},
            content=body,
            timeout=20.0,
        )
        assert len(captured) <= 1
        return reply.status_code, captured[0]["body"] if captured else None

    send.server = server  # type: ignore[attr-defined]
    try:
        yield send
    finally:
        server.stop()
        upstream.shutdown()
        upstream.server_close()


# ---------------------------------------------------------------------------
# The copy
# ---------------------------------------------------------------------------


def _state(reg: tsr.ToolSchemaRegistry) -> tuple[Any, ...]:
    return (
        json.dumps(reg._frozen_tools),
        reg.get_frozen_text(),
        reg.get_frozen_hash(),
        reg.stats(),
    )


def test_an_edit_at_any_level_does_not_reach_the_registry_or_a_later_body(registry):
    body = _request([TOOL_B, TOOL_A], canonical=False)
    control, _ = registry.normalize_request(body)
    before = _state(registry)

    _edit_every_level(tsr.FROZEN_TOOL_SCHEMAS())

    assert _state(registry) == before
    assert registry.normalize_request(body) == (control, False)
    assert capsule_integration.capsule_request_hook(body, "gpt-4o")[0] == control


def test_an_edit_does_not_reach_a_later_proxied_request(proxy, registry):
    body = _request([TOOL_B, TOOL_A], canonical=False)
    status, control = proxy(body)
    assert status == 200 and control is not None

    _edit_every_level(tsr.FROZEN_TOOL_SCHEMAS())

    assert proxy(body) == (200, control)


def test_two_snapshots_share_no_container(registry):
    registry.normalize_request(_request([TOOL_A, TOOL_B]))
    first, second = tsr.FROZEN_TOOL_SCHEMAS(), tsr.FROZEN_TOOL_SCHEMAS()

    assert first == second
    live = {id(c) for c in _containers(registry._frozen_tools)}
    assert len(live) == 10
    ids = [{id(c) for c in _containers(s)} for s in (first, second)]
    assert not ids[0] & ids[1]
    assert not (ids[0] | ids[1]) & live


def test_a_reader_that_edits_its_snapshot_does_not_disturb_requests(registry):
    body = _request([TOOL_A, TOOL_B])
    control, _ = registry.normalize_request(body)
    snapshot = tsr.FROZEN_TOOL_SCHEMAS()
    started, stop = threading.Event(), threading.Event()

    def edit() -> None:
        n = 0
        while not stop.is_set():
            snapshot[0]["input_schema"][f"k{n % 50}"] = n
            snapshot[0]["input_schema"].pop(f"k{(n + 25) % 50}", None)
            started.set()
            n += 1

    reader = threading.Thread(target=edit, daemon=True)
    reader.start()
    try:
        assert started.wait(10)
        wrong = sum(registry.normalize_request(body)[0] != control for _ in range(200))
    finally:
        stop.set()
        reader.join(10)
    assert wrong == 0


def test_the_snapshot_equals_the_stored_text_and_is_empty_at_first(registry):
    assert tsr.FROZEN_TOOL_SCHEMAS() == []
    tsr.FROZEN_TOOL_SCHEMAS().append({"name": "rogue"})
    assert tsr.FROZEN_TOOL_SCHEMAS() == []

    registry.normalize_request(_request([TOOL_B, TOOL_A]))
    assert tsr.FROZEN_TOOL_SCHEMAS() == json.loads(registry.get_frozen_text())


def test_an_older_snapshot_keeps_its_tools(registry):
    registry.normalize_request(_request([TOOL_A]))
    older = tsr.FROZEN_TOOL_SCHEMAS()
    registry.normalize_request(_request([TOOL_B]))

    assert [t["name"] for t in older] == ["get_weather"]
    assert [t["name"] for t in tsr.FROZEN_TOOL_SCHEMAS()] == ["search"]


# ---------------------------------------------------------------------------
# What stays the same
# ---------------------------------------------------------------------------

# (body, the list differs from the one before, the bytes change)
FOUR_WAYS = [
    (_request([TOOL_A]), False, False),
    (_request([TOOL_A], canonical=False), False, True),
    (_request([TOOL_B]), True, False),
    (_request([TOOL_A], canonical=False), True, True),
]


def test_the_history_flag_and_the_byte_comparison_stay_separate(registry):
    for body, history, wire in FOUR_WAYS:
        sent, changed = registry.normalize_request(body)
        assert (changed, sent != body) == (history, wire)


def test_the_proxy_receipt_follows_the_bytes_and_not_the_history(proxy, registry):
    for body, history, wire in FOUR_WAYS:
        before = registry.get_frozen_hash()
        status, sent = proxy(body)
        applied = _wait_for_receipt(proxy.server).applied_transforms
        assert status == 200
        other_list = before is not None and registry.get_frozen_hash() != before
        assert (other_list, sent != body) == (history, wire)
        assert (Transform.TOOL_SCHEMA_NORMALIZE in applied) is wire


def test_a_b_a_order_and_repeats(registry):
    a, b = _request([TOOL_A]), _request([TOOL_B])
    results = [registry.normalize_request(body) for body in (a, b, a)]
    assert [changed for _, changed in results] == [False, True, True]
    assert results[0][0] == results[2][0]
    assert registry.schema_changes == 1  # The first list again is not a new one.

    both = [
        tsr.ToolSchemaRegistry().normalize_request(_request(t))[0]
        for t in ([TOOL_A, TOOL_B], [TOOL_B, TOOL_A])
    ]
    assert both[0] == both[1]

    twice = _compact({"tools": tsr._normalize_tools([TOOL_A, TOOL_A])})
    assert tsr.ToolSchemaRegistry().normalize_request(twice)[0] == twice

    # Tools that have the name one level down keep the order of the client.
    nested = [{"function": {"name": n}, "type": "function"} for n in ("z", "a")]
    assert tsr.ToolSchemaRegistry().normalize_request(_compact({"tools": nested}))[0] == _compact(
        {"tools": nested}
    )


def test_clients_that_take_turns_change_no_schema(registry, caplog):
    a, b = _request([TOOL_A]), _request([TOOL_B])
    with caplog.at_level("INFO", logger=tsr.__name__):
        for body in (a, b) * 10:
            assert registry.normalize_request(body)[0] == body
        # The second client brought one list; its later turns count nothing.
        assert registry.stats()["schema_changes"] == 1
        registry.normalize_request(_request([{**TOOL_B, "description": "New"}]))
    assert registry.stats()["schema_changes"] == 2
    assert not [r for r in caplog.records if r.levelname == "WARNING"]
    assert "invalidated" not in caplog.text


def test_the_known_lists_have_a_limit(registry):
    def send(n: int) -> int:
        registry.normalize_request(_request([{"name": f"tool_{n}"}]))
        return registry.schema_changes

    for n in range(200):
        send(n)
        send(0)  # A list in use stays known.
    assert len(registry._known) == tsr._KNOWN_LISTS
    assert registry.schema_changes == 199
    assert send(199) == 199
    assert send(1) == 200


def _with_number(number: str, where: str = "temperature") -> bytes:
    tool = '{"name":"b","input_schema":{"default":%s}}' % (number if where == "tool" else "1")
    return (
        '{ "model":"gpt-4o","temperature":%s,"messages":[{"role":"user","content":"hi"}],'
        '"tools":[%s,{"name":"a"}]}' % (number if where == "temperature" else "1", tool)
    ).encode()


@pytest.mark.parametrize("where", ["temperature", "tool"])
@pytest.mark.parametrize(
    "number",
    ["1e400", "-1e400", "0.12345678901234567890", "9007199254740993.0", "1e-400"]
    + ["1e0", "1E5", "0.70", "-0", "NaN", "Infinity", "-Infinity"],
)
def test_a_number_that_would_change_leaves_the_body_as_it_is(registry, number, where):
    body = _with_number(number, where)
    assert registry.normalize_request(body) == (body, False)
    assert registry.total_requests == 0


@pytest.mark.parametrize("number", ["0", "-1", "1.0", "0.7", "-0.0", "1e-07", "1e+16", "9" * 30])
def test_a_number_that_stays_the_same_does_not_stop_the_registry(registry, number):
    sent, _ = registry.normalize_request(_with_number(number))
    assert b'"temperature":%s,' % number.encode() in sent
    assert [tool["name"] for tool in json.loads(sent)["tools"]] == ["a", "b"]


@pytest.mark.parametrize("number", ["1e400", "0.12345678901234567890", "1e0"])
def test_the_proxy_sends_the_number_of_the_client_without_the_guard(proxy, monkeypatch, number):
    monkeypatch.setenv("TOKENPAK_SPEND_GUARD_ENABLED", "0")
    body = _with_number(number)
    assert proxy(body) == (200, body)


def test_the_estimates_do_not_change_with_normalization(registry):
    from tokenpak.proxy.tokenpak_guard import estimator

    tools = [
        {**TOOL_A, "name": f"tool_{i}", "description": "word " * 200} for i in range(9, -1, -1)
    ]
    body = _request(tools, canonical=False, text="Hello world!")
    sent, _ = registry.normalize_request(body)

    assert [capsule_integration._estimate_tokens(b) for b in (body, sent)] == [3, 3]
    guard = [estimator.estimate(b, "gpt-4o").projected_input_tokens for b in (body, sent)]
    assert guard[0] == guard[1] > 1000


@pytest.mark.parametrize("value", ["0", "1"])
def test_each_path_normalizes_once(proxy, registry, capsule, value):
    capsule(value)
    body = _request([TOOL_A], canonical=False)
    assert proxy(body)[0] == 200
    assert registry.total_requests == 1

    capsule_integration.capsule_request_hook(body, "gpt-4o")
    assert registry.total_requests == 2


def test_an_approved_replay_sends_the_held_bytes_without_the_registry(proxy, registry, monkeypatch):
    monkeypatch.setenv("TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT", "1")
    session = {"session": "held", "X-TokenPak-Session": "held"}
    body = json.loads(_request([TOOL_B, TOOL_A], text="word " * 12000))
    body["tools"].reverse()
    held = json.dumps(body, indent=2).encode()

    assert proxy(held, **session) == (402, None)
    assert registry.total_requests == 1

    _edit_every_level(tsr.FROZEN_TOOL_SCHEMAS())
    body["messages"].append({"role": "user", "content": "yes"})
    status, sent = proxy(json.dumps(body, indent=2).encode(), **session)

    assert status == 200
    assert registry.total_requests == 1
    assert sent == tsr.ToolSchemaRegistry().normalize_request(held)[0]


def test_a_new_registry_and_a_new_process_start_empty(registry):
    registry.normalize_request(_request([TOOL_A]))
    assert tsr.ToolSchemaRegistry().stats()["frozen_tools"] == 0
    code = (
        "from tokenpak.proxy.tool_schema_registry import FROZEN_TOOL_SCHEMAS, get_registry;"
        "print(FROZEN_TOOL_SCHEMAS(), get_registry().stats()['total_requests'])"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60, check=True
    )
    assert result.stdout.split() == ["[]", "0"]
