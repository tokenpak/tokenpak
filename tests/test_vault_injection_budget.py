# SPDX-License-Identifier: Apache-2.0
"""Retrieval must measure what the user actually sends."""

import copy
import json
import re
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


def _proxy(monkeypatch, limit, glossary, index, *, skeleton=False, counter=len):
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
    monkeypatch.setattr(vault_bridge, "count_tokens", counter)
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


def test_a_join_that_costs_one_more_token_keeps_the_glossary(monkeypatch):
    budgets = []

    def compile_injection(query, budget, **kwargs):
        budgets.append(budget)
        return "a" * (4 * budget + 3), 1, ["a.md"]

    index = SimpleNamespace(available=True, compile_injection=compile_injection)
    quarter = lambda text: len(text) // 4  # noqa: E731 - rounds each part down
    _, (_, used, refs, text) = _proxy(monkeypatch, 20, "g" * 9, index, counter=quarter)
    assert budgets == [18, 17] and refs == ["a.md"]
    assert text == "g" * 9 + "\n\n" + "a" * 71 and used == quarter(text) == 20

    # A backend that ignores the smaller budget still keeps its ranked sources.
    fixed = SimpleNamespace(available=True, compile_injection=lambda *a, **k: ("a" * 75, 1, ["a"]))
    _, (_, used, refs, text) = _proxy(monkeypatch, 20, "g" * 9, fixed, counter=quarter)
    assert (text, used, refs) == ("a" * 75, 18, ["a"])


def test_no_retrieval_when_glossary_consumes_the_budget(monkeypatch):
    index = SimpleNamespace(available=True)
    _, (_, used, refs, text) = _proxy(monkeypatch, 20, "g" * 20, index)
    assert text == "g" * 20 and used == 20 and refs == []
    body, result = _proxy(monkeypatch, 0, "g" * 20, index)
    assert result == (body, 0, [], "")


# ---------------------------------------------------------------------------
# Review follow-ups: Claude Code splice, special tokens, large sources, SQLite
# ---------------------------------------------------------------------------

_SPECIAL = "<|endoftext|>"


class _TiktokenLike:
    """Refuse special-token text in encode() as tiktoken does. Count runs otherwise."""

    def encode(self, text, **kwargs):
        if _SPECIAL in text:
            raise ValueError("Encountered text corresponding to disallowed special token")
        return self.encode_ordinary(text)

    def encode_ordinary(self, text):
        return re.findall(r"\S+|\s+", text)


def _ordinary_count(text):
    return len(_TiktokenLike().encode_ordinary(text))


def _cut_word_count(text):
    # "testing" is one token. Every other character, so a cut "testin", costs one each.
    return len(re.findall(r"testing|.", text, re.S))


def _claude_code(monkeypatch, limit, injection, sources, *, question=None, system=True):
    from tokenpak.proxy import bootstrap, vault_bridge
    from tokenpak.proxy import config as proxy_config
    from tokenpak.proxy.pipeline import process_request
    from tokenpak.proxy.request import ROUTE_CLAUDE_CODE, ProxyRequest
    from tokenpak.proxy.route_policy import get_policy
    from tokenpak.proxy.server import _read_injection_receipt

    def compile_injection(query, budget, **kwargs):
        return injection, _cut_word_count(injection), list(sources)

    index = SimpleNamespace(available=True, compile_injection=compile_injection)
    monkeypatch.setattr(proxy_config, "VAULT_INJECTION_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "INJECT_BUDGET", limit)
    monkeypatch.setattr(vault_bridge, "count_tokens", _cut_word_count)
    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: index)
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)
    monkeypatch.setattr(bootstrap, "SEMANTIC_SCORER", None, raising=False)
    monkeypatch.setattr(bootstrap, "SESSION", {})
    question = question or "Find the release notes for the vault budget feature, please."
    body = {
        "model": "claude-test",
        "max_tokens": 32,
        "messages": [{"role": "user", "content": question}],
    }
    if system:
        body["system"] = [{"type": "text", "text": "stable"}]
    original = json.dumps(body).encode()
    request = ProxyRequest(
        method="POST", url="https://api.anthropic.com/v1/messages", headers={}, body=original
    )
    result = process_request(
        request, get_policy(ROUTE_CLAUDE_CODE), route=ROUTE_CLAUDE_CODE, client_has_auth=True
    )
    blocks = json.loads(result.request.body).get("system", [])
    sent = blocks[-1]["text"] if len(blocks) > 1 else ""
    if not sent:
        assert result.request.body == original
    return sent, _read_injection_receipt(result)


_LABEL_A = "\n\n## Retrieved Context\n--- [a.md] (relevance: 4.0) ---\n"


def test_claude_code_splice_recounts_a_word_cut_by_the_character_limit(monkeypatch):
    injection = _LABEL_A + "x" * (2001 - len(_LABEL_A) - len(" testing")) + " testing"
    assert len(injection) == 2001 and _cut_word_count(injection[:2000]) == 2000
    budget = _cut_word_count(injection)
    sent, (used, sources, reason) = _claude_code(monkeypatch, budget, injection, ["a.md"])
    assert injection.startswith(sent) and len(sent) <= 2000
    assert used == _cut_word_count(sent) <= budget
    assert (sources, reason) == ("a.md", "")


