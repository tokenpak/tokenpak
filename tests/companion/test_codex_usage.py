# SPDX-License-Identifier: Apache-2.0
"""Cost of a Codex session from the token counts in its own session file."""

from __future__ import annotations

import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from tokenpak import models
from tokenpak._python_spawn import python_module_command, python_spawn_prefix
from tokenpak.companion import _sqlite
from tokenpak.companion.budget import gate
from tokenpak.companion.codex import hook_runner, hooks, journal_hook, usage
from tokenpak.proxy import router

SESSION = "019f4d57-8864-7ef2-a5e3-6fb495c9fcb9"
MODEL = "gpt-6.2-sol"


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    directory = tmp_path / "journal"
    for name in list(os.environ):
        if name.startswith(("TOKENPAK_COMPANION_", "TOKENPAK_CODEX_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(directory))
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(tmp_path / "launch"))
    monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
    return directory


class Native:
    """Writes a session file with the records and fields that Codex writes."""

    def __init__(
        self, path: Path, session: str = SESSION, *, records: bool = False, **meta
    ) -> None:
        self.path = path
        self.records = records  # New versions also write a record for each request.
        # Noon of the user's day: near midnight the day in UTC is another one.
        noon = datetime.now().astimezone().replace(hour=12, minute=0, second=0, microsecond=0)
        self.now = noon.astimezone(timezone.utc)
        self.total = dict.fromkeys(
            (
                "input_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "total_tokens",
            ),
            0,
        )
        self.ordinal = 0
        self.add("session_meta", {"id": session, "timestamp": self.stamp(), **meta})

    def stamp(self) -> str:
        return self.now.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def line(self, kind: str, payload: dict) -> bytes:
        self.ordinal += 1
        record = {"timestamp": self.stamp(), "ordinal": self.ordinal, "type": kind}
        return json.dumps({**record, "payload": payload}, separators=(",", ":")).encode() + b"\n"

    def add(self, kind: str, payload: dict) -> None:
        with self.path.open("ab") as handle:
            handle.write(self.line(kind, payload))

    def turn(self, number: int, model: str = MODEL, **started) -> None:
        self.current = f"turn-{number}"
        payload = {"type": "task_started", "turn_id": self.current, **started}
        self.add("event_msg", {"started_at": int(self.now.timestamp()), **payload})
        self.add("turn_context", {"turn_id": self.current, "model": model, "cwd": "/work"})

    def complete(self) -> None:
        self.add("event_msg", {"type": "task_complete", "turn_id": self.current})

    def counts(self, last: dict, **info) -> dict:
        return {
            "type": "token_count",
            "info": {"total_token_usage": dict(self.total), "last_token_usage": last, **info},
            "rate_limits": None,
        }

    def record(self, last: dict, **fields) -> None:
        self.add("token_usage_record", {"turn_id": self.current, "usage": last, **fields})

    def answer(self, fresh: int, cached: int, output: int, write: int = 0) -> tuple:
        last = {
            "input_tokens": fresh + cached + write,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": write,
            "output_tokens": output,
            "reasoning_output_tokens": output // 2,
            "total_tokens": fresh + cached + write + output,
        }
        for name, count in last.items():
            self.total[name] += count
        self.add("response_item", {"type": "message", "role": "assistant", "content": []})
        if self.records:
            self.record(last)
        self.add("event_msg", self.counts(last))
        return last["input_tokens"], output, cached, write


def rows(directory: Path, columns: str = "estimated_cost") -> list:
    with closing(sqlite3.connect(directory / "budget.db")) as conn:
        return conn.execute(
            f"SELECT {columns} FROM companion_costs WHERE source IS NOT NULL ORDER BY date, model"
        ).fetchall()


def cost(model: str, *answers: tuple) -> float:
    return sum(models.estimate_cost(model, *answer) for answer in answers)


def run(event: str, payload: dict, monkeypatch) -> int:
    stdin = SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
    monkeypatch.setattr(sys, "stdin", stdin)
    return hook_runner.main([event])


def event(native: Native, **fields) -> dict:
    base = {"session_id": SESSION, "transcript_path": str(native.path), "model": MODEL}
    return {**base, "cwd": "/work", **fields}


# ── The numbers ──────────────────────────────────────────────


def test_the_ledger_and_the_companion_share_one_cost_function():
    assert router.estimate_cost is models.estimate_cost


def test_cost_is_the_sum_of_the_answers_that_codex_recorded(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(20_000, 0, 500, write=1_000), native.answer(1_000, 20_000, 2_000)]
    # A prompt above the size limit of the model has another price.
    answers.append(native.answer(50_000, 300_000, 100))
    native.complete()

    held = usage.record_usage(str(native.path))

    assert held == usage.SessionUsage(SESSION, 350_100, 300_000)
    ((day, session, model, kind, read, cached, output, dollars),) = rows(
        journal,
        "date, session_id, model, kind, input_tokens, cached_tokens, output_tokens, estimated_cost",
    )
    assert (session, model, kind) == (SESSION, MODEL, "actual")
    assert (read, cached, output) == (392_000, 320_000, 2_600)
    assert dollars == pytest.approx(cost(MODEL, *answers))
    assert dollars != pytest.approx(models.estimate_cost(MODEL, 392_000, 2_600, 320_000, 1_000))
    assert day == native.now.astimezone().date().isoformat()


def test_a_later_read_counts_only_the_new_answers(tmp_path, journal, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(5_000, 0, 100)]
    usage.record_usage(str(native.path))
    place = native.path.stat().st_size
    for number in range(2, 6):
        native.turn(number)
        answers.append(native.answer(100 * number, 5_000, 50))
        usage.record_usage(str(native.path))
        usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]

    # The second read starts behind the first: damage there is not seen.
    with native.path.open("r+b") as handle:
        start = len(handle.readline())
        handle.write(b"#" * (place - start - 1))
    answers.append(native.answer(7, 5_500, 9))
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_each_day_and_model_has_its_own_row(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    first = native.answer(1_000, 0, 10)
    native.turn(2, "gpt-6.1-terra")
    second = native.answer(2_000, 0, 20)
    native.now += timedelta(days=1)
    native.turn(3)
    third = native.answer(3_000, 0, 30)
    usage.record_usage(str(native.path))
    assert rows(journal, "model, estimated_cost") == [
        ("gpt-6.1-terra", pytest.approx(cost("gpt-6.1-terra", second))),
        (MODEL, pytest.approx(cost(MODEL, first))),
        (MODEL, pytest.approx(cost(MODEL, third))),
    ]
    assert len({day for (day,) in rows(journal, "date")}) == 2


def test_a_count_after_a_compaction_is_not_an_answer(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answer = native.answer(200_000, 50_000, 1_000)
    native.add("compacted", {"message": "", "replacement_history": ["x" * 5_000]})
    native.add(
        "event_msg", native.counts({**dict.fromkeys(native.total, 0), "total_tokens": 9_000})
    )
    held = usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]
    assert held == usage.SessionUsage(SESSION, 9_000, 0)


def test_the_request_that_makes_a_compaction_counts_too(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl", records=True)
    native.turn(1)
    answers = [native.answer(200_000, 50_000, 1_000)]
    # Codex keeps this request out of the totals of the session.
    native.record({"input_tokens": 251_000, "cached_input_tokens": 250_000, "output_tokens": 900})
    native.add("compacted", {"message": "short"})
    native.add(
        "event_msg", native.counts({**dict.fromkeys(native.total, 0), "total_tokens": 9_000})
    )
    answers += [(251_000, 900, 250_000, 0), native.answer(1_000, 9_000, 80)]
    held = usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]
    assert held is not None and held.context_tokens == 10_080


def test_a_record_names_its_own_model(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl", records=True)
    native.turn(1)
    native.record({"input_tokens": 1_000, "output_tokens": 10}, model="gpt-6.1-terra")
    native.record({"input_tokens": 1_000, "output_tokens": 10}, model=None)
    assert usage.record_usage(str(native.path)) == usage.SessionUsage(SESSION, 1_010, 0)
    assert rows(journal, "model") == [("gpt-6.1-terra",), (MODEL,)]


def test_a_count_that_codex_repeats_is_one_answer(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(1_000, 0, 10)]
    first = native.path.read_bytes().splitlines(keepends=True)[-1]
    for _ in range(2):
        with native.path.open("ab") as handle:
            handle.write(first)
    answers.append(native.answer(2_000, 1_000, 10))
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_a_count_of_nothing_is_not_an_answer(tmp_path, journal, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(0, 0, 0)
    usage.record_usage(str(native.path))
    # A row for this session would replace the estimate of its first prompt.
    assert rows(journal) == []


def test_a_session_that_changes_to_the_new_records_counts_each_answer_once(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(1_000, 0, 10), native.answer(2_000, 1_000, 20)]
    native.records = True
    answers += [native.answer(3_000, 3_000, 30), native.answer(4_000, 6_000, 40)]
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


@pytest.mark.parametrize("records", [True, False])
def test_the_last_count_of_an_older_file_is_not_a_new_answer(tmp_path, journal, records):
    native = Native(tmp_path / "native.jsonl", records=records)
    native.total.update(input_tokens=3_600_000, cached_input_tokens=3_000_000, output_tokens=900)
    native.turn(1)
    old = {"input_tokens": 140_000, "cached_input_tokens": 130_000, "output_tokens": 25}
    native.add("event_msg", native.counts({**old, "total_tokens": 140_025}))
    held = usage.record_usage(str(native.path))
    assert held == usage.SessionUsage(SESSION, 140_025, 130_000)
    assert rows(journal) == []
    answer = native.answer(1_000, 140_000, 50)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


def test_an_older_codex_can_continue_a_file_with_records(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl", records=True)
    native.turn(1)
    answers = [native.answer(1_000, 0, 10)]
    usage.record_usage(str(native.path))
    native.records = False  # Two requests can have the same size.
    answers += [native.answer(1_000, 0, 10), native.answer(1_000, 0, 10)]
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


@pytest.mark.parametrize(
    "meta, parent",
    [
        ({"subagent_history_start_ordinal": 6}, "the records before this one"),
        ({"history_base": {"rollout_id": "r", "end_ordinal_exclusive": 9}}, "another file"),
    ],
)
def test_the_request_of_a_parent_does_not_count_again(tmp_path, journal, meta, parent):
    native = Native(tmp_path / "native.jsonl", **meta)
    native.turn(1)
    native.answer(100_000, 0, 10)  # The parent had only this one, so total == last.
    answer = native.answer(1_000, 100_000, 10)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)], parent


def test_a_session_that_goes_on_in_a_new_file_keeps_the_cost_of_the_old_one(
    tmp_path, journal, monkeypatch
):
    old, new = Native(tmp_path / "old.jsonl"), Native(tmp_path / "new.jsonl")
    answers = []
    for native in (old, new):  # Codex does this for a revert.
        native.turn(1)
        answers.append(native.answer(100_000, 0, 10))
        usage.record_usage(str(native.path))
    usage.record_usage(str(old.path))
    assert sum(dollars for (dollars,) in rows(journal)) == pytest.approx(cost(MODEL, *answers))


def test_a_fork_does_not_count_the_answers_of_its_parent(tmp_path, journal):
    parent = "019f4d57-8864-7ef2-a5e3-000000000000"
    native = Native(tmp_path / "fork.jsonl", forked_from_id=parent)
    native.add("session_meta", {"id": parent})
    before = int(native.now.timestamp()) - 60
    native.turn(1, started_at=before)
    native.answer(90_000, 0, 5_000)
    native.turn(2)
    own = native.answer(1_000, 90_000, 70)
    held = usage.record_usage(str(native.path))
    assert rows(journal, "session_id, estimated_cost") == [
        (SESSION, pytest.approx(cost(MODEL, own)))
    ]
    assert held is not None and held.context_tokens == 91_070


def test_a_subagent_has_its_own_row_and_no_estimate_for_the_main_session(
    tmp_path, journal, monkeypatch
):
    child = "019f4d57-8864-7ef2-a5e3-111111111111"
    native = Native(tmp_path / "child.jsonl", session=child, session_id=SESSION)
    native.turn(1)
    answer = native.answer(40_000, 0, 400)
    assert run("UserPromptSubmit", event(native, prompt="go on"), monkeypatch) == 0
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "budget.db") as conn:
        stored = conn.execute("SELECT session_id, kind, estimated_cost FROM companion_costs")
        assert stored.fetchall() == [(child, "actual", pytest.approx(cost(MODEL, answer)))]


# ── A file that grows, breaks or changes ─────────────────────


@pytest.mark.parametrize("kind", ["token_count", "response_item"])
def test_a_record_that_is_not_complete_is_read_again_later(tmp_path, journal, monkeypatch, kind):
    monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 2_000)
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    first = native.answer(1_000, 0, 10)
    if kind == "token_count":
        second = native.answer(3_000, 1_000, 30)
    else:
        native.add("response_item", {"type": "message", "text": "x" * 9_000})
        second = None
    whole = native.path.read_bytes()
    for cut in (1, 300):
        native.path.write_bytes(whole[:-cut])
        usage.record_usage(str(native.path))
        assert rows(journal) == [(pytest.approx(cost(MODEL, first)),)]
    native.path.write_bytes(whole)
    second = second or native.answer(3_000, 1_000, 30)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, first, second)),)]


