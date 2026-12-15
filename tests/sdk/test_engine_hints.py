# SPDX-License-Identifier: Apache-2.0
"""Code and the instructions needed to use it should survive prompt compaction."""

import sys
import types

import pytest

from tokenpak import HeuristicEngine
from tokenpak.compression.engines import get_engine
from tokenpak.compression.engines.base import CompactionHints


@pytest.fixture
def engine():
    return HeuristicEngine()


@pytest.mark.parametrize("fence", ["```", "~~~", "````"])
def test_fenced_code_survives_prose_pressure_without_reindentation(engine, fence):
    code = f"{fence}python\r\ndef run():\r\n    return 42\r\n{fence}"
    text = "Earlier observations. " * 35 + "\n" + code + "\n" + "old trace\n" * 50
    result = engine.compact(text, CompactionHints(target_tokens=19))
    assert code in result
    assert len(result) <= 19 * 4


def test_inner_shorter_fence_is_part_of_the_code(engine):
    code = "````md\n```py\n" + "    x = 42\n" * 12 + "```\n````"
    assert code in engine.compact("noise " * 100 + "\n" + code, CompactionHints(target_tokens=60))


def test_impossible_required_context_is_explicit(engine):
    code = "```js\nexport function hello() { return 42; }\n```"
    with pytest.raises(ValueError, match="target_tokens"):
        engine.compact(code, CompactionHints(target_tokens=5))
    result = engine.compact(code, CompactionHints(target_tokens=5, keep_code_blocks=False))
    assert len(result) <= 20


def test_protected_lines_include_identifiers_even_when_aggressive(engine):
    text = "trace\n" * 500 + "Source: orders.go:44\nID=A-42\n" + "noise\n" * 10
    hints = CompactionHints(
        target_tokens=12, aggressive=True, preserve_patterns=[r"orders\.\w+", r"ID=(A-\d+)"]
    )
    result = engine.compact(text, hints)
    assert "Source: orders.go:44\nID=A-42" in result
    assert len(result) <= 48


def test_multiline_pattern_and_overlapping_code_are_preserved_once(engine):
    keep = "TODO\n```py\nx = 5\n```"
    hints = CompactionHints(target_tokens=6, preserve_patterns=[r"TODO\n```py", "x = 5"])
    result = engine.compact("old trace " * 100 + "\n" + keep, hints)
    assert keep in result and result.count("x = 5") == 1


def test_heading_and_last_instruction_precede_body(engine):
    text = "Plan. " + "Discussion. " * 90 + "\n## Ship\nRun tests. Report errors."
    result = engine.compact(text, CompactionHints(target_tokens=15, preserve_last_n_sentences=2))
    assert "Plan." in result and "## Ship" in result
    assert result.endswith("Run tests. Report errors.")
    assert len(result) <= 60


def test_header_can_yield_to_the_task(engine):
    text = "Write tests.\n## Observations\n" + "old logs " * 30
    hints = CompactionHints(target_tokens=4, keep_headers=False)
    assert engine.compact(text, hints).startswith("Write tests.")


@pytest.mark.parametrize("bad", [-1, 1.5, True, float("nan"), 2**53])
@pytest.mark.parametrize(
    "field", ["target_tokens", "preserve_first_n_sentences", "preserve_last_n_sentences"]
)
def test_reject_invalid_counts(engine, field, bad):
    with pytest.raises(ValueError, match=field):
        engine.compact("work", CompactionHints(**{field: bad}))


def test_zero_means_no_truncation_and_tiny_target_includes_marker(engine):
    assert engine.compact("", CompactionHints()) == ""
    assert engine.compact("line", CompactionHints(target_tokens=0)) == "line"
    assert len(engine.compact("A long word", CompactionHints(target_tokens=1))) <= 4


def test_preserving_a_sentence_does_not_repeat_it(engine):
    text = "The notes say this. " * 100
    assert engine.compact(text) == "The notes say this."


