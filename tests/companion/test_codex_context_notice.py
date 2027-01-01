# SPDX-License-Identifier: Apache-2.0
"""The text for a nearly full Codex conversation, through the hooks that Codex starts.

The session files are synthetic. Their records have the names and the order that Codex 0.180.0
writes. Each case that shows nothing starts from the conversation that shows the text, so it
cannot pass without the feature.
"""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from tests.companion.test_codex_usage import (
    MODEL,
    SESSION,
    Native,
    journal,  # noqa: F401
    run,
)
from tokenpak.companion.codex import _context_notice, hook_runner, journal_hook, usage
from tokenpak.core.atomic_config_io import locked
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.status import _footer_config, _footer_state
from tokenpak.status.binding import ENV

WINDOW = 200_000
PROVIDER = "synthetic"
OTHER = "another-session"


@pytest.fixture(autouse=True)
def launch(tmp_path, monkeypatch, journal):  # noqa: F811
    """The folder of one launch. Nothing here may use the network."""

    def refuse(*args, **kwargs):
        pytest.fail("a hook used the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    folder = tmp_path / "launch"
    folder.mkdir()
    return folder


class Talk(Native):
    """A conversation: each turn has the prompt hook, the records of Codex and the stop hook."""

    def __init__(self, path: Path, monkeypatch, capsys, session: str = SESSION, **meta) -> None:
        self.window: object = WINDOW
        self.model, self.provider = MODEL, PROVIDER
        self.session, self.number = session, 0
        self.monkeypatch, self.capsys = monkeypatch, capsys
        meta = {"model_provider": PROVIDER, "cli_version": "0.180.0", **meta}
        super().__init__(path, session, records=True, **meta)

    def known_window(self) -> dict:
        return {} if self.window is ... else {"model_context_window": self.window}

    def counts(self, last: dict, **info) -> dict:
        return super().counts(last, **{**self.known_window(), **info})

    def record(self, last: dict, **fields) -> None:
        super().record(last, **{"thread_id": self.session, "model": self.model, **fields})

    def settings(self, **fields) -> None:
        settings = {"model": self.model, "model_provider_id": self.provider, **fields}
        thread = settings.pop("thread_id", self.session)
        payload = {"type": "thread_settings_applied", "thread_id": thread}
        self.add("event_msg", {**payload, "thread_settings": settings})

    def raw(self, line: bytes) -> None:
        with self.path.open("ab") as handle:
            handle.write(line)

    def hook(self, name: str, **fields) -> str:
        payload = {
            "session_id": self.session,
            "transcript_path": str(self.path),
            "model": self.model,
            "cwd": "/work",
            "turn_id": self.current,
            **fields,
        }
        assert run(name, payload, self.monkeypatch) == 0
        out = self.capsys.readouterr().out
        if not out:
            return ""
        answer = json.loads(out)
        assert set(answer) == {"systemMessage"}  # No text for the model, and no decision.
        return answer["systemMessage"]

    def prompt(self, **fields) -> str:
        """The next prompt. Codex wrote the start of the turn before the hook runs."""
        self.number += 1
        if self.provider is not ...:
            self.settings()
        self.turn(self.number, self.model, **self.known_window())
        return self.hook("UserPromptSubmit", prompt="go on", **fields)

    def reply(self, used: int) -> None:
        cached = self.total["input_tokens"] and 1_000
        self.answer(used - 100 - cached, cached, 100)

    def end(self, **fields) -> None:
        assert self.hook("Stop", **fields) == ""
        self.complete()

    def step(self, used: int) -> str:
        """One whole turn. The answer leaves *used* tokens. The text came with its prompt."""
        shown = self.prompt()
        self.reply(used)
        self.end()
        return shown


@pytest.fixture
def talk(tmp_path, monkeypatch, capsys):
    return Talk(tmp_path / "native.jsonl", monkeypatch, capsys)


def text(used: int, window: int = WINDOW) -> str:
    return (
        "tokenpak: this conversation is nearly full. After the last answer, Codex counted "
        f"{used:,} of {window:,} tokens. Codex shortens the conversation itself when it must. "
        "You can also type /compact, or start a new one with /new. This notice stops nothing, "
        "and nothing moves to a new session without your yes."
    )


# ── When the text comes ──────────────────────────────────────


def test_each_step_comes_once_and_not_with_each_prompt(talk):
    shown = [talk.step(used) for used in (100_000, 159_999, 160_000, 170_000, 179_999, 180_000)]
    shown += [talk.step(190_000), talk.step(200_000), talk.prompt()]
    assert shown == ["", "", "", text(160_000), "", "", text(180_000), "", ""]


def test_a_jump_over_both_steps_gives_one_text(talk):
    assert [talk.step(185_000), talk.step(195_000), talk.prompt()] == ["", text(185_000), ""]


def test_the_window_is_the_one_of_codex_and_never_the_one_of_the_catalog(talk):
    talk.window = 258_400
    talk.model = "gpt-6.3-astra"
    assert get_model_max_context(talk.model) == 922_000
    talk.step(210_000)
    assert talk.prompt() == text(210_000, 258_400)
    talk.reply(1_000)
    talk.end()
    talk.model = "a-model-that-no-list-has"
    talk.step(240_000)
    assert talk.prompt() == text(240_000, 258_400)


def test_the_first_record_of_the_file_can_name_the_route(talk):
    talk.provider = ...  # No other record names it.
    talk.step(170_000)
    assert talk.prompt() == text(170_000)


def test_the_start_of_the_turn_can_come_after_the_hook(talk):
    talk.step(170_000)
    talk.number += 1
    talk.current = "turn-2"
    assert talk.hook("UserPromptSubmit", prompt="go on") == text(170_000)


def test_the_footer_and_the_text_use_the_same_numbers(talk):
    from tests.companion.test_codex_statusline_mcp import RECORDED_USAGE, recorded
    from tokenpak.companion.codex._statusline import CodexFooter

    seen = RECORDED_USAGE[2]["context"]
    talk.window = seen["context_window_size"]
    talk.step(seen["used_tokens"])
    held = usage.record_usage(str(talk.path))
    facts = CodexFooter().facts(recorded(RECORDED_USAGE[2]), environ={}, now=0.0, wanted=())
    assert (held.context["tokens"], held.context["window"]) == (
        facts.context_tokens,
        facts.context_window,
    )


# ── When it stays away ───────────────────────────────────────


def _event(name: str, **fields):
    return lambda talk: talk.add("event_msg", {"type": name, "turn_id": talk.current, **fields})


def _item(name: str):
    return lambda talk: talk.add("response_item", {"type": name, "content": "x"})


def _settings(**fields):
    return lambda talk: talk.settings(**fields)


def _estimate(talk):
    """The count that Codex makes itself after a compaction."""
    last = {**dict.fromkeys(talk.total, 0), "total_tokens": 170_001}
    talk.add("event_msg", talk.counts(last))


def _compaction(talk):
    talk.record({"input_tokens": 171_000, "output_tokens": 900, "total_tokens": 171_900})
    talk.add("compacted", {"message": "", "replacement_history": ["x" * 5_000]})
    _estimate(talk)


def _odd_compaction(talk):
    """A form that the quick check does not know, so the JSON reader sees it."""
    record = {"payload": {"message": "short"}, "type": "compacted", "timestamp": talk.stamp()}
    talk.raw(json.dumps(record).encode() + b"\n")


def _raw(line: bytes):
    return lambda talk: talk.raw(line)


def _other_window(talk):
    talk.add("event_msg", talk.counts(_last(talk), model_context_window=WINDOW + 1))


def _last(talk) -> dict:
    lines = talk.path.read_bytes().splitlines()
    counts = [json.loads(line)["payload"] for line in lines if b'"token_count"' in line]
    return counts[-1]["info"]["last_token_usage"]


def _another_turn(talk):
    """A turn of another client that did not get an answer."""
    current, talk.current = talk.current, "turn-elsewhere"
    talk.add("event_msg", {"type": "task_started", "turn_id": talk.current})
    talk.current = current


BREAKS = {
    "a compaction": _compaction,
    "a compaction in another form": _odd_compaction,
    "an estimate of Codex": _estimate,
    "the older name of a compaction": _event("context_compacted"),
    "a rollback": _event("thread_rolled_back", num_turns=1),
    "a stopped turn": _event("turn_aborted", reason="interrupted"),
    "a failed turn": _event("task_complete", error={"message": "x"}),
    "a failed turn without a reason": _event("task_complete", error={}),
    "an error": _event("error", message="x"),
    "a retry of the connection": _event("stream_error", message="x"),
    "another model in the settings": _settings(model="gpt-6.1-terra"),
    "another route": _settings(model_provider_id="elsewhere"),
    "settings without a route": _settings(model_provider_id=None),
    "settings of another thread": _settings(thread_id=OTHER),
    "settings of no thread": _settings(thread_id=None),
    "settings in an unknown form": _event("thread_settings_applied", thread_settings="new"),
    "an event without a name": _event(None),
    "an event with a name in an unknown form": _event(["turn_aborted"]),
    "an event in an unknown form": lambda talk: talk.add("event_msg", ["turn_aborted"]),
    "a record in an unknown form": _raw(b'{"kind":"turn_aborted"}\n'),
    "the first record again": lambda talk: talk.add(
        "session_meta", {"id": SESSION, "model_provider": PROVIDER}
    ),
    "an event that nobody knows": _event("conversation_replaced"),
    "a long event that nobody knows": _event("conversation_replaced", text="x" * 5_000),
    "an event with the name of a record": _event("turn_context"),
    "an event with a name in another notation": _raw(
        b'{"type":"event_msg","payload":{"type":"new\\u005fevent"}}\n'
    ),
    "an event that does not start with its name": lambda talk: talk.add(
        "event_msg", {"text": "x", "type": "conversation_replaced"}
    ),
    "a record that nobody knows": lambda talk: talk.add("retained_context", {"text": "x"}),
    "a record with the name of an event": lambda talk: talk.add("item_completed", {}),
    "a record with a name in an unknown form": lambda talk: talk.add(["turn_context"], {}),
    "an item that nobody knows": lambda talk: talk.add("response_item", {"type": "compaction"}),
    "an item without a name": lambda talk: talk.add("response_item", {"content": "x"}),
    "an item that does not start with its name": lambda talk: talk.add(
        "response_item", {"content": "x", "type": "message"}
    ),
    "a turn with another model": lambda talk: talk.add(
        "turn_context", {"turn_id": talk.current, "model": "gpt-6.1-terra"}
    ),
    "a request without its count": lambda talk: talk.record(_last(talk)),
    "a count in an unknown form": _event("token_count", info={"total_token_usage": "12"}),
    "a count in no form": _event("token_count", info=[]),
    "a count without its content": _event("token_count"),
    "the same count with another window": _other_window,
    "a turn of another client": _another_turn,
    "a line that cannot be read": _raw(b'{"type":"compac\n'),
    "a line that is too long": _raw(b'{"new":"' + b"x" * 5_000 + b'"}\n'),
}


@pytest.mark.parametrize("name", list(BREAKS))
def test_nothing_after_a_change_until_the_next_answer(talk, monkeypatch, name):
    monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 4_000)
    talk.step(170_000)
    BREAKS[name](talk)
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_an_unknown_record_does_not_hide_the_next_answer(talk):
    """The number of a later request in the same turn is good again."""
    talk.prompt()
    talk.reply(160_000)
    for name in ("an event that nobody knows", "a record that nobody knows"):
        BREAKS[name](talk)
    talk.reply(170_000)
    talk.end()
    assert talk.prompt() == text(170_000)


