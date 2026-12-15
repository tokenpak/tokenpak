# SPDX-License-Identifier: Apache-2.0
"""Verify what an offline query engine actually sees before synthesis."""

import asyncio
import copy
import math
import threading
from types import SimpleNamespace

import pytest

from tokenpak.sdk.llamaindex import (
    LlamaBlock,
    MultiIndexFusion,
    TokenPakIndex,
    TokenPakQueryEngine,
    TokenPakSynthesizer,
    block_to_llamaindex_node,
    llamaindex_node_to_block,
)


def node(name, text, score=1):
    return {"id": name, "text": text, "score": score, "metadata": {"source": "code"}}


def test_scores_ids_round_trips_and_metadata():
    a = llamaindex_node_to_block({"text": "a" * 300 + "1"})
    b = llamaindex_node_to_block({"text": "a" * 300 + "2"})
    assert a.id != b.id
    raw = SimpleNamespace(node_id="z", text="hello", metadata={"tags": ["code"]})
    block = llamaindex_node_to_block(SimpleNamespace(node=raw, score=0))
    assert block.quality == 0 and block.tokens == 2
    block.compressed = True
    restored = llamaindex_node_to_block(block_to_llamaindex_node(block))
    assert restored.quality == 0 and restored.compressed
    assert restored.provenance == block.provenance
    block.to_tokenpak_dict()["metadata"]["tags"].clear()
    assert raw.metadata["tags"] == block.metadata["tags"] == ["code"]
    with pytest.raises(ValueError, match="quality"):
        LlamaBlock("x", "code", quality=float("inf"))


