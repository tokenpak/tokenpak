"""Developer path from SDK blocks through rendered text and receipts."""

import json

import pytest

from tokenpak import ContextPack, PackBlock, count_tokens, pack_prompt
from tokenpak.compression.report import Action
from tokenpak.core import tokens


def test_repeated_labels_keep_insertion_order_and_separate_receipts():
    parts = ["first", "next evidence " * 50, "third"]
    pack = ContextPack(separator=" // ")
    for text in parts:
        pack.add(PackBlock("chunk", "source", text))
    result = pack.compile()
    assert result.text == " // ".join(parts)
    assert result.report.final_order == ["chunk"] * 3
    assert [d.tokens_before for d in result.report.decisions] == list(map(count_tokens, parts))
    assert result.report.output_tokens == result.report.input_tokens == count_tokens(result.text)
    assert result.report.tokens_saved == 0


@pytest.mark.parametrize("priority", ["critical", "CRITICAL", "high", "High"])
def test_quality_only_filters_optional_evidence(priority):
    pack = ContextPack().add(PackBlock("rules", "instructions", "Do not edit.", priority, 0.0))
    assert pack.compile().text == "Do not edit."


@pytest.mark.parametrize("limit", [0, 1, 3, 7])
def test_one_decision_after_both_block_cap_and_global_budget(limit):
    source = "return result + 12345\n" * 50
    pack = ContextPack(budget=limit).add(PackBlock("code", "source", source, "high", max_tokens=12))
    result = pack.compile()
    [decision] = result.report.decisions
    assert decision.tokens_before == count_tokens(source)
    assert (
        decision.tokens_after == result.report.output_tokens == count_tokens(result.text) <= limit
    )
    assert decision.action == (Action.TRUNCATED if result.text else Action.REMOVED)
    assert result.report.final_order == (["code"] if result.text else [])


@pytest.mark.parametrize("separator", ["", "\n\n---\n\n", "⬡🪐" * 32])
def test_count_rendered_prompt_including_separators(separator):
    pack = ContextPack(separator=separator)
    for i, text in enumerate(["a", "界", "🌲", "🧪", " ", "def hello():", "x" * 240]):
        pack.add(PackBlock(str(i), "code", text, "high"))
    for budget in range(0, 55):
        pack.budget = budget
        result = pack.compile()
        assert count_tokens(result.text) == result.report.output_tokens <= budget
        assert len(result.report.decisions) == 7
        assert result.report.output_blocks == len(result.report.final_order)
        json.dumps(result.to_json(), allow_nan=False).encode()


def test_strict_critical_overflow_and_explicit_cap():
    pack = ContextPack(budget=4)
    pack.add(
        PackBlock("rules", "instructions", "Keep public API signatures stable. " * 10, "critical")
    )
    with pytest.raises(ValueError, match="critical"):
        pack.compile(strict=True)
    with pytest.raises(ValueError, match="critical"):
        pack_prompt(system="rule " * 100, budget=5, strict=True)
    assert pack.compile().report.decisions[0].action == Action.TRUNCATED
    capped = PackBlock("rules", "instructions", "rule " * 100, "critical", max_tokens=3)
    assert pack.clear().add(capped).compile(strict=True).report.output_tokens <= 3


def test_explicit_zero_cap_does_not_leave_an_empty_segment():
    pack = ContextPack().add(PackBlock("empty", "source", "secret text", max_tokens=0))
    pack.add(PackBlock("task", "code", "return result"))
    result = pack.compile()
    assert result.text == "return result"
    assert result.report.final_order == ["task"]
    assert result.report.decisions[0].action == Action.REMOVED


def test_anthropic_can_include_a_current_user_turn():
    result = ContextPack().add(PackBlock("context", "code", "def add(): pass")).compile()
    assert result.to_anthropic("Explain this code.") == (
        result.text,
        [{"role": "user", "content": "Explain this code."}],
    )
    assert result.to_anthropic() == (result.text, [])


BAD_COUNTS = [True, False, -1, 0.5, float("inf"), float("nan"), 10**400, "unknown", [], {}]


