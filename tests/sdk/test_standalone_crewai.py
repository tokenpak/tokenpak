# SPDX-License-Identifier: Apache-2.0
"""Standalone CrewAI helpers that crewai-tokenpak and tokenpak-agents import.

The existing ``tokenpak.sdk.crewai`` classes keep their behavior. The wire
handoff and the kickoff helper are new private names.
"""

import json
import math
import warnings
from unittest.mock import Mock

import pytest

from tokenpak.orchestration import handoff as handoff_module
from tokenpak.orchestration.handoff import HandoffBlock, HandoffManager, HandoffWire, TokenPak
from tokenpak.sdk import crewai as crewai_sdk
from tokenpak.sdk.crewai import crew as crew_module
from tokenpak.sdk.crewai import handoff as legacy_handoff
from tokenpak.sdk.crewai._wire import TokenPakHandoff
from tokenpak.sdk.crewai.crew import TokenPakCrew, _kickoff_args

BAD_COUNTS = [None, True, -1, 1.5, math.nan, math.inf, "3", 2**53, 10**400, [1]]
BAD_RATES = [None, True, 0, -0.25, math.nan, math.inf, "0.25", 10**400, [0.25]]
BAD_TEXT = [None, 5, b"x", "\ud800", ["x"], object()]


def _manager(tmp_path):
    return HandoffManager(tmp_path / "handoffs")


# ── Existing behavior that this change keeps ────────────────────────────────


def test_existing_crewai_names_are_unchanged():
    assert crewai_sdk.__all__ == [
        "TokenPakContext",
        "TokenPakHandoff",
        "TokenPakCrew",
        "context",
        "crew",
        "examples",
        "handoff",
        "tests",
    ]
    public = sorted(name for name in vars(crew_module) if not name.startswith("_"))
    assert public == ["TokenPakContext", "TokenPakCrew", "TokenPakHandoff"]
    assert crewai_sdk.TokenPakHandoff is legacy_handoff.TokenPakHandoff
    assert crew_module.TokenPakHandoff is legacy_handoff.TokenPakHandoff


def test_existing_crew_kickoff_keeps_its_fallback():
    crew = Mock()
    crew.kickoff.side_effect = [TypeError("no inputs"), "plain"]
    assert TokenPakCrew(crew).kickoff({"topic": "x"}) == "plain"
    assert [c.kwargs for c in crew.kickoff.call_args_list] == [{"inputs": {"topic": "x"}}, {}]
    crew = Mock()
    crew.kickoff.return_value = "ok"
    assert TokenPakCrew(crew).kickoff({}) == "ok"
    assert crew.kickoff.call_args.kwargs == {}
    status = TokenPakCrew(crew, total_budget=800).budget_status
    assert status == {"total_budget": 800, "handoff_budget": 200}


def test_existing_dictionary_handoff_is_unchanged():
    h = legacy_handoff.TokenPakHandoff(budget=4)
    out = h.compress({"a": "x" * 8, "b": "y" * 100, "n": [1]})
    assert out == {"a": "x" * 8, "b": "[truncated]", "n": [1]}
    assert h.package("short", metadata={"k": 1}) == {"output": "short"}
    assert not hasattr(h, "prepare_handoff")


# ── _kickoff_args ───────────────────────────────────────────────────────────


class NativeCrew:
    def kickoff(self, inputs=None):
        return inputs


class RequiredInputs:
    def kickoff(self, inputs):
        return inputs


class ControlledCrew:
    def kickoff(self, inputs=None, verbose=False):
        return inputs, verbose


class KeywordCrew:
    def kickoff(self, **inputs):
        return inputs


class NoInputs:
    def kickoff(self, verbose=False):
        return verbose


