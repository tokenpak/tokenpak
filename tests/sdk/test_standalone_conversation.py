# SPDX-License-Identifier: Apache-2.0
"""Standalone AutoGen helpers that autogen-tokenpak and tokenpak-agents import."""

import json
import math
from unittest.mock import Mock

import pytest

from tokenpak import HandoffBlock
from tokenpak.core._limits import check_count, check_fraction, check_text
from tokenpak.orchestration.handoff import HandoffManager, HandoffWire, TokenPak
from tokenpak.sdk import _context
from tokenpak.sdk.autogen._conversation import TokenPakAssistant, budget_history


def test_adapter_import_paths_resolve():
    from tokenpak.sdk.autogen import _conversation

    assert _conversation.__all__ == ["TokenPakAssistant", "budget_history"]
    assert TokenPakAssistant.__module__ == "tokenpak.sdk.autogen._conversation"


def test_prompt_cap_includes_required_handoff_blocks_and_headers():
    manager = Mock()
    editor = TokenPakAssistant("editor", manager=manager, budget=44)
    editor.receive_message("old debug log" * 16, sender_name="log")
    editor.receive_message("Check parser", sender_name="planner")
    evidence = HandoffBlock("code", "parse.py", "return 7")
    wire = editor.prepare_handoff(
        target="reviewer", what_was_done="Fixed input", whats_next="Test", extra_blocks=[evidence]
    )
    pack = HandoffWire.from_wire(wire).pack
    prompt = pack.to_prompt()
    assert len(prompt) <= 4 * editor.budget
    assert "Check parser" in prompt and "debug log" not in prompt
    assert [pack.get(k).content for k in ["done", "next", "parse.py"]] == [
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
    for bad in ({"broken": object()}, {"score": math.nan}, {"note": "\ud800"}):
        with pytest.raises(ValueError, match="metadata"):
            editor.prepare_handoff("reader", **bad)
    manager.create_handoff.assert_not_called()


def test_rendered_handoff_fits_at_the_exact_limit():
    author = TokenPakAssistant("author", manager=Mock(), budget=400)
    author.receive_message("Check parser", sender_name="planner")
    prompt = HandoffWire.from_wire(author.prepare_handoff("r", whats_next="Test")).pack.to_prompt()
    exact = TokenPakAssistant("author", manager=Mock(), budget=math.ceil(len(prompt) / 4))
    exact.receive_message("Check parser", sender_name="planner")
    exact_prompt = HandoffWire.from_wire(exact.prepare_handoff("r", whats_next="Test"))
    assert len(exact_prompt.pack.to_prompt()) <= 4 * exact.budget
    assert "Check parser" in exact_prompt.pack.to_prompt()


def test_evidence_alone_can_exceed_the_limit():
    sender = TokenPakAssistant("author", budget=3, manager=Mock())
    with pytest.raises(ValueError, match="budget"):
        sender.prepare_handoff("reader", extra_blocks=[HandoffBlock("code", "check", "ok")])


def test_handoff_and_delegation_keep_the_next_action_and_sender():
    delegate = Mock()
    author = TokenPakAssistant("author", manager=Mock())
    reader = TokenPakAssistant("reader", agent=delegate)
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


def test_tracking_failure_keeps_the_wire(tmp_path):
    manager = HandoffManager(tmp_path, allowed_agents=["someone-else"])
    author = TokenPakAssistant("author", manager=manager)
    with pytest.warns(RuntimeWarning, match="tracking failed"):
        wire = author.prepare_handoff("reader", whats_next="Run tests")
    assert json.loads(wire)["metadata"]["whats_next"] == "Run tests"
    tracked = TokenPakAssistant("author", manager=HandoffManager(tmp_path / "ok"))
    tracked.prepare_handoff("reader", whats_next="Run tests")
    assert len(list((tmp_path / "ok").glob("*.json"))) == 1


def test_offline_reply_warns_and_does_not_call_a_model():
    assistant = TokenPakAssistant("solo", budget=10)
    assistant.receive_message("hello", sender_name="user")
    with pytest.warns(RuntimeWarning, match="Offline"):
        assert assistant.generate_reply("next") == "[solo reply based on 2 messages]"


@pytest.mark.parametrize("budget", [None, True, -1, 0.5, math.inf, math.nan, 10**400, "4"])
def test_invalid_budget_is_refused(budget):
    with pytest.raises(ValueError, match="budget"):
        TokenPakAssistant("a", budget=budget)
    with pytest.raises(ValueError, match="budget"):
        budget_history([], budget)


@pytest.mark.parametrize("name", [None, 5, b"x", "\ud800"])
def test_invalid_names_and_text_are_refused(name):
    with pytest.raises(ValueError, match="name"):
        TokenPakAssistant(name)
    assistant = TokenPakAssistant("a", manager=Mock())
    with pytest.raises(ValueError, match="message"):
        assistant.receive_message(name if name is not None else 5)
    with pytest.raises(ValueError, match="sender_name"):
        assistant.receive_message("ok", sender_name=name if name is not None else 5)
    with pytest.raises(ValueError, match="prompt"):
        assistant.generate_reply(name if name is not None else 5)
    for field in ("to_agent", "what_was_done", "whats_next"):
        with pytest.raises(ValueError, match=field):
            assistant.prepare_handoff(**{field: name if name is not None else 5})


def test_collaborators_and_flags_are_checked():
    with pytest.raises(ValueError, match="manager"):
        TokenPakAssistant("a", manager=object())
    with pytest.raises(ValueError, match="agent"):
        TokenPakAssistant("a", agent=object())
    with pytest.raises(ValueError, match="compress"):
        TokenPakAssistant("a").get_messages(compress="no")


@pytest.mark.parametrize(
    "extra, field",
    [
        ("block", "extra_blocks must be a list of HandoffBlock objects"),
        (5, "extra_blocks must be a list of HandoffBlock objects"),
        ({"type": "code"}, "extra_blocks must be a list of HandoffBlock objects"),
        ([{"type": "code"}], "extra_blocks\\[0\\]"),
        ([HandoffBlock("code", "x", 5)], "extra_blocks\\[0\\].content"),
        ([HandoffBlock(None, "x", "y")], "extra_blocks\\[0\\].type"),
        ([HandoffBlock("code", "\ud800", "y")], "extra_blocks\\[0\\].id"),
        ([HandoffBlock("code", "x", "y", metadata=[1])], "extra_blocks\\[0\\].metadata"),
        ([HandoffBlock("code", "x", "y", metadata={"n": math.inf})], "metadata"),
    ],
)
def test_extra_blocks_are_checked(extra, field):
    with pytest.raises(ValueError, match=field):
        TokenPakAssistant("a", manager=Mock()).prepare_handoff("b", extra_blocks=extra)


def _wire(**changes):
    pack = TokenPak([HandoffBlock("summary", "done", "ok")])
    payload = json.loads(HandoffWire(pack, "author", "reader").to_wire())
    payload.update(changes)
    return json.dumps(payload)


@pytest.mark.parametrize(
    "wire",
    [
        None,
        5,
        "\ud800",
        "not json",
        "[]",
        json.dumps({"version": "tokpak-handoff:1"}),
        _wire(version="other"),
        _wire(version=1),
        _wire(from_agent=5),
        _wire(from_agent="\ud800"),
        _wire(pack=None),
        _wire(pack={"blocks": 5}),
        _wire(pack={"blocks": [5]}),
        _wire(pack={"blocks": [{"type": "x"}]}),
        _wire(pack={"blocks": [{"type": 1, "id": "a", "content": "b"}]}),
        _wire(pack={"blocks": [{"type": "x", "id": "a", "content": "\ud800"}]}),
        _wire(pack={"blocks": [{"type": "x", "id": "a", "content": "b", "metadata": 3}]}),
        _wire(metadata="s"),
    ],
)
def test_malformed_wires_raise_value_errors_and_change_nothing(wire):
    reader = TokenPakAssistant("reader")
    with pytest.raises(ValueError):
        reader.apply_handoff_wire(wire)
    assert reader.get_messages(compress=False) == []


@pytest.mark.parametrize(
    "messages, field",
    [
        ("text", "messages must be a list of message objects"),
        ({"role": "user"}, "messages must be a list of message objects"),
        (5, "messages must be a list of message objects"),
        (None, "messages must be a list of message objects"),
        ([5], "messages\\[0\\]"),
        ([{"role": "user", "content": object()}], "messages\\[0\\]"),
        ([{"role": "user", "content": "\ud800"}], "messages\\[0\\]"),
        ([{"role": "user", "content": [{"text": math.nan}]}], "messages\\[0\\]"),
        ([{"role": "user", "content": "ok"}, {"role": "user", "content": 10**400}], None),
    ],
)
def test_budget_history_checks_messages(messages, field):
    if field is None:
        # A large integer is valid JSON. It is charged by its JSON length.
        assert budget_history(messages, 10**6) == messages
        return
    with pytest.raises(ValueError, match=field):
        budget_history(messages, 100)


def test_budget_history_keeps_policy_latest_turn_and_tool_exchanges():
    history = [
        {"role": "system", "content": "policy"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call1"}]},
        {"role": "tool", "tool_call_id": "call1", "content": "success"},
        {"role": "user", "content": "old " * 10},
        {"role": "user", "content": "next"},
    ]
    assert budget_history(history, 3) == [history[0], history[-1]]
    assert budget_history(history, 1000) == history
    selected = budget_history(history, 1000)
    selected[0]["content"] = "edited"
    assert history[0]["content"] == "policy"
    assert budget_history([], 10) == [] and budget_history(history, 0) == []
    with pytest.raises(ValueError, match="Required context exceeds budget"):
        budget_history([{"role": "system", "content": "p" * 400}, history[-1]], 2)


def test_long_latest_turn_is_clipped_with_the_mark_inside_the_estimate():
    latest = {"role": "user", "content": "z" * 1000}
    (kept,) = budget_history([latest], 20)
    assert kept["content"].endswith("...") and len(kept["content"]) <= 80


@pytest.mark.parametrize(
    "call, message",
    [
        (lambda: _context.fit_document(5, 10), "text"),
        (lambda: _context.fit_document("x", -1), "budget"),
        (lambda: _context.fit_document("x", 10, rate=0), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, rate=math.nan), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, marker=None), "marker"),
        (lambda: _context.fit_document("x", 10, rate=True), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, rate="0.25"), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, rate=10**400), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, rate=-math.inf), "avg_tokens_per_char"),
        (lambda: _context.fit_document("x", 10, keep_code=1), "keep_headers and keep_code"),
        (lambda: _context.fit_document("x", 10, keep_headers="yes"), "keep_headers and keep_code"),
    ],
)
def test_fit_document_checks_inputs(call, message):
    with pytest.raises(ValueError, match=message):
        call()


