# SPDX-License-Identifier: Apache-2.0
"""Cost and budget of a Claude Code session from the token counts in its own files."""

from __future__ import annotations

import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak import models
from tokenpak.companion import _session_file, _sqlite, launcher, windows_claude
from tokenpak.companion.budget import answers, gate
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.hooks import pre_send, usage

SESSION = "0b0e6a52-6a3d-4a55-9d5b-1f2c3d4e5f60"
MODEL = "claude-opus-5-5"
REPOSITORY = Path(__file__).parents[2]


@pytest.fixture(autouse=True)
def journal(tmp_path, monkeypatch):
    directory = tmp_path / "journal"
    for name in list(os.environ):
        if name.startswith("TOKENPAK_COMPANION_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("TOKENPAK_COMPANION_JOURNAL_DIR", str(directory))
    monkeypatch.setenv("TOKENPAK_COMPANION_SESSION_DIR", str(tmp_path / "launch"))
    monkeypatch.setenv("TOKENPAK_COMPANION_ASYNC_FLUSH", "0")
    return directory


class Native:
    """Writes a session file with the records and fields that Claude Code writes."""

    number = 0

    def __init__(self, path: Path, **fields) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self.now = datetime.now(timezone.utc)
        self.fields = {"sessionId": SESSION, "isSidechain": False, "version": "2.1.0", **fields}
        self.add({"type": "mode", "mode": "normal"})

    def add(self, record: dict) -> None:
        Native.number += 1
        stamp = self.now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        record = {"uuid": f"uuid-{Native.number}", "timestamp": stamp, **self.fields, **record}
        with self.path.open("ab") as handle:
            handle.write(json.dumps(record, separators=(",", ":")).encode() + b"\n")

    def answer(
        self,
        fresh: int,
        cached: int,
        output: int,
        short: int = 0,
        long: int = 0,
        *,
        model: str = MODEL,
        blocks: int = 2,
        name: str = "",
    ) -> float:
        """Add one answer, with a record for each block; return its cost."""
        Native.number += 1
        counts = {
            "input_tokens": fresh,
            "cache_creation_input_tokens": short + long,
            "cache_read_input_tokens": cached,
            "output_tokens": output,
            "cache_creation": {
                "ephemeral_5m_input_tokens": short,
                "ephemeral_1h_input_tokens": long,
            },
        }
        name = name or f"msg_{Native.number}"
        for _ in range(blocks):
            message = {"id": name, "role": "assistant", "model": model, "usage": counts}
            self.add({"type": "assistant", "requestId": f"req_{name}", "message": message})
        rates = models.get_pricing(model)
        prices = (rates.input_per_mtok, rates.cache_read_per_mtok, rates.output_per_mtok)
        written = (short * 1.25 + long * 2) * prices[0]
        return (fresh * prices[0] + cached * prices[1] + output * prices[2] + written) / 1e6

    def subagent(self, name: str) -> "Native":
        path = self.path.with_suffix("") / "subagents" / f"agent-{name}.jsonl"
        return Native(path, isSidechain=True, agentId=name)


def rows(directory: Path, columns: str = "estimated_cost") -> list:
    with closing(sqlite3.connect(directory / "budget.db")) as conn:
        return conn.execute(
            f"SELECT {columns} FROM companion_costs WHERE source = 'claude' ORDER BY date, model"
        ).fetchall()


def stored(directory: Path) -> float:
    return sum(dollars for (dollars,) in rows(directory))


def event(native: Native, name: str = "UserPromptSubmit", **fields) -> dict:
    base = {"session_id": SESSION, "transcript_path": str(native.path), "hook_event_name": name}
    return {**base, "cwd": "/work", **fields}


def run(payload: object, monkeypatch) -> int:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    return pre_send.main()


@pytest.fixture
def native(tmp_path) -> Native:
    return Native(tmp_path / f"{SESSION}.jsonl")


# ── The numbers ──────────────────────────────────────────────


def test_cost_is_the_sum_of_the_answers(native, journal):
    cost = native.answer(10, 0, 500, long=20_000)
    cost += native.answer(3, 20_000, 2_000, short=1_000)
    cost += native.answer(3, 21_000, 100, short=500, long=1_500, blocks=1)
    usage.record_usage(str(native.path), SESSION)
    ((session, model, kind, prompt, cached, output, dollars),) = rows(
        journal,
        "session_id, model, kind, input_tokens, cached_tokens, output_tokens, estimated_cost",
    )
    assert (session, model, kind) == (SESSION, MODEL, "actual")
    assert (prompt, cached, output) == (64_016, 41_000, 2_600)
    assert dollars == pytest.approx(cost)

    last = native.now.timestamp()
    native.now -= timedelta(seconds=1)
    cost += native.answer(4, 1_000, 5)
    agent = native.subagent("a")
    agent.now = native.now
    cost += agent.answer(0, 2_000, 5)
    usage.record_usage(str(native.path), "")  # The name of the file is the session too.
    columns = "session_id, input_tokens, cached_tokens, output_tokens, estimated_cost, timestamp"
    assert rows(journal, columns) == [
        (SESSION, 67_020, 44_000, 2_610, pytest.approx(cost), pytest.approx(last, abs=0.002))
    ]


def test_each_answer_counts_once(native, journal, monkeypatch):
    """Not again for another record, another read, or a copy in another file."""
    cost = native.answer(10, 0, 500, long=20_000, name="first", blocks=3)
    usage.record_usage(str(native.path), SESSION)
    native.answer(10, 0, 500, long=20_000, name="first", blocks=1)
    agent = native.subagent("a")
    cost += agent.answer(10, 0, 50, short=5_000, name="second")
    usage.record_usage(str(native.path), SESSION)
    usage.record_usage(str(native.path), SESSION)
    fork = native.subagent("b")
    fork.answer(10, 0, 50, short=5_000, name="second")
    cost += fork.answer(10, 5_000, 60)
    branch = Native(native.path.with_name("branch.jsonl"))
    branch.answer(10, 0, 500, long=20_000, name="first")
    cost += branch.answer(10, 20_000, 70)
    usage.record_usage(str(native.path), SESSION)
    usage.record_usage(str(branch.path), "branch")
    assert stored(journal) == pytest.approx(cost)
    assert len(rows(journal)) == 2  # One for each session.


def test_each_day_and_model_has_its_own_row(native, journal):
    native.now = native.now.replace(hour=12)
    first = native.answer(1_000, 0, 10)
    second = native.answer(2_000, 0, 20, model="claude-haiku-5-5")
    native.now -= timedelta(days=1)
    third = native.answer(3_000, 0, 30)
    usage.record_usage(str(native.path), SESSION)
    assert rows(journal, "model, estimated_cost") == [
        (MODEL, pytest.approx(third)),
        ("claude-haiku-5-5", pytest.approx(second)),
        (MODEL, pytest.approx(first)),
    ]


def test_a_later_read_takes_only_the_new_part(native, journal):
    cost = native.answer(1_000, 0, 10)
    usage.record_usage(str(native.path), SESSION)
    data = native.path.read_bytes()
    start = data.index(b"\n") + 1
    native.path.write_bytes(data[:start] + b"#" * (len(data) - start - 1) + b"\n")
    cost += native.answer(2_000, 0, 20)
    usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)


