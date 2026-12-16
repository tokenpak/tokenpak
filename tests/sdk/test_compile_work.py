# SPDX-License-Identifier: Apache-2.0
"""Legacy content budgets and one-call tokenization work reuse."""

import importlib.util
import sys
from types import SimpleNamespace

import pytest

from tokenpak.compression import pack
from tokenpak.compression.report import Action


@pytest.fixture
def counted(monkeypatch):
    """Give a private module a one-character tokenizer without loading a vocabulary."""
    calls = []

    def encode(text):
        calls.append(text)
        return list(text)

    tokenizer = SimpleNamespace(encode=encode, decode="".join)
    monkeypatch.setitem(
        sys.modules, "tiktoken", SimpleNamespace(encoding_for_model=lambda name: tokenizer)
    )
    name = "tokenpak.compression._sample_counted_pack"
    spec = importlib.util.spec_from_file_location(name, pack.__file__)
    copy = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, copy)
    spec.loader.exec_module(copy)
    return copy, calls


def test_repeated_content_is_counted_once_per_call(counted):
    module, calls = counted
    value = "tests failed at example.py:27"
    context = module.ContextPack(budget=100)
    for name in ("a", "b", "c"):
        context.add(module.PackBlock(name, "log", value, max_tokens=5))
    for n in [1, 2]:
        result = context.compile()
        assert calls.count(value) == n
        assert calls.count("tests...") == n
        assert result.text == context.separator.join(["tests..."] * 3)
        assert result.report.output_tokens == 24
        assert result.report.input_tokens == len(value) * 3
        assert [item.action for item in result.report.decisions] == [Action.COMPACTED] * 3


def test_different_caps_and_edits_cannot_reuse_an_old_excerpt(counted):
    module, _ = counted
    context = module.ContextPack(budget=100)
    first = module.PackBlock("A", "log", "0123456789", max_tokens=3)
    context.add(first)
    context.add(module.PackBlock("B", "log", first.content, max_tokens=6))
    assert context.compile().text == "012345..." + context.separator + "012..."
    first.content = "abcde"
    assert context.compile().text == "012345..." + context.separator + "abc..."


def test_priority_ties_and_receipt_order(counted):
    module, _ = counted
    context = module.ContextPack(budget=8)
    for name, priority in (("a", "high"), ("b", "critical"), ("c", "high"), ("d", "low")):
        context.add(module.PackBlock(name, "code", name * 4, priority=priority))
    compiled = context.compile()
    assert compiled.text == "bbbb" + context.separator + "cccc"
    assert compiled.report.final_order == ["b", "c"]
    assert [(d.block_id, d.action) for d in compiled.report.decisions] == [
        ("a", Action.REMOVED),
        ("b", Action.KEPT),
        ("c", Action.KEPT),
        ("d", Action.REMOVED),
    ]


def test_legacy_repeat_ids_keep_their_output_order(counted):
    module, _ = counted
    context = module.ContextPack(budget=100)
    for label, content, priority in (
        ("a", "first", "critical"),
        ("b", "other", "medium"),
        ("a", "third", "low"),
    ):
        context.add(module.PackBlock(label, "code", content, priority=priority))
    result = context.compile()
    assert result.report.final_order == ["b", "a", "a"]
    assert result.text == context.separator.join(["other", "first", "third"])
    assert [d.block_id for d in result.report.decisions] == ["b", "a", "a"]


def test_quality_filter_does_not_prepare_discarded_excerpts(counted):
    module, calls = counted
    context = module.ContextPack()
    context.add(module.PackBlock("a", "code", "discard", quality=0.0, max_tokens=2))
    assert context.compile().text == ""
    assert calls == ["discard"]


def test_empty_legacy_pack(counted):
    module, calls = counted
    result = module.ContextPack().compile()
    assert result.text == ""
    assert not result.report.decisions
    assert result.report.output_tokens == 0
    assert not calls