@pytest.mark.parametrize(
    ("method", "values", "expected"),
    [
        (NativeCrew().kickoff, {"topic": "x"}, {"inputs": {"topic": "x"}}),
        (NativeCrew().kickoff, {}, {}),
        (NativeCrew().kickoff, {"inputs": {"a": 1}}, {"inputs": {"a": 1}}),
        (RequiredInputs().kickoff, {}, {"inputs": {}}),
        (
            ControlledCrew().kickoff,
            {"verbose": True, "topic": "x"},
            {"verbose": True, "inputs": {"topic": "x"}},
        ),
        (ControlledCrew().kickoff, {"verbose": True}, {"verbose": True}),
        (KeywordCrew().kickoff, {"topic": "x"}, {"topic": "x"}),
        (NoInputs().kickoff, {"verbose": True}, {"verbose": True}),
        (len, {"topic": "x"}, {"topic": "x"}),
    ],
)
def test_kickoff_args_maps_named_variables(method, values, expected):
    before = json.dumps(values)
    result = _kickoff_args(method, values)
    assert result == expected
    assert json.dumps(values) == before


def test_kickoff_args_dispatches_once_through_a_crew():
    crew = Mock(spec=ControlledCrew)
    crew.kickoff.return_value = "done"
    method = crew.kickoff
    assert method(**_kickoff_args(ControlledCrew().kickoff, {"topic": "x"})) == "done"
    assert crew.kickoff.call_count == 1
    assert crew.kickoff.call_args.kwargs == {"inputs": {"topic": "x"}}


@pytest.mark.parametrize("values", [None, ["topic"], "topic", 5, (("topic", 1),)])
def test_kickoff_args_refuses_values_that_are_not_an_object(values):
    with pytest.raises(ValueError, match="kickoff values"):
        _kickoff_args(NativeCrew().kickoff, values)


# ── _wire.TokenPakHandoff ───────────────────────────────────────────────────


def test_wire_round_trip_keeps_evidence_and_records_once(tmp_path):
    mgr = _manager(tmp_path)
    h = TokenPakHandoff(budget=30, manager=mgr)
    extra = [HandoffBlock(type="evidence", id="run", content="2 tests failed")]
    wire = h.prepare_handoff(
        {"notes": "a" * 500}, "writer", "reviewer", extra_blocks=extra, whats_next="review"
    )
    result = h.receive_handoff_wire(wire)
    assert "2 tests failed" in result["prompt"] and "..." in result["prompt"]
    assert len(result["prompt"]) <= 120
    assert result["metadata"] == {"what_was_done": "", "whats_next": "review"}
    assert (result["from_agent"], result["to_agent"]) == ("writer", "reviewer")
    assert result["summary"] == "Done:  | Next: review"
    assert isinstance(result["pack"], TokenPak)
    assert len(mgr.list_handoffs()) == 1
    with pytest.raises(ValueError, match="budget"):
        h.prepare_handoff({"n": [1] * 500}, "writer", "reviewer", extra_blocks=extra)
    with pytest.raises(ValueError, match="budget"):
        h.prepare_handoff(
            {}, "writer", "reviewer", extra_blocks=[HandoffBlock("evidence", "big", "1" * 120)]
        )
    assert len(mgr.list_handoffs()) == 1


def test_wire_without_summary_fields_and_default_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(handoff_module, "DEFAULT_HANDOFF_DIR", tmp_path / "default")
    h = TokenPakHandoff()
    wire = h.prepare_handoff({"k": "v"}, from_agent="alice", to_agent="bob")
    unpacked = h.receive_handoff_wire(wire)
    assert unpacked["summary"] == "" and "k: v" in unpacked["prompt"]
    assert len(list((tmp_path / "default").glob("*.json"))) == 1


def test_tracking_failure_warns_and_still_returns_the_wire():
    manager = Mock()
    manager.create_handoff.side_effect = OSError("disk full")
    h = TokenPakHandoff(manager=manager)
    with pytest.warns(RuntimeWarning, match="tracking failed"):
        wire = h.prepare_handoff({"k": "v"}, "a", "b")
    assert HandoffWire.from_wire(wire).from_agent == "a"
    manager.create_handoff.assert_called_once()


