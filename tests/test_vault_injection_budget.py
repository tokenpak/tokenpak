# SPDX-License-Identifier: Apache-2.0
"""Retrieval must measure what the user actually sends."""

import copy
import json
from types import SimpleNamespace

import pytest

from tokenpak.vault.retrieval import vault_index
from tokenpak.vault.search import _compile_from_results, inject_retrieved_context


def row(path="notes.md", body="hello", score=4.0, **extra):
    return ({"source_path": path, "content": body, "raw_tokens": 1, **extra}, score)


def byte_count(s):
    return len(s.encode("utf-8"))


def joined_cost(s):
    return 1 + len(s) // 6 + 7 * s.count("\n\n")


@pytest.mark.parametrize("counter", [len, byte_count, joined_cost])
def test_complete_injection_at_every_boundary(counter):
    rows = [row("a.md", "東🍵" * 15), row("b.md", "left\nright"), row("x", "x", 2.5)]
    original = copy.deepcopy(rows)
    expected, count, refs = inject_retrieved_context(rows, 1000, counter)
    assert refs == ["a.md", "b.md", "x"]
    assert count == counter(expected)
    for limit in range(-1, count + 2):
        result = inject_retrieved_context(rows, limit, counter)
        text, used, sources = result
        assert used == (counter(text) if text else 0)
        assert used <= max(0, limit)
        assert bool(text) == bool(sources)
        assert text.count("(relevance: ") == len(sources)
        assert all(f"--- [{source}] " in text for source in sources)
        assert result == inject_retrieved_context(rows[::-1], limit, counter)
        assert result == _compile_from_results(rows, limit, counter)
        if limit >= count:
            assert text == expected
    assert rows == original


def test_short_paths_still_fit_without_fabricating_empty_sections():
    rows = [row("very_long/" * 1000, "a", 10.0), row("empty", " \n"), row("x", "x", 1.0)]
    expected = "\n\n## Retrieved Context\n--- [x] (relevance: 1.0) ---\nx"
    assert inject_retrieved_context(rows, len(expected), len) == (expected, len(expected), ["x"])
    assert inject_retrieved_context(rows, len(expected) - 1, len) == ("", 0, [])


def test_augment_keeps_its_own_order_and_ignores_stale_sizes():
    rows = [row("z", "A", 1.0), row("a", "B" * 800, 2.0)]
    text, used, refs = _compile_from_results(rows, 110, len)
    assert refs == ["z", "a"]
    assert used == len(text) == 110
    assert text.index("[z]") < text.index("[a]") and text.endswith("…")


@pytest.mark.parametrize(
    "intent", ["raw text", "cite line 8", "quote the exact details", "code review"]
)
def test_precision_request_bypasses_both_summary_layers(intent):
    body = "# Topic\n" + "precise " * 90 + "required detail"
    entry = row(body=body, metadata={"schema": {"a": "value"}})
    text, used, _ = inject_retrieved_context([entry], 1200, len, intent=intent)
    assert text.endswith(body) and used == len(text)


def test_never_send_a_json_fragment():
    schema = {"title": "東京", "detail": "data" * 100}
    entry = row(body="raw backup", metadata={"schema": schema, "doc_type": "spec"})
    text, used, _ = inject_retrieved_context([entry], 1000, len, "summarize")
    assert json.loads(text.splitlines()[-1])["schema"] == schema
    short, count, _ = inject_retrieved_context([entry], used - 1, len, "summarize")
    assert short.endswith("raw backup") and "schema" not in short
    assert count == len(short) < used
    for bad in (set(), float("nan")):
        schema["title"] = bad
        assert inject_retrieved_context([entry], 1000, len)[0].endswith("raw backup")