def test_a_file_that_was_written_anew_starts_again(tmp_path, journal):
    path = tmp_path / "native.jsonl"
    native = Native(path)
    native.turn(1)
    for _ in range(5):
        native.answer(1_000, 0, 10)
    usage.record_usage(str(path))
    path.unlink()
    native = Native(path)
    native.turn(1)
    answer = native.answer(2_000, 0, 20)
    usage.record_usage(str(path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


def _broken(native: Native) -> list[bytes]:
    half = native.line("event_msg", {"type": "token_count"})[:40] + b"\n"
    late = native.line("event_msg", {"type": "task_complete", "turn_id": native.current})
    return [
        half,  # A crash cuts a line, and Codex ends it later.
        b"[]\n",
        b"\n",
        b'{"type":"event_msg","payload":{"type":"token_count"},"deep":' + b"[" * 200_000 + b"\n",
        native.line("retained_context", {"text": "x" * 5_000}),
        native.line("session_meta", {"id": "another"}),
        late.replace(native.stamp().encode(), b"yesterday"),
        *(
            late.replace(native.stamp().encode(), odd)
            for odd in (b"0001-01-01T00:00:00Z", b"0001-01-01T00:00:00", b"9999-12-31T00:00:00Z")
        ),
    ]


@pytest.mark.parametrize("number", range(10))
def test_a_record_that_nobody_can_read_hides_no_later_answer(
    tmp_path, journal, monkeypatch, number
):
    if number != 3:  # The deep record must reach the JSON parser.
        monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 4_096)
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(1_000, 0, 10)]
    with native.path.open("ab") as handle:
        handle.write(_broken(native)[number])
    answers.append(native.answer(2_000, 1_000, 10))
    native.complete()
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]
    assert journal_hook.record(event(native, hook_event_name="Stop", turn_id="turn-1")) == 1
    # A user who recovers one file must know that it is damaged.
    if number not in (2,):
        with pytest.raises((ValueError, RecursionError)):
            journal_hook.transcript_turns(native.path, SESSION)