@pytest.mark.parametrize("limit", [0, 1, 5, 20, 29, 50, 70, 240, 1000])
def test_final_render_includes_headers_all_inputs_and_reserve(limit):
    items = [node(str(i), f"print({i})\n" * 40, i / 20) for i in range(20)]
    s = TokenPakSynthesizer(budget=limit, system_prompt_reserve=limit // 5)
    result = s.synthesize("where", items)
    stats = result["compression_stats"]
    assert len(result["response"]) <= (limit - limit // 5) * 4
    assert stats["input_tokens"] == sum(math.ceil(len(n["text"]) / 4) for n in items)
    assert stats["context_tokens"] == math.ceil(len(result["response"]) / 4)
    assert stats["output_tokens"] <= limit - limit // 5
    assert stats["dropped_nodes"] == 20 - len(result["source_nodes"])
    stats.clear()
    assert s.last_stats


def test_fences_do_not_expand_budgets_and_kept_code_is_complete():
    code = "\x60\x60\x60python\n" + "do()\n" * 200 + "\x60\x60\x60"
    out = TokenPakSynthesizer._trim_content(code, token_budget=8)
    assert not out
    for size in range(33):
        assert len(TokenPakSynthesizer._trim_content("body " * 200, size)) <= 4 * size


def test_current_request_is_charged_before_calling_model():
    sent = []
    s = TokenPakSynthesizer(60, llm=sent.append, system_prompt_reserve=8)
    s.synthesize("check tests", [node("1", "a" * 2000)])
    assert len(sent[0]) <= (60 - 8) * 4
    assert sent[0].count("check tests") == 1
    with pytest.raises(ValueError, match="budget"):
        s.synthesize("x" * 9000, [])
    assert len(sent) == 1


def test_explicit_reserve_and_limits():
    with pytest.raises(ValueError, match="reserve"):
        TokenPakSynthesizer(1, system_prompt_reserve=2)
    with pytest.raises(ValueError, match="budget"):
        TokenPakIndex(None, budget=-1)
    with pytest.raises(ValueError, match="index"):
        TokenPakIndex(None).as_query_engine()
    assert TokenPakIndex(None, budget=0).compress_nodes([node("x", "abc")]) == []


class Engine:
    def __init__(self):
        self.calls = []
        self.items = [node("a", "source " * 300, 0), node("b", "more " * 500, 0.7)]

    def query(self, q):
        raise AssertionError("A full query would bypass compression")

    def retrieve(self, q):
        self.calls.append(("retrieve", q, threading.get_ident()))
        return self.items

    def synthesize(self, q, nodes):
        self.calls.append(("synthesize", q, threading.get_ident()))
        return nodes


def test_compression_precedes_synthesis_and_pack_export_avoids_inference():
    engine = Engine()
    before = copy.deepcopy(engine.items)
    wrapper = TokenPakQueryEngine(engine, budget=150)
    out = wrapper.query("find")
    assert [a[0] for a in engine.calls] == ["retrieve", "synthesize"]
    assert out[0]["id"] == "b"
    assert sum(len(n["text"]) for n in out) <= 600
    assert engine.items == before
    assert wrapper.compression_stats["input_nodes"] == 2
    pack = wrapper.query_as_tokenpak("find", extra_nodes=[node("c", "code")])
    assert [a[0] for a in engine.calls] == ["retrieve", "synthesize", "retrieve"]
    assert pack["raw_response"] is None
    assert pack["tokens"]["context"] == math.ceil(len(pack["context"]) / 4)
    assert wrapper.compression_stats["input_nodes"] == 3


@pytest.mark.asyncio
async def test_async_fallback_is_nonblocking_and_uses_the_same_selection():
    engine = Engine()
    wrapper = TokenPakQueryEngine(engine, budget=160)
    out = await wrapper.aquery("q")
    pack = await wrapper.aquery_as_tokenpak("q")
    assert [n["text"] for n in out] == [b["content"] for b in pack["blocks"]]
    assert all(c[-1] != threading.get_ident() for c in engine.calls)


@pytest.mark.asyncio
async def test_async_direct_completion_sets_measured_stats():
    async def complete(text):
        return text

    s = TokenPakSynthesizer(70, llm=SimpleNamespace(acomplete=complete))
    response = await s.asynthesize("q", [node("1", "x" * 900)])
    assert 0 < len(response) <= 280
    assert s.last_stats["input_tokens"] == 225


def test_query_only_engine_is_explicit_about_what_it_can_measure():
    base = SimpleNamespace(
        query=lambda q: {"response": "already generated", "source_nodes": [node("s", "code")]}
    )
    wrapper = TokenPakQueryEngine(base)
    assert wrapper.query("find")["response"] == "already generated"
    assert wrapper.compression_stats == {"mode": "passthrough"}
    exported = wrapper.query_as_tokenpak("find")
    assert exported["blocks"][0]["content"] == "code"
    assert wrapper.compression_stats["mode"] == "post_query"


def test_fusion_uses_top_k_keeps_round_robin_and_does_not_mutate_the_index():
    a, b = Engine(), Engine()
    a.items = [node("a1", "a1", 0.9), node("a2", "a2", 0.8), node("a3", "a3", 0.6)]
    raw = SimpleNamespace(node_id="b1", text="b1", metadata={})
    b.items = [SimpleNamespace(node=raw, score=0.1), node("b2", "b2", 0.01)]
    engine = MultiIndexFusion({"a": a, "b": b}, top_k_per_index=2, strategy="round_robin")
    result = engine.query("find")
    assert [x["id"] for x in result["blocks"]] == ["a1", "b1", "a2", "b2"]
    assert result["sources"] == {"a": 2, "b": 2}
    assert raw.metadata == {}


def test_fusion_distinguishes_unavailable_indexes_from_empty_results():
    def fail(q):
        raise TimeoutError("network")

    bad = SimpleNamespace(query=fail)
    good = SimpleNamespace(query=lambda q: [node("id", "value")])
    result = MultiIndexFusion({"a": bad, "b": good}).query("find")
    assert result["errors"] == {"a": "TimeoutError"}
    with pytest.raises(RuntimeError, match="failed"):
        MultiIndexFusion({"a": bad}).query("find")
    with pytest.raises(ValueError, match="top_k"):
        MultiIndexFusion({"a": bad}, top_k_per_index=-1)
    with pytest.raises(ValueError, match="weights"):
        MultiIndexFusion({"a": bad}, strategy="weighted", weights={"a": -1})


@pytest.mark.asyncio
async def test_weight_only_changes_weighted_results_and_handles_identical_ids():
    a = SimpleNamespace(query=lambda q: [node("same", "a", 0.8)])
    b = SimpleNamespace(query=lambda q: [node("same", "b", 0.2)])

    def build(strategy):
        return MultiIndexFusion({"a": a, "b": b}, strategy=strategy, weights={"a": 0.1, "b": 0.9})

    assert build("rank").query("q")["blocks"][0]["content"] == "a"
    result = await build("weighted").aquery_as_tokenpak("q")
    assert result["blocks"][0]["content"] == "b"
    assert len({b["id"] for b in result["blocks"]}) == 2


def test_native_synthesis_receives_only_selected_content_under_all_text_aliases():
    source = {"id": "1", "content": "log " * 1000, "other": {"tags": ["a"]}}

    class Engine:
        def retrieve(self, query):
            return [source]

        def synthesize(self, query, nodes):
            node = nodes[0]
            assert node["content"] == node["text"]
            assert len(node["content"]) <= 4 * 128
            node["other"]["tags"].clear()
            return node["content"]

    engine = TokenPakQueryEngine(Engine(), budget=128)
    assert engine.query("diagnose") == asyncio.run(engine.aquery("diagnose"))
    assert source == {"id": "1", "content": "log " * 1000, "other": {"tags": ["a"]}}
