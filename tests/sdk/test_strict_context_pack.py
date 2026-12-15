# SPDX-License-Identifier: Apache-2.0
"""Opt-in whole rendered prompt limits: ContextPack.compile(strict=True)."""

import math

import pytest

from tokenpak import ContextPack, PackBlock, pack_prompt
from tokenpak.compression import _token_budget
from tokenpak.compression.pack import CompiledResult
from tokenpak.core import tokens as core_tokens


class _Encoder:
    """One token per character, with the byte decoder that the prefix path uses."""

    def encode_ordinary(self, text):
        return [ord(c) for c in text]

    def encode(self, text):  # pragma: no cover - only encode_ordinary is used
        raise AssertionError("strict paths must not use encode()")

    def decode_bytes(self, ids):
        return "".join(chr(i) for i in ids).encode("utf-8", "surrogatepass")


@pytest.fixture(params=["chars", "bpe"])
def counter(request, monkeypatch):
    """Run each case with the character fallback and with a tokenizer."""
    if request.param == "chars":
        monkeypatch.setattr(core_tokens, "_get_encoder", lambda: None)
        monkeypatch.setattr(_token_budget, "_get_encoder", lambda: None)
    else:
        enc = _Encoder()
        monkeypatch.setattr(core_tokens, "_get_encoder", lambda: enc)
        monkeypatch.setattr(_token_budget, "_get_encoder", lambda: enc)
    return request.param


def _pack(budget, *blocks, separator="\n\n"):
    pack = ContextPack(budget=budget, separator=separator)
    for block in blocks:
        pack.add(block)
    return pack


def test_rendered_prompt_with_separators_fits(counter):
    blocks = [PackBlock(f"b{i}", "evidence", "x" * 40, priority="medium") for i in range(5)]
    pack = _pack(40, PackBlock("task", "instructions", "y" * 40, priority="critical"), *blocks)
    result = pack.compile(strict=True)
    assert isinstance(result, CompiledResult)
    assert _token_budget.count(result.text) == result.report.output_tokens <= 40
    assert result.report.final_order[0] == "task"
    assert result.text.startswith("y" * 40)
    kept = [d for d in result.report.decisions if d.action.value == "kept"]
    assert [d.block_id for d in kept] == result.report.final_order


def test_critical_blocks_are_never_cut_by_the_total_limit(counter):
    critical = PackBlock("test", "code", "assert cart([]) == 0\n" * 10, priority="critical")
    budget = _token_budget.count(critical.content)
    pack = _pack(budget, critical, PackBlock("notes", "context", "z" * 400, priority="high"))
    result = pack.compile(strict=True)
    assert critical.content in result.text
    with pytest.raises(ValueError, match="critical blocks need"):
        _pack(budget - 1, critical).compile(strict=True)


def test_exact_boundary_and_one_over(counter):
    a = PackBlock("a", "code", "a" * 16, priority="critical")
    b = PackBlock("b", "code", "b" * 16, priority="critical")
    exact = _token_budget.count("a" * 16 + "\n\n" + "b" * 16)
    assert _pack(exact, a, b).compile(strict=True).report.output_tokens == exact
    with pytest.raises(ValueError, match="critical blocks need"):
        _pack(exact - 1, a, b).compile(strict=True)