def test_a_lost_count_costs_only_its_own_answer(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    first = native.answer(1_000, 0, 10)
    size = native.path.stat().st_size
    native.answer(5_000, 0, 10)
    data = native.path.read_bytes()
    native.path.write_bytes(data[:size] + b"{half\n")
    last = native.answer(2_000, 1_000, 10)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, first, last)),)]


def test_another_file_with_records_of_the_same_length_starts_again(tmp_path, journal):
    path = tmp_path / "native.jsonl"
    for version, count in (("old", 1_000), ("new", 2_000)):
        path.unlink(missing_ok=True)
        native = Native(path, cli_version=version)
        native.turn(1)
        answer = native.answer(count, 0, 10)
        usage.record_usage(str(path))
        assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


@pytest.mark.parametrize("offset", [None, "9", -1, 0, 10, 10**9])
def test_a_stored_place_that_is_no_place_in_the_file_starts_again(tmp_path, offset):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000, 0, 10)
    _, answers, state = journal_hook.read_transcript(native.path)
    assert len(answers) == 1
    assert journal_hook.read_transcript(native.path, state)[1] == []
    assert journal_hook.read_transcript(native.path, {**state, "offset": offset})[1] == answers


def test_the_file_of_a_fork_is_not_the_file_of_its_parent(tmp_path):
    parent = "019f4d57-0000-7ef2-a5e3-6fb495c9fcb9"
    native = Native(tmp_path / "native.jsonl", forked_from_id=parent)
    native.add("session_meta", {"id": parent, "timestamp": native.stamp()})
    with pytest.raises(ValueError, match="does not match"):
        journal_hook.read_transcript(native.path, session_id=parent)