def test_a_read_without_a_new_answer_keeps_what_the_session_holds(native):
    native.answer(0, 0, 100, long=30_000)
    before = usage.record_usage(str(native.path), SESSION)
    native.add({"type": "user", "message": {"content": "x"}})
    assert usage.record_usage(str(native.path), SESSION) == before
    native.answer(0, 90_000, 100)
    facts = {"postTokens": 9_000}
    native.add({"type": "system", "subtype": "compact_boundary", "compactMetadata": facts})
    assert usage.record_usage(str(native.path), SESSION).tokens == 39_000


def test_a_file_that_was_written_anew_starts_again(native, journal):
    cost = native.answer(0, 0, 100, long=30_000)
    usage.record_usage(str(native.path), SESSION)
    native.path.unlink()
    again = Native(native.path)
    assert usage.record_usage(str(again.path), SESSION) is None
    cost += again.answer(0, 0, 100, long=20_000)
    assert usage.record_usage(str(again.path), SESSION).tokens == 20_100
    assert stored(journal) == pytest.approx(cost)


def test_without_a_new_answer_the_store_stays_free(native, journal):
    native.answer(1_000, 0, 10)
    usage.record_usage(str(native.path), SESSION)
    with sqlite3.connect(journal / "budget.db", isolation_level=None) as other:
        other.execute("BEGIN IMMEDIATE")
        assert usage.record_usage(str(native.path), SESSION, lock_wait_ms=0).tokens == 1_010
        native.answer(2_000, 0, 10)
        with pytest.raises(sqlite3.OperationalError):
            usage.record_usage(str(native.path), SESSION, lock_wait_ms=0)
        other.execute("ROLLBACK")
    other.close()