@pytest.mark.parametrize("bad", [None, *BAD_COUNTS])
def test_invalid_budget_is_actionable(bad):
    with pytest.raises(ValueError, match="budget"):
        ContextPack(budget=bad).compile()


@pytest.mark.parametrize("bad", BAD_COUNTS)
def test_invalid_cap_is_actionable(bad):
    with pytest.raises(ValueError, match="max_tokens"):
        ContextPack().add(PackBlock("x", "code", "x", max_tokens=bad)).compile()


@pytest.mark.parametrize(
    "bad", [True, -0.1, 1.01, float("inf"), float("nan"), 10**400, "unknown", [], {}]
)
def test_invalid_ranking_fields_are_actionable(bad):
    with pytest.raises(ValueError, match="quality"):
        ContextPack().add(PackBlock("x", "code", "x", quality=bad)).compile()
    with pytest.raises(ValueError, match="quality_threshold"):
        ContextPack(quality_threshold=bad).compile()


@pytest.mark.parametrize("field", ["id", "type", "content", "priority", "separator"])
@pytest.mark.parametrize("bad", [None, True, [], {}, "\ud800"])
def test_text_errors_identify_the_field_before_rendering(field, bad):
    with pytest.raises(ValueError, match=field):
        pack = ContextPack()
        block = PackBlock("x", "code", "hello")
        setattr(pack if field == "separator" else block, field, bad)
        pack.add(block).compile()


def test_unknown_priority_is_not_silently_demoted():
    with pytest.raises(ValueError, match="priority"):
        ContextPack().add(PackBlock("x", "code", "x", "critcal")).compile()


def test_special_token_spelling_in_source_code_counts_as_text():
    text = 'if tag == "<|endoftext|>": pass'
    assert count_tokens(text) == tokens.count_tokens_uncached(text) > 0
    assert pack_prompt(docs=text) == text


def test_word_boundary_marker_never_exceeds_budget(monkeypatch):
    class Encoder:
        def encode(self, text):
            return list(text.replace("…", "....."))

    tokens.clear_cache()
    monkeypatch.setattr(tokens, "_ENC", Encoder())
    try:
        output, used = tokens.truncate_to_tokens("abcdefghijk kkkkkkk", 12)
        assert used == tokens.count_tokens(output) <= 12
        assert output.startswith("abcdef")
    finally:
        tokens.clear_cache()


def test_unavailable_optional_encoding_falls_back(monkeypatch):
    import sys
    from types import SimpleNamespace

    def unavailable(_name):
        raise OSError("offline tokenizer cache")

    monkeypatch.setitem(sys.modules, "tiktoken", SimpleNamespace(get_encoding=unavailable))
    monkeypatch.setattr(tokens, "_ENC", None)
    monkeypatch.setattr(tokens, "_FALLBACK_MODE", False)
    assert tokens.tokenizer_name() is None
    assert tokens.count_tokens_uncached("12345678") == 2


@pytest.mark.parametrize("use_encoder", [True, False])
def test_counter_does_not_retain_large_log_or_prompt_text(monkeypatch, use_encoder):
    import gc
    import weakref

    class Document(str):
        pass

    class Encoder:
        def encode(self, text):
            return range(len(text))

    monkeypatch.setattr(tokens, "_FALLBACK_MODE", not use_encoder)
    monkeypatch.setattr(tokens, "_ENC", Encoder() if use_encoder else None)
    tokens.clear_cache()
    try:
        log = Document("ERROR message\n" * 8192)
        ref = weakref.ref(log)
        expected = len(log) if use_encoder else len(log) // 4
        assert count_tokens(log) == count_tokens(str(log)) == expected
        del log
        gc.collect()
        assert ref() is None
        info = tokens.cache_info()
        assert info.hits == int(use_encoder)
        assert info.currsize == int(use_encoder)
        assert count_tokens.cache_parameters() == {"maxsize": info.maxsize, "typed": False}
        assert count_tokens.cache_info() == info
    finally:
        count_tokens.cache_clear()


