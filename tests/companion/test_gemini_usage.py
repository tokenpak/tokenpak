# SPDX-License-Identifier: Apache-2.0
"""Cost and budget of Gemini CLI and Antigravity sessions from the counts in their own files."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tokenpak import models
from tokenpak.companion import _session_file, _sqlite
from tokenpak.companion.gemini import hook_runner, usage

SESSION = "3f2b8a9e-5c1d-4e7f-9a0b-1c2d3e4f5a6b"
MODEL = "gemini-2.5-pro"
CLIENTS = ["gemini", "antigravity"]


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("TOKENPAK_COMPANION_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(tmp_path / "journal"))
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(tmp_path / "launch"))
    monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
    return tmp_path / "journal"


def price(prompt: int, cached: int, output: int, model: str = MODEL) -> float:
    rates = models.get_pricing(model)
    fresh = (prompt - cached) * rates.input_per_mtok
    return (fresh + cached * rates.cache_read_per_mtok + output * rates.output_per_mtok) / 1e6


class Native:
    """Writes a session file with the records and fields of one client."""

    number = 0

    def __init__(self, client: str, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.client, self.path, self.step = client, path, 0
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        if client == "gemini":
            self.add({"sessionId": SESSION, "startTime": self.stamp(), "kind": "main"})
        else:
            self.add_step("USER_INPUT", content="go")

    def stamp(self) -> str:
        return self.now.isoformat().replace("+00:00", "Z")

    def add(self, record: dict) -> None:
        with self.path.open("ab") as handle:
            handle.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")

    def add_step(self, kind: str, **fields) -> None:
        base = {"step_index": self.step, "source": "MODEL", "type": kind, "status": "DONE"}
        self.add({**base, "created_at": self.stamp(), **fields})
        self.step += 1

    def answer(
        self, fresh: int, cached: int, output: int, *, model: str = MODEL, name: str = ""
    ) -> float:
        """Add one answer; return its cost."""
        Native.number += 1
        if self.client == "gemini":
            thoughts = output // 2
            tokens = {"input": fresh + cached - 1, "cached": cached, "tool": 1}
            tokens |= {"output": output - thoughts, "thoughts": thoughts}
            record = {"id": name or f"message-{Native.number}", "timestamp": self.stamp()}
            record |= {"type": "gemini", "content": "x", "tokens": None, "model": model}
            self.add(record)
            self.add({**record, "tokens": tokens})
            self.add({**record, "tokens": tokens, "toolCalls": [{"id": "t"}]})
            self.add({"$set": {"lastUpdated": self.stamp()}})
        else:
            counts = {"input_tokens": fresh, "cache_read_tokens": cached, "output_tokens": output}
            self.add_step("PLANNER_RESPONSE", model=model, **counts)
            self.add_step("RUN_COMMAND", content="done")
        return price(fresh + cached, cached, output, model)


@pytest.fixture(params=CLIENTS)
def native(tmp_path, request) -> Native:
    names = {
        "gemini": tmp_path / "chats" / "session-2026-12-19T10-00-3f2b8a9e.jsonl",
        "antigravity": tmp_path / "brain" / SESSION / "logs" / "transcript.jsonl",
    }
    return Native(request.param, names[request.param])


def record(native: Native, **options):
    return usage.record_usage(native.client, str(native.path), SESSION, **options)


def rows(directory: Path, columns: str = "estimated_cost") -> list:
    with closing(sqlite3.connect(directory / "budget.db")) as conn:
        return conn.execute(
            f"SELECT {columns} FROM companion_costs WHERE kind = 'actual' ORDER BY date, model"
        ).fetchall()


def stored(directory: Path) -> float:
    return sum(dollars for (dollars,) in rows(directory))


def event(native: Native, kind: str, **fields) -> dict:
    """The answer of the hook to a prompt, to the next request of a turn, or to its end."""
    if native.client == "gemini":
        names = {"prompt": "BeforeAgent", "end": "AfterAgent"}
        payload = {"session_id": SESSION, "transcript_path": str(native.path), "prompt": "go"}
        return hook_runner.dispatch("gemini", names[kind], {**payload, **fields})
    names = {"prompt": "PreInvocation", "request": "PreInvocation", "end": "Stop"}
    payload = {"conversationId": SESSION, "transcriptPath": str(native.path)}
    payload |= {"lastUserInput": "go", "invocationNum": 0 if kind == "prompt" else 3}
    return hook_runner.dispatch("antigravity", names[kind], {**payload, **fields})


def refused(answer: dict) -> bool:
    return answer.get("decision") == "deny" or answer.get("terminationBehavior") == "terminate"


# ── The numbers ──────────────────────────────────────────────


def test_cost_is_the_sum_of_the_answers(native, journal):
    cost = native.answer(20_000, 0, 500)
    cost += native.answer(1_000, 20_000, 2_000)
    record(native)
    cost += native.answer(500, 21_000, 100)
    conversation = record(native)
    columns = "session_id, model, source, input_tokens, cached_tokens, output_tokens"
    assert rows(journal, columns) == [(SESSION, MODEL, native.client, 62_500, 41_000, 2_600)]
    assert stored(journal) == pytest.approx(cost)
    assert conversation == usage.Conversation(MODEL, 21_600, 21_500, 1.0)
    assert conversation.answered_at == native.now.timestamp()


def test_each_answer_counts_once(native, journal, tmp_path):
    cost = native.answer(20_000, 0, 500, name="first")
    record(native)
    copy = native.path.with_name("transcript_full.jsonl")
    copy.write_bytes(native.path.read_bytes())
    usage.record_usage(native.client, str(copy), SESSION)
    assert stored(journal) == pytest.approx(cost)


@pytest.mark.parametrize("named", [True, False])
def test_two_conversations_have_their_own_answers(journal, tmp_path, named):
    """The steps and the file of each Antigravity conversation have the same names."""
    cost = 0.0
    for name in ("one", "two"):
        native = Native("antigravity", tmp_path / name / "transcript.jsonl")
        cost += native.answer(20_000, 0, 500)
        usage.record_usage("antigravity", str(native.path), name if named else "")
    assert len(rows(journal)) == 2
    assert stored(journal) == pytest.approx(cost)


def test_subagents_of_gemini_cli_count_for_their_session(journal, tmp_path):
    main = Native("gemini", tmp_path / "chats" / "session-x.jsonl")
    cost = main.answer(20_000, 0, 500)
    for name in ("a", "b"):
        agent = Native("gemini", tmp_path / "chats" / SESSION / f"{name}.jsonl")
        cost += agent.answer(1_000, 0, 10, model="gemini-2.5-flash")
    other = Native("gemini", tmp_path / "chats" / "another-session" / "c.jsonl")
    other.answer(1_000, 0, 10)
    assert record(main).tokens == 20_500
    assert stored(journal) == pytest.approx(cost)
    assert {session for (session,) in rows(journal, "session_id")} == {SESSION}


@pytest.mark.parametrize("session", ["..", "../chats", "", "a/b", "C:", "."])
def test_a_wrong_session_name_opens_no_other_folder(journal, tmp_path, session):
    main = Native("gemini", tmp_path / "top" / "chats" / "session-x.jsonl")
    cost = main.answer(20_000, 0, 500)
    Native("gemini", tmp_path / "top" / "outside.jsonl").answer(1_000, 0, 10)
    usage.record_usage("gemini", str(main.path), session)
    assert stored(journal) == pytest.approx(cost)


def test_a_checkpoint_of_antigravity_counts_and_replaces_the_conversation(journal, tmp_path):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    cost = native.answer(10_000, 0, 500)
    cost += native.answer(1_000, 500_000, 500)
    counts = {"input_tokens": 20_000, "cache_read_tokens": 490_000, "output_tokens": 9_000}
    native.add_step("CHECKPOINT", source="SYSTEM", **counts)  # It names no model.
    cost += price(510_000, 490_000, 9_000)
    conversation = record(native)
    assert conversation == usage.Conversation(MODEL, 19_000, 0, 1.0)
    assert rows(journal, "model") == [(MODEL,)]
    assert stored(journal) == pytest.approx(cost)


@pytest.mark.parametrize(
    "removal",
    [
        {"$rewindTo": "prompt"},
        {"$patch": {"removeIds": ["prompt", "oldest", "newest"], "orderIds": []}},
    ],
)
def test_a_removed_conversation_does_not_count_in_the_estimate(
    journal, tmp_path, monkeypatch, removal
):
    """After /compress or /rewind, the old size refused each prompt, and no answer could follow."""
    native = Native("gemini", tmp_path / "session.jsonl")
    cost = native.answer(400_000, 0, 10, name="oldest")
    cost += native.answer(1_000, 400_000, 10, name="newest")
    assert record(native).tokens == 401_010
    native.add(removal)
    assert record(native) == usage.Conversation(MODEL, 0, 0, 1.0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(cost + 0.01))
    assert not refused(event(native, "prompt"))
    native.answer(20_000, 0, 10, name="after")
    assert record(native).tokens == 20_010
    native.add({"$patch": {"removeIds": ["after"]}})  # A second /compress.
    assert record(native).tokens == 0


@pytest.mark.parametrize(
    "other",
    [
        {"$patch": {"removeIds": ["prompt"]}},  # A prompt that was stopped with Esc.
        {"$patch": {"removeIds": ["prompt", "newest"]}},
        {"$patch": {"id": "oldest", "toolCalls": []}},
        {"$patch": {"removeIds": []}},
        {"$patch": {"removeIds": "oldest"}},
        {"$patch": None},
        {"$rewindTo": ""},
        {"$set": {"note": {"$rewindTo": "oldest", "removeIds": ["oldest"]}}},
    ],
)
def test_other_changes_of_a_gemini_file_keep_the_size(journal, tmp_path, other):
    native = Native("gemini", tmp_path / "session.jsonl")
    native.answer(10_000, 0, 10, name="oldest")
    native.answer(1_000, 50_000, 10, name="newest")
    native.add(other)
    assert record(native).tokens == 51_010


def test_a_removal_before_the_first_answer_hides_no_answer(journal, tmp_path):
    native = Native("gemini", tmp_path / "session.jsonl")
    native.add({"$rewindTo": "prompt"})
    native.answer(10_000, 0, 10)
    assert record(native).tokens == 10_010


def test_the_same_step_after_an_undo_counts_again(journal, tmp_path):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    step = native.step
    cost = native.answer(1_000, 0, 10)
    native.step = step
    native.now += timedelta(seconds=30)
    cost += native.answer(2_000, 0, 10)
    record(native)
    assert stored(journal) == pytest.approx(cost)


def test_the_status_line_gets_the_cost_of_today(native, journal, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        hook_runner._footer, "record_budget_snapshot", lambda *_, **facts: seen.update(facts)
    )
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "50")
    cost = native.answer(20_000, 0, 500)
    event(native, "prompt")
    assert (seen["daily_usd"], seen["budget_usd"]) == (pytest.approx(cost), 50)


def test_a_checkpoint_without_output_keeps_the_size(journal, tmp_path):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    native.answer(10_000, 0, 500)
    native.answer(1_000, 50_000, 500)
    native.add_step("CHECKPOINT", output_tokens=0)
    assert record(native).tokens == 51_500


def test_a_model_with_half_of_a_surrogate_pair_hides_no_other_answer(native, journal):
    cost = native.answer(1_000, 0, 10)
    native.answer(1_000, 0, 10, model="\ud800")
    cost += native.answer(1_000, 0, 10)
    record(native)
    assert stored(journal) == pytest.approx(cost)


def test_a_file_that_begins_with_a_checkpoint_counts(journal, tmp_path):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    native.add_step("CHECKPOINT", input_tokens=20_000, output_tokens=9_000)
    native.answer(30_000, 0, 10)
    assert record(native).tokens == 30_010
    assert rows(journal, "model, input_tokens") == [("", 20_000), (MODEL, 30_000)]


def test_counts_inside_another_field_are_no_answer(journal, tmp_path):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    native.answer(30_000, 0, 10)
    native.add_step("RUN_COMMAND", result={"input_tokens": 5, "output_tokens": 5})
    assert record(native).tokens == 30_010


GOOD = {
    "gemini": {
        "id": '"broken"',
        "timestamp": '"2026-01-01T00:00:00Z"',
        "type": '"gemini"',
        "tokens": '{"input":5,"output":1}',
        "model": '"m"',
    },
    "antigravity": {
        "step_index": "99",
        "type": '"PLANNER_RESPONSE"',
        "created_at": '"2026-01-01T00:00:00Z"',
        "input_tokens": "5",
        "model": '"m"',
    },
}
ODD = [
    {"tokens": '{"input":-5}', "input_tokens": "-5"},
    {"tokens": '{"input":true}', "input_tokens": "true"},
    {"tokens": '{"output":"5"}', "output_tokens": '"5"'},
    {"tokens": '{"cached":1.5}', "cache_read_tokens": "1.5"},
    {"tokens": "[]", "input_tokens": "[]x"},
    {"timestamp": '"today"', "created_at": '"today"'},
    {"timestamp": "null", "created_at": "null"},
    {"id": "null", "created_at": '"0001-01-01T00:00:00Z"'},
    {"type": '"user"', "input_tokens": '{"a":1}'},
]


def _line(client: str, odd: dict[str, str]) -> bytes:
    fields = GOOD[client] | {
        name: value
        for name, value in odd.items()
        if name in GOOD[client]
        or (client == "antigravity" and name in ("output_tokens", "cache_read_tokens"))
    }
    return ("{" + ",".join(f'"{k}":{v}' for k, v in fields.items()) + "}\n").encode()


@pytest.mark.parametrize("odd", [{}, *ODD], ids=str)
def test_a_record_in_an_unknown_form_hides_no_answer(native, journal, odd):
    cost = native.answer(1_000, 0, 10)
    with native.path.open("ab") as handle:
        handle.write(_line(native.client, odd))
    cost += native.answer(2_000, 1_000, 20)
    assert record(native).tokens == 3_020
    broken = [row for row in rows(journal, "model") if row == ("m",)]
    assert len(broken) == (0 if odd else 1)  # Without a fault, the record counts.
    if odd:
        assert stored(journal) == pytest.approx(cost)


@pytest.mark.parametrize("minutes, cached", [(1, 21_000), (59, 21_000), (61, 0)])
def test_the_next_request_reads_what_the_cache_still_holds(native, minutes, cached):
    native.now -= timedelta(minutes=minutes)
    native.answer(1_000, 20_000, 500)
    tokens, cost = usage.estimate_next(record(native), str(native.path), "x" * 400)
    assert tokens == 21_600
    assert cost == pytest.approx(price(21_600, cached, 0))


# ── The hooks ────────────────────────────────────────────────


def test_a_budget_counts_what_the_session_used(native, journal, monkeypatch, capsys):
    spent = native.answer(20_000, 400_000, 1_000)
    _, following = usage.estimate_next(record(native), str(native.path), "go")
    for budget, result in (
        (spent * 0.9, True),
        (spent + following * 0.9, True),
        (spent + following * 1.1, False),
    ):
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(budget))
        assert refused(event(native, "prompt")) is result
    message = f"tokenpak: ~421,000 tokens  est ${following:.4f}  budget"
    assert capsys.readouterr().err.splitlines()[-1].startswith(message)


def test_a_budget_of_antigravity_counts_before_each_request(tmp_path, journal, monkeypatch):
    native = Native("antigravity", tmp_path / "transcript.jsonl")
    cost = native.answer(100_000, 0, 100)
    assert event(native, "request") == {}
    assert not journal.exists()  # Without a budget, the end of the turn is enough.
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    results = []
    while cost < 1.2:
        results.append((cost < 1, not refused(event(native, "request"))))
        cost += native.answer(100_000, 0, 100)
    assert len(results) > 3
    assert all(below == allowed for below, allowed in results)


def test_a_long_session_with_a_warm_cache_is_not_refused(native, monkeypatch):
    native.add({"type": "user", "content": "x" * 10_000_000})
    native.answer(100, 150_000, 100)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "0.5")
    assert event(native, "prompt") == {}


def test_each_turn_has_its_cost_and_its_line_in_the_journal(native, journal):
    cost = 0.0
    for turn in range(3):
        cost += native.answer(1_000, 0, 10)
        stamp = {"timestamp": native.stamp()}
        assert event(native, "end", **stamp) == {}
        assert event(native, "end", **stamp) == {}  # The same event, delivered twice.
        assert stored(journal) == pytest.approx(cost)
        native.now += timedelta(seconds=7)
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "journal.db") as conn:
        lines = conn.execute("SELECT metadata_json FROM entries").fetchall()
    facts = [json.loads(line) for (line,) in lines]
    assert len({line["ended_at"] for line in facts}) == len(facts) == 3
    assert {line["model"] for line in facts} == {MODEL}


def test_a_prompt_has_the_model_of_the_session_in_the_journal(native, journal):
    native.answer(1_000, 0, 10)
    event(native, "prompt")
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "journal.db") as conn:
        ((facts,),) = conn.execute("SELECT metadata_json FROM entries").fetchall()
    assert json.loads(facts)["model"] == MODEL


def test_a_session_whose_file_comes_later_gives_no_warning(native, monkeypatch, capsys):
    native.path.unlink()
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5")
    assert event(native, "prompt") == {}
    assert capsys.readouterr().err == ""


def test_a_session_without_a_file_has_its_line_too(journal):
    for client, name, payload in (
        ("gemini", "AfterAgent", {"session_id": "s", "timestamp": "2026-12-19T10:00:00Z"}),
        ("antigravity", "Stop", {"conversationId": "c", "transcriptPath": "missing"}),
    ):
        assert hook_runner.dispatch(client, name, payload) == {}
    assert _sqlite.flush_pre_send_events(journal) == 2


def test_the_budget_holds_when_the_count_fails(native, journal, monkeypatch, capsys):
    cost = native.answer(100_000, 0, 10)
    record(native)

    def fail(*_args, **_options):
        raise PermissionError

    monkeypatch.setattr(_session_file, "open_file", fail)
    native.answer(1_000, 0, 10)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(cost / 2))
    assert refused(event(native, "prompt"))
    assert f"deferred {native.client}_usage for budget.db" in capsys.readouterr().err
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "50")
    answer = event(native, "prompt")
    problem = "tokenpak: the cost of this session could not be read (PermissionError), so more"
    shown = (
        answer.get("systemMessage", "") if native.client == "gemini" else capsys.readouterr().err
    )
    assert problem in shown
    assert not refused(answer)


def test_the_size_of_the_file_refuses_nothing_when_the_count_fails(native, journal, monkeypatch):
    native.answer(1_000, 0, 10)
    with native.path.open("a", encoding="utf-8") as handle:
        handle.write("x" * 5_000_000)

    def fail(*_args, **_options):
        raise PermissionError

    monkeypatch.setattr(_session_file, "open_file", fail)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "0.01")
    assert not refused(event(native, "prompt"))


def test_a_warning_and_a_hint_come_together(journal, monkeypatch):
    (journal / "capsules").mkdir(parents=True)
    (journal / "capsules" / "day.md").write_text("x", encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "five")
    answer = hook_runner.dispatch(
        "gemini", "BeforeAgent", {"session_id": SESSION, "prompt": "what have we decided"}
    )
    assert set(answer) == {"systemMessage", "hookSpecificOutput"}


def test_a_locked_store_does_not_hold_the_prompt(native, journal, monkeypatch):
    native.answer(1_000, 0, 10)
    record(native)
    native.answer(1_000, 0, 10)
    monkeypatch.setenv("TOKENPAK_COMPANION_SQLITE_BUSY_MS", "0")
    with sqlite3.connect(journal / "budget.db") as other:
        other.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert not refused(event(native, "prompt"))
        assert time.monotonic() - started < 0.8


def test_the_first_prompt_has_the_price_of_the_model_in_the_event(native, journal):
    native.path.unlink()
    event(
        native,
        "prompt",
        prompt="x" * 40_000,
        lastUserInput="x" * 40_000,
        model=MODEL,
        modelName=MODEL,
    )
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "budget.db") as conn:
        ((model, cost),) = conn.execute("SELECT model, estimated_cost FROM companion_costs")
    assert (model, cost) == (MODEL, pytest.approx(price(10_000, 0, 0)))