def test_the_limit_of_one_read_is_for_all_files_together(native, journal, monkeypatch):
    agents = [native.subagent(f"{number}/deep/x") for number in range(6)]
    cost = sum(agent.answer(1_000, 0, 10, blocks=8) for agent in agents)
    size = agents[0].path.stat().st_size
    monkeypatch.setattr(_session_file, "HOOK_READ_BYTES", size * 2)
    usage.record_usage(str(native.path), SESSION)
    assert 0 < stored(journal) < cost * 0.6
    for _ in range(4):
        usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)


def test_a_very_large_file_is_read_in_parts(native, journal, monkeypatch):
    cost = sum(native.answer(1_000, 0, 10) for _ in range(8))
    agent = native.subagent("a")
    cost += agent.answer(1_000, 0, 10)
    monkeypatch.setattr(_session_file, "HOOK_READ_BYTES", native.path.stat().st_size // 3)
    usage.record_usage(str(native.path), SESSION)
    assert 0 < stored(journal) < cost / 2
    for _ in range(4):
        usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)


def test_hooks_that_run_together_count_each_answer_once(native, journal):
    cost = 0.0
    for number in range(5):
        cost += native.answer(1_000, 2_000, 10)
        cost += native.subagent(str(number)).answer(500, 0, 10)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(
                pool.map(
                    lambda _: usage.record_usage(str(native.path), SESSION, lock_wait_ms=4_000),
                    range(4),
                )
            )
    assert stored(journal) == pytest.approx(cost)


def _odd(usage_counts: str = '{"input_tokens":5}', **fields: str) -> bytes:
    """A good record, but for the named fields."""
    good = {
        "type": '"assistant"',
        "timestamp": '"2026-01-01T00:00:00Z"',
        "requestId": '"r"',
        "message": '{"id":"m","model":"x","usage":' + usage_counts + "}",
    }
    record = {**good, **fields}
    return ("{" + ",".join(f'"{k}":{v}' for k, v in record.items()) + "}\n").encode()


BROKEN = [
    _odd()[:40] + b"\n",
    b"[]\n",
    b'"usage"\n',
    _odd("[]"),
    _odd(message='{"usage":{"input_tokens":5}}'),
    _odd(type='"user"'),
    _odd(timestamp="5"),
    *(
        _odd(timestamp=f'"{stamp}"')
        for stamp in (
            "today",
            "0001-01-01T00:00:00Z",
            "0001-01-01T00:00:00",
            "9999-12-31T00:00:00Z",
        )
    ),
    *(
        _odd(f'{{"input_tokens":{count}}}')
        for count in ("-5", "true", "1.5", '"5"', "[5]", "1e400", str(2**53))
    ),
    _odd(
        '{"input_tokens":5,"cache_creation_input_tokens":5,"cache_creation":{"ephemeral_1h_input_tokens":-5}}'
    ),
    b'{"type":"system","subtype":"compact_boundary","compactMetadata":{"postTokens":"x"}}\n',
    b'{"type":"system","subtype":"compact_boundary"}\n',
    b'{"usage":1,"deep":' + b"[" * 200_000 + b"\n",
    b'{"usage":1,"text":"' + b"x" * 5 * 1024 * 1024 + b'"}\n',
]


def test_the_odd_records_have_only_one_fault(native):
    native.path.write_bytes(_odd())
    assert usage.record_usage(str(native.path), SESSION).tokens == 5


@pytest.mark.parametrize("number", range(len(BROKEN)))
def test_a_record_in_an_unknown_form_hides_no_answer(native, journal, number):
    cost = native.answer(1_000, 0, 10)
    with native.path.open("ab") as handle:
        handle.write(BROKEN[number])
    cost += native.answer(2_000, 1_000, 20)
    conversation = usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)
    assert conversation.tokens == 3_020