@pytest.mark.parametrize("same_start", [True, False])
def test_a_longer_file_in_the_place_of_the_old_one_starts_again(tmp_path, journal, same_start):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000, 0, 10)
    usage.record_usage(str(native.path))
    header = native.path.read_bytes().split(b"\n")[0] + b"\n"
    native.path.unlink()
    native = Native(native.path, cli_version="new")
    if same_start:
        native.path.write_bytes(header)
    native.add("event_msg", {"type": "agent_message", "message": "x" * 3_000})
    native.turn(1)
    answer = native.answer(2_000, 0, 20)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


def test_a_very_large_file_is_read_in_parts(tmp_path, journal, monkeypatch):
    monkeypatch.setattr(journal_hook, "HOOK_READ_BYTES", 3_000)
    native = Native(tmp_path / "native.jsonl")
    answers = []
    for number in range(1, 9):
        native.turn(number)
        answers.append(native.answer(1_000, 0, 10))
        native.complete()
    stop = event(native, hook_event_name="Stop", turn_id="turn-8")
    added = journal_hook.record(stop)
    assert 1 < added < 8  # The turns of the first part, and the one that ends now.
    usage.record_usage(str(native.path))
    assert rows(journal)[0][0] < cost(MODEL, *answers) / 2
    for _ in range(4):
        added += journal_hook.record(stop)
        usage.record_usage(str(native.path))
    assert added == 8
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_the_day_is_the_day_of_the_user(tmp_path, journal, monkeypatch):
    if hasattr(time, "tzset"):
        monkeypatch.setenv("TZ", "Pacific/Kiritimati")  # 14 hours before UTC
        time.tzset()
    try:
        native = Native(tmp_path / "native.jsonl")
        native.turn(1)
        for hour in (0, 23):
            native.now = native.now.replace(hour=hour)
            native.answer(1_000, 0, 10)
        usage.record_usage(str(native.path))
        days = {native.now.replace(hour=hour).astimezone().date().isoformat() for hour in (0, 23)}
        assert {day for (day,) in rows(journal, "date")} == days
    finally:
        monkeypatch.undo()
        if hasattr(time, "tzset"):
            time.tzset()


def _odd(count: object) -> dict:
    return {"input_tokens": count, "total_tokens": 5}


@pytest.mark.parametrize(
    "info",
    [
        None,
        [],
        {},
        {"total_token_usage": None, "last_token_usage": None},
        {"total_token_usage": {"input_tokens": 1}, "last_token_usage": "12"},
        {"total_token_usage": _odd(-1), "last_token_usage": _odd(-1)},
        {"total_token_usage": _odd(True), "last_token_usage": _odd(True)},
        {"total_token_usage": _odd(1.5), "last_token_usage": _odd(1.5)},
        {"total_token_usage": _odd(2**60), "last_token_usage": _odd(2**60)},
    ],
)
def test_counts_in_an_unknown_form_do_not_hide_the_turn(tmp_path, journal, info):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.add("event_msg", {"type": "token_count", "info": info})
    answer = native.answer(1_000, 0, 10)
    native.complete()
    assert journal_hook.record(event(native, hook_event_name="Stop", turn_id="turn-1")) == 1
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


def test_large_records_without_counts_are_not_read_as_json(tmp_path, journal, monkeypatch):
    monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 1_024)
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    for kind, payload in (
        ("compacted", {"message": "x" * 5_000}),
        ("world_state", {"files": "x" * 5_000}),
        ("event_msg", {"type": "user_message", "images": ["x" * 5_000]}),
        ("response_item", {"type": "function_call_output", "output": "x" * 5_000}),
    ):
        native.add(kind, payload)
    answer = native.answer(1_000, 0, 10)
    native.complete()
    turns, _ = journal_hook.transcript_turns(native.path, SESSION)
    assert len(turns) == 1
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, answer)),)]


def test_hooks_that_run_together_count_each_answer_once(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = []
    for _ in range(6):
        answers.append(native.answer(1_000, 2_000, 10))
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(
                    lambda _: usage.record_usage(str(native.path), lock_wait_ms=4000), range(4)
                )
            )
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_a_second_reader_drops_what_the_first_one_stored(tmp_path, journal, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(1_000, 0, 10)]
    real = usage.read_transcript

    def slow(path, state=None):
        result = real(path, state)
        monkeypatch.setattr(usage, "read_transcript", real)
        answers.append(native.answer(5_000, 1_000, 10))
        usage.record_usage(str(native.path))  # Another hook, and it sees more.
        return result

    monkeypatch.setattr(usage, "read_transcript", slow)
    usage.record_usage(str(native.path))
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_stop_stores_each_turn_once_and_tries_no_turn_again(tmp_path, journal):
    native = Native(tmp_path / "native.jsonl")
    for number in range(1, 21):
        native.turn(number)
        native.complete()
        payload = event(native, hook_event_name="Stop", turn_id=f"turn-{number}")
        assert journal_hook.record(payload) == 1
    with sqlite3.connect(journal / "journal.db") as conn:
        (count,) = conn.execute("SELECT COUNT(*) FROM entries").fetchone()
        (last_id,) = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='entries'").fetchone()
        assert (count, last_id) == (20, 20)
        assert conn.execute("SELECT total_requests, model FROM sessions").fetchone() == (20, MODEL)


# ── The hook ─────────────────────────────────────────────────