ITEMS = [
    "additional_tools",
    "agent_message",
    "configuration_update",
    "custom_tool_call",
    "custom_tool_call_output",
    "function_call",
    "function_call_output",
    "message",
    "reasoning",
]


@pytest.mark.parametrize(
    "harmless",
    [
        _event("token_count", info=None, rate_limits={}),
        _event("item_completed", item={"type": "AgentMessage"}),
        _event("raw_response_completed", response_id="x"),
        _settings(),
        *(_item(name) for name in ITEMS),
        lambda talk: talk.add("inter_agent_communication_metadata", {"trigger_turn": True}),
        lambda talk: talk.add("event_msg", talk.counts(_last(talk))),  # Codex repeats a count.
        lambda talk: talk.add("response_item", {"type": "message", "content": "compacted"}),
        lambda talk: talk.add("world_state", {"text": "x"}),
    ],
)
def test_other_records_keep_the_numbers(talk, harmless):
    talk.step(170_000)
    harmless(talk)
    assert talk.prompt() == text(170_000)


@pytest.mark.parametrize(
    "fields",
    [
        {"model": "gpt-6.1-terra"},  # Changed after the last answer.
        {"model": ""},
        {"model": None},
        {"turn_id": "turn-elsewhere"},
        {"turn_id": None},
        {"session_id": OTHER},  # A subagent has its own file and names the main session.
        {"session_id": None},
        {"session_id": "../escape"},
        {"agent_id": "a1"},
        {"agent_id": ""},
        {"transcript_path": None},
        {"transcript_path": "missing.jsonl"},
    ],
)
def test_nothing_when_the_hook_names_something_else(talk, launch, fields):
    talk.step(170_000)
    assert talk.prompt(**fields) == ""
    assert talk.hook("UserPromptSubmit", prompt="go on") == text(170_000)
    assert [path.name for path in launch.glob("context_notice_*.json")] == [
        f"context_notice_{SESSION}.json"
    ]