def test_dictionary_interface_fits_recent_fields_and_detaches_state():
    h = TokenPakHandoff(budget=30)
    state = {"history": "too old " * 95, "active": {"tests": [1, 2]}}
    sent = h.prepare_handoff_dict(state)
    received = h.receive_handoff(sent)
    assert "history" not in sent
    received["active"]["tests"].append(3)
    sent["active"]["tests"].append(4)
    assert state["active"]["tests"] == [1, 2]
    assert received["active"]["tests"] == [1, 2, 3]
    assert TokenPakHandoff(keep_recent=2).prepare_handoff_dict({"a": 1, "b": 2, "c": 3}) == {
        "b": 2,
        "c": 3,
    }
    assert TokenPakHandoff(keep_recent=0).prepare_handoff_dict({"a": 1}) == {}
    assert TokenPakHandoff()._compress_state({"obj": {"a": 1}}) == 'obj: {"a": 1}'


def test_latest_field_is_clipped_only_when_it_is_text():
    h = TokenPakHandoff(budget=3)
    assert h.prepare_handoff_dict({"k": "abcdefghijklmnop"}) == {"k": "abcdef..."}
    with pytest.raises(ValueError, match="Latest handoff field exceeds budget"):
        h.prepare_handoff_dict({"k": list(range(40))})
    with pytest.raises(ValueError, match="Latest handoff field exceeds budget"):
        TokenPakHandoff(budget=1).prepare_handoff_dict({"k": "abcdefghijklmnop"})
    with pytest.raises(ValueError, match="evidence and headings exceed budget"):
        h._compress_state({"k": "v"}, reserved=100)


@pytest.mark.parametrize("field", ["budget", "keep_recent"])
@pytest.mark.parametrize("value", BAD_COUNTS)
def test_counts_are_checked(field, value):
    with pytest.raises(ValueError, match=field):
        TokenPakHandoff(**{field: value})
    h = TokenPakHandoff(manager=Mock())
    setattr(h, field, value)
    with pytest.raises(ValueError, match=field):
        h.prepare_handoff_dict({"k": "v"})


@pytest.mark.parametrize("value", BAD_RATES)
def test_rate_is_checked(value):
    with pytest.raises(ValueError, match="avg_tokens_per_char"):
        TokenPakHandoff(avg_tokens_per_char=value)
    h = TokenPakHandoff(manager=Mock())
    h.avg_tokens_per_char = value
    with pytest.raises(ValueError, match="avg_tokens_per_char"):
        h.prepare_handoff_dict({"k": "v"})


def test_accepted_edge_values_run():
    assert TokenPakHandoff(budget=0).prepare_handoff_dict({}) == {}
    big = TokenPakHandoff(budget=2**53 - 1, avg_tokens_per_char=1e-300)
    assert big.prepare_handoff_dict({"k": "v"}) == {"k": "v"}
    assert TokenPakHandoff(avg_tokens_per_char=2).prepare_handoff_dict({"k": "v"}) == {"k": "v"}


@pytest.mark.parametrize("manager", [object(), Mock(spec=[]), "dir"])
def test_manager_must_provide_create_handoff(manager):
    with pytest.raises(ValueError, match="manager"):
        TokenPakHandoff(manager=manager)


@pytest.mark.parametrize(
    ("state", "field"),
    [
        (None, "state"),
        ([("k", "v")], "state"),
        ("k", "state"),
        ({1: "v"}, "state key"),
        ({"\ud800": "v"}, "state key"),
        ({"k": "\ud800"}, "state value"),
        ({"k": {"n": "\ud800"}}, "state value"),
        ({"k": math.nan}, "state value"),
        ({"k": math.inf}, "state value"),
        ({"k": object()}, "state value"),
        ({"k": {1j}}, "state value"),
        ({"k": b"v"}, "state value"),
    ],
)
def test_state_is_checked(state, field):
    manager = Mock()
    h = TokenPakHandoff(manager=manager)
    with pytest.raises(ValueError, match=field):
        h.prepare_handoff(state, "a", "b")
    with pytest.raises(ValueError, match=field):
        h.prepare_handoff_dict(state)
    manager.create_handoff.assert_not_called()


@pytest.mark.parametrize("value", [None, [], "x", 5])
def test_receive_handoff_needs_an_object(value):
    with pytest.raises(ValueError, match="state"):
        TokenPakHandoff().receive_handoff(value)


