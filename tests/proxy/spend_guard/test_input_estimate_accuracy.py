# SPDX-License-Identifier: Apache-2.0
"""The projected input of requests that the guard refused without a reason (offline)."""

from __future__ import annotations

import base64
import csv
import io
import json
import random
import re
import time
import zipfile
import zlib

import pytest

from tokenpak.proxy.spend_guard import media, orchestrator, usage_anchor
from tokenpak.proxy.spend_guard.estimator import estimate, measure
from tokenpak.proxy.spend_guard.policy import SpendGuardConfig

from .media_fixtures import image_block

MODEL = "claude-opus-5-5"
WINDOW = 1_000_000


@pytest.fixture(autouse=True)
def _no_anchors():
    usage_anchor.reset_for_testing()
    yield
    usage_anchor.reset_for_testing()


@pytest.fixture
def cfg(tmp_path):
    config = SpendGuardConfig()
    config.audit_db_path = str(tmp_path / "guard.db")
    config.rolling_caps_enabled = False
    return config


def wire(value) -> bytes:
    return json.dumps(value).encode()


def turns(count: int, chars: int = 40_000, tag: str = "main") -> list[dict]:
    roles = ("user", "assistant")
    return [
        {"role": roles[i % 2], "content": f"{tag} {i} ".ljust(chars, "x")} for i in range(count)
    ]


def request(messages, system="You are the main agent", model=MODEL) -> dict:
    return {"model": model, "max_tokens": 100, "system": system, "messages": messages}


def complete(value, total, *, at=1.0, session="s", provider="anthropic") -> None:
    usage = {"input_tokens": 5, "cache_read_input_tokens": total - 5}
    if provider != "anthropic":
        usage = {"input_tokens": total}
    usage_anchor.record_completed(
        wire(value),
        value["model"],
        session,
        usage,
        provider=provider,
        started_at=at,
    )


def run(value, cfg, session="s"):
    return orchestrator.evaluate(wire(value), value["model"], session, {}, config=cfg)


def projected(value, cfg, session="s") -> int:
    return run(value, cfg, session).decision.risk.projected_input_tokens


# ---------------------------------------------------------------------------
# Rewritten histories and several conversations in one session
# ---------------------------------------------------------------------------


def _compacted():
    return request([{"role": "user", "content": "Summary of the work so far. ".ljust(60_000, "s")}])


def _tool_results_cleared():
    history = turns(40)
    for message in history[:34]:
        message["content"] = "[Old tool result content cleared]"
    return request(history)


def _rewound():
    return request(
        [*turns(4), {"role": "assistant", "content": "a"}, {"role": "user", "content": "b"}]
    )


def _subagent():
    return request([{"role": "user", "content": "Find the config file"}], "You are a search agent")


@pytest.mark.parametrize("rewrite", [_compacted, _tool_results_cleared, _rewound, _subagent])
def test_a_request_without_the_old_history_is_not_charged_for_it(cfg, rewrite):
    """The provider counted 850,000 tokens for a request estimated at 400,000."""
    complete(request(turns(40)), 850_000)
    value = rewrite()
    plain = measure(value, MODEL)
    outcome = run(value, cfg)
    assert outcome.kind in ("forward", "forward_modified")
    tokens = outcome.decision.risk.projected_input_tokens
    # Corrected by the same factor as the earlier request, and no more.
    assert tokens == pytest.approx((plain.cached + plain.fresh) * 2.125, rel=0.01, abs=2)


def test_a_rewritten_history_that_is_still_too_large_is_refused(cfg):
    complete(request(turns(40)), 850_000)
    assert run(request(turns(60, tag="other")), cfg).kind == "hard_block"


def test_the_correction_is_limited_and_never_lowers_the_estimate(cfg):
    small = request([{"role": "user", "content": "x" * 40_000}])
    for total, factor in ((1_000, 1), (500_000, 4)):
        usage_anchor.reset_for_testing()
        complete(small, total)
        other = request([{"role": "user", "content": "y" * 40_000}])
        plain = measure(other, MODEL)
        risk = run(other, cfg).decision.risk
        known = risk.projected_input_tokens - risk.unreadable_input_tokens
        assert known == (plain.cached + plain.fresh) * factor


def test_the_projection_is_never_above_the_old_total_plus_the_request(cfg):
    complete(request(turns(10)), 400_000)
    value = request(turns(20, tag="other"))
    plain = measure(value, MODEL)
    assert projected(value, cfg) == 400_000 + plain.cached + plain.fresh


def test_a_subagent_does_not_replace_the_baseline_of_the_main_conversation(cfg):
    main = request(turns(39))
    complete(main, 700_000, at=1)
    for number in range(5):
        complete(_subagent_turn(number), 2_000 + number, at=2 + number)
    again = request([*turns(39), {"role": "assistant", "content": "done"}, _user("x" * 400)])
    assert projected(again, cfg) == 700_000 + 101
    for number in range(5):
        follow_up = _subagent_turn(number)
        follow_up["messages"] += [{"role": "assistant", "content": "done"}, _user("x" * 400)]
        assert projected(follow_up, cfg) == 2_000 + number + 101


def _user(text):
    return {"role": "user", "content": text}


def _subagent_turn(number):
    return request([_user(f"Subagent task {number}")], "You are a search agent")


def test_a_session_keeps_a_limited_number_of_conversations():
    for number in range(150):
        complete(_subagent_turn(number), 1_000, at=number)
    (anchors,) = usage_anchor._ANCHORS.values()
    assert [anchor.started_at for anchor in anchors] == list(range(22, 150))