def test_the_prompt_line_has_the_true_decimals(tmp_path, journal, monkeypatch, capsys):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(100_000, 0, 0)
    assert run("UserPromptSubmit", event(native, prompt=""), monkeypatch) == 0
    captured = capsys.readouterr()
    # 100,000 tokens at 2 USD per million. The shell hook printed 0.0200.
    assert captured.err == f"tokenpak: ~100,000 tokens  est $0.2000 ({MODEL})\n"
    assert captured.out == ""
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "journal.db") as conn:
        assert conn.execute("SELECT content FROM entries").fetchall() == [
            (f"prompt submitted (~100,000 tokens, est $0.2000, model: {MODEL})",)
        ]


def test_the_estimate_uses_the_cache_price_for_the_part_in_the_cache(tmp_path):
    held = usage.SessionUsage(SESSION, 100_000, 90_000)
    tokens, dollars = usage.estimate_next(held, "", "x" * 4_000, MODEL)
    assert tokens == 101_000
    assert dollars == pytest.approx((11_000 * 2.0 + 90_000 * 0.1) / 1_000_000)


def test_before_the_first_answer_the_size_of_the_file_counts(tmp_path):
    path = tmp_path / "native.jsonl"
    path.write_bytes(b"x" * 40_000)
    assert usage.estimate_next(None, str(path), "x" * 400, MODEL)[0] == 10_100
    # A prompt over this size would have the price of a long one.
    path.write_bytes(b"x" * 8_000_000)
    assert usage.estimate_next(None, str(path), "x" * 400, MODEL)[0] == 272_000
    assert usage.estimate_next(None, str(tmp_path / "absent"), "", MODEL) == (0, 0.0)
    assert usage.estimate_next(None, "bad\0path", "", MODEL) == (0, 0.0)


@pytest.mark.parametrize(
    "name, fields",
    [("UserPromptSubmit", {"prompt": "go on"}), ("PreToolUse", {"tool_name": "Bash"})],
)
def test_the_real_cost_so_far_stops_the_next_step(tmp_path, monkeypatch, capsys, name, fields):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000_000, 0, 0)  # A long prompt: 4 USD per million.
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "9")
    assert run(name, event(native, **fields), monkeypatch) == 0
    capsys.readouterr()
    native.answer(1_500_000, 0, 0)  # The same turn goes on.
    assert run(name, event(native, **fields), monkeypatch) == 2
    captured = capsys.readouterr()
    answer = json.loads(captured.out)["hookSpecificOutput"]
    reason = answer.get("reason") or answer.get("permissionDecisionReason")
    assert "budget exceeded ($10.00 / $9.00 daily)" in reason
    assert captured.err.strip() == reason


@pytest.mark.parametrize(
    "name,fields",
    [
        ("UserPromptSubmit", {"prompt": "go on"}),
        ("PreToolUse", {"tool_name": "Bash"}),
        ("Stop", {}),
    ],
)
def test_the_footer_gets_the_cost_of_today(tmp_path, monkeypatch, name, fields):
    (tmp_path / "launch").mkdir()
    shown = tmp_path / "launch" / "footer_budget.json"
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000_000, 0, 0)
    assert run(name, event(native, **fields), monkeypatch) == 0
    assert not shown.exists()  # No budget, no file.
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "9")
    assert run(name, event(native, **fields), monkeypatch) == 0
    found = json.loads(shown.read_text(encoding="utf-8"))
    assert (found["daily_usd"], found["budget_usd"]) == (4.0, 9.0)
    # Also when the hook stops the next step.
    native.answer(1_500_000, 0, 0)
    assert run(name, event(native, **fields), monkeypatch) == (0 if name == "Stop" else 2)
    assert json.loads(shown.read_text(encoding="utf-8"))["daily_usd"] == 10.0
    # Nobody can say from this file that the prompt cache is warm.
    assert not [path for path in (tmp_path / "launch").iterdir() if "cache" in path.name]


def test_the_last_dollar_of_the_budget(tmp_path, monkeypatch):
    """A prompt counts with its estimate. A tool call needs something that is left."""
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000_000, 0, 0)  # 4 USD.
    for budget, prompt, tool in (("4", 2, 2), ("4.01", 2, 0), ("99", 0, 0)):
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", budget)
        assert run("UserPromptSubmit", event(native, prompt="x"), monkeypatch) == prompt
        assert run("PreToolUse", event(native, tool_name="Bash"), monkeypatch) == tool


@pytest.mark.parametrize("name", ["UserPromptSubmit", "PreToolUse", "Stop"])
@pytest.mark.parametrize("directory", ["", "missing", "launch\0"])
def test_a_footer_that_fails_does_not_open_the_budget(tmp_path, monkeypatch, name, directory):
    from tokenpak.status import _footer_state

    def fail(*args, **kwargs):
        raise RuntimeError("no space")

    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(2_500_000, 0, 0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "9")
    if "\0" in directory:
        monkeypatch.setattr(_footer_state, "record_budget_snapshot", fail)
    else:
        monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", directory and str(tmp_path / "gone"))
    expected = 0 if name == "Stop" else 2
    assert run(name, event(native, prompt="x", tool_name="Bash"), monkeypatch) == expected