def test_cached_substring_does_not_retain_its_document():
    import gc
    import weakref

    class Snippet(str):
        __hash__ = None

    tokens.clear_cache()
    try:
        excerpt = Snippet("return subtotal")
        excerpt.parent = "large file" * 16384
        ref = weakref.ref(excerpt)
        assert count_tokens(excerpt) == count_tokens("return subtotal")
        del excerpt
        gc.collect()
        assert ref() is None
        assert tokens.cache_info().hits == 1
    finally:
        tokens.clear_cache()


def test_token_counter_lru_eviction_and_concurrent_hits(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setattr(tokens, "_MAX_ENTRIES", 3)
    monkeypatch.setattr(tokens, "_FALLBACK_MODE", True)
    monkeypatch.setattr(tokens, "_ENC", None)
    tokens.clear_cache()
    try:
        for text in ("a", "b", "c", "a", "d", "a", "b"):
            assert count_tokens(text) == 1
        assert tokens.cache_info().hits == 2
        assert tokens.cache_info().currsize == 3
        data = [str(i) * (1 + i % 15) for i in range(200)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            assert list(pool.map(count_tokens, data)) == list(
                map(tokens.count_tokens_uncached, data)
            )
        assert tokens.cache_info().currsize <= 3
        with pytest.raises(TypeError, match="string"):
            count_tokens(b"binary input")
    finally:
        tokens.clear_cache()


def test_repeated_documents_share_one_cut_but_keep_each_source(monkeypatch):
    from tokenpak.compression import pack as module

    calls = []

    def truncate(text, budget):
        calls.append(budget)
        return tokens.truncate_to_tokens(text, budget)

    monkeypatch.setattr(module, "truncate_to_tokens", truncate)
    pack = ContextPack(budget=300)
    for i, cap in enumerate((12, 12, 20, 20)):
        pack.add(PackBlock(str(i), "code", "long example " * 100, max_tokens=cap))
    result = pack.compile()
    assert calls == [12, 20]
    assert result.report.final_order == ["0", "1", "2", "3"]
    assert result.report.output_tokens == count_tokens(result.text)


def test_truncation_preserves_indentation_and_valid_unicode_boundaries(monkeypatch):
    class ByteEncoder:
        def encode(self, text):
            return list(text.encode("utf-8"))

        def decode_bytes(self, ids):
            return bytes(ids)

    monkeypatch.setattr(tokens, "_ENC", ByteEncoder())
    tokens.clear_cache()
    try:
        code = "head\n           expression()"
        prefix, used = tokens.truncate_to_tokens(code, 18)
        assert prefix == code[:18] and used == 18
        text = "patch🙂 log 漢字" * 10
        for limit in range(1, 72):
            prefix, used = tokens.truncate_to_tokens(text, limit)
            assert used == tokens.count_tokens_uncached(prefix) <= limit
            assert text.startswith(prefix.removesuffix("…"))
            assert "\ufffd" not in prefix

        class NonRoundTripping(ByteEncoder):
            def decode_bytes(self, ids):
                return b"wrong codec"

        monkeypatch.setattr(tokens, "_ENC", NonRoundTripping())
        assert tokens.truncate_to_tokens("abcdef", 3) == ("abc", 3)
    finally:
        tokens.clear_cache()


def test_debug_displays_distinguish_the_prompt_from_aggregate_counts():
    from tokenpak import CacheManager

    prompt = "Fix the refund bug"
    result = ContextPack().add(PackBlock("task", "instructions", prompt)).compile()
    assert str(result) == result.to_prompt() == prompt
    with CacheManager() as cache:
        cache.set("current", prompt, layer="volatile")
        cache.set("reference", prompt, layer="stable")
        assert "volatile_size=1" in repr(cache) and "stable_size=1" in repr(cache)
        assert "size=1" in repr(cache.volatile) and "size=1" in repr(cache.stable)
        assert all(prompt not in repr(obj) for obj in (cache, cache.volatile, cache.stable))


def test_default_registry_follows_the_project_home(monkeypatch, tmp_path):
    from pathlib import Path

    from tokenpak import BlockRegistry

    home = tmp_path / "isolated-editor"
    monkeypatch.setenv("TOKENPAK_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    with BlockRegistry() as registry:
        assert Path(registry.db_path) == home / "registry.db"
        assert registry.get_stats()["total_files"] == 0
    assert not (tmp_path / ".tokenpak").exists()