@pytest.mark.parametrize(
    "window",
    [..., None, True, 0, -1, 170_000.0, "200000", [], {}, 10**400, float("nan"), float("inf")],
    ids=str,
)
def test_nothing_without_a_usable_window(talk, window):
    talk.window = window
    talk.step(170_000)
    assert talk.prompt() == ""
    talk.window = WINDOW
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize(
    "last",
    [
        {"total_tokens": 170_500},  # Not the sum.
        {"total_tokens": 200_001, "input_tokens": 199_901},  # More than the window.
        {"input_tokens": 0, "output_tokens": 170_000},
        {"total_tokens": None},
        {"total_tokens": 1.5},
        {"input_tokens": -1},
        {"total_tokens": True},
    ],
    ids=str,
)
def test_nothing_with_numbers_that_do_not_agree(talk, last):
    talk.step(100_000)
    talk.prompt()
    counts = {"input_tokens": 169_900, "output_tokens": 100, "total_tokens": 170_000, **last}
    for name, count in counts.items():  # The record, the count and the total agree.
        talk.total[name] += count if type(count) is int else 0
    talk.record(counts)
    talk.add("event_msg", talk.counts(counts))
    talk.end()
    assert talk.prompt() == ""
    talk.reply(100_000)  # Its total can still have the answer that nobody could count.
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize(
    "fields",
    [
        {"model": "gpt-6.1-terra"},
        {"model": None},
        {"turn_id": "turn-other"},
        {"turn_id": None},
        {"thread_id": OTHER},
        {"thread_id": None},
        {"usage": {"input_tokens": 169_901, "output_tokens": 100, "total_tokens": 170_001}},
        {"usage": None},
        None,  # No usage record at all.
    ],
    ids=str,
)
def test_nothing_when_the_usage_record_does_not_agree_with_the_count(talk, fields):
    talk.prompt()
    talk.records = False
    if fields is not None:
        last = {"input_tokens": 169_900, "output_tokens": 100, "total_tokens": 170_000}
        talk.record(last, **fields)
    talk.reply(170_000)
    talk.end()
    assert talk.prompt() == ""
    talk.records = True
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize("where", ["the answer", "the session"])
@pytest.mark.parametrize("name", ["input_tokens", "output_tokens", "total_tokens"])
def test_nothing_when_a_count_is_missing(talk, name, where):
    """The reader fills in a 0, and the other counts still agree with it."""
    talk.prompt()
    last = {"input_tokens": 170_000, "output_tokens": 0, "total_tokens": 170_000}
    talk.total.update(last)
    del (last if where == "the answer" else talk.total)[name]
    talk.record(last)
    talk.add("event_msg", talk.counts(last))
    talk.end()
    assert talk.prompt() == ""