def test_yesterday_does_not_count_for_today(tmp_path, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.now -= timedelta(days=1)
    native.turn(1)
    native.answer(9_000_000, 0, 0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    assert run("PreToolUse", event(native, tool_name="Bash"), monkeypatch) == 0


def test_a_budget_stops_the_first_prompt_of_a_new_session(tmp_path, journal, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000_000, 0, 0)
    usage.record_usage(str(native.path))
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "3")
    payload = {"session_id": "new-session", "transcript_path": None, "prompt": "hello"}
    assert run("UserPromptSubmit", payload, monkeypatch) == 2


@pytest.mark.parametrize("value", ["abc", "nan", "inf", "-1", "1,5"])
def test_a_budget_that_is_no_amount_is_named_and_gives_no_limit(
    tmp_path, monkeypatch, capsys, value
):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(9_000_000, 0, 0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", value)
    assert run("UserPromptSubmit", event(native, prompt="x"), monkeypatch) == 0
    # Codex shows this message. It shows no stderr after exit code 0.
    shown = json.loads(capsys.readouterr().out)["systemMessage"]
    assert f"TOKENPAK_COMPANION_BUDGET is not an amount, so there is no limit: '{value}'" in shown


def test_text_from_codex_never_becomes_sql(tmp_path, journal, monkeypatch):
    evil = "x'); DROP TABLE entries; --"
    native = Native(tmp_path / "native.jsonl")
    native.turn(1, evil)
    native.answer(1_000, 0, 10)
    journal_hook.record(event(native, hook_event_name="SessionStart"))
    for name in ("UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop"):
        payload = event(native, model=evil, tool_name=evil, turn_id="turn-1", prompt=evil)
        assert run(name, payload, monkeypatch) == 0
    _sqlite.flush_pre_send_events(journal)
    with sqlite3.connect(journal / "journal.db") as conn:
        contents = [row[0] for row in conn.execute("SELECT content FROM entries")]
    assert f"turn completed (model: {evil})" in contents
    assert rows(journal, "model") == [(evil,)]


@pytest.mark.parametrize("name", [*hook_runner._EVENTS, "Unknown", ""])
@pytest.mark.parametrize("raw", [b"", b"[]", b"{broken", b"\xff\xfe", b"[" * 200_000, b"{}"])
def test_input_that_is_no_event_does_not_stop_the_turn(monkeypatch, name, raw):
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    assert hook_runner.main([name]) == 0


def test_the_budget_counts_also_without_a_readable_event(tmp_path, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000_000, 0, 0)
    usage.record_usage(str(native.path))
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "3")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"{broken")))
    assert hook_runner.main(["PreToolUse"]) == 2


@pytest.mark.parametrize("name", list(hook_runner._EVENTS))
@pytest.mark.parametrize("value", ["0", "false", "No", "off"])
def test_a_companion_that_is_off_does_nothing(tmp_path, journal, monkeypatch, capsys, name, value):
    monkeypatch.setenv("TOKENPAK_COMPANION_ENABLED", value)
    native = Native(tmp_path / "native.jsonl")
    assert run(name, event(native, prompt="x"), monkeypatch) == 0
    assert capsys.readouterr() == ("", "")
    assert not journal.exists()


def test_a_locked_budget_store_delays_the_count_and_not_the_turn(
    tmp_path, journal, monkeypatch, capsys
):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    answers = [native.answer(1_000, 0, 10)]
    usage.record_usage(str(native.path))
    answers.append(native.answer(2_000, 1_000, 10))
    holder = sqlite3.connect(journal / "budget.db")
    holder.execute("BEGIN IMMEDIATE")
    monkeypatch.setenv("TOKENPAK_COMPANION_SQLITE_BUSY_MS", "50")
    started = time.monotonic()
    # The size of a long file would be over this budget.
    native.add("response_item", {"type": "message", "content": "x" * 4_000_000})
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    assert run("UserPromptSubmit", event(native, prompt="x"), monkeypatch) == 0
    assert time.monotonic() - started < 3
    assert "deferred codex_usage for budget.db" in capsys.readouterr().err
    holder.rollback()
    holder.close()
    assert run("UserPromptSubmit", event(native, prompt="x"), monkeypatch) == 0
    assert rows(journal) == [(pytest.approx(cost(MODEL, *answers)),)]


def test_without_a_new_answer_the_store_stays_free(tmp_path, journal, capsys):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000, 0, 10)
    held = usage.record_usage(str(native.path))
    holder = sqlite3.connect(journal / "budget.db")
    holder.execute("BEGIN IMMEDIATE")
    try:
        assert usage.record_usage(str(native.path), lock_wait_ms=1) == held
    finally:
        holder.rollback()
        holder.close()


@pytest.mark.parametrize(
    "raw, expected",
    [("50", 50), ("4000", 4000), ("99999", 4000), ("", 1000), ("-5", 1000), ("x", 1000)],
)
def test_the_wait_for_a_lock_has_a_limit(monkeypatch, raw, expected):
    monkeypatch.setenv("TOKENPAK_COMPANION_SQLITE_BUSY_MS", raw)
    assert gate.lock_wait_ms() == expected


@pytest.mark.parametrize("name", list(hook_runner._EVENTS))
def test_an_error_in_a_hook_does_not_stop_the_turn(monkeypatch, capsys, name):
    def fail(_payload):
        raise RuntimeError("broken")

    monkeypatch.setitem(hook_runner._EVENTS, name, fail)
    assert run(name, {}, monkeypatch) == 0
    assert capsys.readouterr().err == f"tokenpak: {name} hook failed (RuntimeError: broken)\n"


def test_the_estimate_of_the_first_prompt_counts_until_the_first_answer(
    tmp_path, journal, monkeypatch
):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    assert run("UserPromptSubmit", event(native, prompt="x" * 400_000), monkeypatch) == 0
    assert gate.spent_today() == pytest.approx(0.2, rel=0.01)
    answer = native.answer(150_000, 0, 10)
    assert run("Stop", event(native, turn_id=native.current), monkeypatch) == 0
    assert gate.spent_today() == pytest.approx(cost(MODEL, answer))