def test_one_conversation_keeps_a_few_anchors():
    """They cover all of it, so a later branch finds a near one."""
    for count in range(1, 200):
        complete(request(turns(count, 100)), 1_000 * count, at=count)
    (anchors,) = usage_anchor._ANCHORS.values()
    kept = [anchor.input_tokens // 1_000 for anchor in anchors]
    assert len(kept) == 8 and kept[0] == 1 and kept[-2:] == [198, 199]
    assert max(b - a for a, b in zip(kept, kept[1:])) <= 64


def test_many_turns_of_a_subagent_do_not_remove_the_main_conversation(cfg):
    main = request(turns(39))
    complete(main, 700_000, at=1)
    for count in range(1, 400, 2):
        complete(request(turns(count, 100, "sub"), "You are a search agent"), 1_000, at=1 + count)
    again = request([*turns(39), {"role": "assistant", "content": "done"}, _user("x" * 400)])
    assert 700_101 <= projected(again, cfg) <= 700_101 + 303


ANSWER = {"role": "assistant", "content": "done"}


@pytest.mark.parametrize("more", [1, 2, 30])
def test_a_background_request_does_not_remove_the_count_of_a_file(cfg, more):
    """Claude Code asks for a suggested prompt behind the last answer. Each question asked again."""
    history = [{"role": "user", "content": [FILE_ID, _text("read this")]}]
    complete(request(history), 45_000, at=1)
    side = [*history, ANSWER]
    for number in range(more):
        side = [*side, _user(f"suggest {number}"), ANSWER]
        complete(request(side[:-1]), 45_100 + number, at=2 + number)
    outcome = run(request([*history, ANSWER, _user("next question")]), cfg)
    assert outcome.kind == "forward"
    # What the background request cost above its estimate stays as a small allowance.
    assert 45_000 < outcome.decision.risk.projected_input_tokens < 45_200


def test_a_rewind_uses_the_count_before_it(cfg):
    history = [{"role": "user", "content": [FILE_ID, _text("read this")]}]
    complete(request(history), 45_000, at=1)
    complete(request([*history, ANSWER, _user("x" * 400_000)]), 145_000, at=2)
    outcome = run(request([*history, ANSWER, _user("another question")]), cfg)
    assert outcome.kind == "forward"
    assert 45_000 < outcome.decision.risk.projected_input_tokens < 45_100


@pytest.mark.parametrize("files", [1, 3, 12])
@pytest.mark.parametrize("turns_of_fork", [1, 2, 7, 8, 9, 30])
def test_a_long_fork_keeps_the_count_of_the_files(cfg, files, turns_of_fork):
    """The main conversation asked about its file again after a fork of 20 requests."""
    history, at, count = [], 0, 45_000
    for number in range(files):
        history += [{"role": "user", "content": [FILE_ID, _text(f"read {number}")]}]
        at, count = at + 1, count + 1_000
        complete(request(history), count, at=at)
        history += [ANSWER]
    fork = history
    for number in range(turns_of_fork):
        fork = [*fork, _user(f"fork {number}")]
        at += 1
        complete(request(fork), count + 10 * (number + 1), at=at)
        fork = [*fork, ANSWER]
    outcome = run(request([*history, _user("next question")]), cfg)
    assert outcome.kind == "forward"
    assert count < outcome.decision.risk.projected_input_tokens < count + 500


@pytest.mark.parametrize("turn", range(8))
def test_going_back_to_a_question_behind_a_file_does_not_ask(cfg, turn):
    history = [_user("start"), ANSWER, {"role": "user", "content": [FILE_ID, _text("read")]}]
    complete(request(history[:1]), 100, at=1)
    complete(request(history), 45_000, at=2)
    for number in range(60):
        history += [ANSWER, _user(f"question {number}")]
        complete(request(history), 45_020 + 10 * number, at=3 + number)
    back = [*history[: 4 + 2 * turn], _user("another question")]
    assert run(request(back), cfg).kind == "forward"


def test_a_dense_subagent_says_nothing_about_the_main_conversation(cfg):
    """Its logs multiplied the plain text of the main conversation."""
    history = [_user("x" * 400_000)]
    complete(request(history), 100_000, at=1)
    dense = request([_user("9f" * 20_000), ANSWER, _user("a"), ANSWER, _user("b")], "Sub")
    complete(dense, 24_300, at=2)
    next_question = request([*history, ANSWER, _user("y" * 160_000)])
    assert 140_000 <= projected(next_question, cfg) < 140_100


def _docx(characters: int) -> dict:
    raw = base64.b64encode(_office(b"x" * characters)).decode()
    return {"type": "input_file", "filename": "a.docx", "file_data": raw}


def edited(cfg, first, count, rest, total, new, **fields):
    """Two counted requests; then the last question of the second one is edited."""
    complete(request([_user(first)]) | fields, count, at=1)
    complete(request([_user(first), ANSWER, *rest]) | fields, total, at=2)
    return run(request([_user(first), ANSWER, *new]) | fields, cfg)


def test_an_edited_question_costs_what_the_old_one_did(cfg):
    """Dense text passed when an accurate first part diluted the ratio."""
    sheet = "1,2;" * 331_000  # twice its estimate
    outcome = edited(
        cfg, "x" * 1_200_000, 300_000, [_user(sheet)], 962_000, [_user(sheet + " edited")]
    )
    assert outcome.kind == "block"
    assert 960_000 < outcome.decision.risk.projected_input_tokens < 970_000
    # This size was observed, so it is no allowance that an approval can lift.
    assert outcome.decision.risk.unreadable_input_tokens < 1_000


def test_an_edited_question_can_keep_only_the_dense_part(cfg):
    """The ratio of the old question was low because of the part that is gone."""
    code, sheet = _user("x" * 1_200_000), _user("1,2;" * 331_000)
    outcome = edited(cfg, "start", 100, [code, ANSWER, sheet], 962_000, [sheet])
    assert outcome.decision.risk.projected_input_tokens > 661_000


def test_a_light_edited_question_asks_nothing(cfg):
    sheet = _user("1,2;" * 331_000)
    outcome = edited(cfg, "x" * 1_200_000, 300_000, [sheet], 962_000, [_user("never mind")])
    assert outcome.kind == "forward"
    assert outcome.decision.risk.projected_input_tokens < 300_100


@pytest.mark.parametrize("turns_back", [1, 12, 40])
def test_stored_content_is_not_forgotten_after_an_edit(cfg, turns_back):
    """The request shows only IDs, so nothing else says how large it is."""

    def chat(count, last):
        items = []
        for number in range(count - 1):
            items += [_user(f"question {number}"), {"type": "item_reference", "id": str(number)}]
        return {"model": "gpt-4.1", "input": [*items, _user(last)]}

    for count in range(1, 209):
        complete(chat(count, f"question {count - 1}"), 5_000 * count, at=count, provider="openai")
    risk = run(chat(208 - turns_back, "edited"), cfg).decision.risk
    assert risk.projected_input_tokens >= 5_000 * (208 - turns_back)


@pytest.mark.parametrize(
    "fields", [{"mcp_servers": [{"type": "url", "url": "https://example.com/mcp"}]}, {}]
)
def test_tokens_that_a_question_did_not_show_stay_after_an_edit(cfg, fields):
    outcome = edited(cfg, "start", 100, [_user("question")], 950_000, [_user("edited")], **fields)
    assert outcome.kind == "block"
    assert 949_990 <= outcome.decision.risk.projected_input_tokens < 950_100


def test_stored_content_is_not_forgotten_behind_a_long_question(cfg):
    """Most of the cost was shown, but the rest can come back."""

    def body(text):
        return {"model": "gpt-4.1", "input": [_user("a"), {"type": "item_reference"}, _user(text)]}

    complete({"model": "gpt-4.1", "input": [_user("a")]}, 10, at=1, provider="openai")
    complete(body("x" * 1_600_000), 1_000_000, at=2, provider="openai")
    assert projected(body("edited"), cfg) >= 600_000


def test_a_short_dense_request_says_little_about_a_long_text(cfg):
    """A background request with a few tokens must not multiply the next message."""
    history = [_user("x" * 400_000), ANSWER]
    complete(request(history[:1]), 100_000, at=1)
    complete(request([*history, _user("suggest")]), 100_040, at=2)
    risk = run(request([*history, _user("y" * 160_000)]), cfg).decision.risk
    assert 140_000 <= risk.projected_input_tokens < 140_100
    assert 0 <= risk.unreadable_input_tokens < 100


@pytest.mark.parametrize("behind", [[], [ANSWER, {"role": "user", "content": "more"}]])
@pytest.mark.parametrize("length", [10, 48_000])
def test_a_file_that_is_gone_explains_its_cost(cfg, behind, length):
    """After an edit or a fork, a conversation without the file was asked about."""
    question = {"role": "user", "content": [FILE_ID, _text("read")]}
    new = [_user("x" * length)]
    outcome = edited(cfg, "x" * 160_000, 40_000, [question, *behind], 990_000, new)
    assert outcome.kind == "forward"
    assert 0 <= outcome.decision.risk.projected_input_tokens - 40_000 - length // 4 < 100


def test_a_file_that_is_gone_leaves_room_for_the_text_behind_it(cfg):
    """The cost can come from the text, so it stays as an allowance."""
    dense = _text("1,2;" * 225_000)
    question = {"role": "user", "content": [FILE_ID, dense]}
    new = [{"role": "user", "content": [dense]}]
    outcome = edited(cfg, "start", 100, [question], 905_000, new)
    assert outcome.kind == "block"
    risk = outcome.decision.risk
    assert risk.projected_input_tokens >= 900_000
    # The cost can also come from the file, so the text does not count four times.
    assert risk.projected_input_tokens - risk.unreadable_input_tokens < 300_000


@pytest.mark.parametrize("text, asks", [("edited", True), ("", True), (None, False)])
def test_an_edited_question_can_keep_a_file_that_cost_more_than_its_allowance(cfg, text, asks):
    """Office text can take more tokens than its size divided by four."""
    raw = base64.b64encode(_office(b"x" * 160_000)).decode()
    file = {"type": "file", "file": {"filename": "a.docx", "file_data": raw}}

    def chat(*parts):
        history = [_user("x" * 280_000), ANSWER, {"role": "user", "content": list(parts)}]
        return {"model": "gpt-4o", "messages": history if parts else history[:1]}

    complete(chat(), 70_000, at=1, provider="openai")
    complete(chat(file, _text("read")), 118_000, at=2, provider="openai")
    risk = run(
        chat(*([_text("edited")] if text is None else [file, _text(text)])), cfg
    ).decision.risk
    if asks:
        assert 117_990 <= risk.projected_input_tokens < 118_100
        assert 70_000 <= risk.projected_input_tokens - risk.unreadable_input_tokens < 70_100
    else:
        assert risk.projected_input_tokens < 70_100


@pytest.mark.parametrize("before, after", [([], []), ([2_000_000], []), ([], [100_000])])
def test_a_file_that_stays_keeps_its_cost(cfg, before, after):
    """It cost more than its allowance. The allowance of another file can hide that."""

    def body(*sizes):
        files = [_docx(size) for size in sizes]
        new = [ANSWER, {"role": "user", "content": [*files, _text("read")]}] if sizes else []
        return {"model": "gpt-4.1", "input": [_user("x" * 800_000), *new]}

    complete(body(), 200_000, at=1, provider="openai")
    complete(body(1_600_000, *before), 960_000, at=2, provider="openai")
    complete(body(4), 200_020, at=3, provider="openai")
    # A small new file cannot cost as much as the one that is gone.
    assert run(body(4_000), cfg).kind == "forward"
    outcome = run(body(1_600_000, *after), cfg)
    assert outcome.kind == "block"
    own = sum(after) // 4
    assert 0 <= outcome.decision.risk.projected_input_tokens - 959_990 - own < 110


@pytest.mark.parametrize("size", [1_600_000, 4_000_000])
def test_the_text_of_a_file_can_cost_what_the_file_did(cfg, size):
    """The size of an office file includes its markup, so the text alone looks cheap."""

    def body(*parts):
        new = [ANSWER, {"role": "user", "content": list(parts)}] if parts else []
        return {"model": "gpt-4.1", "input": [_user("x" * 800_000), *new]}

    complete(body(), 200_000, at=1, provider="openai")
    complete(body(_docx(size)), 960_000, at=2, provider="openai")
    # Less text than a quarter of that cost is another text.
    less = body(_text("x" * 700_000))
    assert run(less, cfg).kind == "forward"
    assert usage_anchor.project(json.dumps(less).encode(), "gpt-4.1", "s").unreadable_tokens >= 0
    risk = run(body(_text("x" * 1_600_000)), cfg).decision.risk
    assert 959_990 <= risk.projected_input_tokens < 960_100
    assert risk.unreadable_input_tokens >= 0


def test_a_late_completion_of_an_older_turn_changes_nothing(cfg):
    complete(request(turns(21, 400)), 60_000, at=5)
    complete(request(turns(21, 400)), 10, at=1)
    complete(request(turns(11, 400)), 20_000, at=2)
    again = request([*turns(21, 400), {"role": "assistant", "content": "done"}, _user("x" * 400)])
    assert projected(again, cfg) == 60_000 + 101
    (anchors,) = usage_anchor._ANCHORS.values()
    assert [(anchor.started_at, anchor.input_tokens) for anchor in anchors] == [
        (2, 20_000),
        (5, 60_000),
    ]


def test_the_longest_known_history_is_the_baseline(cfg):
    """Also after a newer request repeated an earlier part of it."""
    complete(request(turns(21, 400)), 60_000, at=1)
    complete(request(turns(11, 400)), 20_000, at=2)
    again = request([*turns(21, 400), {"role": "assistant", "content": "done"}, _user("x" * 400)])
    assert projected(again, cfg) == 60_000 + 101


def test_new_tools_and_instructions_count_on_top_of_the_baseline(cfg):
    value = request(turns(3, 400))
    complete(value, 60_000)
    tools = [{"name": "search", "description": "d" * 40_000}]
    assert projected({**value, "tools": tools}, cfg) == 60_000 + len(json.dumps(tools)) // 4
    assert projected({**value, "system": "y" * 40_000}, cfg) == 60_000 + 10_000 - 5
    assert projected({**value, "system": ""}, cfg) == 60_000


def test_stored_provider_history_still_counts(cfg):
    """``previous_response_id`` adds history that the request does not carry."""
    model = "gpt-4.1"
    first = {"model": model, "input": [_user("x" * 4_000)]}
    complete(first, 900_000, provider="openai")
    for key in ("previous_response_id", "conversation"):
        value = {"model": model, key: "id-1", "input": [_user("y" * 400)]}
        risk = run(value, cfg).decision.risk
        assert risk.projected_input_tokens == 900_000 + measure(value, model).fresh
        assert risk.unreadable_input_tokens == 0


def test_a_request_without_history_is_no_baseline():
    """Every other history would continue an empty one."""
    complete({"model": "gpt-4.1", "input": []}, 900_000, provider="openai")
    assert not usage_anchor._ANCHORS


def test_stored_history_gives_no_correction_factor(cfg):
    model = "gpt-4.1"
    complete(
        {"model": model, "previous_response_id": "id-1", "input": [_user("x" * 400)]},
        900_000,
        provider="openai",
    )
    value = {"model": model, "input": [_user("y" * 4_000)]}
    plain = measure(value, model)
    risk = run(value, cfg).decision.risk
    # The factor is unknown, so the range up to the largest one is an allowance.
    assert risk.projected_input_tokens == 4 * (plain.cached + plain.fresh)
    assert risk.unreadable_input_tokens == 3 * (plain.cached + plain.fresh)


@pytest.mark.parametrize("count", [None, True, -1, 1.5, float("nan"), "900", [], {}, 0])
def test_usage_that_is_not_a_count_leaves_the_anchors_alone(count):
    chat = {"model": "gpt-4.1", "messages": [_user("x" * 400)]}
    for usage in ({"prompt_tokens": count}, {"input_tokens": count, "prompt_tokens": 7}):
        usage_anchor.record_completed(
            wire(chat), "gpt-4.1", "s", usage, provider="openai", started_at=1
        )
    usage_anchor.record_completed(
        wire(chat), "gpt-4.1", "s", {"completion_tokens": 3}, provider="openai", started_at=1
    )
    assert not usage_anchor._ANCHORS


# ---------------------------------------------------------------------------
# OpenAI Chat requests
# ---------------------------------------------------------------------------


def test_chat_usage_sets_an_anchor(cfg):
    chat = {"model": "gpt-4.1", "messages": [_user("x" * 400)]}
    usage = {"prompt_tokens": 5_000, "prompt_tokens_details": {"cached_tokens": 4_000}}
    usage_anchor.record_completed(
        wire(chat), "gpt-4.1", "s", usage, provider="openai", started_at=1
    )
    chat["messages"] += [{"role": "assistant", "content": "done"}, _user("x" * 400)]
    assert projected(chat, cfg) == 5_101


@pytest.mark.parametrize(
    "part",
    [
        {"tool_calls": [{"id": "1", "type": "function", "function": {"arguments": "y" * 80_000}}]},
        {"function_call": {"name": "f", "arguments": "y" * 80_000}},
        {"reasoning_content": "y" * 80_000},
        {"refusal": "y" * 80_000},
    ],
)
def test_parts_next_to_the_content_of_a_chat_message_count(part):
    message = {"role": "assistant", "content": None, **part}
    size = measure({"model": "gpt-4.1", "messages": [message]}, "gpt-4.1")
    assert 20_000 <= size.fresh < 20_050


@pytest.mark.parametrize("value", [None, "", [], {}, 0, False])
def test_empty_parts_of_a_chat_message_do_not_count(value):
    message = {"role": "assistant", "content": "x" * 400, "tool_calls": value}
    assert measure({"messages": [message]}, "gpt-4.1").fresh == 100


def test_chat_images_use_the_rules_of_the_openai_model():
    picture = image_block()["source"]["data"]
    part = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + picture}}
    for detail, tokens in (("auto", 497), ("low", 269)):
        part["image_url"]["detail"] = detail
        chat = {"messages": [{"role": "user", "content": [part]}]}
        assert measure(chat, "gpt-6-astra").fresh == tokens
        assert measure(chat, "openai/gpt-6-astra").fresh == tokens
    assert measure({"messages": [{"role": "user", "content": [image_block()]}]}, MODEL).fresh == 546