@pytest.mark.parametrize(
    "total",
    [
        {"total_tokens": 175_000},
        {"total_tokens": 0},
        {"total_tokens": ...},
        {"total_tokens": None},
        {"total_tokens": "170000"},
        {"total_tokens": True},
        {"total_tokens": -1},
        {"total_tokens": 170_000.0},
        {"total_tokens": 10**400},
        {"input_tokens": ...},
        {"output_tokens": ...},
        {"cached_input_tokens": 5},
        {"cache_write_input_tokens": 5},
        ...,
        None,
        [],
    ],
    ids=lambda total: str(total)[:40],
)
def test_the_first_total_of_a_session_must_agree_with_its_answer(talk, total):
    talk.prompt()
    talk.records = False
    last = {"input_tokens": 169_900, "output_tokens": 100, "total_tokens": 170_000}
    talk.total.update(last)
    count = talk.counts(last)
    if isinstance(total, dict):
        for name, value in total.items():
            count["info"]["total_token_usage"][name] = value
            if value is ...:
                del count["info"]["total_token_usage"][name]
    elif total is ...:
        del count["info"]["total_token_usage"]
    else:
        count["info"]["total_token_usage"] = total
    talk.record(last)
    talk.add("event_msg", count)
    talk.end()
    assert talk.prompt() == ""
    talk.records = True
    talk.reply(100_000)  # The wrong total can still hide this one.
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_nothing_when_an_answer_is_missing_in_the_file(talk):
    """The total of the session then grows by more than the last answer."""
    talk.step(100_000)
    talk.prompt()
    talk.total["input_tokens"] += 5_000
    talk.reply(170_000)
    talk.end()
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


# ── Lines that nobody can read, or not yet ───────────────────

#: Each kind of record that the notice needs.
NEEDED = [
    *(("event_msg", {"type": name}) for name in ("task_started", "task_complete", "token_count")),
    *(("event_msg", {"type": name}) for name in sorted(_context_notice.EVENTS)),
    ("turn_context", {}),
    ("token_usage_record", {}),
    ("compacted", {}),
]
IDS = [payload.get("type", kind) for kind, payload in NEEDED]