@pytest.mark.parametrize(
    "limit, size, noted",
    [("10", 60, True), ("10", 30, False), ("0", 60, False), ("x", 60, False), ("", 60, False)],
)
def test_only_a_result_over_the_limit_gets_a_note(monkeypatch, capsys, limit, size, noted):
    monkeypatch.setenv("TOKENPAK_COMPANION_RESPONSE_HARDCAP_TOKENS", limit)
    payload = {"tool_name": "Bash", "tool_response": "x" * size}
    assert run("PostToolUse", payload, monkeypatch) == 0
    output = capsys.readouterr().out
    if noted:
        assert "Bash response ~15 tokens exceeds hard cap 10" in output
    else:
        assert output == ""


@pytest.mark.parametrize("exists", [True, False])
def test_doctor_needs_the_script_of_a_hook_but_no_sqlite_program(tmp_path, monkeypatch, exists):
    from tokenpak.cli.commands import doctor

    script = tmp_path / "tokenpak" / "hook.sh"
    if exists:
        script.parent.mkdir()
        script.touch()
    command = {"type": "command", "command": f"bash {script.as_posix()}"}
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex" / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [command]}]}}), encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(doctor, "_claude_settings_path", lambda: tmp_path / "absent.json")
    monkeypatch.setattr("shutil.which", lambda *_args, **_options: None)
    ((status, message, _),) = doctor.companion_hook_integrity()
    assert status == ("pass" if exists else "warn")
    assert ("1 hook command(s)" if exists else "1 installed hook script path(s) missing") in message


def test_the_size_of_the_file_refuses_nothing_when_the_count_fails(tmp_path, monkeypatch):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.add("response_item", {"type": "message", "content": "x" * 5_000_000})
    monkeypatch.setattr(usage, "record_usage", lambda *_, **__: 1 / 0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "0.01")
    assert run("UserPromptSubmit", event(native, prompt="x"), monkeypatch) == 0


@pytest.mark.parametrize("name", ["UserPromptSubmit", "PreToolUse"])
def test_a_budget_still_holds_when_the_count_fails(tmp_path, monkeypatch, capsys, name):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(200_000, 0, 0)
    usage.record_usage(str(native.path))

    def fail(*_args, **_options):
        raise RecursionError

    monkeypatch.setattr(usage, "record_usage", fail)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "0.39")
    assert run(name, event(native, prompt="x"), monkeypatch) == 2
    capsys.readouterr()
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5")
    assert run(name, event(native, prompt="x"), monkeypatch) == 0
    output = capsys.readouterr().out
    if name == "UserPromptSubmit":  # Once for each prompt, not for each tool call.
        assert "the cost of this session could not be read" in json.loads(output)["systemMessage"]
    else:
        assert output == ""


def test_a_store_that_another_program_locks_completely_does_not_hold_a_tool(
    tmp_path, journal, monkeypatch
):
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    journal.mkdir()
    holder = sqlite3.connect(journal / "budget.db")
    holder.execute("CREATE TABLE x (y)")
    holder.execute("BEGIN EXCLUSIVE")
    monkeypatch.setenv("TOKENPAK_COMPANION_SQLITE_BUSY_MS", "50")
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    started = time.monotonic()
    try:
        assert run("PreToolUse", event(native, tool_name="Bash"), monkeypatch) == 0
        assert time.monotonic() - started < 3  # Codex stops this hook after 5 seconds.
    finally:
        holder.rollback()
        holder.close()


def test_an_old_store_gets_the_new_column_and_keeps_its_rows(tmp_path, journal):
    journal.mkdir()
    with sqlite3.connect(journal / "budget.db") as conn:
        conn.execute(
            "CREATE TABLE companion_costs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "timestamp REAL NOT NULL, date TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '', "
            "model TEXT NOT NULL DEFAULT '', input_tokens INTEGER NOT NULL DEFAULT 0, "
            "cached_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0, "
            "estimated_cost REAL NOT NULL DEFAULT 0.0)"
        )
        conn.execute(
            "INSERT INTO companion_costs (timestamp, date, session_id, model, estimated_cost) "
            "VALUES (1, '2026-01-01', 'old', 'gpt-5', 0.5)"
        )
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    native.answer(1_000, 0, 10)
    usage.record_usage(str(native.path))
    with sqlite3.connect(journal / "budget.db") as conn:
        assert conn.execute(
            "SELECT session_id, source FROM companion_costs ORDER BY id"
        ).fetchall() == [
            ("old", None),
            (SESSION, "codex:native.jsonl"),
        ]


# ── How Codex starts the hook ────────────────────────────────


@pytest.mark.parametrize(
    "executable, shown",
    [
        (r"C:\tools\python.exe", r"C:\tools\python.exe"),
        (r"C:\Program Files\py\python.exe", r"& 'C:\Program Files\py\python.exe'"),
        (r"C:\a&b\python.exe", r"& 'C:\a&b\python.exe'"),
        (r"C:\Users\O'Neil\py\python.exe", r"& 'C:\Users\O''Neil\py\python.exe'"),
        (r"C:\dir $foo\py\python.exe", r"& 'C:\dir $foo\py\python.exe'"),
    ],
)
def test_the_windows_command_names_the_module(monkeypatch, executable, shown):
    monkeypatch.setattr(hooks, "python_spawn_prefix", lambda: [executable, "-P"])
    command = hooks._hook_command("Stop", Path("unused"), windows=True)
    assert command == f"{shown} -X utf8 -P -m tokenpak.companion.codex.hook_runner Stop"