def test_messages_that_claude_code_makes_itself_are_no_answers(native, journal):
    cost = native.answer(1_000, 0, 10)
    native.answer(0, 0, 0)
    conversation = usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)
    assert conversation.tokens == 1_010


def test_the_last_line_counts_when_it_is_complete(native, journal):
    native.answer(1_000, 0, 10, blocks=1)
    data = native.path.read_bytes()
    native.path.write_bytes(data[:-20])
    assert usage.record_usage(str(native.path), SESSION) is None
    native.path.write_bytes(data)
    assert usage.record_usage(str(native.path), SESSION).tokens == 1_010


def test_one_subagent_file_that_cannot_be_read_hides_no_other(native, journal):
    cost = native.answer(1_000, 0, 10)
    native.subagent("a").path.unlink()
    (native.path.with_suffix("") / "subagents" / "agent-b.jsonl").mkdir()
    cost += native.subagent("c").answer(500, 0, 10)
    usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)


def test_many_new_subagents_are_counted_in_more_than_one_hook(native, journal, monkeypatch):
    """Claude Code stops a hook that takes too long, and then nothing is stored."""
    cost = native.answer(0, 0, 10, long=1_000)
    for number in range(5):
        cost += native.subagent(f"agent-{number}").answer(0, 0, 10, long=1_000)
    clock, read = [0], answers._read

    def slow(*args):
        before = len(args[-1])
        state = read(*args)
        clock[0] += 3 * (len(args[-1]) > before)
        return state

    monkeypatch.setattr(answers, "_read", slow)
    clocks = SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    monkeypatch.setattr(answers, "time", clocks)
    seen = []
    for _ in range(3):
        usage.record_usage(str(native.path), SESSION)
        seen.append(round(stored(journal) / cost * 6))
    assert seen == [2, 4, 6]


def test_new_subagents_are_counted_also_when_old_ones_take_all_the_time(
    native, journal, monkeypatch
):
    cost = native.answer(0, 0, 10, long=1_000)
    cost += native.subagent("a").answer(0, 0, 10, long=1_000)
    usage.record_usage(str(native.path), SESSION)
    cost += native.subagent("b").answer(0, 0, 10, long=1_000)
    clock, read = [0], answers._read

    def slow(*args):
        clock[0] += 3
        return read(*args)

    monkeypatch.setattr(answers, "_read", slow)
    clocks = SimpleNamespace(monotonic=lambda: clock[0], time=time.time)
    monkeypatch.setattr(answers, "time", clocks)
    usage.record_usage(str(native.path), SESSION)
    assert stored(journal) == pytest.approx(cost)


def test_a_session_file_that_cannot_be_read_is_an_error(native, monkeypatch):
    native.answer(1_000, 0, 10)
    usage.record_usage(str(native.path), SESSION)
    native.answer(1_000, 0, 10)

    def fail(_path):
        raise PermissionError

    monkeypatch.setattr(_session_file, "open_file", fail)
    with pytest.raises(PermissionError):
        usage.record_usage(str(native.path), SESSION)


def test_old_identities_are_forgotten(native, journal):
    usage.record_usage(str(native.path), SESSION)
    with sqlite3.connect(journal / "budget.db") as conn:
        old = time.time() - (_sqlite.COUNTED_ANSWERS_DAYS + 1) * 86_400
        for name, stamp in ((b"old", old), (b"new", time.time())):
            conn.execute("INSERT INTO counted_answers VALUES (?, ?)", (name, stamp))
    other = Native(native.path.with_name("other.jsonl"))
    usage.record_usage(str(other.path), "other")
    with sqlite3.connect(journal / "budget.db") as conn:
        assert conn.execute("SELECT identity FROM counted_answers").fetchall() == [(b"new",)]


# ── The estimate for the next request ────────────────────────