def test_chat_audio_counts_by_length_not_as_text():
    part = {"type": "input_audio", "input_audio": {"data": "A" * 4_000_000, "format": "mp3"}}
    size = measure({"messages": [{"role": "user", "content": [part]}]}, "gpt-4o")
    # 3 MB: 16 seconds of uncompressed stereo, or more than ten minutes of speech.
    assert (size.fresh, size.fresh + size.unreadable) == (156, 24_000)


@pytest.mark.parametrize(
    "audio",
    [None, {}, 7, [], {"data": 7}, {"data": None}, {"data": ""}, {"url": "https://example.com/a"}]
    + ["https://example.com/a.mp3", {"data": "https://example.com/a.mp3"}],
)
def test_audio_of_unknown_length_gets_an_allowance(audio):
    """An unknown shape counted as nothing."""
    assert media.audio_size({"input_audio": audio}) == (0, 200_000)


def test_audio_without_an_envelope_counts_by_length():
    assert sum(media.audio_size({"input_audio": "A" * 4_000_000})) == 24_000


@pytest.mark.parametrize(
    "model", ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-7", "gpt-5.10", "GPT-6-mini"]
)
def test_openai_models_newer_than_the_guide_use_its_newest_rules(model):
    picture = image_block(width=1024, height=1024, size=385_200)["source"]["data"]
    block = {"type": "input_image", "image_url": "data:image/jpeg;base64," + picture}
    assert media.image_size(block, model, anthropic=False) == (1229, 0)


