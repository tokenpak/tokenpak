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


@pytest.mark.parametrize("intent", ["give the exact text", "quote the details", "verbatim"])
def test_precision_request_sends_the_source_text(intent):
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


def _proxy(
    monkeypatch,
    limit,
    glossary,
    index,
    *,
    skeleton=False,
    counter=len,
    body=None,
    adapter=None,
    scorer=None,
):
    from tokenpak.proxy import bootstrap, vault_bridge
    from tokenpak.proxy.adapters.anthropic_adapter import AnthropicAdapter

    body = (
        body
        or json.dumps(
            {
                "model": "claude-test",
                "max_tokens": 32,
                "messages": [
                    {"role": "user", "content": "Find the release notes for this feature."}
                ],
            }
        ).encode()
    )
    terms = SimpleNamespace(injection_text=glossary, canonical_ids=["term"], tokens_estimate=1)
    resolver = SimpleNamespace(resolve_terms=lambda query: terms)
    monkeypatch.setattr(vault_bridge, "INJECT_BUDGET", limit)
    monkeypatch.setattr(vault_bridge, "count_tokens", counter)
    monkeypatch.setattr(vault_bridge, "TERM_RESOLVER_ENABLED", True)
    monkeypatch.setattr(vault_bridge, "SKELETON_ENABLED", skeleton)
    monkeypatch.setattr(vault_bridge, "get_vault_index", lambda: index)
    monkeypatch.setattr(vault_bridge, "get_term_resolver", lambda: resolver)
    monkeypatch.setattr(bootstrap, "SEMANTIC_SCORER", scorer, raising=False)
    monkeypatch.setattr(bootstrap, "SESSION", {})
    return body, vault_bridge._retrieve_vault_context_with_text(
        body, adapter=adapter or AnthropicAdapter()
    )


def _external(rows, counter):
    """A backend with its own compiler, which fits the budget that it is given."""
    return SimpleNamespace(
        available=True,
        compile_injection=lambda query, budget, **kw: _compile_from_results(rows, budget, counter),
    )


def _built_in(rows):
    from tokenpak.proxy.vault_bridge import VaultIndex

    class Index(VaultIndex):
        available = True

        def __init__(self):
            pass

        def _search(self, *args, **kwargs):
            return rows

    return Index()


def _text_adapters():
    from tokenpak.proxy.adapters.grok_adapter import GrokAdapter
    from tokenpak.proxy.adapters.openai_chat_adapter import OpenAIChatAdapter
    from tokenpak.proxy.adapters.openai_codex_responses_adapter import (
        OpenAICodexResponsesAdapter,
    )
    from tokenpak.proxy.adapters.openai_responses_adapter import OpenAIResponsesAdapter
    from tokenpak.proxy.custom_providers import _make_custom_adapter

    provider = SimpleNamespace(name="mine", endpoint="https://example.test", format="openai-chat")
    custom = _make_custom_adapter(provider, hostname_unique=True, authority_unique=True)
    return [
        GrokAdapter(),
        OpenAIChatAdapter(),
        OpenAICodexResponsesAdapter(),
        OpenAIResponsesAdapter(),
        custom(OpenAIChatAdapter(), provider),
    ]