@pytest.mark.parametrize(
    "written, minutes, cached, multiple",
    [
        ({"short": 1_000}, 4, 51_010, 1.25),
        ({"short": 1_000}, 6, 0, 1.25),
        ({"long": 1_000}, 59, 51_010, 2),
        ({"long": 1_000}, 61, 0, 2),
    ],
)
def test_the_next_request_reads_what_the_cache_still_holds(
    native, written, minutes, cached, multiple
):
    native.now -= timedelta(minutes=minutes)
    native.answer(10, 50_000, 990, **written)
    native.answer(1_010, 50_000, 990)  # Wrote nothing, so the lifetime stays.
    conversation = usage.record_usage(str(native.path), SESSION)
    assert conversation == usage.Conversation(MODEL, 52_000, cached, multiple)
    tokens, cost = usage.estimate_next(conversation, str(native.path), "x" * 400)
    assert tokens == 52_100
    rates = models.get_pricing(MODEL)
    expected = cached * rates.cache_read_per_mtok
    expected += (52_100 - cached) * rates.input_per_mtok * multiple
    assert cost == pytest.approx(expected / 1e6)


def test_a_subagent_does_not_change_what_the_session_holds(native):
    native.answer(10, 50_000, 990)
    native.subagent("a").answer(7, 0, 1, model="claude-haiku-5-5")
    assert usage.record_usage(str(native.path), SESSION).tokens == 51_000


@pytest.mark.parametrize("facts", [{"postTokens": 0}, {"preTokens": 30_100}])
def test_a_compaction_without_a_size_keeps_the_size(native, facts):
    native.answer(0, 0, 100, long=30_000)
    native.answer(0, 50_000, 100)
    native.add({"type": "system", "subtype": "compact_boundary", "compactMetadata": facts})
    assert usage.record_usage(str(native.path), SESSION).tokens == 50_100


def test_after_a_compaction_the_session_holds_the_summary_and_its_start(native):
    native.answer(0, 0, 100, long=30_000)
    native.answer(0, 500_000, 100)
    facts = {"trigger": "auto", "preTokens": 500_100, "postTokens": 9_000}
    native.add({"type": "system", "subtype": "compact_boundary", "compactMetadata": facts})
    conversation = usage.record_usage(str(native.path), SESSION)
    assert (conversation.tokens, conversation.cached_tokens) == (39_000, 0)


def test_a_compaction_before_the_first_answer_changes_nothing(native):
    facts = {"postTokens": 9_000}
    native.add({"type": "system", "subtype": "compact_boundary", "compactMetadata": facts})
    assert usage.record_usage(str(native.path), SESSION) is None
    native.answer(0, 0, 100, long=30_000)
    assert usage.record_usage(str(native.path), SESSION).tokens == 30_100


def test_before_the_first_answer_the_size_of_the_file_counts(native):
    size = native.path.stat().st_size
    assert usage.estimate_next(None, str(native.path), "x" * 400)[0] == size // 4 + 100
    assert usage.estimate_next(None, "", "x" * 400) == (100, pytest.approx(100 * 3 / 1e6))
    assert usage.estimate_next(None, str(native.path) + "-no", "")[0] == 0
    with native.path.open("ab") as handle:
        handle.write(b"x" * 4_000_000)
    assert usage.estimate_next(None, str(native.path), "x")[0] == 200_000


# ── The hooks ────────────────────────────────────────────────


def test_a_budget_stops_the_prompt_and_the_tool_call(native, monkeypatch, capsys):
    cost = native.answer(0, 0, 100, long=50_000)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(cost * 0.9))
    assert run(event(native, prompt="go"), monkeypatch) == 2
    output = capsys.readouterr()
    answer = json.loads(output.out)["hookSpecificOutput"]
    assert (answer["hookEventName"], answer["decision"]) == ("UserPromptSubmit", "block")
    assert output.err.startswith("tokenpak: budget exceeded ($")

    assert run(event(native, "PreToolUse", tool_name="Bash"), monkeypatch) == 2
    output = capsys.readouterr()
    answer = json.loads(output.out)["hookSpecificOutput"]
    assert (answer["hookEventName"], answer["permissionDecision"]) == ("PreToolUse", "deny")
    assert answer["permissionDecisionReason"] == output.err.strip()
    assert output.err.strip().endswith("blocking Bash")


def test_a_prompt_counts_before_it_is_sent(native, monkeypatch):
    spent = native.answer(0, 0, 0, long=100_000)
    _, following = usage.estimate_next(
        usage.record_usage(str(native.path), SESSION), str(native.path), "go"
    )
    for budget, result in ((spent + following * 0.9, 2), (spent + following * 1.1, 0)):
        monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(budget))
        assert run(event(native, prompt="go"), monkeypatch) == result
        assert run(event(native, "PreToolUse"), monkeypatch) == 0  # Not yet spent.