@pytest.mark.parametrize("cut", ["the start", "the middle", "all but the end of the line"])
@pytest.mark.parametrize("name", ["a stopped turn", "a failed turn", "a compaction", "a text"])
def test_nothing_while_the_last_line_is_not_finished(talk, name, cut):
    """Codex can write it at the moment of the hook, before the next turn starts."""
    talk.step(170_000)
    before = talk.path.stat().st_size
    if name == "a text":
        talk.add("response_item", {"type": "message", "content": "x" * 200})
    elif name == "a compaction":
        talk.add("compacted", {"message": "x"})
    else:
        BREAKS[name](talk)
    whole = talk.path.read_bytes()
    end = {"the start": before + 1, "the middle": (before + len(whole)) // 2}
    talk.path.write_bytes(whole[: end.get(cut, len(whole) - 1)])
    asked = {"prompt": "go on", "turn_id": "turn-2"}
    assert talk.hook("UserPromptSubmit", **asked) == ""
    assert talk.hook("UserPromptSubmit", **asked) == ""
    talk.path.write_bytes(whole)
    shown = text(170_000) if name == "a text" else ""
    assert talk.hook("UserPromptSubmit", **asked) == shown


def test_a_file_is_read_whole_only_up_to_its_end(talk):
    size = talk.path.stat().st_size
    places = [usage._is_read_whole(str(talk.path), place) for place in (size - 1, size, size + 1)]
    assert places == [False, True, False]
    assert not usage._is_read_whole("missing.jsonl", 0)


@pytest.mark.parametrize("finished", [True, False])
@pytest.mark.parametrize(("kind", "payload"), NEEDED, ids=IDS)
def test_nothing_after_a_needed_line_over_the_limit(talk, monkeypatch, kind, payload, finished):
    monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 4_000)
    talk.step(170_000)
    line = talk.line(kind, {**payload, "turn_id": talk.current, "error": "x" * 9_000})
    talk.raw(line if finished else line[:-1])
    assert talk.hook("UserPromptSubmit", prompt="go on", turn_id="turn-2") == ""
    if not finished:
        talk.raw(b"\n")
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize(("kind", "payload"), NEEDED, ids=IDS)
def test_nothing_after_a_needed_line_that_is_broken(talk, kind, payload):
    talk.step(170_000)
    talk.raw(talk.line(kind, payload)[:-2] + b"\n")
    assert talk.hook("UserPromptSubmit", prompt="go on", turn_id="turn-2") == ""


def test_after_an_unknown_change_the_route_must_be_named_again(talk):
    """The line that nobody could read can be the one with another route."""
    talk.prompt()
    talk.raw(b'{"type":"event_msg","payload":{"type":"thread_settings_applied","thr\n')
    talk.reply(170_000)
    talk.end()
    assert talk.prompt() == ""  # This prompt has the settings again.
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize("line", ["broken", "long"])
@pytest.mark.parametrize("name", [*sorted(_context_notice.EVENTS), "conversation_replaced"])
def test_only_the_notice_needs_these_events(tmp_path, monkeypatch, name, line):
    """Recovery refuses a line that it cannot read. It never needed this one."""
    monkeypatch.setattr(journal_hook, "MAX_LINE_BYTES", 4_000)
    native = Native(tmp_path / "native.jsonl")
    native.turn(1)
    raw = native.line("event_msg", {"type": name, "x": "y" * (9_000 if line == "long" else 9)})
    raw = raw if line == "long" else raw[:-3] + b"\n"
    with native.path.open("ab") as handle:
        handle.write(raw)
    native.complete()
    turns, _ = journal_hook.transcript_turns(native.path, SESSION)
    assert [turn["turn_id"] for turn in turns] == ["turn-1"]
    # A hook also reads past such a line in front of the first record.
    native.path.write_bytes(raw + native.path.read_bytes().replace(raw, b""))
    turns, _, state = journal_hook.read_transcript(native.path)
    assert ([turn["turn_id"] for turn in turns], state["session"]) == (["turn-1"], SESSION)


@pytest.mark.parametrize("provider", [None, "", 7, ["x"]])
def test_nothing_without_the_name_of_the_route(tmp_path, monkeypatch, capsys, provider):
    talk = Talk(tmp_path / "native.jsonl", monkeypatch, capsys, model_provider=provider)
    talk.provider = provider
    talk.step(170_000)
    assert talk.prompt() == ""
    talk.provider = PROVIDER
    talk.settings()
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


# ── Sessions, launches and threads ───────────────────────────


def test_a_fork_starts_without_the_numbers_of_its_parent(talk, tmp_path, monkeypatch, capsys):
    talk.step(170_000)
    fork = Talk(tmp_path / "fork.jsonl", monkeypatch, capsys, OTHER, forked_from_id=SESSION)
    fork.add("session_meta", {"id": SESSION, "timestamp": talk.stamp()})
    fork.add("turn_context", {"turn_id": "turn-1", "model": MODEL})
    fork.total = dict(talk.total)
    fork.add("event_msg", fork.counts(_last(talk)))
    fork.add("event_msg", {"type": "task_complete", "turn_id": "turn-1"})
    fork.number, fork.now = 1, fork.now + timedelta(minutes=1)
    assert fork.prompt() == ""
    fork.reply(172_000)
    fork.end()
    assert fork.prompt() == text(172_000)
    # The parent goes on as before.
    assert talk.prompt() == text(170_000)