@pytest.mark.parametrize("field", ["from_agent", "to_agent", "what_was_done", "whats_next"])
@pytest.mark.parametrize("value", BAD_TEXT)
def test_text_fields_are_checked(field, value):
    manager = Mock()
    args = {"from_agent": "a", "to_agent": "b", field: value}
    with pytest.raises(ValueError, match=field):
        TokenPakHandoff(manager=manager).prepare_handoff({"k": "v"}, **args)
    manager.create_handoff.assert_not_called()


@pytest.mark.parametrize(
    ("extra", "field"),
    [
        (HandoffBlock("evidence", "x", "y"), "extra_blocks"),
        ("block", "extra_blocks"),
        ([{"type": "evidence"}], r"extra_blocks\[0\]"),
        ([HandoffBlock(None, "x", "y")], r"extra_blocks\[0\]\.type"),
        ([HandoffBlock("evidence", 5, "y")], r"extra_blocks\[0\]\.id"),
        ([HandoffBlock("evidence", "x", "\ud800")], r"extra_blocks\[0\]\.content"),
        ([HandoffBlock("evidence", "x", "y", metadata=[])], r"extra_blocks\[0\]\.metadata"),
        (
            [HandoffBlock("evidence", "x", "y", metadata={"s": math.nan})],
            r"extra_blocks\[0\]\.metadata",
        ),
        (
            [HandoffBlock("evidence", "x", "y", metadata={"s": object()})],
            r"extra_blocks\[0\]\.metadata",
        ),
    ],
)
def test_extra_blocks_are_checked(extra, field):
    manager = Mock()
    with pytest.raises(ValueError, match=field):
        TokenPakHandoff(manager=manager).prepare_handoff({}, "a", "b", extra_blocks=extra)
    manager.create_handoff.assert_not_called()


def test_empty_extra_blocks_and_tuples_are_accepted():
    h = TokenPakHandoff(manager=Mock())
    for extra in ([], (), None, (HandoffBlock("evidence", "x", "y"),)):
        assert HandoffWire.from_wire(h.prepare_handoff({}, "a", "b", extra_blocks=extra))


def _wire(**changes):
    payload = json.loads(
        HandoffWire(TokenPak([HandoffBlock("note", "n", "hi")]), "a", "b").to_wire()
    )
    for key, value in changes.items():
        if value is KeyError:
            del payload[key]
        else:
            payload[key] = value
    return json.dumps(payload)


@pytest.mark.parametrize(
    "wire",
    [
        None,
        5,
        b"{}",
        "\ud800",
        "not json",
        "[]",
        '"text"',
        "{}",
        _wire(version="other:1"),
        _wire(version=5),
        _wire(from_agent=KeyError),
        _wire(to_agent=KeyError),
        _wire(from_agent=5),
        _wire(to_agent=None),
        _wire(summary=[]),
        _wire(from_agent="\ud800"),
        _wire(metadata=[]),
        _wire(metadata="ab"),
        _wire(metadata=[["k", "v"]]),
        _wire(metadata={"k": "\ud800"}),
        _wire(pack=[]),
        _wire(pack={"blocks": {}}),
        _wire(pack={"blocks": [5]}),
        _wire(pack={"blocks": [{"type": "note"}]}),
        _wire(pack={"blocks": [{"type": 5, "id": "n", "content": "x"}]}),
        _wire(pack={"blocks": [{"type": "n", "id": "n", "content": "x", "metadata": []}]}),
        "[" * 100000 + "]" * 100000,
    ],
)
def test_malformed_wires_raise_value_errors(wire):
    with pytest.raises(ValueError):
        TokenPakHandoff().receive_handoff_wire(wire)


def test_tracking_failure_warning_does_not_hide_value_errors(tmp_path):
    mgr = HandoffManager(tmp_path, allowed_agents=["writer"])
    h = TokenPakHandoff(manager=mgr)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        wire = h.prepare_handoff({"k": "v"}, "writer", "stranger")
    assert any("tracking failed" in str(w.message) for w in seen)
    assert h.receive_handoff_wire(wire)["to_agent"] == "stranger"
    assert mgr.list_handoffs() == []
