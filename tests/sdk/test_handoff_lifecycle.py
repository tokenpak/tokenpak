# SPDX-License-Identifier: Apache-2.0
"""Acceptance tests for local handoffs and the v1 agent exchange format."""

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak import Handoff, HandoffBlock, TokenPak
from tokenpak.orchestration import handoff as module
from tokenpak.orchestration.handoff import ContextRef, HandoffManager, HandoffStatus
from tokenpak.sdk.autogen import TokenPakAssistant, TokenPakCompressionReport
from tokenpak.sdk.autogen._conversation import TokenPakAssistant as StandaloneAssistant
from tokenpak.sdk.autogen.assistant import TokenPakAssistant as AgentWrapper
from tokenpak.sdk.autogen.groupchat import TokenPakGroupChat


def example():
    pack = TokenPak([HandoffBlock("code", "src", "    return '🐳'\n", {"labels": ["src"]})])
    return Handoff(pack, "editor", "reviewer", metadata={"ids": ["src"]})


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", "tokpak-handoff:2"),
        ("version", 1),
        ("id", []),
        ("metadata", "s"),
        ("to_agent", 1),
        ("from_agent", None),
        ("created_at", "now"),
        ("pack", None),
        ("pack", {"blocks": "text"}),
        ("pack", {"blocks": [{}]}),
        ("pack", {"blocks": [{"type": "history", "id": "x", "content": ["oops"]}]}),
        ("pack", {"blocks": [{"type": "code", "id": "test", "content": "\ud800"}]}),
    ],
)
def test_invalid_wire_fields_raise_named_errors(key, value):
    payload = example().to_dict()
    payload[key] = value
    with pytest.raises(ValueError, match=key):
        Handoff.from_wire(json.dumps(payload))


@pytest.mark.parametrize("value", [None, [], 1, False, "raw text"])
def test_wire_requires_an_object(value):
    with pytest.raises(ValueError, match="wire"):
        Handoff.from_wire(json.dumps(value))


def test_wire_exports_and_block_metadata_are_independent():
    wire = example()
    exported = wire.to_dict()
    assert exported == json.loads(wire.to_wire())
    assert exported == Handoff.from_wire(wire.to_wire()).to_dict()
    assert exported["pack"]["blocks"][0]["content"] == "    return '🐳'\n"
    copied = TokenPak.from_dict(exported["pack"])
    exported["pack"]["blocks"][0]["metadata"]["labels"].append("edit")
    exported["metadata"]["ids"].clear()
    assert copied.blocks[0].metadata == {"labels": ["src"]}
    block = wire.pack.blocks[0].to_dict()
    block["metadata"]["labels"].clear()
    assert wire.to_dict() == example_dict(wire)


def example_dict(wire):
    expected = example().to_dict()
    expected.update(id=wire.id, created_at=wire.created_at)
    return expected


def test_wire_is_portable_json():
    handoff = example()
    handoff.metadata["score"] = float("nan")
    with pytest.raises(ValueError):
        handoff.to_wire()


@pytest.mark.parametrize("ttl", [-1, float("nan"), True, float("inf"), 10**400, "24"])
def test_bad_lifetime_fails_before_writing(tmp_path, ttl):
    manager = HandoffManager(tmp_path)
    with pytest.raises(ValueError, match="ttl_hours"):
        manager.create_handoff("editor", "reviewer", ttl_hours=ttl)
    assert not manager.list_handoffs()


def test_ttl_boundary_and_detached_snapshots(tmp_path, monkeypatch):
    clock = SimpleNamespace(time=Mock(return_value=1000.0))
    monkeypatch.setattr(module, "time", clock)
    manager = HandoffManager(tmp_path)
    files = ["src.py"]
    meta = {"next": ["review"]}
    record = manager.create_handoff(
        "editor", "reviewer", ttl_hours=0.5, relevant_files=files, metadata=meta
    )
    files.clear()
    meta["next"].append("other")
    exported = record.to_dict()
    exported["metadata"]["next"].clear()
    assert record.metadata == {"next": ["review"]} and record.relevant_files == ["src.py"]
    assert record.ttl_remaining_s() == 1800
    clock.time.return_value = 2800
    assert record.is_expired() and record.ttl_remaining_s() == 0
    with pytest.raises(ValueError, match="expired"):
        manager.receive_handoff(record.id)
    assert manager.get_handoff(record.id).status == HandoffStatus.EXPIRED