def test_reports_count_whole_input_and_output(counter):
    pack = _pack(
        1000,
        PackBlock("a", "code", "alpha " * 10, priority="critical"),
        PackBlock("b", "context", "beta " * 10, priority="low", max_tokens=2),
    )
    report = pack.compile(strict=True).report
    joined = pack.separator.join(["alpha " * 10, "beta " * 10])
    if counter == "bpe":
        assert report.input_tokens == _token_budget.count(joined)
    else:
        assert report.input_tokens == max(1, len(joined) // 4)
    decision = report.decisions[1]
    assert decision.action.value == "compacted"
    assert decision.tokens_after <= 2
    assert report.to_json()["summary"]["output_tokens"] == report.output_tokens


def test_high_block_is_cut_to_fill_the_rest_and_never_split_a_code_point(counter):
    text = "é🍓漢" * 50
    pack = _pack(
        30,
        PackBlock("task", "instructions", "fix", priority="critical"),
        PackBlock("doc", "knowledge", text, priority="high"),
    )
    result = pack.compile(strict=True)
    assert result.report.output_tokens <= 30
    result.text.encode("utf-8")  # no lone surrogate from a split pair
    cut = result.text.split("\n\n", 1)[1]
    assert text.startswith(cut.rstrip("…")) and cut


def test_quality_filters_only_optional_blocks(counter):
    pack = _pack(
        100,
        PackBlock("c", "code", "keep", priority="critical", quality=0.0),
        PackBlock("m", "evidence", "drop", priority="medium", quality=0.1),
    )
    result = pack.compile(strict=True)
    assert result.text == "keep"
    assert [d.action.value for d in result.report.decisions] == ["kept", "removed"]


def test_repeated_labels_keep_separate_receipts(counter):
    pack = _pack(
        100,
        PackBlock("chunk", "code", "one", priority="critical"),
        PackBlock("chunk", "code", "two", priority="critical"),
    )
    result = pack.compile(strict=True)
    assert result.text == "one\n\ntwo"
    assert len(result.report.decisions) == 2


def test_special_token_spellings_are_literal_text(counter):
    text = "print('<|endoftext|>')"
    result = _pack(100, PackBlock("s", "code", text, priority="critical")).compile(strict=True)
    assert result.text == text


@pytest.mark.parametrize(
    "budget", [None, True, False, -1, 0.5, math.inf, math.nan, 10**400, 2**53, "8", "unknown"]
)
def test_invalid_budget_is_refused(budget):
    with pytest.raises(ValueError, match="budget"):
        ContextPack(budget=budget).compile(strict=True)


@pytest.mark.parametrize("cap", [True, -1, 0.5, math.inf, math.nan, 10**400, "2", object()])
def test_invalid_block_cap_is_refused(cap):
    pack = _pack(10, PackBlock("a", "code", "x", max_tokens=cap))
    with pytest.raises(ValueError, match="max_tokens"):
        pack.compile(strict=True)


@pytest.mark.parametrize("value", [True, -0.1, 1.01, math.inf, math.nan, 10**400, "0.5", None])
def test_invalid_quality_fields_are_refused(value):
    with pytest.raises(ValueError, match="quality_threshold"):
        ContextPack(budget=10, quality_threshold=value).compile(strict=True)
    if value is not None:
        with pytest.raises(ValueError, match="quality"):
            _pack(10, PackBlock("a", "code", "x", quality=value)).compile(strict=True)


@pytest.mark.parametrize("bad", [None, True, 3, b"x", object(), "\ud800"])
@pytest.mark.parametrize("field", ["id", "type", "content", "priority"])
def test_text_fields_name_the_field(bad, field):
    values = {"id": "a", "type": "code", "content": "x", "priority": "high", field: bad}
    pack = _pack(10, PackBlock(**values))
    with pytest.raises(ValueError, match=field):
        pack.compile(strict=True)


@pytest.mark.parametrize("bad", [None, 3, "\ud800"])
def test_separator_must_be_text(bad):
    with pytest.raises(ValueError, match="separator"):
        _pack(10, PackBlock("a", "code", "x"), separator=bad).compile(strict=True)


@pytest.mark.parametrize("priority", ["urgent", "", " critical"])
def test_unknown_priority_is_refused(priority):
    with pytest.raises(ValueError, match="priority must be"):
        _pack(10, PackBlock("a", "code", "x", priority=priority)).compile(strict=True)


@pytest.mark.parametrize("strict", [1, 0, "yes", None, []])
def test_strict_flag_must_be_boolean(strict):
    with pytest.raises(ValueError, match="strict must be a boolean"):
        ContextPack(budget=10).compile(strict=strict)
    with pytest.raises(ValueError, match="strict must be a boolean"):
        pack_prompt(system="s", strict=strict)


def test_empty_pack_and_empty_blocks():
    assert ContextPack(budget=0).compile(strict=True).text == ""
    result = _pack(5, PackBlock("e", "code", "", priority="critical")).compile(strict=True)
    assert result.text == "" and result.report.decisions[0].action.value == "removed"


def test_pack_prompt_strict_refuses_cut_system_text_and_names_fields(counter):
    system = "Keep refunds negative. " * 20
    with pytest.raises(ValueError, match="critical"):
        pack_prompt(system=system, budget=10, strict=True)
    budget = _token_budget.count(system)
    assert pack_prompt(system=system, history="old " * 100, budget=budget, strict=True) == system
    for name in ("system", "docs", "history"):
        with pytest.raises(ValueError, match=name):
            pack_prompt(**{name: "\ud800"}, strict=True)
        with pytest.raises(ValueError, match=name):
            pack_prompt(**{name: 5}, strict=True)


def test_to_anthropic_user_turn():
    compiled = _pack(10, PackBlock("a", "code", "ctx")).compile()
    assert compiled.to_anthropic() == ("ctx", [])
    assert compiled.to_anthropic(None) == ("ctx", [])
    assert compiled.to_anthropic("Explain") == ("ctx", [{"role": "user", "content": "Explain"}])
    for bad in (5, b"x", "\ud800", True, ["Explain"]):
        with pytest.raises(ValueError, match="user must be"):
            compiled.to_anthropic(bad)
    # The Messages API refuses an empty user turn.
    for empty in ("", "  \n"):
        with pytest.raises(ValueError, match="user must not be empty"):
            compiled.to_anthropic(empty)