@pytest.mark.parametrize("spent, shown", [(0.4, ""), (0.6, "  budget 60%")])
def test_the_line_for_the_user(monkeypatch, capsys, spent, shown):
    monkeypatch.setattr(gate, "spent_today", lambda: spent)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    payload = {"session_id": SESSION, "prompt": "x" * 8}
    assert run(payload, monkeypatch) == 0
    assert capsys.readouterr().err == f"tokenpak: ~2 tokens  est $0.0000{shown}\n"
    assert run({**payload, "prompt": ""}, monkeypatch) == 0
    assert capsys.readouterr().err == ""


def test_a_tool_call_is_refused_when_the_whole_budget_is_used(monkeypatch, native):
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    for spent, code in ((0.99, 0), (1.0, 2)):
        monkeypatch.setattr(gate, "spent_today", lambda spent=spent: spent)
        assert run(event(native, "PreToolUse"), monkeypatch) == code


@pytest.mark.parametrize("session", ["", "bad'identity", None, 5])
def test_a_prompt_without_a_usable_session_has_a_line_too(journal, monkeypatch, session):
    assert run({"session_id": session, "prompt": "x"}, monkeypatch) == 0
    assert _sqlite.flush_pre_send_events(journal) == 1
    with sqlite3.connect(journal / "journal.db") as conn:
        ((name,),) = conn.execute("SELECT session_id FROM entries").fetchall()
    assert name.startswith("anon-")


def test_a_long_session_with_a_warm_cache_is_not_refused(native, monkeypatch):
    """The size of this file would cost $15 with the old rule."""
    native.add({"type": "user", "message": {"content": "x" * 20_000_000}})
    native.answer(10, 150_000, 100, short=10)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    assert run(event(native, prompt="go"), monkeypatch) == 0


def test_the_requests_of_a_turn_and_of_subagents_count_before_a_tool_call(native, monkeypatch):
    agent = native.subagent("a")
    cost = native.answer(0, 0, 10, long=1_000)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    results = []
    while cost < 1.2:
        results.append((cost < 1, run(event(native, "PreToolUse"), monkeypatch)))
        cost += agent.answer(0, 0, 10, long=20_000)
    assert len(results) > 3
    assert all(code == (0 if below else 2) for below, code in results)


@pytest.mark.parametrize("name", ["Stop", "SessionEnd"])
def test_the_end_of_a_turn_stores_its_cost(native, journal, monkeypatch, capsys, tmp_path, name):
    cost = native.answer(0, 0, 10, long=1_000)
    assert run(event(native, name), monkeypatch) == 0
    assert stored(journal) == pytest.approx(cost)
    assert capsys.readouterr() == ("", "")
    snapshots = [p for p in (tmp_path / "launch").glob("*.json")]
    assert snapshots == []  # Without a budget, the status line needs none.
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "5")
    (tmp_path / "launch").mkdir(exist_ok=True)
    assert run(event(native, name), monkeypatch) == 0
    (snapshot,) = (tmp_path / "launch").glob("*.json")
    assert json.loads(snapshot.read_text())["daily_usd"] == pytest.approx(cost, abs=1e-6)


@pytest.mark.parametrize("value", ["five", "-1", "nan", "inf", "1e999"])
def test_a_budget_that_is_no_amount_gives_a_warning(native, monkeypatch, capsys, value):
    native.answer(0, 0, 10, long=1_000)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", value)
    assert run(event(native, prompt="go"), monkeypatch) == 0
    answer = json.loads(capsys.readouterr().out)
    assert f"is not an amount, so there is no limit: '{value}'" in answer["systemMessage"]
    assert run(event(native, "PreToolUse"), monkeypatch) == 0
    assert capsys.readouterr().out == ""


def test_the_budget_holds_when_the_count_fails(native, monkeypatch, capsys):
    cost = native.answer(0, 0, 10, long=50_000)
    usage.record_usage(str(native.path), SESSION)

    def fail(*_args, **_options):
        raise RecursionError

    monkeypatch.setattr(usage, "record_usage", fail)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(cost / 2))
    assert run(event(native, prompt="go"), monkeypatch) == 2
    assert run(event(native, "PreToolUse"), monkeypatch) == 2
    capsys.readouterr()
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "50")
    assert run(event(native, prompt="go"), monkeypatch) == 0
    warning = json.loads(capsys.readouterr().out)["systemMessage"]
    assert warning.startswith("tokenpak: the cost of this session could not be read")