def test_the_command_elsewhere_stays_the_same_for_the_trust_of_codex():
    path = PurePosixPath("/opt/venv/lib/python3.12/site-packages/tokenpak/hooks_stop.sh")
    assert hooks._hook_command("Stop", path, windows=False) == f"bash {path}"
    path = PurePosixPath("/opt/my venv/hooks_stop.sh")
    assert hooks._hook_command("Stop", path, windows=False) == f"bash '{path}'"
    for path in ("/home/j\u00fcrgen/hooks_stop.sh", "/opt/a~b/hooks_stop.sh"):
        assert hooks._hook_command("Stop", PurePosixPath(path), windows=False) == f"bash {path}"


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A folder with files that have the names of modules of ours. They leave a trace."""
    project = tmp_path / "project"
    (project / "tokenpak").mkdir(parents=True)
    for name in ("json.py", "sqlite3.py", "runpy.py", "tokenpak/__init__.py"):
        code = f"open({str(project / 'ran')!r}, 'a').write({name!r}); raise SystemExit(2)"
        (project / name).write_text(code, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(Path(hooks.__file__).parents[3]))
    return project


def _python_versions():
    return [(3, 10)] + [(3, 11)] * (sys.version_info >= (3, 11))


@pytest.mark.parametrize("version", _python_versions())
def test_the_windows_command_takes_no_module_from_the_project(
    journal, monkeypatch, project, version
):
    prefix = python_spawn_prefix(version_info=version)
    monkeypatch.setattr(hooks, "python_spawn_prefix", lambda: prefix)
    monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "1")
    command = hooks._hook_command("UserPromptSubmit", Path("unused"), windows=True)
    prompt = json.dumps({"session_id": SESSION, "prompt": "x" * 8}).encode()
    result = subprocess.run(command, shell=True, cwd=project, input=prompt, capture_output=True)
    assert (result.returncode, result.stdout) == (0, b""), result.stderr
    assert b"tokenpak: ~2 tokens" in result.stderr
    # The hook starts another process, which writes the journal.
    deadline = time.monotonic() + 20
    while not _journal_lines(journal) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _journal_lines(journal) == 1
    assert not (project / "ran").exists()


@pytest.mark.parametrize("version", _python_versions())
def test_the_journal_worker_takes_no_module_from_the_project(
    journal, monkeypatch, project, version
):
    assert run("UserPromptSubmit", {"session_id": SESSION, "prompt": "x"}, monkeypatch) == 0
    command = python_module_command("tokenpak.companion._sqlite", version_info=version)
    command += ["--flush-pre-send", str(journal), "token"]
    result = subprocess.run(command, cwd=project, capture_output=True)
    assert (result.returncode, result.stderr) == (0, b"")
    assert _journal_lines(journal) == 1
    assert not (project / "ran").exists()


def _journal_lines(journal: Path) -> int:
    if not (journal / "journal.db").exists():
        return 0
    with sqlite3.connect(journal / "journal.db") as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'entries'").fetchall():
            return 0
        return conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]


def test_a_budget_says_when_codex_names_no_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5")
    payload = {"session_id": SESSION, "transcript_path": None, "prompt": "x"}
    assert run("UserPromptSubmit", payload, monkeypatch) == 0
    message = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "Codex named no file for this session, so more than the budget" in message
    # Codex makes the file of a new session after the first prompt.
    payload["transcript_path"] = str(tmp_path / "later.jsonl")
    assert run("UserPromptSubmit", payload, monkeypatch) == 0
    assert capsys.readouterr().out == ""


def _bash() -> str | None:
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")  # bash on PATH can be the WSL starter.
    for parent in Path(git).parents if git else ():
        if (parent / "bin" / "bash.exe").is_file():
            return str(parent / "bin" / "bash.exe")
    return None


@pytest.mark.skipif(_bash() is None, reason="needs bash")
@pytest.mark.parametrize("status, expected", [(0, 0), (1, 0), (2, 2), (127, 0)])
def test_the_shell_scripts_find_the_python_of_their_installation(tmp_path, status, expected):
    source = Path(hooks.__file__).parent
    package = tmp_path / "pre fix/lib/python3.12/site-packages/tokenpak/companion/codex"
    package.mkdir(parents=True)
    for script in source.glob("hooks_*.sh"):
        (package / script.name).write_bytes(script.read_bytes())
    (package / "hook_runner.py").write_text("")
    python = tmp_path / "pre fix/bin/python3"
    python.parent.mkdir()
    python.write_bytes(
        b'#!/bin/sh\nprintf "%s|" "$(basename "$1")" "$2"\ncat\nexit ' + str(status).encode()
    )
    python.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TOKENPAK_")}
    tool_scripts = ("hooks_pre_tool_use.sh", "hooks_post_tool_use.sh")
    for script in tool_scripts:  # Nothing to check, so no Python.
        result = subprocess.run(
            [_bash(), str(package / script)], input=b"{}", capture_output=True, env=env, timeout=30
        )
        assert (result.returncode, result.stdout) == (0, b"")
    env["TOKENPAK_COMPANION_BUDGET"] = env["TOKENPAK_COMPANION_RESPONSE_HARDCAP_TOKENS"] = "1"
    for script, name in (
        ("hooks_session_start.sh", "SessionStart"),
        ("hooks_pre_send.sh", "UserPromptSubmit"),
        ("hooks_pre_tool_use.sh", "PreToolUse"),
        ("hooks_post_tool_use.sh", "PostToolUse"),
        ("hooks_stop.sh", "Stop"),
    ):
        result = subprocess.run(
            [_bash(), str(package / script)], input=b"{}", capture_output=True, env=env, timeout=30
        )
        assert result.returncode == expected, result.stderr
        assert result.stdout == f"hook_runner.py|{name}|{{}}".encode()
    (package / "hook_runner.py").unlink()
    result = subprocess.run(
        [_bash(), str(package / "hooks_stop.sh")], input=b"{}", capture_output=True, env=env
    )
    assert result.returncode == 0