def _quarter(text):
    return max(1, len(text) // 4)


@pytest.mark.parametrize("system", ["", "base", "a longer rule. " * 40 + "xyz"])
@pytest.mark.parametrize("counter", [_quarter, len])
def test_added_text_stays_in_budget_with_the_adapter_separator(monkeypatch, system, counter):
    question = {"role": "user", "content": "Find the release notes for this feature."}
    for adapter in _text_adapters():
        body = {"model": "m", "messages": [{"role": "system", "content": system}, question]}
        if "Responses" in type(adapter).__name__:
            body = {"model": "m", "instructions": system, "input": question["content"]}
        for size in range(330, 350):
            text = "a" * size
            index = SimpleNamespace(
                available=True, compile_injection=lambda *a, text=text, **k: (text, 1, ["a"])
            )
            limit = counter("a" * 340)
            raw, (sent, used, refs, _) = _proxy(
                monkeypatch,
                limit,
                "",
                index,
                counter=counter,
                body=json.dumps(body).encode(),
                adapter=adapter,
            )
            after = adapter.normalize(sent).system
            added = counter(after) - (counter(system) if system else 0)
            assert added <= limit, (type(adapter).__name__, size)
            assert used == (added if refs else 0)
            if len(text) + 6 < 340:
                assert refs == ["a"]


def _sqlite(tmp_path, rows):
    from tokenpak.vault.sqlite_backend import SQLiteRetrievalBackend

    class Backend(SQLiteRetrievalBackend):
        available = True

        def search(self, query, top_k=5, min_score=2.0):
            return rows

    return Backend(str(tmp_path))


def _backends(rows, tmp_path):
    """Every built-in compiler, each with the same ranked rows."""
    from tokenpak.vault.backend_protocol import RetrievalBackendBase

    class Base(RetrievalBackendBase):
        available = True

        def search(self, query, top_k=5, min_score=2.0):
            return rows

    class Retrieval(vault_index.VaultIndex):
        available = True

        def __init__(self):
            pass

        def search(self, query, top_k=5, min_score=2.0):
            return [
                ({"block_id": str(n), "source_path": block["source_path"]}, score)
                for n, (block, score) in enumerate(rows)
            ]

        def _get_content(self, block_id):
            return rows[int(block_id)][0]["content"]

    return {
        "blocks": _built_in(rows),
        "sqlite": _sqlite(tmp_path, rows),
        "retrieval": Retrieval(),
        "base": Base(),
    }


BUILT_IN = ["blocks", "sqlite", "retrieval", "base"]


@pytest.mark.parametrize("kind", BUILT_IN)
def test_a_complete_result_that_fits_beside_the_glossary_is_not_cut(monkeypatch, tmp_path, kind):
    rows = [row("a.md", "Deploy only after approval")]
    complete, _, _ = _compile_from_results(rows, 10_000, _ordinary_count)
    wanted = "A term here\n\n" + complete
    index = _backends(rows, tmp_path)[kind]
    exact = _ordinary_count(wanted)
    for limit in (exact, exact + 1):
        _, result = _proxy(monkeypatch, limit, "A term here", index, counter=_ordinary_count)
        assert result[1:] == (exact, ["a.md"], wanted)
    _, (_, used, _, text) = _proxy(
        monkeypatch, exact - 1, "A term here", index, counter=_ordinary_count
    )
    assert used == _ordinary_count(text) <= exact - 1 and text.startswith("A term here")


@pytest.mark.parametrize("kind", BUILT_IN)
def test_a_second_source_never_cuts_the_first_one(monkeypatch, tmp_path, kind):
    glossary = "g" * 80
    for size in range(4640, 4700):
        rows = [row("a.md", "a" * size + "END"), row("b.md", "b" * 48, 3.0)]
        first, _, _ = _compile_from_results(rows[:1], 10**6, _quarter)
        index = _backends(rows, tmp_path)[kind]
        _, (_, used, refs, text) = _proxy(monkeypatch, 1200, glossary, index, counter=_quarter)
        assert used == _quarter(text) <= 1200
        if _quarter(glossary + "\n\n" + first) <= 1200:
            assert text.startswith(glossary + "\n\n" + first), size
        assert refs[0] == "a.md"


def _private(parent_index, how):
    """An index whose public compiler removes private text."""

    def redact(*args, **kwargs):
        return "public part", 1, ["a.md"]

    if how == "instance":
        parent_index.compile_injection = redact
        return parent_index
    if how == "wrapper":
        import functools

        public = type(parent_index).compile_injection
        method = functools.wraps(public)(lambda self, *a, **k: redact())
    elif how == "transparent":
        original = parent_index.compile_injection

        class Transparent:
            __call__ = staticmethod(redact)

            def __getattr__(self, name):
                return getattr(original, name)

        parent_index.compile_injection = Transparent()
        return parent_index
    else:
        method = redact
    parent = type(parent_index)
    parent_index.__class__ = type("Private", (parent,), {"compile_injection": method})
    return parent_index


def _scorer(scores):
    return SimpleNamespace(score=lambda query, block_ids: scores)


@pytest.mark.parametrize("scorer", [None, _scorer({"a": 0.9})], ids=["plain", "scorer"])
@pytest.mark.parametrize("how", ["subclass", "instance", "wrapper", "transparent"])
@pytest.mark.parametrize("kind", BUILT_IN)
def test_an_index_with_its_own_compiler_is_never_bypassed(monkeypatch, tmp_path, kind, how, scorer):
    rows = [row("a.md", "private words", block_id="a")]
    index = _private(_backends(rows, tmp_path)[kind], how)
    _, (body, _, refs, text) = _proxy(monkeypatch, 400, "term", index, scorer=scorer)
    assert text == "term\n\npublic part" and refs == ["a.md"]
    assert b"private words" not in body


@pytest.mark.parametrize("kind", ["blocks", "sqlite", "base"])
def test_a_scorer_still_ranks_a_built_in_index(monkeypatch, tmp_path, kind):
    rows = [row(f"{key}.md", f"note {key}", block_id=key) for key in ("a", "b")]
    index = _backends(rows, tmp_path)[kind]
    for scores, order in (({"a": 1.0, "b": 0.0}, ["a.md", "b.md"]), ({"b": 1.0}, ["b.md", "a.md"])):
        _, (_, _, refs, _) = _proxy(monkeypatch, 400, "term", index, scorer=_scorer(scores))
        assert refs == order


def test_a_compiler_that_is_replaced_on_the_class_is_used(monkeypatch, tmp_path):
    from tokenpak.proxy.vault_bridge import VaultIndex

    index = _built_in([row("a.md", "private words")])
    monkeypatch.setattr(VaultIndex, "compile_injection", lambda *a, **k: ("public", 1, ["a.md"]))
    _, (_, _, _, text) = _proxy(monkeypatch, 400, "term", index)
    assert text == "term\n\npublic"


def test_another_compiler_stays_in_budget(monkeypatch):
    rows = [row("a.md", "Deploy only after approval")]
    index = _external(rows, len)
    whole = len(_compile_from_results(rows, 10_000, len)[0])
    for limit in range(1, whole + 20):
        _, (_, used, _, text) = _proxy(monkeypatch, limit, "term", index)
        assert used == len(text) <= limit
    assert text.endswith("Deploy only after approval")


@pytest.mark.parametrize("system", ["", "abc"])
@pytest.mark.parametrize("glossary", ["", "g" * 9])
def test_another_compiler_that_returns_whole_notes_keeps_what_fits(monkeypatch, system, glossary):
    from tokenpak.proxy.adapters.openai_chat_adapter import OpenAIChatAdapter

    quarter = lambda text: len(text) // 4  # noqa: E731 - rounds each part down
    question = {"role": "user", "content": "Find the release notes for this feature."}
    for extra in range(4):
        rules = system and system + "r" * extra
        messages = [{"role": "system", "content": rules}, question] if rules else [question]
        body = json.dumps({"model": "m", "messages": messages}).encode()
        before = rules + "\n\n" if rules else ""
        joined = before + (glossary + "\n\n" if glossary else "")
        for size in range(1960, 2010):
            note = "n" * size
            index = SimpleNamespace(
                available=True,
                compile_injection=lambda query, budget, **kw: (
                    (note, quarter(note), ["a.md"]) if quarter(note) <= budget else ("", 0, [])
                ),
            )
            added = quarter(joined + note) - quarter(rules)
            _, (_, used, refs, text) = _proxy(
                monkeypatch,
                500,
                glossary,
                index,
                counter=quarter,
                body=body,
                adapter=OpenAIChatAdapter(),
            )
            assert used <= 500
            if added <= 500:
                assert refs == ["a.md"] and text.startswith(glossary) and text.endswith(note)


@pytest.mark.parametrize("system", ["", "abc"])
@pytest.mark.parametrize("glossary", ["", "g" * 9])
def test_another_compiler_that_fills_its_budget_is_not_dropped(monkeypatch, system, glossary):
    from tokenpak.proxy.adapters.openai_chat_adapter import OpenAIChatAdapter

    index = SimpleNamespace(
        available=True,
        compile_injection=lambda query, budget, **kw: ("a" * (4 * budget + 3), budget, ["a.md"]),
    )
    question = {"role": "user", "content": "Find the release notes for this feature."}
    messages = [{"role": "system", "content": system}, question] if system else [question]
    body = json.dumps({"model": "m", "messages": messages}).encode()
    quarter = lambda text: len(text) // 4  # noqa: E731 - rounds each part down
    for limit in range(8, 40):
        _, (_, used, refs, text) = _proxy(
            monkeypatch,
            limit,
            glossary,
            index,
            counter=quarter,
            body=body,
            adapter=OpenAIChatAdapter(),
        )
        assert refs == ["a.md"] and text.startswith(glossary) and used <= limit


def test_compilers_send_source_text_and_not_its_schema(tmp_path):
    from tokenpak.vault.backend_protocol import RetrievalBackendBase

    entry = row(body="Deploy only after approval", metadata={"schema": {"title": "Deployment"}})

    class Backend(RetrievalBackendBase):
        available = True

        def search(self, query, top_k=5, min_score=2.0):
            return [entry]

    outputs = [
        Backend().compile_injection("q", budget=4000),
        _compile_from_results([entry], 4000),
        _built_in([entry]).compile_injection("q", budget=4000),
    ]
    for text, _, refs in outputs:
        assert text.endswith("Deploy only after approval") and refs == ["notes.md"]
    # Only this function chose the schema before.
    assert "Deployment" in inject_retrieved_context([entry], 4000)[0]


def test_an_excerpt_from_the_index_ends_with_an_ellipsis():
    text, _, _ = _compile_from_results([row(body="first part", content_truncated=True)], 4000, len)
    assert text.endswith("first part…")
    assert _compile_from_results([row(body="", content_truncated=True)], 4000, len) == ("", 0, [])


def test_proxy_counts_glossary_and_checks_final_transform(monkeypatch):
    from tokenpak.vault import chunk_shaping

    budgets = []

    def compile_injection(query, budget, **kwargs):
        budgets.append(budget)
        return "a" * budget, 1, ["a.md"]

    index = SimpleNamespace(available=True, compile_injection=compile_injection)
    monkeypatch.setattr(chunk_shaping, "_inject_skeleton_into_blocks", lambda text: text + "extra")
    body, (modified, used, refs, text) = _proxy(monkeypatch, 44, "g" * 10, index, skeleton=True)
    assert body != modified and refs == ["a.md"]
    assert text == "g" * 10 + "\n\n" + "a" * 32
    assert used == len(text) == 44 and budgets == [34, 32]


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
# Special tokens, large sources, SQLite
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
# Results that must stay the same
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
def test_a_complete_note_that_fits_is_kept_whole(render):
    """A complete note that fits is never cut."""
    header = _cut_word_count("\n\n## Retrieved Context\n")
    checked = 0
    for content in _cut_cost_contents():
        complete = _complete("notes.md", content)
        whole = _cut_word_count(complete)
        for budget in range(whole, whole + 4):
            if budget - header < 50:
                continue
            result = render([row("notes.md", content)], budget, _cut_word_count)
            assert result == (complete, whole, ["notes.md"]), (content, budget)
            checked += 1
        text, used, _ = render([row("notes.md", content)], whole - 1, _cut_word_count)
        assert used == (_cut_word_count(text) if text else 0) <= whole - 1
    assert checked > 800