def test_index_excerpts_leave_no_trial_strings_in_the_global_token_cache(monkeypatch):
    from tokenpak.core import tokens

    # Keep the probe independent of optional encoder packages and the network.
    monkeypatch.setattr(tokens, "_get_encoder", lambda: None)
    index = SimpleNamespace(
        search=lambda *args, **kwargs: [({"block_id": "a", "source_path": "a"}, 1.0)],
        _get_content=lambda key: "x" * 250_000,
    )
    tokens.clear_cache()
    try:
        text, used, refs = vault_index.VaultIndex.compile_injection(index, "q", budget=98)
        assert refs == ["a"] and text.endswith("…")
        assert used == tokens.count_tokens_uncached(text) <= 98
        assert tokens.cache_info().currsize == 0
    finally:
        tokens.clear_cache()


def test_index_hydrates_only_while_there_is_room(monkeypatch):
    metadata = [({"block_id": key, "source_path": key, "raw_tokens": 1}, 1.0) for key in ("a", "b")]
    calls = []

    class Index:
        def search(self, *args, **kwargs):
            return metadata

        def _get_content(self, key):
            calls.append(key)
            return key * 8000

    monkeypatch.setattr(vault_index, "count_tokens", len)
    compile_notes = vault_index.VaultIndex.compile_injection
    assert compile_notes(Index(), "q", budget=0) == ("", 0, [])
    assert calls == []
    text, used, refs = compile_notes(Index(), "q", budget=98)
    assert calls == refs == ["a"]
    assert used == len(text) == 98 and text.endswith("…")
    assert all("content" not in block for block, _ in metadata)


def _proxy(monkeypatch, limit, glossary, index, *, skeleton=False):
    from tokenpak.proxy import bootstrap, vault_bridge
    from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter

    body = json.dumps(
        {
            "model": "claude-test",
            "max_tokens": 32,
            "messages": [{"role": "user", "content": "Find the release notes for this feature."}],
        }
    ).encode()
    terms = SimpleNamespace(injection_text=glossary, canonical_ids=["term"], tokens_estimate=1)
    resolver = SimpleNamespace(resolve_terms=lambda query: terms)
    monkeypatch.setattr(vault_bridge, "INJECT_BUDGET", limit)
    monkeypatch.setattr(vault_bridge, "count_tokens", len)
    monkeypatch.setattr(vault_bridge, "TERM_RESOLVER_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", skeleton)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: index)
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: resolver)
    monkeypatch.setattr(bootstrap, "SEMANTIC_SCORER", None, raising=False)
    monkeypatch.setattr(bootstrap, "SESSION", {})
    return body, vault_bridge._retrieve_vault_context_with_text(body, adapter=AnthropicAdapter())


def test_proxy_counts_glossary_and_checks_final_transform(monkeypatch):
    from tokenpak.vault import chunk_shaping

    def compile_injection(query, budget, **kwargs):
        assert budget == 32
        return "a" * budget, 1, ["a.md"]

    index = SimpleNamespace(available=True, compile_injection=compile_injection)
    monkeypatch.setattr(chunk_shaping, "_inject_skeleton_into_blocks", lambda text: text + "extra")
    body, (modified, used, refs, text) = _proxy(monkeypatch, 44, "g" * 10, index, skeleton=True)
    assert body != modified and refs == ["a.md"]
    assert text == "g" * 10 + "\n\n" + "a" * 32
    assert used == len(text) == 44


def test_proxy_discards_oversized_external_results_without_phantom_refs(monkeypatch):
    index = SimpleNamespace(
        available=True, compile_injection=lambda *_, **kw: ("a" * 201, 1, ["oversize.md"])
    )
    _, (_, count, refs, text) = _proxy(monkeypatch, 50, "definition", index)
    assert count == len(text) and text == "definition" and refs == []
    body, result = _proxy(monkeypatch, 50, "g" * 51, index)
    assert result == (body, 0, [], "")


def test_no_retrieval_when_glossary_consumes_the_budget(monkeypatch):
    index = SimpleNamespace(available=True)
    _, (_, used, refs, text) = _proxy(monkeypatch, 20, "g" * 20, index)
    assert text == "g" * 20 and used == 20 and refs == []
    body, result = _proxy(monkeypatch, 0, "g" * 20, index)
    assert result == (body, 0, [], "")