def test_the_size_limit_of_the_listed_openai_models():
    picture = image_block(width=4096, height=512, size=385_200)["source"]["data"]
    block = {"type": "input_image", "image_url": "data:image/jpeg;base64," + picture}
    block["detail"] = "high"
    assert media.image_tokens(block, "gpt-6-astra", anthropic=False) == 2458
    assert media.image_tokens(block, "gpt-5.6-sol", anthropic=False) == 615


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def pdf(*objects: bytes, stream: dict[int, bytes] | None = None, extra=b"", compress=True) -> bytes:
    """A PDF with plain objects and, when given, an object stream (PDF 1.5)."""
    raw = b"%PDF-1.5\n"
    for number, item in enumerate(objects, start=1):
        raw += b"%d 0 obj\n%s\nendobj\n" % (number, item)
    if stream:
        parts, offsets = b"", []
        for number, item in stream.items():
            offsets.append(b"%d %d" % (number, len(parts)))
            parts += item + b"\n"
        header = b" ".join(offsets) + b" "
        data = header + parts
        if compress:
            data = zlib.compress(data)
        raw += b"90 0 obj\n<< /Type /ObjStm /N %d /First %d /Length %d %s%s >>\nstream\n" % (
            len(stream),
            len(header),
            len(data),
            b"/Filter /FlateDecode " if compress else b"",
            extra,
        )
        raw += data + b"\nendstream\nendobj\n"
    return raw + b"startxref\n0\n%%EOF\n"


ROOT = b"<< /Type /Pages /Kids [4 0 R 5 0 R] /Count 3 >>"
BIG_ROOT = b"<< /Type /Pages /Count 500 >>"
BRANCH = b"<< /Type /Pages /Parent 2 0 R /Kids [6 0 R 7 0 R] /Count 2 >>"
PAGE = b"<< /Type /Page /Parent 2 0 R >>"


@pytest.mark.parametrize(
    "raw, pages",
    [
        (pdf(ROOT, BRANCH, PAGE), 3),
        (pdf(stream={1: b"<< /Type /Catalog >>", 2: ROOT, 4: BRANCH, 5: PAGE}), 3),
        (pdf(stream={4: BRANCH, 2: ROOT}), 3),
        (pdf(stream={2: ROOT}, compress=False), 3),
        (pdf(ROOT).replace(b"endobj\n", b"endobj"), 3),
        (pdf(b"<< /A 1 >>", ROOT).replace(b"endobj\n2", b"endobj2"), 3),
        (pdf(stream={2: ROOT}, extra=b"/DecodeParms << /Predictor 1 >> "), 3),
        (pdf(b"<< /Type/Pages/Count +3/Kids [] >>"), 3),
        (pdf(b"<< /T#79pe /P#61ge#73 /#43ount 3 >>"), 3),
        (pdf(b"<< /Type /Pages /Count 3 /Names 5 0 R >>"), 3),
        (pdf(ROOT, BRANCH.replace(b"/Count 2", b"/Count 9")), 3),  # an old branch
        # Not readable: a newer page tree can be in the part that is not.
        (pdf(BRANCH), 0),  # a page tree without its root
        (pdf(ROOT, BIG_ROOT.replace(b"500", b"5 0 R")), 0),
        (pdf(ROOT, stream={2: BIG_ROOT.replace(b"500", b"5 0 R")}), 0),
        (pdf(ROOT, stream={2: BIG_ROOT.replace(b"/Pages", b"% a comment\n/Pages")}), 0),
        (pdf(ROOT, BIG_ROOT.replace(b"/Pages", b"% a comment\n/Pages")), 0),
        (pdf(ROOT) + BIG_ROOT + b"%%EOF", 0),  # outside an object
        (pdf(ROOT, stream={2: BIG_ROOT}).replace(b"90 0 obj", b"90 0 xxx"), 0),
        (pdf(stream={2: ROOT}, compress=False).replace(b"2 0 <<", b"2 x <<"), 0),
        (pdf(ROOT, stream={4: PAGE}).replace(b"/Filter /FlateDecode", b"/Filter 9 0 R"), 0),
        (pdf(stream={2: ROOT, 3: BIG_ROOT}).replace(b"/N 2", b"/N 1"), 0),
        # A table without an entry raised an error that nobody could approve.
        (pdf(stream={2: ROOT}).replace(b"/First 4", b"/First 0"), 0),
        (pdf(stream={2: ROOT}, compress=False).replace(b"/First 4", b"/First 1"), 0),
        (pdf(stream={2: ROOT}).replace(b"/N 1", b"/N 0"), 0),
        (pdf(ROOT, stream={4: BRANCH}, extra=b"/DecodeParms << /Predictor 12 >> "), 0),
        (pdf(ROOT, stream={2: BIG_ROOT}).replace(b"stream\nx", b"stream\n\0"), 0),
        (pdf(BRANCH, stream={2: ROOT}, extra=b"/DecodeParms << /Predictor 12 >> "), 0),
        (pdf(BRANCH, stream={2: ROOT})[:-40] + b"%%EOF", 0),
        (pdf(stream={2: ROOT}).replace(b"/FlateDecode", b"/LZWDecode"), 0),
        (pdf(stream={2: ROOT}).replace(b"/N 1", b"/N 8 0 R"), 0),
        (pdf(BRANCH, stream={2: ROOT}).replace(b"stream\nx", b"stream\n\0"), 0),
        (pdf(b"<< /Type /Pages /Count 9 0 R >>"), 0),
        (pdf(b"<< /Type /Pages /Count 0 >>"), 0),
        (pdf(b"<< /Type /Pages /Count -4 >>"), 0),
        (pdf(b"<< /Type /Pages >>"), 0),
        (pdf(ROOT).replace(b"%%EOF", b""), 0),
        (b"%PDF-", 0),
    ],
)
def test_page_count_of_a_pdf(raw, pages):
    assert media._pdf_pages(raw) == (pages, pages)


@pytest.mark.parametrize("compress", [True, False])
def test_a_page_that_was_saved_again_counts_once(compress, monkeypatch):
    """Saving comments wrote pages again, and a PDF of 35 pages counted as 41."""

    def saved(**pages):
        return pdf(
            stream={int(number[1:]): item for number, item in pages.items()}, compress=compress
        )

    plain = pdf(PAGE, PAGE, PAGE, ROOT)
    assert media._pdf_pages(plain + pdf(PAGE, PAGE) * 5) == (3, 3)
    assert media._pdf_pages(plain + saved(_2=PAGE, _3=PAGE) * 5) == (3, 3)
    packed = saved(_1=PAGE, _2=PAGE, _3=PAGE, _4=ROOT)
    assert media._pdf_pages(packed + saved(_3=PAGE) + pdf(PAGE)) == (3, 3)
    # Other numbers are other pages, whatever the page tree says.
    assert media._pdf_pages(packed + saved(_5=PAGE, _6=PAGE)) == (3, 5)
    # Without the numbers each version counts.
    monkeypatch.setattr(media, "_PDF_TABLE_BYTES", 3)
    assert media._pdf_pages(plain + saved(_3=PAGE) * 5) == (3, 8)


@pytest.mark.timeout(20)
def test_a_compressed_object_stream_cannot_fill_the_memory(monkeypatch):
    monkeypatch.setattr(media, "_PDF_OBJECT_BYTES", 10_000)
    bomb = pdf(stream={4: BRANCH + b" " * 50_000_000, 2: ROOT})
    assert len(bomb) < 100_000
    assert media._pdf_trees(bomb) is None
    assert media._pdf_pages(bomb) == (0, 0)


def test_the_limit_holds_for_all_object_streams_of_a_file(monkeypatch):
    monkeypatch.setattr(media, "_PDF_OBJECT_BYTES", 10_000)
    part = pdf(stream={4: BRANCH + b" " * 6_000})
    assert media._pdf_trees(part)
    assert media._pdf_trees(part + pdf(stream={2: ROOT + b" " * 6_000})) is None


