# SPDX-License-Identifier: Apache-2.0
"""Public prompt builders must budget the string a caller receives."""

from __future__ import annotations

import json

import pytest

from tokenpak import Action, ContextPack, PackBlock, count_tokens, pack_prompt
from tokenpak.core import tokens


def test_large_separator_cannot_silently_overrun_the_budget():
    pack = ContextPack(budget=8, separator=" ------ split here ------ " * 8)
    for i in range(10):
        pack.add(PackBlock(str(i), "knowledge", "demo", priority="high"))
    result = pack.compile()
    assert result.text == "demo"
    assert result.report.output_tokens == count_tokens(result.text) <= 8
    assert result.report.input_tokens == count_tokens(pack.separator.join(["demo"] * 10))
    assert result.report.final_order == ["0"]
    assert result.report.output_blocks == 1
    assert len(result.report.decisions) == 10


def test_equal_priority_preserves_conversation_and_repeated_ids():
    messages = ["First question", "Short reply", "The follow-up is longer than the first question"]
    pack = ContextPack(separator=" | ")
    for message in messages:
        pack.add(PackBlock("same", "conversation", message))
    result = pack.compile()
    assert result.text == " | ".join(messages)
    assert result.report.final_order == ["same"] * 3
    assert result.report.input_tokens == result.report.output_tokens == count_tokens(result.text)
    assert result.report.tokens_saved == 0
    assert [d.tokens_before for d in result.report.decisions] == list(map(count_tokens, messages))
    assert all(d.action is Action.KEPT for d in result.report.decisions)


def test_a_block_that_hits_two_limits_has_one_final_decision():
    doc = "Deployment steps for the first run. " * 100
    result = (
        ContextPack(budget=12)
        .add(PackBlock("guide", "knowledge", doc, priority="HIGH", max_tokens=35))
        .compile()
    )
    (decision,) = result.report.decisions
    assert decision.action is Action.TRUNCATED
    assert decision.tokens_before == count_tokens(doc)
    assert decision.tokens_after == count_tokens(result.text) <= 12
    assert result.text and result.text.startswith("Deployment")
    assert result.report.output_tokens == count_tokens(result.text)
    assert json.loads(json.dumps(result.to_json()))["report"]["final_order"] == ["guide"]


def test_capped_then_excluded_block_does_not_claim_it_was_sent():
    pack = ContextPack(budget=count_tokens("keep me"))
    pack.add(PackBlock("extra", "conversation", "history " * 100, priority="low", max_tokens=5))
    pack.add(PackBlock("task", "instructions", "keep me", priority="critical"))
    result = pack.compile()
    assert result.text == "keep me"
    a, b = result.report.decisions
    assert a.action is Action.REMOVED and a.tokens_after == 0
    assert a.tokens_before == count_tokens("history " * 100)
    assert b.action is Action.KEPT


@pytest.mark.parametrize("budget", [0, 1, 2, 4, 8, 17, 64])
@pytest.mark.parametrize("separator", ["", "\n\n---\n\n", "🛠️ 東京 "])
def test_final_text_matches_public_count_across_unicode_boundaries(budget, separator):
    pack = ContextPack(budget=budget, separator=separator)
    pack.add(PackBlock("a", "instructions", "Review", priority="critical"))
    pack.add(PackBlock("b", "knowledge", "開発者 🌍 café " * 9, priority="high", max_tokens=13))
    pack.add(PackBlock("c", "conversation", "Hi", priority="low"))
    result = pack.compile()
    assert "�" not in result.text
    assert not separator or not result.text.endswith(separator)
    assert result.report.output_tokens == count_tokens(result.text) <= budget
    assert result.report.decisions[1].tokens_after <= 13
    assert len(result.report.decisions) == 3
    assert result.report.budget_used_percent <= 100
    assert pack.compile().text == result.text
    assert count_tokens(pack_prompt("Review", "開発者 🌍 café " * 9, "Hi", budget)) <= budget


@pytest.mark.parametrize("limit", [0, -1, 1, 2, 5])
def test_block_caps_include_the_truncation_marker_and_never_add_empty_separators(limit):
    pack = ContextPack(separator="|")
    pack.add(PackBlock("first", "instructions", "First"))
    pack.add(PackBlock("doc", "knowledge", "large payload " * 50, max_tokens=limit))
    result = pack.compile()
    assert result.report.decisions[1].tokens_after <= max(0, limit)
    if limit <= 0:
        assert result.text == "First"
        assert result.report.final_order == ["first"]
        assert result.report.decisions[1].action is Action.REMOVED
    else:
        assert count_tokens(result.text.split("|")[1]) <= limit


def test_special_token_spelling_is_treated_as_literal_user_text():
    content = "Explain the literal <|endoftext|> marker."
    result = pack_prompt(docs=content)
    assert result == content
    assert count_tokens(result) == tokens.count_tokens_uncached(result) > 0


def test_no_tokenizer_estimator_counts_across_join_boundaries(monkeypatch):
    monkeypatch.setattr(tokens, "_FALLBACK_MODE", True)
    monkeypatch.setattr(tokens, "_ENC", None)
    tokens.clear_cache()
    try:
        pack = ContextPack(budget=2, separator=".")
        for i in range(5):
            pack.add(PackBlock(str(i), "unit", "x"))
        result = pack.compile()
        assert result.text == "x.x.x.x.x"
        assert (
            result.report.input_tokens == result.report.output_tokens == count_tokens(result.text)
        )
    finally:
        tokens.clear_cache()


class _ByteEncoder:
    """Exercise real boundary handling in CI without downloading a tokenizer."""

    def __init__(self):
        self.bytes_read = 0

    def encode_ordinary(self, text):
        data = text.encode("utf8")
        self.bytes_read += len(data)
        return data

    def decode(self, data, errors):
        return data.decode("utf8", errors=errors)


def test_overflow_finds_a_later_small_block_without_recounting_every_prefix(monkeypatch):
    encoder = _ByteEncoder()
    monkeypatch.setattr(tokens, "_ENC", encoder)
    pack = ContextPack(separator="|", budget=5003)
    pack.add(PackBlock("instructions", "text", "x" * 5000))
    for i in range(100):
        pack.add(PackBlock(str(i), "text", f"too large {i}"))
    pack.add(PackBlock("tail", "text", "ok"))
    result = pack.compile()
    assert result.report.final_order == ["instructions", "tail"]
    assert result.text.endswith("|ok")
    assert result.report.output_tokens == 5003
    assert encoder.bytes_read < 50000


def test_clipping_omits_partial_utf8_sequence_even_without_optional_dependency(monkeypatch):
    monkeypatch.setattr(tokens, "_ENC", _ByteEncoder())
    pack = ContextPack()
    pack.add(PackBlock("emojis", "text", "ab😎cdef", max_tokens=5))
    result = pack.compile()
    assert result.report.output_tokens <= 5
    assert result.text == "ab..."
    assert result.report.decisions[0].action == Action.COMPACTED


def test_offline_tokenizer_initialization_keeps_the_estimator_available(monkeypatch):
    import sys
    from types import SimpleNamespace

    def offline(name):
        raise OSError("tokenizer data unavailable")

    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=offline))
    monkeypatch.setattr(tokens, "_FALLBACK_MODE", False)
    monkeypatch.setattr(tokens, "_ENC", None)
    assert tokens.tokenizer_name() is None
    assert pack_prompt(system="abcdefgh", budget=1).startswith("abcd")