def test_receipt_idempotence_and_lost_reference(tmp_path):
    manager = HandoffManager(tmp_path / "handoffs")
    src = tmp_path / "src.py"
    src.write_text("return 1")
    record = manager.create_handoff("a", "b", context_refs=[ContextRef("file", str(src))])
    first = manager.receive_handoff(record.id)
    assert manager.receive_handoff(record.id).received_at == first.received_at
    src.unlink()
    with pytest.raises(ValueError, match="invalid refs"):
        manager.apply_handoff(record.id)
    assert manager.get_handoff(record.id).status == HandoffStatus.INVALID
    src.write_text("return 2")
    manager.receive_handoff(record.id)
    assert manager.apply_handoff(record.id).status == HandoffStatus.APPLIED


def test_corrupt_record_isolated_and_file_refs_must_be_files(tmp_path):
    manager = HandoffManager(tmp_path)
    record = manager.create_handoff("a", "b", context_refs=[ContextRef("file", str(tmp_path))])
    assert manager.receive_handoff(record.id).status == HandoffStatus.INVALID
    (tmp_path / "broken.json").write_text(
        '{"id":"broken","from_agent":"a","to_agent":"b","status":"bad"}'
    )
    (tmp_path / "wrong.json").write_text("[]")
    assert manager.get_handoff("broken") is manager.get_handoff("wrong") is None
    assert [r.id for r in manager.list_handoffs()] == [record.id]


def test_one_transition_per_apply_and_readers_never_observe_partial_json(tmp_path, monkeypatch):
    manager = HandoffManager(tmp_path)
    record = manager.create_handoff("a", "b", metadata={"items": ["file"] * 50})
    save = Mock(wraps=manager._save)
    monkeypatch.setattr(manager, "_save", save)
    with ThreadPoolExecutor(max_workers=8) as pool:
        applied = list(pool.map(manager.apply_handoff, [record.id] * 24))
    assert {item.status for item in applied} == {HandoffStatus.APPLIED}
    assert len({item.applied_at for item in applied}) == 1
    assert save.call_count == 1 and applied[0].received_at is not None
    assert manager.get_handoff(record.id).applied_at == applied[0].applied_at


def test_failed_publish_keeps_prior_record(tmp_path, monkeypatch):
    manager = HandoffManager(tmp_path)
    record = manager.create_handoff("a", "b")
    prior = (tmp_path / f"{record.id}.json").read_bytes()
    with monkeypatch.context() as scoped:
        scoped.setattr(module.os, "replace", Mock(side_effect=OSError("disk unavailable")))
        with pytest.raises(OSError):
            manager.apply_handoff(record.id)
    assert (tmp_path / f"{record.id}.json").read_bytes() == prior
    assert manager.get_handoff(record.id).status == HandoffStatus.PENDING


def test_assistant_carries_evidence_and_original_sender(tmp_path):
    manager = HandoffManager(tmp_path)
    editor = TokenPakAssistant("editor", manager=manager)
    editor.receive_message("Review parser", sender_name="planner")
    extra = [HandoffBlock("evidence", "test.py", "assert parse() == 2")]
    wire = editor.prepare_handoff(target="reviewer", whats_next="Run tests", extra_blocks=extra)
    parsed = Handoff.from_wire(wire)
    assert manager.list_handoffs()[0].metadata["wire_id"] == parsed.id
    assert parsed.pack.get("msg0").metadata["sender"] == "planner"
    reviewer = TokenPakAssistant("reviewer")
    loaded = reviewer.apply_handoff_wire(wire)
    assert any("assert parse()" in msg["content"] for msg in loaded)
    assert all(msg["role"] == "user" for msg in loaded)
    loaded[0]["content"] = "changed"
    assert reviewer.get_messages()[0]["content"] == "Review parser"


def test_wrapper_delegation_and_report():
    primary = Mock()
    recipient = object()
    AgentWrapper(primary).initiate_chat(recipient, "Review", silent=True)
    primary.initiate_chat.assert_called_once_with(recipient, message="Review", silent=True)
    TokenPakGroupChat(SimpleNamespace(messages=[]), recipient).run(primary, "Continue")
    primary.initiate_chat.assert_called_with(recipient, message="Continue")
    report = TokenPakCompressionReport("editor", 40, 20, 0.5, 2, 1, 15)
    assert report.to_dict()["compressed_tokens"] == 20 and "editor" in str(report)


