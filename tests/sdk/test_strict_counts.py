# SPDX-License-Identifier: Apache-2.0
"""Strict prompts must be re-counted only when rendered boundaries can change."""

from __future__ import annotations

import pytest

from tokenpak import ContextPack, PackBlock
from tokenpak.compression import _token_budget
from tokenpak.core import tokens


class _Counter:
    def __init__(self):
        self.calls = []

    def encode(self, text):
        self.calls.append(text)
        return list(text)


@pytest.fixture
def counter(monkeypatch):
    counter = _Counter()
    monkeypatch.setattr(tokens, "_get_encoder", lambda: counter)
    monkeypatch.setattr(_token_budget, "_get_encoder", lambda: counter)
    return counter


def _compile(texts, budget=1000, cap=None, priority="medium"):
    pack = ContextPack(budget=budget, separator="|")
    for text in texts:
        pack.add(PackBlock("repeated", "code", text, priority=priority, max_tokens=cap))
    return pack.compile(strict=True)


def test_each_compile_counts_its_own_repeated_text(counter):
    for _ in range(2):
        result = _compile(["kept"] * 4)
        assert [d.tokens_after for d in result.report.decisions] == [4] * 4
        assert result.text == "kept|kept|kept|kept"
        assert result.report.input_tokens == result.report.output_tokens == len(result.text)
    assert counter.calls == ["kept", result.text] * 2


def test_no_extra_pass_over_single_capped_source(counter):
    source = "0123456789" * 32
    result = _compile([source], cap=3)
    assert (result.text, result.report.input_tokens, result.report.output_tokens) == ("012", 320, 3)
    assert counter.calls.count(source) == 1


def test_fitting_uses_verified_prompt_once(counter):
    result = _compile(["one", "two", "three"], budget=7)
    assert result.text == "one|two"
    assert result.report.output_tokens == 7
    assert counter.calls.count(result.text) == 1


def test_required_prefix_does_not_get_reencoded(counter):
    pack = ContextPack(budget=3, separator="|")
    pack.add(PackBlock("task", "code", "one", priority="critical"))
    pack.add(PackBlock("x", "code", "two"))
    result = pack.compile(strict=True)
    assert (result.text, result.report.output_tokens) == ("one", 3)
    assert counter.calls.count("one") == 1


def test_fitting_keeps_last_verified_prefix(counter):
    original = counter.encode

    def more_at_boundary(text):
        return original(text) + [0] * (3 if text.endswith("|C") else 0)

    counter.encode = more_at_boundary
    result = _compile(["A", "B", "C", "D"], budget=5)
    assert result.text == "A|B"
    assert result.report.output_tokens == 3
    assert counter.calls.count("A|B") == 1
    assert [d.tokens_after for d in result.report.decisions] == [1, 1, 0, 0]


def test_unhashable_subclasses_can_still_use_caps(counter):
    class Text(str):
        __hash__ = None

    class Limit(int):
        __hash__ = None

    result = _compile([Text("abcde"), "fghij"], cap=Limit(3))
    assert result.text == "abc|fgh"
    assert result.report.input_tokens == 11
    assert result.report.output_tokens == 7
