# SPDX-License-Identifier: Apache-2.0
"""The projected input of requests that the guard refused without a reason (offline)."""

from __future__ import annotations

import base64
import json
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
        wire(value), value["model"], session, usage, provider=provider, started_at=at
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
        assert projected(other, cfg) == (plain.cached + plain.fresh) * factor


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
    for number in range(50):
        complete(_subagent_turn(number), 1_000, at=number)
    (anchors,) = usage_anchor._ANCHORS.values()
    assert len(anchors) == usage_anchor._MAX_CONVERSATIONS
    assert [anchor.started_at for anchor in anchors] == list(range(42, 50))


def test_one_conversation_keeps_one_anchor():
    for count in range(1, 20):
        complete(request(turns(count, 100)), 1_000 * count, at=count)
    (anchors,) = usage_anchor._ANCHORS.values()
    assert [anchor.input_tokens for anchor in anchors] == [19_000]


def test_a_late_completion_of_an_older_turn_changes_nothing(cfg):
    complete(request(turns(21, 400)), 60_000, at=5)
    complete(request(turns(21, 400)), 10, at=1)
    complete(request(turns(11, 400)), 20_000, at=2)
    again = request([*turns(21, 400), {"role": "assistant", "content": "done"}, _user("x" * 400)])
    assert projected(again, cfg) == 60_000 + 101
    (anchors,) = usage_anchor._ANCHORS.values()
    assert [anchor.started_at for anchor in anchors] == [2, 5]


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
        assert projected(value, cfg) == 900_000 + measure(value, model).fresh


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
    assert projected(value, cfg) == plain.cached + plain.fresh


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
    assert measure({"messages": [{"role": "user", "content": [part]}]}, "gpt-4o").fresh == 24_000
    for broken in ({}, {"input_audio": None}, {"input_audio": {"data": 7}}):
        assert media.audio_size(broken) == (0, 0)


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
BRANCH = b"<< /Type /Pages /Parent 2 0 R /Kids [6 0 R 7 0 R] /Count 2 >>"
PAGE = b"<< /Type /Page /Parent 2 0 R >>"


@pytest.mark.parametrize(
    "raw, pages",
    [
        (pdf(ROOT, BRANCH, PAGE), 3),
        (pdf(stream={1: b"<< /Type /Catalog >>", 2: ROOT, 4: BRANCH, 5: PAGE}), 3),
        (pdf(stream={4: BRANCH, 2: ROOT}), 3),
        (pdf(stream={2: ROOT}, compress=False), 3),
        (pdf(ROOT, stream={4: BRANCH}, extra=b"/DecodeParms << /Predictor 12 >> "), 3),
        (pdf(stream={2: ROOT}, extra=b"/DecodeParms << /Predictor 1 >> "), 3),
        (pdf(BRANCH), 2),  # no root, but every object was readable
        # Not readable: the size of a branch alone would be too small.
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
    assert media._pdf_pages(raw) == pages


@pytest.mark.timeout(20)
def test_a_compressed_object_stream_cannot_fill_the_memory(monkeypatch):
    monkeypatch.setattr(media, "_PDF_OBJECT_BYTES", 10_000)
    bomb = pdf(stream={4: BRANCH + b" " * 50_000_000, 2: ROOT})
    assert len(bomb) < 100_000
    objects, complete = media._pdf_objects(bomb)
    assert not complete and sum(map(len, objects)) <= 10_000
    assert media._pdf_pages(bomb) == 0


def test_the_limit_holds_for_all_object_streams_of_a_file(monkeypatch):
    monkeypatch.setattr(media, "_PDF_OBJECT_BYTES", 10_000)
    part = pdf(stream={4: BRANCH + b" " * 6_000})
    assert media._pdf_objects(part)[1]
    assert not media._pdf_objects(part + pdf(stream={2: ROOT + b" " * 6_000}))[1]


def document(raw: bytes) -> dict:
    data = base64.b64encode(raw).decode()
    return {"type": "document", "source": {"type": "base64", "data": data}}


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
    assert known == 3 * 1500
    assert known + allowance == 3 * (3000 + (1568 if shape == "nested" else 3000))


def test_files_that_are_not_pdf():
    def size(raw):
        part = {"type": "input_file", "file_data": base64.b64encode(raw).decode()}
        return media.document_size(part, "gpt-6-astra", anthropic=False)

    assert size(b"a,b,c\n" * 4_000) == (6_000, 0)
    assert size(b"PK\x03\x04\0\0" + b"z" * 20_000) == (0, 20_006)
    assert size(b"PK\x03\x04\0\0" + b"z" * 9_000_000) == (0, 600 * 6_000)


@pytest.mark.parametrize("source", [None, "text", 7, [], {"type": "file", "file_id": "f"}])
def test_a_document_without_data_gets_the_allowance(source):
    block = {"type": "document", "source": source}
    assert media.document_size(block, MODEL, anthropic=True) == (0, 600 * 4568)


# ---------------------------------------------------------------------------
# Sizes that the request does not show: ask, never refuse
# ---------------------------------------------------------------------------

FILE_ID = {"type": "document", "source": {"type": "file", "file_id": "file-1"}}
IMAGE_URL = {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}


@pytest.mark.parametrize(
    "parts, model",
    [
        ([FILE_ID], MODEL),
        ([FILE_ID] * 5, MODEL),
        ([FILE_ID], "claude-sonnet-4-5"),  # 200,000 token window
        ([FILE_ID], "unlisted-model"),
        ([IMAGE_URL] * 400, MODEL),
        ([{"type": "file", "file": {"file_id": "file-1"}}], "gpt-6.2-sol"),
        (
            [{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}] * 40,
            "gpt-4o-mini",
        ),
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
def test_the_hard_dollar_limit_ignores_the_allowance_only(cfg, model):
    value = request([{"role": "user", "content": [FILE_ID]}], model=model)
    cfg.hard_block_cost_usd = 1.0
    assert run(value, cfg).kind == "block"
    cfg.hard_block_cost_usd = 0.0001
    assert run(value, cfg, "another session").kind == "hard_block"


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