@pytest.mark.parametrize("stored", [True, False])
def test_the_size_of_the_file_refuses_nothing_when_the_count_fails(native, monkeypatch, stored):
    native.add({"type": "user", "message": {"content": "x" * 5_000_000}})
    cost = native.answer(0, 0, 10, long=5_000)
    if stored:
        usage.record_usage(str(native.path), SESSION)
    monkeypatch.setattr(usage, "record_usage", lambda *_, **__: 1 / 0)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", str(cost + 0.01))
    for _ in range(3):
        assert run(event(native, prompt="go"), monkeypatch) == 0


def test_the_hook_command_stops_nothing_when_the_package_is_gone(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    path = launcher._write_settings(CompanionConfig(budget_daily_usd=1), run_dir=run_dir)
    hooks = json.loads(Path(path).read_text())["hooks"]
    empty = tmp_path / "empty"
    empty.mkdir()
    environment = {**os.environ, "PYTHONPATH": str(empty)}
    for name in ("UserPromptSubmit", "PreToolUse", "Stop", "SessionEnd"):
        ((hook,),) = [group["hooks"] for group in hooks[name]]
        # Windows gets the arguments as a list.
        command = (
            [hook["command"], *hook["args"]] if os.name == "nt" else shlex.split(hook["command"])
        )
        gone = [part.replace("tokenpak.", "tokenpak_gone.") for part in command]
        assert gone != command
        result = subprocess.run(gone, input=b"{}", capture_output=True, env=environment)
        assert (result.returncode, result.stdout) == (1, b"")


@pytest.mark.parametrize("raw", [b"", b"{", b"[]", b"null", b"[" * 200_000, b'"x"', b"\xff"])
@pytest.mark.parametrize("budget", ["", "1"])
def test_a_payload_in_an_unknown_form_stops_nothing(monkeypatch, capsys, raw, budget):
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", budget)
    assert run(raw, monkeypatch) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "name", ["UserPromptSubmit", "PreToolUse", "Stop", "SessionEnd", "", "Other", None, 5]
)
def test_fields_of_a_wrong_type_stop_nothing(monkeypatch, capsys, name):
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "1")
    for value in (None, 5, ["x"], {"x": 1}, "\ud800"):
        payload = dict.fromkeys(("session_id", "transcript_path", "prompt", "tool_name"), value)
        assert run({**payload, "hook_event_name": name}, monkeypatch) == 0
        assert capsys.readouterr().out == ""


def test_an_error_in_a_hook_stops_nothing(native, monkeypatch, capsys):
    def fail(*_args, **_options):
        raise OSError("disk")

    monkeypatch.setattr(pre_send, "_queue_pre_send", fail)
    assert run(event(native, prompt="x"), monkeypatch) == 0
    assert "hook failed (OSError: disk)" in capsys.readouterr().err


def test_the_history_in_the_old_home_counts(tmp_path, monkeypatch):
    """Also after the first count in the new home, and a session in both counts once."""
    monkeypatch.delenv("TOKENPAK_COMPANION_JOURNAL_DIR")
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.delenv("TOKENPAK_HOME", raising=False)
    first, second = Native(tmp_path / "x.jsonl"), Native(tmp_path / "y.jsonl")
    cost = first.answer(0, 0, 10, long=50_000) + second.answer(0, 0, 10, long=10_000)
    cost += first.answer(0, 0, 10, long=20_000, model="claude-haiku-5-5")
    (tmp_path / ".tpk").mkdir()
    (tmp_path / ".tpk" / "config.json").write_text("{}")  # So it is the home in use.
    for native, session in ((first, SESSION), (second, "second")):
        usage.record_usage(str(native.path), session)
    (tmp_path / ".tokenpak").mkdir()
    (tmp_path / ".tpk" / "companion").rename(tmp_path / ".tokenpak" / "companion")
    assert gate.spent_today() == pytest.approx(cost)
    cost += second.answer(0, 10_000, 10)
    usage.record_usage(str(second.path), "second")
    assert (tmp_path / ".tpk" / "companion" / "budget.db").is_file()
    assert gate.spent_today() == pytest.approx(cost)
    # A home that the user chose is separate.
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "own"))
    assert gate.spent_today() == 0