def test_the_answers_of_a_parent_in_the_same_file_do_not_count(tmp_path, monkeypatch, capsys):
    path = tmp_path / "native.jsonl"
    talk = Talk(path, monkeypatch, capsys, subagent_history_start_ordinal=1_000)
    talk.step(170_000)
    assert talk.prompt() == ""
    talk.ordinal = 1_000
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_a_new_launch_waits_for_its_own_answer(talk, tmp_path, monkeypatch):
    """It can have another profile or another route, and only its own turns say so."""
    talk.step(170_000)
    (tmp_path / "second").mkdir()
    monkeypatch.setenv(ENV, str(tmp_path / "second"))
    assert talk.hook("SessionStart", source="resume") == ""
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "", None])
@pytest.mark.parametrize("session", [SESSION, OTHER, None])
def test_a_session_start_in_the_same_launch_ends_the_old_count(talk, source, session):
    talk.step(170_000)
    talk.hook("SessionStart", source=source, session_id=session)
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)
    # The step stays noted.
    talk.hook("SessionStart", source=source, session_id=session)
    talk.reply(172_000)
    talk.end()
    assert talk.prompt() == ""


def _full(*args, **kwargs):
    raise OSError("no space")


@pytest.mark.parametrize("trouble", ["a full disk", "a lock", "a file that stays", "none"])
def test_a_session_start_ends_the_old_count_and_keeps_the_step(talk, launch, monkeypatch, trouble):
    assert [talk.step(170_000), talk.step(171_000)] == ["", text(170_000)]
    note = launch / f"context_notice_{SESSION}.json"
    with monkeypatch.context() as broken:
        if trouble == "a full disk":
            broken.setattr(_footer_config, "replace_text", _full)
        if trouble == "a file that stays":  # Windows: another program reads it.
            broken.setattr(Path, "unlink", _full)
        with locked(note, state_dir=launch) if trouble == "a lock" else closing(talk.path.open()):
            talk.hook("SessionStart", source="resume")
    held = usage.record_usage(str(talk.path))
    assert held.context["tokens"] == 171_000  # Only the launch says that it is an old one.
    assert not note.exists() or "turn" not in note.read_text(encoding="utf-8")
    assert talk.prompt() == ""
    talk.reply(172_000)
    talk.end()
    assert talk.prompt() == ""  # The step was shown.
    talk.reply(181_000)
    talk.end()
    assert talk.prompt() == text(181_000)


def test_a_session_start_ends_the_old_count_while_a_program_reads_the_note(talk, launch):
    talk.step(170_000)
    with (launch / f"context_notice_{SESSION}.json").open("rb"):
        talk.hook("SessionStart", source="resume")
    assert talk.prompt() == ""


def test_a_session_start_waits_only_once_for_all_notes(launch, monkeypatch):
    notes = [launch / f"context_notice_{number}.json" for number in range(4)]
    monkeypatch.setenv(ENV, str(launch))
    monkeypatch.setattr(Path, "unlink", _full)
    monkeypatch.setattr(os, "truncate", _full)
    with contextlib.ExitStack() as stack:
        for note in notes:
            note.write_text("{}", encoding="utf-8")
            stack.enter_context(locked(note, state_dir=launch))
        start = time.monotonic()
        _context_notice.session_started()
        assert time.monotonic() - start < 2


@pytest.mark.parametrize("error", [RuntimeError, ValueError, OSError, RecursionError, MemoryError])
def test_the_notice_never_stops_the_rest_of_a_session_start(talk, monkeypatch, capsys, error):
    def broken():
        raise error("x")

    done = []
    monkeypatch.setattr(_context_notice, "session_started", broken)
    monkeypatch.setattr(hook_runner, "write_session", lambda *args: done.append("session"))
    monkeypatch.setattr(hook_runner, "_record_lifecycle", lambda *args: done.append("record"))
    monkeypatch.setattr(hook_runner, "_last_capsule", lambda *args: "sample-capsule")
    payload = {"session_id": SESSION, "source": "resume", "model": MODEL}
    assert run("SessionStart", payload, monkeypatch) == 0
    assert done == ["session", "record"]
    assert "sample-capsule" in capsys.readouterr().out