def test_claude_code_receipt_names_only_sources_whose_label_was_sent(monkeypatch):
    second = "\n\n--- [b.md] (relevance: 3.0) ---\nlater"
    injection = _LABEL_A + "x" * (1990 - len(_LABEL_A)) + second
    sent, (used, sources, _) = _claude_code(monkeypatch, 10_000, injection, ["a.md", "b.md"])
    assert sent == injection[:2000] and used == len(sent) == 2000
    assert sources == "a.md"
    whole = injection[:1960] + second
    sent, (used, sources, _) = _claude_code(monkeypatch, 10_000, whole, ["a.md", "b.md"])
    assert sent == whole and used == len(whole) and sources == "a.md,b.md"


@pytest.mark.parametrize(
    "kwargs", [{"question": "Short question?"}, {"system": False}], ids=["short", "no-system"]
)
def test_claude_code_receipt_is_zero_when_nothing_is_spliced(monkeypatch, kwargs):
    sent, receipt = _claude_code(monkeypatch, 500, _LABEL_A + "note", ["a.md"], **kwargs)
    assert sent == "" and receipt == (0, "", "")


def test_special_token_text_in_a_note_counts_as_ordinary_text(monkeypatch):
    from tokenpak.core import tokens
    from tokenpak.proxy import token_cache

    monkeypatch.setattr(tokens, "_get_encoder", lambda: _TiktokenLike())
    rows = [row("a.md", "alpha " * 50, 9.0), row("b.md", f"quoted {_SPECIAL} marker", 1.0)]
    text, used, refs = inject_retrieved_context(rows, 150)
    assert refs == ["a.md", "b.md"] and _SPECIAL in text
    assert used == _ordinary_count(text) <= 150
    index = SimpleNamespace(
        search=lambda *args, **kwargs: [({"block_id": "b", "source_path": "b.md"}, 1.0)],
        _get_content=lambda key: _SPECIAL,
    )
    text, used, refs = vault_index.VaultIndex.compile_injection(index, "q", budget=150)
    assert refs == ["b.md"] and used == _ordinary_count(text)
    assert token_cache._token_count_cached(_SPECIAL + " x", _TiktokenLike()) == 3


def test_sources_that_cannot_fit_are_never_measured_whole():
    measured = []

    def counter(text):
        measured.append(len(text))
        return len(text)

    first = row("a.md", "a" * 60, 9.0)
    huge = [row(f"{n}.md", "b" * 5_000_000, 1.0) for n in range(4)]
    complete, used, _ = inject_retrieved_context([first], 1000, counter)
    measured.clear()
    assert inject_retrieved_context([first, *huge], used + 1, counter) == (
        complete,
        used,
        ["a.md"],
    )
    assert max(measured) < 1000

    measured.clear()
    text, used, refs = _compile_from_results(huge, 4000, counter)
    assert refs == ["0.md"] and used == len(text) == 4000 and text.endswith("…")
    assert max(measured) < 50_000

    measured.clear()
    schema = row("s.md", "short body", 1.0, metadata={"schema": {"text": "c" * 5_000_000}})
    text, used, refs = inject_retrieved_context([schema], 4000, counter, intent="summarize")
    assert refs == ["s.md"] and text.endswith("short body") and used == len(text)
    assert max(measured) < 50_000


class _EmptyCallableDict(dict):
    def __call__(self, text):
        return byte_count(text)


@pytest.mark.parametrize("render", [inject_retrieved_context, _compile_from_results])
def test_a_falsy_custom_counter_is_still_used(render):
    counter = _EmptyCallableDict()
    assert not counter
    text, used, refs = render([row("a.md", "é" * 400)], 100, counter)
    assert refs == ["a.md"] and used == byte_count(text) <= 100


def _needle_vault(tmp_path):
    from tokenpak.vault.sqlite_backend import SQLiteRetrievalBackend

    (tmp_path / "blocks").mkdir()
    blocks = {}
    notes = [("n", "needle.md", "needle " * 3999)]
    notes += [(f"f{n}", f"f{n}.md", f"filler words {n}") for n in range(9)]
    for key, path, text in notes:
        (tmp_path / "blocks" / f"{key}.txt").write_text(text, encoding="utf-8")
        blocks[key] = {"source_path": path, "raw_tokens": 1}
    (tmp_path / "index.json").write_text(json.dumps({"blocks": blocks}), encoding="utf-8")
    backend = SQLiteRetrievalBackend(str(tmp_path))
    backend.maybe_reload()
    assert backend.available
    return backend