def test_optional_engine_force_tokens_use_whole_matches(monkeypatch):
    calls = []
    module = types.ModuleType("llmlingua")

    class Compressor:
        def __init__(self, **kwargs):
            pass

        def compress_prompt(self, text, **kwargs):
            calls.append(kwargs)
            return {"compressed_prompt": text}

    module.PromptCompressor = Compressor
    monkeypatch.setitem(sys.modules, "llmlingua", module)
    model = get_engine("llmlingua")
    hints = CompactionHints(target_tokens=5, preserve_patterns=[r"(BUG)-(\d+)"])
    assert model.compact("BUG-12 and BUG-12 were fixed", hints).startswith("BUG-12")
    assert calls[0]["force_tokens"] == ["BUG-12", "BUG-12"]


@pytest.mark.parametrize(
    "failure",
    [
        "FAILED tests/cart.py::test_empty",
        "AssertionError: expected 0 got None",
        "E       assert 19 == 29",
        "[ERROR] cannot build checkout",
        "[12:05:04] ERROR missing basket",
        "npm ERR! test failed",
        "src/cart.ts(33,9): error TS1234",
        "src/cart.ts:33:9: error TS1234",
        "panic: invalid cart",
    ],
)
def test_recognizable_diagnostic_outlives_noisy_setup(engine, failure):
    source = "INFO collecting tests\n" * 40 + failure + "\n" + "INFO cleanup\n" * 80
    assert failure in engine.compact(source)
    for aggressive in (True, False):
        result = engine.compact(source, CompactionHints(target_tokens=12, aggressive=aggressive))
        assert failure in result and len(result) <= 48


def test_recent_diagnostics_follow_required_code_in_priority(engine):
    code = "~~~py\nsubtotal([])\n~~~"
    failure = "TypeError: got None"
    text = "ERROR older problem\n" * 100 + code + "\n" + failure
    result = engine.compact(text, CompactionHints(target_tokens=12))
    assert code in result and failure in result and len(result) <= 48
    tiny = engine.compact(text, CompactionHints(target_tokens=6))
    assert code in tiny and len(tiny) <= 24


def test_text_processor_protects_long_and_unclosed_fences():
    from tokenpak.compression.processors.text import TextProcessor

    processor = TextProcessor()
    inner = "```py\n" + "    line()\n" * 40 + "    assert subtotal([]) == 0\n```"
    for fence in ("~~~~", "````"):
        code = fence + "md\n" + inner + "\n" + fence
        assert processor.process(code) == code
        assert processor.process(code + "\n" + fence + "\n" + inner).endswith(inner)
    assert "Fix empty carts" in processor.process("---\nFix empty carts")
    assert "Source: cart.py:22" in processor.process("Source: cart.py:22")
    assert "title: setup" not in processor.process("---\ntitle: setup\n---\n# Body")


def test_text_processor_keeps_numbered_failures_and_visible_html():
    from tokenpak.compression.processors.text import TextProcessor

    processor = TextProcessor()
    log = "old news\n" * 12 + "12. Critical fix in cart.py\nAssertionError: bad total"
    excerpt = processor.process(log)
    assert "Critical fix" in excerpt and "AssertionError" in excerpt
    html = "<script>hidden()</script><style>button{}</style><b>Cart</b> total"
    assert processor.process(html, "guide.HTML") == "Cart total"


@pytest.mark.parametrize("patterns", [r"BUG-\d+", ["("], [42], ["a{9999999999999}"]])
def test_pattern_options_fail_before_partial_compaction(engine, patterns):
    with pytest.raises(ValueError, match="preserve_patterns"):
        engine.compact("required text", CompactionHints(preserve_patterns=patterns))


@pytest.mark.parametrize("key", ["keep_code_blocks", "keep_headers", "aggressive"])
def test_misleading_truthy_flags_are_rejected(engine, key):
    with pytest.raises(ValueError, match=key):
        engine.compact("title", CompactionHints(**{key: "false"}))


def test_unpunctuated_failure_and_trailing_action_have_space(engine):
    text = "setup\n" * 1200 + "FAILED test_negative_amount\n" + "log\n" * 500 + "Keep refunds."
    result = engine.compact(text, CompactionHints(target_tokens=16, preserve_last_n_sentences=1))
    assert "FAILED test_negative_amount" in result
    assert result.endswith("Keep refunds.") and len(result) <= 64