def test_a_turn_of_another_client_does_not_count(talk, tmp_path, monkeypatch, launch):
    talk.step(100_000)
    (tmp_path / "second").mkdir()
    monkeypatch.setenv(ENV, str(tmp_path / "second"))
    talk.step(170_000)
    monkeypatch.setenv(ENV, str(launch))
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_two_threads_of_one_launch_do_not_share_their_steps(talk, tmp_path, monkeypatch, capsys):
    other = Talk(tmp_path / "other.jsonl", monkeypatch, capsys, OTHER)
    talk.step(170_000)
    other.step(50_000)
    assert other.step(165_000) == ""
    assert talk.prompt() == text(170_000)
    assert other.prompt() == text(165_000)


def test_the_stop_of_a_subagent_does_not_change_the_main_session(talk, tmp_path, monkeypatch):
    talk.step(170_000)
    child = Native(tmp_path / "child.jsonl", OTHER, model_provider=PROVIDER)
    child.turn(9)
    child.answer(190_000, 0, 10)
    talk.hook("Stop", transcript_path=str(child.path), turn_id="turn-9")
    talk.hook("Stop", turn_id="turn-9", agent_id="a1")
    assert talk.prompt() == text(170_000)


@pytest.mark.parametrize("folder", ["", " ", "missing"])
def test_nothing_without_the_folder_of_a_launch(talk, tmp_path, monkeypatch, launch, folder):
    talk.step(170_000)
    monkeypatch.setenv(ENV, folder and str(tmp_path / folder))
    assert talk.prompt() == ""
    monkeypatch.setenv(ENV, str(launch))
    assert talk.hook("UserPromptSubmit", prompt="go on") == text(170_000)


def test_after_a_compaction_the_steps_can_come_again(talk):
    assert [talk.step(170_000), talk.step(185_000)] == ["", text(170_000)]
    assert talk.prompt() == text(185_000)
    talk.reply(190_000)
    _compaction(talk)  # In the middle of a turn, and the work goes on.
    talk.reply(40_000)
    talk.end()
    shown = [talk.step(161_000), talk.step(165_000), talk.step(181_000), talk.prompt()]
    assert shown == ["", text(161_000), "", text(181_000)]


def test_the_older_name_of_a_compaction_also_lets_the_steps_come_again(talk):
    assert [talk.step(170_000), talk.step(172_000)] == ["", text(170_000)]
    BREAKS["the older name of a compaction"](talk)
    assert [talk.step(171_000), talk.prompt()] == ["", text(171_000)]


def test_nothing_when_the_next_turn_starts_with_another_window(talk):
    talk.step(170_000)
    talk.window = 190_000
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000, 190_000)


def test_a_step_back_does_not_repeat_a_step(talk):
    assert [talk.step(161_000), talk.step(162_000)] == ["", text(161_000)]
    for used in (150_000, 163_000):
        BREAKS["a rollback"](talk)
        assert talk.step(used) == ""
    assert talk.prompt() == ""


def test_the_lower_step_does_not_come_after_the_higher_one(talk):
    assert [talk.step(185_000), talk.step(186_000)] == ["", text(185_000)]
    BREAKS["a rollback"](talk)
    assert [talk.step(165_000), talk.prompt()] == ["", ""]


# ── The reader ───────────────────────────────────────────────


def test_a_file_that_was_read_in_part_says_nothing(talk, monkeypatch):
    talk.step(170_000)
    talk.add("event_msg", {"type": "item_completed", "item": "x" * 100})
    with monkeypatch.context() as limit:
        limit.setattr(journal_hook, "HOOK_READ_BYTES", 1)
        assert talk.prompt() == ""
    for _ in range(3):
        usage.record_usage(str(talk.path))
    assert talk.hook("UserPromptSubmit", prompt="go on") == text(170_000)


def _stored(folder: Path, change) -> None:
    with closing(sqlite3.connect(folder / "budget.db")) as conn, conn:
        for path, raw in conn.execute("SELECT path, state FROM transcript_progress").fetchall():
            state = json.loads(raw)
            change(state)
            conn.execute(
                "UPDATE transcript_progress SET state = ? WHERE path = ?", (json.dumps(state), path)
            )


def test_the_state_of_an_older_version_waits_for_the_next_answer(talk, journal):  # noqa: F811
    talk.step(170_000)

    def older(state):
        for name in ("provider", "compacted", "context", "record_of", "followed"):
            del state[name]

    _stored(journal, older)
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


@pytest.mark.parametrize("name", ["a stopped turn", "another route", "a compaction"])
def test_a_change_that_an_older_version_read_ends_the_old_count(talk, journal, name):  # noqa: F811
    """It moves the place in the file and leaves the rest of the state as it was."""
    talk.step(170_000)
    BREAKS[name](talk)
    size = talk.path.stat().st_size
    _stored(journal, lambda state: state.update(offset=size))
    assert talk.hook("UserPromptSubmit", prompt="go on", turn_id="turn-2") == ""
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_the_costs_stay_the_same(talk, journal, monkeypatch):  # noqa: F811
    from tests.companion.test_codex_usage import cost, rows

    talk.step(170_000)
    assert talk.prompt() == text(170_000)
    first, second = (169_900, 100, 0, 0), (171_000, 900, 0, 0)
    talk.record({"input_tokens": 171_000, "output_tokens": 900, "total_tokens": 171_900})
    talk.add("compacted", {"message": "x"})
    _estimate(talk)
    talk.end()
    assert rows(journal) == [(pytest.approx(cost(MODEL, first, second)),)]