def test_fit_document_keeps_headings_and_whole_fences_first():
    doc = "# Title\n" + "prose " * 50 + "\n```py\nprint('ok')\n```\n" + "tail " * 50
    fitted = _context.fit_document(doc, 20)
    assert "# Title" in fitted and "```py\nprint('ok')\n```" in fitted
    assert _context.estimate(fitted) <= 20
    assert _context.fit_document(doc, 0) == ""
    assert _context.fit_document("short", 10) == "short"


@pytest.mark.parametrize(
    "value", [True, -1, 0.5, math.inf, math.nan, 2**53, 10**400, "1", None, object()]
)
def test_limit_checks_refuse_each_shape(value):
    with pytest.raises(ValueError, match="field"):
        check_count(value, "field")
    if not (isinstance(value, float) and value == 0.5):
        with pytest.raises(ValueError, match="field"):
            check_fraction(value, "field")


def test_limit_checks_accept_valid_values():
    check_count(0, "n")
    check_count(2**53 - 1, "n")
    check_fraction(0, "q")
    check_fraction(1, "q")
    check_fraction(0.5, "q")
    check_text("", "t")
    check_text("漢字🧾", "t")
    with pytest.raises(ValueError, match="t must be valid UTF-8"):
        check_text("a\ud800", "t")


def test_empty_prompt_delegates_the_existing_history():
    delegate = Mock()
    delegate.generate_reply.return_value = "ok"
    reader = TokenPakAssistant("reader", agent=delegate, budget=1000)
    reader.receive_message("Earlier question", sender_name="user")
    assert reader.generate_reply("") == "ok"
    sent = delegate.generate_reply.call_args.kwargs["messages"]
    assert [m["content"] for m in sent] == ["Earlier question"]


def test_handoff_keeps_recent_turns_in_one_transcript_block():
    author = TokenPakAssistant("author", manager=Mock(), budget=1000)
    author.receive_message("first", sender_name="user")
    author.receive_message("second", sender_name="critic")
    pack = TokenPakAssistant("reader").apply_handoff_wire(
        author.prepare_handoff("reader", whats_next="Ship")
    )
    assert pack.get("history").content == "user: first\ncritic: second"
    assert pack.get("next").content == "Ship"