@pytest.mark.parametrize("rate", [0.25, 0.3, 1.0])
def test_crew_wire_uses_rate_on_final_text_and_preserves_evidence(tmp_path, rate):
    from tokenpak.sdk.crewai import TokenPakHandoff

    manager = HandoffManager(tmp_path, allowed_agents=["author", "reader"])
    handoff = TokenPakHandoff(150, rate, manager=manager, keep_recent=2)
    raw = {"first": "discard", "facts": {"ids": [5]}, "task": "read this " * 120}
    wire = handoff.prepare_handoff(
        raw,
        "author",
        "reader",
        whats_next="trace",
        extra_blocks=[HandoffBlock("code", "line1", "    value = 'λ'")],
    )
    received = handoff.receive_handoff_wire(wire)
    assert len(received["prompt"]) * rate <= 150
    assert "    value = 'λ'" in received["prompt"] and "task: read" in received["prompt"]
    assert received["summary"].endswith("Next: trace")
    assert manager.list_handoffs()[0].metadata["wire_id"] == json.loads(wire)["id"]
    assert handoff.receive_handoff(handoff.prepare_handoff_dict({"n": 2})) == {"n": 2}
    with pytest.raises(ValueError, match="budget"):
        handoff.prepare_handoff({"oversized": [1] * 1000}, "author", "reader")
    assert len(manager.list_handoffs()) == 1


def test_crew_tracking_failure_leaves_wire_available():
    from tokenpak.sdk.crewai import TokenPakHandoff

    manager = Mock()
    manager.create_handoff.side_effect = OSError("offline")
    h = TokenPakHandoff(budget=30, manager=manager)
    with pytest.warns(RuntimeWarning, match="tracking failed"):
        wire = h.prepare_handoff({"task": "build"}, "a", "b")
    assert "build" in h.receive_handoff_wire(wire)["prompt"]


@pytest.mark.parametrize("assistant", [TokenPakAssistant, StandaloneAssistant])
def test_prompt_cap_includes_required_handoff_blocks_and_headers(assistant):
    manager = Mock()
    editor = assistant("editor", manager=manager, budget=44)
    editor.receive_message("old debug log" * 16, sender_name="log")
    editor.receive_message("Check parser", sender_name="planner")
    evidence = HandoffBlock("code", "parse.py", "return 7")
    wire = editor.prepare_handoff(
        target="reviewer",
        what_was_done="Fixed input",
        whats_next="Test",
        extra_blocks=[evidence],
    )
    pack = Handoff.from_wire(wire).pack
    prompt = pack.to_prompt()
    assert len(prompt) <= 4 * editor.budget
    assert "Check parser" in prompt and "debug log" not in prompt
    assert [pack.get(key).content for key in ["done", "next", "parse.py"]] == [
        "Fixed input",
        "Test",
        "return 7",
    ]
    manager.create_handoff.assert_called_once()
    for compress in (False, True):
        editor.get_messages(compress=compress)[-1]["content"] = "overwritten"
        assert editor.get_messages()[-1]["content"] == "Check parser"
    manager.reset_mock()
    editor.budget = (len(prompt) - 1) // 4
    with pytest.raises(ValueError, match="budget"):
        editor.prepare_handoff(
            "reader", what_was_done="Fixed input", whats_next="Test", extra_blocks=[evidence]
        )
    editor.budget = 400
    with pytest.raises(ValueError):
        editor.prepare_handoff("reader", broken=object())
    manager.create_handoff.assert_not_called()


@pytest.mark.parametrize("assistant", [TokenPakAssistant, StandaloneAssistant])
def test_evidence_alone_can_exceed_the_limit(assistant):
    sender = assistant("author", budget=3, manager=Mock())
    with pytest.raises(ValueError, match="budget"):
        sender.prepare_handoff("reader", extra_blocks=[HandoffBlock("code", "check", "ok")])


def test_standalone_handoff_and_delegation_keep_the_next_action_and_sender():
    delegate = Mock()
    author = StandaloneAssistant("author", manager=Mock())
    reader = StandaloneAssistant("reader", agent=delegate)
    pack = reader.apply_handoff_wire(author.prepare_handoff("reader", whats_next="Run tests"))
    assert pack.get("next").content == "Run tests"
    reader.generate_reply("Proceed")
    messages = delegate.generate_reply.call_args.kwargs["messages"]
    assert messages[0]["role"] == "user" and messages[0]["name"] == "author"
    assert "Run tests" in messages[0]["content"]
    assert reader.get_messages()[0]["role"] == "author"
    reader.receive_message(content="status", sender="reviewer")
    with pytest.raises(ValueError, match="message"):
        reader.receive_message("duplicate", content="message")
    with pytest.raises(ValueError, match="prompt"):
        reader.generate_reply("code" * 8000)
    delegate.generate_reply.assert_called_once()