# ── Switches, budget and failures ────────────────────────────


@pytest.mark.parametrize("value", ["0", "false", "No", "off"])
@pytest.mark.parametrize("name", ["TOKENPAK_COMPANION_SHOW_COST", "TOKENPAK_COMPANION_ENABLED"])
def test_the_settings_that_exist_switch_it_off(talk, monkeypatch, launch, name, value):
    with monkeypatch.context() as off:
        off.setenv(name, value)
        talk.step(170_000)
        assert talk.prompt() == ""
        assert not list(launch.glob("context_notice_*.json"))
        talk.reply(171_000)
    talk.end()
    with monkeypatch.context() as off:
        off.setenv(name, value)
        assert talk.hook("UserPromptSubmit", prompt="go on", turn_id="turn-3") == ""
    assert talk.prompt() == text(171_000)


def test_a_prompt_that_the_budget_refuses_does_not_use_a_step(talk, monkeypatch, capsys):
    talk.step(170_000)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "0.01")
    payload = {"session_id": SESSION, "transcript_path": str(talk.path), "model": MODEL}
    payload.update(prompt="go on", turn_id="turn-2")
    assert run("UserPromptSubmit", payload, monkeypatch) == 2
    assert "nearly full" not in capsys.readouterr().out
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "99")
    assert talk.prompt() == text(170_000)


def test_a_wrong_budget_and_the_text_are_one_answer(talk, monkeypatch):
    talk.step(170_000)
    monkeypatch.setenv("TOKENPAK_COMPANION_BUDGET", "abc")
    wrong, notice = talk.prompt().splitlines()
    assert "TOKENPAK_COMPANION_BUDGET is not an amount" in wrong
    assert notice == text(170_000)


def test_no_text_when_nobody_can_note_it(talk, monkeypatch):
    talk.step(170_000)
    real = Path.open

    def full(path, mode="r", *args, **kwargs):
        return _full() if mode == "x" else real(path, mode, *args, **kwargs)

    with monkeypatch.context() as broken:
        broken.setattr(Path, "open", full)
        assert talk.prompt() == ""
    assert talk.hook("UserPromptSubmit", prompt="go on") == text(170_000)


def test_two_prompts_at_the_same_time_show_a_step_once(talk, monkeypatch):
    talk.step(170_000)
    held = usage.record_usage(str(talk.path))
    payload = {"session_id": SESSION, "model": MODEL, "turn_id": "turn-2"}
    both, real = threading.Barrier(2), _footer_state._read_json_dict

    def together(path):
        note = real(path)
        with contextlib.suppress(threading.BrokenBarrierError):
            both.wait(timeout=0.5)  # Each has read the note, and nobody noted the step yet.
        return note

    monkeypatch.setattr(_footer_state, "_read_json_dict", together)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(_context_notice.message, payload, held) for _ in range(2)]
        shown = [job.result(timeout=20) for job in jobs]
    assert sorted(shown) == ["", text(170_000).removeprefix("tokenpak: ")]


@pytest.mark.parametrize(
    "note",
    [
        b"",
        b"{half",
        b"[]",
        b"\xff",
        b"{}",
        json.dumps({"turn": "turn-1"}).encode(),  # Of no file.
        json.dumps({"turn": "turn-1", "file": "context_notice_OTHER.json"}).encode(),
        json.dumps({"turn": ["turn-1"], "file": f"context_notice_{SESSION}.json"}).encode(),
    ],
)
def test_a_damaged_note_waits_for_the_next_turn(talk, launch, note):
    talk.step(170_000)
    (launch / f"context_notice_{SESSION}.json").write_bytes(note)
    assert talk.prompt() == ""
    talk.reply(171_000)
    talk.end()
    assert talk.prompt() == text(171_000)


def test_the_note_has_no_text_and_no_path(talk, launch):
    talk.step(170_000)
    talk.prompt()
    (note,) = launch.glob("context_notice_*.json")
    assert json.loads(note.read_text(encoding="utf-8")) == {
        "file": note.name,
        "turn": "turn-1",
    }
    (step,) = set(launch.glob("context_notice_*")) - {note}
    assert (step.name, step.read_bytes()) == (f"context_notice_{SESSION}.0.80", b"")