@pytest.mark.timeout(20)
def test_a_large_offset_table_is_not_read():
    """A table of 60 MB took seconds and more than a gigabyte."""
    table = b"1 0 " * 15_000_000
    data = zlib.compress(table + ROOT)
    raw = b"%%PDF-1.5\n9 0 obj\n<< /Type /ObjStm /N 15000000 /First %d %s>>\nstream\n" % (
        len(table),
        b"/Filter /FlateDecode ",
    )
    assert media._pdf_trees(raw + data + b"\nendstream\nendobj\n%%EOF\n") is None


def test_the_offset_tables_of_a_file_have_a_limit(monkeypatch):
    monkeypatch.setattr(media, "_PDF_TABLE_BYTES", 10)
    one = pdf(stream={2: ROOT, 4: BRANCH})
    assert media._pdf_pages(pdf(stream={2: ROOT})) == (3, 3)
    assert media._pdf_pages(one + pdf(stream={2: ROOT})) == (0, 0)


def test_two_page_trees_are_a_range():
    """An old revision must not refuse the file, and a new one must not be missed."""
    raw = pdf(ROOT, BIG_ROOT)
    assert media._pdf_pages(raw) == (3, 500)
    assert media.document_size(document(raw), MODEL, anthropic=True) == (4_500, 500 * 4_568 - 4_500)


def test_a_file_has_at_least_the_pages_that_it_holds():
    """The root can be old, so more page objects raise the allowance."""
    assert media._pdf_pages(pdf(ROOT, *[PAGE] * 7)) == (3, 7)
    assert media._pdf_pages(pdf(ROOT, stream={n: PAGE for n in range(20, 29)})) == (3, 9)