def test_sqlite_backend_fits_the_shared_rendering(tmp_path, monkeypatch):
    from tokenpak.vault.search import _default_counter

    backend = _needle_vault(tmp_path)
    text, used, refs = backend.compile_injection("needle", budget=4000)
    assert refs == ["needle.md"] and text.endswith("…")
    assert used == _default_counter()(text) <= 4000
    assert backend.compile_injection("needle", budget=0) == ("", 0, [])

    from tokenpak.proxy import vault_bridge

    monkeypatch.setattr(vault_bridge, "INJECT_BUDGET", 4000)
    monkeypatch.setattr(vault_bridge, "TERM_RESOLVER_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", False)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: backend)
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: None)
    from tokenpak.proxy import bootstrap
    from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter

    monkeypatch.setattr(bootstrap, "SEMANTIC_SCORER", None, raising=False)
    monkeypatch.setattr(bootstrap, "SESSION", {})
    body = json.dumps(
        {"model": "m", "max_tokens": 8, "messages": [{"role": "user", "content": "needle"}]}
    ).encode()
    _, injected, sources, injection = vault_bridge._retrieve_vault_context_with_text(
        body, adapter=AnthropicAdapter()
    )
    assert (injection, sources) == (text, ["needle.md"])
    assert injected == vault_bridge.count_tokens(text) <= 4000


# ---------------------------------------------------------------------------
# Second review: same results as origin/main where main was right
# ---------------------------------------------------------------------------


def _complete(path, content, score=4.0):
    return f"\n\n## Retrieved Context\n--- [{path}] (relevance: {score:.1f}) ---\n{content}"


def _cut_cost_contents():
    # A window that ends inside "testing" costs more than the whole note does.
    import random

    rng = random.Random(773)
    contents = ["testing " * n + "testing" for n in range(8, 80)]
    pieces = ["testing", " ", "x", "\n", "testing testing"]
    contents += ["".join(rng.choices(pieces, k=rng.randint(10, 120))) for _ in range(150)]
    return contents


@pytest.mark.parametrize("render", [inject_retrieved_context, _compile_from_results])
def test_a_complete_note_that_fits_is_kept_whole_as_on_main(render):
    """origin/main kept every complete note that fitted. Keep the same result."""
    header = _cut_word_count("\n\n## Retrieved Context\n")
    checked = 0
    for content in _cut_cost_contents():
        complete = _complete("notes.md", content)
        whole = _cut_word_count(complete)
        for budget in range(whole, whole + 4):
            if budget - header < 50:
                continue  # main sent nothing when fewer than 50 tokens remained
            result = render([row("notes.md", content)], budget, _cut_word_count)
            assert result == (complete, whole, ["notes.md"]), (content, budget)
            checked += 1
        text, used, _ = render([row("notes.md", content)], whole - 1, _cut_word_count)
        assert used == (_cut_word_count(text) if text else 0) <= whole - 1
    assert checked > 800


def test_overview_requests_count_a_bounded_part_of_large_notes(monkeypatch):
    from tokenpak.vault import search

    measured = []

    def counter(text):
        measured.append(len(text))
        return len(text) // 4

    body = "# Errors\n" + "File not found in the rollout log.\n" * 140_000
    rows = [row(f"{n}.log", body, 5.0 - n) for n in range(5)]
    text, used, refs = inject_retrieved_context(rows, 4000, counter, intent="summarize")
    assert refs == [f"{n}.log" for n in range(5)] and used == counter(text) <= 4000
    assert len(body) > 4_000_000 and max(measured) < 250_000

    # The sample changes no choice that a complete count would make.
    small = "# Setup\n" + "install the tools\n" * 400 + "# Usage\n" + "run the job\n" * 400
    for content in (small, body):
        for intent in ("summarize", "give me an overview", "raw text"):
            rows = [row("a.md", content), row("b.md", small, 2.0)]
            sampled = inject_retrieved_context(rows, 4000, counter, intent=intent)
            monkeypatch.setattr(search, "_sampled", lambda count: count)
            exact = inject_retrieved_context(rows, 4000, counter, intent=intent)
            monkeypatch.undo()
            assert sampled == exact, intent


def test_claude_code_keeps_the_sources_of_another_backend_format(monkeypatch):
    injection = "Source: rollout.md\n" + "x" * (2001 - len("Source: rollout.md\n"))
    sent, (used, sources, _) = _claude_code(monkeypatch, 10_000, injection, ["rollout.md"])
    assert sources == "rollout.md"  # as on main
    assert sent == injection[:2000] and used == 2000
    two = "Source: a.md\nalpha\n\nSource: b.md\n" + "y" * 1990
    sent, (_, sources, _) = _claude_code(monkeypatch, 10_000, two, ["a.md", "b.md"])
    assert sources == "a.md,b.md"  # as on main
    assert sent == two[:2000]


@pytest.mark.parametrize("extra", [0, 1, 150])
def test_claude_code_receipt_matches_main_while_every_source_is_sent(monkeypatch, extra):
    """origin/main reported every listed source. That stays while each one is sent."""
    second = "\n\n--- [b.md] (relevance: 3.0) ---\n" + "later " * 35
    filler = "x" * (2000 + extra - len(_LABEL_A) - len(second))
    injection = _LABEL_A + filler + second
    sent, (used, sources, _) = _claude_code(monkeypatch, 10_000, injection, ["a.md", "b.md"])
    assert sources == "a.md,b.md"  # as on main
    assert sent == injection[:2000] and used == 2000