def test_the_title_the_hint_and_the_warning_are_one_answer(native, monkeypatch, capsys, journal):
    (journal / "capsules").mkdir(parents=True)
    (journal / "capsules" / "x.md").write_text("x")
    monkeypatch.setenv("TOKENPAK_COMPANION_DYNAMIC_TITLE", "1")
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "x")
    prompt = "Repair the parser as decided in the previous session"
    assert run(event(native, prompt=prompt), monkeypatch) == 0
    answer = json.loads(capsys.readouterr().out)
    assert set(answer) == {"hookSpecificOutput", "systemMessage"}
    assert set(answer["hookSpecificOutput"]) == {
        "hookEventName",
        "sessionTitle",
        "additionalContext",
    }


# ── The commands in the settings ─────────────────────────────


@pytest.mark.parametrize("budget, events", [(0.0, 3), (5.0, 4)])
def test_the_launcher_adds_the_tool_hook_only_with_a_budget(tmp_path, monkeypatch, budget, events):
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    config = CompanionConfig(journal_dir=tmp_path / "journal", budget_daily_usd=budget)
    (tmp_path / "run").mkdir()
    for name in ("nt", "posix"):
        settings: dict = {}
        if name == "nt":
            windows_claude.configure_native_settings(
                settings, config, None, status_line=False, replaced_commands=set()
            )
        elif os.name == "nt":
            continue
        else:
            path = launcher._write_settings(config, run_dir=tmp_path / "run")
            settings = json.loads(Path(path).read_text())
        wanted = ["UserPromptSubmit", "Stop", "SessionEnd", "PreToolUse"][:events]
        found = [
            kind
            for kind, entries in settings["hooks"].items()
            for entry in entries
            for hook in entry["hooks"]
            if "pre_send" in json.dumps(hook)
        ]
        assert sorted(found) == sorted(wanted)


def test_the_hook_takes_no_module_from_the_project(tmp_path, native):
    native.answer(0, 0, 10, long=1_000)
    project = tmp_path / "project"
    (project / "tokenpak").mkdir(parents=True)
    for name in ("json.py", "sqlite3.py", "tokenpak/__init__.py"):
        (project / name).write_text("raise SystemExit(2)")
    result = subprocess.run(
        [sys.executable, pre_send.__file__],  # As on Python 3.10, which has no -P.
        cwd=project,
        env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        input=json.dumps(event(native, prompt="go")).encode(),
        capture_output=True,
    )
    assert (result.returncode, result.stdout) == (0, b""), result.stderr
    assert b"tokenpak: ~1,010 tokens" in result.stderr


def test_a_locked_store_does_not_hold_the_prompt(native, journal, monkeypatch):
    """The line for the journal goes to another process, which closes its pipes."""
    native.answer(0, 0, 10, long=1_000)
    journal.mkdir()
    holders = [sqlite3.connect(journal / name) for name in ("budget.db", "journal.db")]
    for holder in holders:
        holder.execute("CREATE TABLE x (y)")
        holder.execute("BEGIN EXCLUSIVE")
    environment = {**os.environ, "TOKENPAK_COMPANION_SQLITE_BUSY_MS": "100"}
    environment.pop("TOKENPAK_COMPANION_ASYNC_FLUSH")
    started = time.monotonic()
    try:
        result = subprocess.run(
            [sys.executable, pre_send.__file__],
            input=json.dumps(event(native, prompt="go")).encode(),
            capture_output=True,
            env=environment,
            timeout=20,
        )
        waited = time.monotonic() - started
        assert (result.returncode, result.stdout) == (0, b""), result.stderr
        assert waited < 4
    finally:
        for holder in holders:
            holder.rollback()
            holder.close()
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and not (journal / "journal.db.nonempty").exists():
        _sqlite.flush_pre_send_events(journal)
        time.sleep(0.1)
    with sqlite3.connect(journal / "journal.db") as conn:
        assert conn.execute("SELECT COUNT(*) FROM entries").fetchone() == (1,)