@pytest.mark.timeout(20)
@pytest.mark.parametrize("part", [b"/Type%", b"/Type ", b"/Type /Pages /Count ", b"1 0 obj /Type"])
def test_a_file_full_of_keys_takes_one_pass(part):
    raw = b"%PDF-1.5\n" + part * (4_000_000 // len(part)) + b"%%EOF"
    assert media._pdf_pages(raw) == (0, 0)


@pytest.mark.timeout(20)
def test_objects_without_an_end_take_one_pass():
    """256 KB of them took 27 seconds."""
    assert media._pdf_pages(b"%PDF-1.5\n" + b"1 0 obj " * 500_000 + b"%%EOF") == (0, 0)


def document(raw: bytes, **more) -> dict:
    data = base64.b64encode(raw).decode()
    return {"type": "document", "source": {"type": "base64", "data": data}, **more}


def test_a_modern_pdf_costs_its_pages(cfg):
    """Three pages counted as 600 before, 4.67 million tokens."""
    value = request([{"role": "user", "content": [document(pdf(stream={2: ROOT}))]}])
    outcome = run(value, cfg)
    assert outcome.kind == "forward"
    assert outcome.decision.risk.projected_input_tokens == 3 * (3000 + 1568) + 5


@pytest.mark.parametrize("shape", ["input_file", "chat", "chat_url", "nested"])
def test_every_document_shape_is_read(shape):
    data = base64.b64encode(pdf(stream={2: ROOT})).decode()
    url = "data:application/pdf;base64," + data
    part = {
        "input_file": {"type": "input_file", "filename": "a.pdf", "file_data": url},
        "chat": {"type": "file", "file": {"filename": "a.pdf", "file_data": data}},
        "chat_url": {"type": "file", "file": {"filename": "a.pdf", "file_data": url}},
        "nested": {"type": "document", "source": {"type": "base64", "data": data}},
    }[shape]
    model = MODEL if shape == "nested" else "gpt-6-astra"
    known, allowance = media.document_size(part, model, anthropic=shape == "nested")
    assert known == 3 * (1500 if shape == "nested" else 308)
    assert known + allowance == 3 * (3000 + (1568 if shape == "nested" else 3000))


def test_files_that_are_not_pdf():
    def size(raw):
        part = {"type": "input_file", "file_data": base64.b64encode(raw).decode()}
        return media.document_size(part, "gpt-6-astra", anthropic=False)

    assert size(b"a,b,c\n" * 4_000) == (6_000, 0)
    # An old binary format holds at most one token per byte.
    assert size(b"\xd0\xcf\0\0" + b"z" * 20_000) == (0, 20_004)
    assert size(b"\xd0\xcf\0\0" + b"z" * 9_000_000) == (0, 600 * 6_000)


def _office(text: bytes, picture: bytes = b"") -> bytes:
    file = io.BytesIO()
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", text)
        archive.writestr("word/media/image1.png", picture)
    return file.getvalue()


def test_an_office_file_counts_its_text_not_its_compressed_size():
    """Log text takes a hundredth of its size in the archive."""

    def size(raw, **names):
        part = {"type": "input_file", "file_data": base64.b64encode(raw).decode(), **names}
        return media.document_size(part, "gpt-6-astra", anthropic=False)

    raw = _office(b"2026-12-18 INFO request done\n" * 100_000)
    assert len(raw) < 30_000
    assert size(raw) == (0, 725_000)
    assert size(_office(b"x" * 4_000, b"p" * 1_000_000)) == (0, 1_000)
    # Without a readable directory the size is unknown.
    for broken in (raw[:-30], b"PK\x03\x04\0" + b"z" * 20_000, b"PK\0PK\x05\x06"):
        assert size(broken) == (0, 600 * 6_000)


@pytest.mark.parametrize("field", ["filename", "file_data"])
def test_a_sheet_counts_its_first_thousand_rows(field):
    """OpenAI reads no more, and a file of 5 MB was refused."""
    data = base64.b64encode(b"a,b,c,d\n" * 700_000).decode()
    part = {"type": "input_file", "file_data": data}
    if field == "filename":
        part["filename"] = "Data.CSV"
    else:
        part["file_data"] = "data:text/csv;base64," + data
    known, allowance = media.document_size(part, "gpt-6-astra", anthropic=False)
    assert (known, allowance) == (1_001 * 8 // 4, 0)


def test_a_row_of_a_sheet_can_have_many_lines():
    """The cut at 1,001 lines lost most of a sheet with line ends in its cells."""
    row = b'1,"' + b"one line\n" * 100 + b'a ""word"" b"\n'
    for rows in (900, 5_000):
        data = base64.b64encode(row * rows).decode()
        part = {"type": "file", "file": {"filename": "a.csv", "file_data": data}}
        read = min(rows, 1_001) * len(row)
        assert media.document_size(part, "gpt-4.1", anthropic=False) == (read // 4, 0)


@pytest.mark.parametrize(
    "row",
    [
        b'1,5" pipe\n',
        b'1,5" pipe,"two\nlines"\n',
        b'1,"elbow, steel",5" pipe\n',
        b'1," ""two""\n,lines"\n',
        b'1,"""two""\nlines","",""""\n',
        b'1,"two"\n',
        b'1, "two"\n',
        b'"two\n\n\nlines"\n',
        b'"a"\r\n',
        b'"a\r\nb","c"\r',
        b"a,b\n\n \n",
    ],
)
def test_a_quote_inside_a_cell_starts_nothing(row):
    """One such cell made the rest of the sheet count, or hid a cell of many lines."""
    assert media._first_rows(row * 3_000) == (1_001 * len(row),) * 2


@pytest.mark.parametrize("start", [b"", b"\n", b"\xef\xbb\xbf", b"\xef\xbb\xbf \r\n\n"])
def test_the_first_cell_of_a_sheet_can_hold_line_ends(start):
    row = b'"one\ntwo",b\n'
    assert media._first_rows(start + row * 3_000) == (1_001 * len(row),) * 2
    # A space in front makes it a plain cell, so these are two rows.
    plain = b" " + row
    assert media._first_rows(start + plain + row * 3_000) == (len(plain) + 999 * len(row),) * 2


def test_a_quote_without_an_end_keeps_the_whole_sheet():
    raw = b'1,"a\n' + b"2,b\n" * 5_000
    assert media._first_rows(raw) == (len(raw),) * 2
    assert media._first_rows(b'1,5"\n' + b"2,b\n" * 5_000) == (5 + 1_000 * 4,) * 2


@pytest.mark.parametrize(
    "header, cell",
    [
        ("a{}b", '"two\nlines"'),
        ("a{}b", '"\nlines"'),
        ("Tickets", '"two\nlines"'),
        ("Tickets, 2026", '"""two"" long\nlines"'),
    ],
)
@pytest.mark.parametrize("separator", [";", "\t", "|"])
def test_a_separator_that_is_not_sure_gives_a_range(separator, header, cell):
    """A reader that expects commas sees two rows here, and another one sees one."""
    head = header.format(separator) + "\n"
    row = f"1{separator}{cell}\n".encode()
    data = base64.b64encode(head.encode() + row * 3_000).decode()
    part = {"type": "file", "file": {"filename": "a.csv", "file_data": data}}
    known, allowance = media.document_size(part, "gpt-4.1", anthropic=False)
    least, most = (len(head) + rows * len(row) for rows in (500, 1_000))
    assert (known, known + allowance) == (least // 4, most // 4)


@pytest.mark.parametrize("end", [b"\n", b",3\n"])
@pytest.mark.parametrize("text", [b"select 1;", b"two\nlines |", b'a ""word"";', b";", b'x;""y""'])
def test_a_cell_that_ends_with_another_separator_is_no_doubt(text, end):
    """A sheet of SQL queries has no second reading."""
    row = b'1,"' + text + b'"' + end
    assert media._first_rows(b"id,text\n" + row * 3_000) == (8 + 1_000 * len(row),) * 2


@pytest.mark.parametrize("separator", [b";", b"\t", b"|"])
def test_a_cell_can_end_with_another_separator_in_every_sheet(separator):
    for end in (b";", b"\t", b"|"):
        row = separator.join((b"1", b'"select 1' + end + b'"', b"3\n"))
        sheet = b"id" + separator + b"text\n" + row * 3_000
        assert media._first_rows(sheet) == (8 + 1_000 * len(row),) * 2


def test_a_row_of_empty_cells_is_a_row():
    """Rows of tabs behind the data counted as blank lines, so all of them were read."""
    for separator in (b",", b"\t"):
        row = separator * 5 + b"\n"
        sheet = b"a" + row + b"1" * 200 + row * 30_000
        assert media._first_rows(sheet) == (200 + 1 + 1_001 * len(row),) * 2
        assert media._first_rows(row * 30_000) == (1_001 * len(row),) * 2


def test_the_rows_are_those_of_the_csv_module(monkeypatch):
    monkeypatch.setattr(media, "_SHEET_ROWS", 3)
    rng = random.Random(1)
    for _ in range(5_000):
        sheet = "".join(rng.choices('a ,"\n\r', k=rng.randint(1, 60)))
        sheet = re.sub(r"\A\s*[\r\n]", "", sheet)  # no blank lines in front
        lines = io.StringIO(sheet, newline="").readlines()
        reader, read, rows = csv.reader(lines), 0, 0
        for _ in reader:
            rows += bool("".join(lines[read : reader.line_num]).strip())
            read = reader.line_num
            if rows == 4:
                break
        size = len("".join(lines[:read]).rstrip())
        least, most = media._first_rows(sheet.encode())
        assert least == most
        assert len(sheet[:least].rstrip()) == size, sheet


def test_a_sheet_of_one_row_takes_one_pass():
    for raw in (b",;\t|" + b"a" * 8_000_000, b'""' * 4_000_000, b'x"' * 4_000_000):
        started = time.perf_counter()
        assert media._first_rows(raw) == (len(raw),) * 2
        assert time.perf_counter() - started < 5


def test_only_openai_stops_reading_a_sheet():
    data = base64.b64encode(b"a,b,c,d\n" * 70_000).decode()
    part = {"type": "file", "file": {"filename": "a.csv", "file_data": data}}
    for model in ("anthropic/claude-sonnet-4-6", "gemini-3-pro"):
        assert media.document_size(part, model, anthropic=False) == (140_000, 0)


@pytest.mark.parametrize("start", [b"\n", b"\xef\xbb\xbf", b"x" * 900, b"\0"])
def test_a_pdf_with_other_bytes_in_front_costs_its_pages(start):
    """It counted as an office file, one token per byte."""
    raw = start + pdf(b"<< /Type /Pages /Count 600 >>")
    assert sum(media.document_size(document(raw), MODEL, anthropic=True)) == 600 * 4_568


def test_a_file_that_is_named_pdf_is_never_text():
    part = {"type": "input_file", "filename": "a.PDF", "file_data": base64.b64encode(b"x").decode()}
    assert media.document_size(part, "gpt-6-astra", anthropic=False) == (0, 600 * 6_000)


@pytest.mark.parametrize(
    "model, detail, page",
    [
        ("gpt-6-astra", None, (308, 6_000)),
        ("gpt-6-astra", "auto", (308, 6_000)),
        ("gpt-6-astra", "low", (308, 3_308)),
        # Before GPT-5.6, "auto" means "low".
        ("gpt-4o", None, (85, 3_085)),
        ("gpt-4o", "high", (255, 3_765)),
        ("gpt-4o-mini", 7, (2_833, 5_833)),
        ("gpt-4-turbo", None, (0, 51_169)),
    ],
)
def test_a_pdf_page_follows_the_detail_of_the_file(model, detail, page):
    part = {"type": "input_file", "file_data": document(pdf(ROOT))["source"]["data"]}
    if detail:
        part["detail"] = detail
    known, allowance = media.document_size(part, model, anthropic=False)
    assert (known, known + allowance) == (3 * page[0], 3 * page[1])


@pytest.mark.parametrize("source", [None, "text", 7, [], {"type": "file", "file_id": "f"}])
def test_a_document_without_data_gets_the_allowance(source):
    block = {"type": "document", "source": source}
    assert media.document_size(block, MODEL, anthropic=True) == (0, 600 * 4568)


# ---------------------------------------------------------------------------
# Sizes that the request does not show: ask, never refuse
# ---------------------------------------------------------------------------

FILE_ID = {"type": "document", "source": {"type": "file", "file_id": "file-1"}}
IMAGE_URL = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}
CHAT_IMAGE_URL = {"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}


@pytest.mark.parametrize(
    "model, images", [("gpt-4o-mini", 3), ("gpt-4o", 100), ("gpt-6.2-sol", 15), ("gpt-5.5", 42)]
)
def test_image_urls_count_as_large_images_not_as_the_largest(cfg, model, images):
    """A client without a session cannot answer a question about them."""
    value = request([{"role": "user", "content": [CHAT_IMAGE_URL] * images}], model=model)
    assert run(value, cfg, "").kind == "forward"


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-4o", "gpt-4o-mini", "gpt-5.5"])
def test_an_image_url_costs_no_less_than_a_normal_photo(model):
    photos = [image_block(width=w, height=h, size=385_200) for w, h in ((4000, 3000), (1200, 800))]
    url = media.image_tokens(CHAT_IMAGE_URL, model, anthropic=False)
    # The largest size is rounded in another way for another shape.
    assert url * 1.01 >= max(media.image_tokens(p, model, anthropic=False) for p in photos)


def test_an_unclosed_directive_in_an_old_turn_takes_one_pass():
    """60,000 spaces behind it took seven seconds, on each request."""
    history = [_user("[TIP:" + " " * 1_000_000), {"role": "assistant", "content": "ok"}]
    value = request(history)
    started = time.perf_counter()
    complete(value, 250_000)
    assert usage_anchor.project(wire(value), MODEL, "s").counted_tokens == 250_000
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    "parts, model",
    [
        ([FILE_ID], MODEL),
        ([FILE_ID] * 5, MODEL),
        ([FILE_ID], "claude-sonnet-4-5"),  # 200,000 token window
        ([FILE_ID], "unlisted-model"),
        ([IMAGE_URL] * 400, MODEL),
        ([{"type": "file", "file": {"file_id": "file-1"}}], "gpt-6.2-sol"),
        ([CHAT_IMAGE_URL] * 40, "gpt-4o-mini"),
    ],
)
def test_an_unknown_size_asks_for_approval(cfg, parts, model):
    value = request([{"role": "user", "content": parts}], model=model)
    first = run(value, cfg)
    assert first.kind == "block"
    risk = first.decision.risk
    assert 0 < risk.unreadable_input_tokens <= WINDOW + 47_576
    assert "allowance" in json.loads(first.response_body)["error"]["message"]
    value["messages"] += [{"role": "assistant", "content": "approve?"}, _user("yes")]
    assert run(value, cfg).kind in ("replay", "forward", "forward_modified")


def test_a_known_size_still_stops_the_request(cfg):
    """The allowance does not hide text that is too large by itself."""
    value = request(
        [{"role": "user", "content": [FILE_ID, {"type": "text", "text": "x" * 4_100_000}]}]
    )
    assert run(value, cfg).kind == "hard_block"


@pytest.mark.parametrize("model", [MODEL, "unlisted-model"])
@pytest.mark.parametrize("pages", [120, None])
def test_the_hard_dollar_limit_asks_when_only_the_allowance_reaches_it(cfg, model, pages):
    """It must not go through without a question, and a "yes" must release it."""
    part = document(pdf(b"<< /Type /Pages /Count %d >>" % pages)) if pages else FILE_ID
    value = request([{"role": "user", "content": [part]}], model=model)
    cfg.hard_block_cost_usd = 2.0
    first = run(value, cfg)
    assert first.kind == "block" and first.decision.requires_approval
    value["messages"] += [{"role": "assistant", "content": "approve?"}, _user("yes")]
    assert run(value, cfg).kind == "replay"
    cfg.hard_block_cost_usd = 0.0001
    assert run(value, cfg, "another session").kind == "hard_block"


def test_a_session_grant_does_not_lift_the_dollar_limit(cfg):
    cfg.hard_block_cost_usd = 3.0
    text = {"type": "text", "text": "[TIP: allow=session] read"}
    value = request([{"role": "user", "content": [text, FILE_ID]}])
    first = run(value, cfg)
    assert first.kind == "block" and first.decision.requires_approval
    assert first.decision.threshold_hit == "hard_block_cost_usd>=3.0"


def test_an_allowance_asks_at_the_hard_stop_when_the_soft_band_is_above_it(cfg):
    cfg.default_context_window_percent = 100
    cfg.hard_stop_context_window_percent = 50
    value = request(
        [{"role": "user", "content": [document(pdf(BIG_ROOT).replace(b"500", b"150"))]}]
    )
    first = run(value, cfg)
    assert first.decision.risk.projected_input_tokens < WINDOW
    assert first.kind == "block" and first.decision.requires_approval


def test_the_session_dollar_cap_counts_the_allowance(cfg):
    value = request([{"role": "user", "content": [FILE_ID]}])
    cfg.session_block_cost_usd = 1.0
    outcome = run(value, cfg)
    assert outcome.kind == "block" and not outcome.decision.requires_approval
    assert outcome.decision.reason == "session_cumulative_cost_exceeded"


def test_after_the_first_answer_the_provider_count_replaces_the_allowance(cfg):
    first = request([{"role": "user", "content": [FILE_ID, IMAGE_URL]}])
    complete(first, 9_000)
    first["messages"] += [{"role": "assistant", "content": "done"}, _user("x" * 400)]
    outcome = run(first, cfg)
    assert outcome.kind == "forward"
    risk = outcome.decision.risk
    assert (risk.projected_input_tokens, risk.unreadable_input_tokens) == (9_101, 0)
    # A new file in the same conversation asks again, for the new file only.
    first["messages"] += [
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [FILE_ID]},
    ]
    second = run(first, cfg)
    assert second.kind == "block"
    assert second.decision.risk.unreadable_input_tokens == WINDOW


def test_the_provider_count_replaces_the_estimate_of_a_readable_file(cfg):
    """300 thin pages, estimated at 1.37 million tokens, cost 90,000."""
    thin = document(pdf(b"<< /Type /Pages /Count 300 >>"))
    value = request([{"role": "user", "content": [thin, {"type": "text", "text": "x" * 400}]}])
    assert run(value, cfg, "first").kind == "block"
    complete(value, 90_000)
    value["messages"] += [{"role": "assistant", "content": "done"}, _user("x" * 400)]
    outcome = run(value, cfg)
    assert outcome.kind == "forward"
    assert outcome.decision.risk.projected_input_tokens == 90_101


@pytest.mark.parametrize("limit", ["hard_block_cost_usd", "block_cost_usd"])
def test_new_text_behind_a_counted_file_is_not_priced_as_cached(cfg, limit):
    """The old estimate of the file made 300,000 new tokens look cached."""
    setattr(cfg, limit, 1.0)
    thin = document(pdf(b"<< /Type /Pages /Count 300 >>"), cache_control={"type": "ephemeral"})
    value = request([{"role": "user", "content": [thin]}])
    complete(value, 90_000)
    value["messages"] += [{"role": "assistant", "content": "done"}, _user("x" * 1_200_000)]
    outcome = run(value, cfg)
    assert outcome.kind in ("block", "hard_block")
    risk = outcome.decision.risk
    assert risk.projected_input_tokens == 390_001
    assert risk.current_context_tokens == 90_000
    # As cached input, the new text costs less than a tenth of this.
    assert risk.projected_cost_usd > 1.2


@pytest.mark.parametrize("words, rate", [(90_000, 0.1), (110_000, 0.5)])
def test_a_prompt_over_the_limit_has_the_higher_price(words, rate):
    body = {"model": "claude-haiku-5-5", "max_tokens": 1_000, "messages": [_user("x" * 4 * words)]}
    risk = estimate(wire(body), "claude-haiku-5-5")
    assert risk.rates == {"input": rate, "output": 5 * rate, "cached": rate / 10}
    expected = risk.projected_input_tokens * rate + 1_000 * 5 * rate
    assert risk.projected_cost_usd == pytest.approx(expected / 1_000_000, rel=1e-3)


def test_small_files_by_id_settle_with_the_count_of_the_provider(cfg):
    value = request([{"role": "user", "content": [FILE_ID] * 5}])
    complete(value, 1_700)
    value["messages"] += [{"role": "assistant", "content": "done"}, _user("next")]
    assert run(value, cfg).decision.risk.projected_input_tokens == 1_702


@pytest.mark.parametrize("count", [10**400, 10**10])
def test_an_impossible_count_is_not_used(cfg, count):
    value = request([_user("x" * 400)])
    complete(value, count)
    assert usage_anchor.project(wire(value), MODEL, "s") is None
    assert run(value, cfg).kind == "forward"


@pytest.mark.parametrize("part", [None, IMAGE_URL, "pdf"])
def test_a_file_does_not_switch_the_correction_off(cfg, part):
    """Text that costs four times its estimate went through behind one image."""
    history = turns(40, 22_000)
    value = request(history)
    if part:
        image = document(pdf(BRANCH)) if part == "pdf" else part
        value["messages"] = [{"role": "user", "content": [image]}, *history[1:]]
    complete(value, 890_000)
    risky = request([{"role": "user", "content": "cleared"}, *turns(48, 22_000)[1:]])
    assert run(risky, cfg).kind in ("block", "hard_block")


@pytest.mark.parametrize(
    "field, value",
    [
        ("input", [{"type": "item_reference", "id": f"item-{n}"} for n in range(200)]),
        ("prompt", {"id": "prompt-1"}),
        ("tools", [{"type": "mcp", "server_url": "https://example.com"}]),
    ],
)
def test_content_that_the_provider_fills_in_keeps_the_old_count(cfg, field, value):
    """The request shows only its ID, so the old count is the best information."""
    model = "gpt-4.1"
    first = {"model": model, "input": [], field: value}
    first["input"] = [_user("the time is 10:01"), *first["input"]]
    complete(first, 950_000, provider="openai")
    first["input"] = [_user("the time is 10:02"), *first["input"][1:]]
    outcome = run(first, cfg)
    assert outcome.kind == "block" and outcome.decision.requires_approval
    assert outcome.decision.risk.projected_input_tokens >= 950_000


@pytest.mark.parametrize("stored", ["item-1", "prompt-1", "prompt-2"])
def test_a_request_without_the_stored_content_does_not_have_its_count(cfg, stored):
    """Otherwise the guard refuses it for good, as larger than the context window."""
    model = "gpt-4.1"

    def request_with(name, text):
        body = {"model": model, "input": [_user(text)]}
        if name == "item-1":
            body["input"].insert(0, {"type": "item_reference", "id": name})
        elif name:
            body["prompt"] = {"id": name}
        return body

    text = "x" * 1_300_000  # 325,000 tokens
    complete(request_with(stored, "short"), 700_000, provider="openai")
    assert run(request_with(None, text), cfg).kind == "forward"
    assert run(request_with(None, "short" + text), cfg).kind == "forward"
    same = "item-1" if stored == "item-1" else "prompt-1"
    held = run(request_with(same, text), cfg).kind != "forward"
    assert held == (stored == same)


def test_other_references_do_not_have_the_old_count(cfg):
    def body(name, text):
        return {"model": "gpt-4.1", "input": [{"type": "item_reference", "id": name}, _user(text)]}

    complete(body("a", "short"), 700_000, provider="openai")
    text = "x" * 1_300_000  # 325,000 tokens
    assert run(body("b", text), cfg).kind == "forward"
    assert run(body("a", text), cfg).kind != "forward"


def test_a_count_with_one_more_name_is_only_an_allowance(cfg):
    """The stored prompt can be the large part, so this request can be small."""
    first = {"model": "gpt-4.1", "input": [{"type": "item_reference", "id": "a"}, _user("q")]}
    complete({**first, "prompt": {"id": "prompt-1"}}, 1_047_000, provider="openai")
    outcome = run({**first, "input": [*first["input"], _user("x" * 40_000)]}, cfg)
    assert outcome.kind == "block" and outcome.decision.requires_approval


def test_the_cost_of_another_reference_is_not_the_cost_of_text(cfg):
    """Otherwise the guard refuses this request for good."""

    def body(name, text):
        more = [{"type": "item_reference", "id": name}, _user(text)] if name else []
        first = {"type": "item_reference", "id": "a"}
        return {"model": "gpt-4.1", "input": [first, _user("q"), *more]}

    complete(body(None, ""), 700_000, at=1, provider="openai")
    complete(body("b", "short"), 955_000, at=2, provider="openai")
    outcome = run(body("c", "x" * 400_000), cfg)  # 100,000 tokens
    assert outcome.kind == "block" and outcome.decision.requires_approval


def test_a_stored_prompt_does_not_replace_the_count_without_it(cfg):
    first = {"model": "gpt-4.1", "input": [_user("x" * 400_000)]}
    complete(first, 850_000, at=1, provider="openai")
    complete({**first, "prompt": {"id": "prompt-1"}}, 850_100, at=2, provider="openai")
    risk = run({**first, "input": [*first["input"], _user("x" * 400_000)]}, cfg).decision.risk
    assert risk.projected_input_tokens >= 950_000


def test_the_count_of_the_newest_conversation_corrects_the_estimate(cfg):
    text = "x" * 400_000  # 100,000 tokens
    for at, (word, count) in enumerate([("old", 300_000), ("new", 150_000)]):
        complete(request([_user(word + text)]), count, at=at)
    risk = run(request([_user("other" + text)]), cfg).decision.risk
    assert 149_000 < risk.projected_input_tokens < 151_000


def test_a_stored_conversation_adds_to_the_newest_count(cfg):
    body = {"model": "gpt-4.1", "input": [_user("a")]}
    for at, count in enumerate([600_000, 100_000]):
        body["input"] = [_user(f"question {at}")]
        complete(body, count, at=at, provider="openai")
    risk = run({**body, "previous_response_id": "r"}, cfg).decision.risk
    assert 100_000 <= risk.projected_input_tokens < 100_100


@pytest.mark.parametrize("more", [[{"type": "item_reference", "id": "item-1"}], "prompt"])
def test_a_reference_keeps_the_old_count_next_to_much_text(cfg, more):
    """The ratio does not show it when the request held much text as well."""
    items, other = (more, {}) if more != "prompt" else ([], {"prompt": {"id": "prompt-1"}})
    first = {"model": "gpt-4.1", "input": [_user("x" * 960_000), *items], **other}
    complete(first, 950_000, provider="openai")
    outcome = run({"model": "gpt-4.1", "input": [_user("short"), *items], **other}, cfg)
    assert outcome.kind == "block" and outcome.decision.requires_approval


# ---------------------------------------------------------------------------
# One conversation in the shapes that clients send
# ---------------------------------------------------------------------------


def _text(text, **more):
    return {"type": "text", "text": text, **more}


SHAPES = {
    "text as a string": [
        _user("read this"),
        {"role": "assistant", "content": "done"},
        _user("next"),
    ],
    "merged approval": [
        {"role": "user", "content": [_text("read this\n"), _text("yes")]},
        {"role": "assistant", "content": [_text("done")]},
        _user("next"),
    ],
    "approval as a message": [_user("read this"), _user("yes"), _user("next")],
    "directive is back": [_user("[TIP: allow=once] read this"), _user("next")],
    "merged question": [{"role": "user", "content": [_text("read this"), _text("next")]}],
}


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_the_next_request_continues_the_conversation_in_every_shape(shape, provider):
    """Claude Code sends the last text as a block, and as a string one request later."""
    model = MODEL if provider == "anthropic" else "gpt-4.1"
    field = "messages" if provider == "anthropic" else "input"
    cached = [_text("read this", cache_control={"type": "ephemeral"})]
    complete(
        {"model": model, field: [{"role": "user", "content": cached}]}, 50_000, provider=provider
    )
    projection = usage_anchor.project(wire({"model": model, field: SHAPES[shape]}), model, "s")
    assert projection.counted_tokens == 50_000
    assert 50_000 < projection.input_tokens < 50_020


@pytest.mark.parametrize(
    "messages",
    [
        [_user("read that"), _user("next")],
        [{"role": "assistant", "content": "read this"}, _user("next")],
        [_user("read this and that")],
        [_user("read"), _user("this")],
        [_user("read this" + " " * 4_000)],
        [_user("read this" + "\n" * 4_000)],
        [{"role": "user", "content": [IMAGE_URL, _text("read this")]}],
        [{"role": "user", "content": "read this", "name": "other"}],
        [_user(""), _user("next")],
    ],
)
def test_another_conversation_is_not_taken_for_the_known_one(messages):
    complete(request([_user("read this")]), 50_000)
    projection = usage_anchor.project(wire(request(messages)), MODEL, "s")
    assert projection.counted_tokens is None


@pytest.mark.parametrize("content", ["", None, []])
def test_tool_calls_without_text_are_part_of_the_conversation(content):
    def history(name):
        call = {"id": "1", "function": {"name": name, "arguments": "{}"}}
        answer = {"role": "assistant", "content": content, "tool_calls": [call]}
        return [_user("read this"), answer, {"role": "tool", "tool_call_id": "1", "content": "ok"}]

    complete(request(history("read"), model="gpt-4.1"), 50_000, provider="openai")
    for name, known in (("read", True), ("write", False)):
        value = wire(request([*history(name), _user("next")], model="gpt-4.1"))
        projection = usage_anchor.project(value, "gpt-4.1", "s")
        assert (projection.counted_tokens is not None) == known


def test_only_the_new_blocks_of_a_merged_message_count(cfg):
    complete(request([{"role": "user", "content": [FILE_ID, _text("read this")]}]), 9_000)
    merged = [FILE_ID, _text("read this"), _text("x" * 400), IMAGE_URL]
    risk = run(request([{"role": "user", "content": merged}]), cfg).decision.risk
    assert risk.projected_input_tokens == 9_000 + 100 + 4_784
    assert risk.unreadable_input_tokens == 4_784


@pytest.mark.parametrize("content", ["", [], [_text("")], "[TIP: allow=once] "])
def test_a_request_without_content_is_no_baseline(content):
    """Every other conversation would continue it."""
    complete(request([{"role": "user", "content": content}]), 900_000)
    assert not usage_anchor._ANCHORS


@pytest.mark.parametrize(
    "history",
    [
        [None, 7, [], {}, "text"],
        [{"role": None, "content": "a"}, {"role": 7, "content": []}],
        [{"role": "user", "content": [None, 7, [], {"type": "text", "text": None}, "a"]}],
        [{"role": "user", "content": [{"type": "text", "text": "\ud800"}]}],
        [{"role": "user", "content": {"type": "text"}}],
        [{"role": "user", "content": [{"type": [], "text": {}}]}],
    ],
)
def test_odd_histories_are_compared_without_an_error(history):
    value = {"model": "gpt-4.1", "input": history}
    complete(value, 50_000, provider="openai")
    again = {"model": "gpt-4.1", "input": [*history, _user("next")]}
    assert usage_anchor.project(wire(again), "gpt-4.1", "s").counted_tokens == 50_000


def test_a_provider_count_does_not_hide_the_text_of_the_request(cfg):
    """A gateway that reports one token must not switch the guard off."""
    value = request(turns(39))
    complete(value, 6)
    plain = measure(value, MODEL)
    assert projected(value, cfg) == plain.cached + plain.fresh > 380_000


def test_the_estimate_without_a_projection_is_unchanged():
    value = wire(request(turns(3)))
    assert estimate(value, MODEL).projected_input_tokens == 30_005
    assert estimate(value, MODEL, fallback_session_tokens=50_000).projected_input_tokens == 50_000
