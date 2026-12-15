# SPDX-License-Identifier: Apache-2.0
"""Consumer-facing diagnostics, compatibility paths and injected framework factories."""

import importlib
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tokenpak import Budgeter, CacheManager, ContextPack, PackBlock
from tokenpak.cache.stable_cache import StableCache
from tokenpak.cache.volatile_cache import VolatileCache
from tokenpak.sdk import (
    AnthropicAdapter,
    OpenAIAdapter,
    TokenPakAdapter,
    TokenPakAuthError,
    TokenPakConfigError,
    TokenPakTimeoutError,
)
from tokenpak.sdk.integrations.claude_code import mcp_server
from tokenpak.sdk.llamaindex import TokenPakIndex
from tokenpak.telemetry import CompletionTracker, CostTracker


@pytest.mark.parametrize(
    ("module", "names"),
    [
        ("openai", [TokenPakAuthError, TokenPakTimeoutError]),
        ("anthropic", [TokenPakAuthError, TokenPakTimeoutError]),
        (
            "langchain.adapter",
            [AnthropicAdapter, OpenAIAdapter, TokenPakAdapter, TokenPakConfigError],
        ),
    ],
)
def test_provider_compatibility_paths(module, names):
    sdk = importlib.import_module("tokenpak.sdk." + module)
    for item in names:
        assert getattr(sdk, item.__name__) is item


def test_aliases_to_shared_budget_and_node_helpers():
    from tokenpak.sdk.llamaindex import fusion, llamaindex_nodes_to_blocks
    from tokenpak.sdk.local import auto_budget, ollama, openai_compat

    assert ollama.auto_budget is openai_compat.auto_budget is auto_budget
    assert fusion.llamaindex_nodes_to_blocks is llamaindex_nodes_to_blocks


def test_local_debug_views_use_counts_and_preserve_original_prompt():
    stable = StableCache(max_size=8)
    transient = VolatileCache()
    manager = CacheManager(stable_cache=stable, volatile_cache=transient)
    assert "size=0/8" in repr(stable)
    assert "size=0" in repr(transient)
    assert "stable_size=0" in repr(manager)
    pack = ContextPack(budget=80).add(PackBlock("task", "instructions", "Fix the parser"))
    result = pack.compile()
    assert str(result) == result.to_prompt() == "Fix the parser"
    assert "blocks=1/1" in repr(result.report) and "Fix the parser" not in repr(result.report)


def test_legacy_tracker_warns_and_uses_the_same_storage_api():
    with pytest.warns(DeprecationWarning, match="CompletionTracker"):
        tracker = CostTracker(":memory:")
    assert isinstance(tracker, CompletionTracker)
    tracker.close()


def test_budget_file_fallback_without_yaml_module(tmp_path, monkeypatch):
    path = tmp_path / "budget.yaml"
    path.write_text(
        "total_tokens: 900  # local\nflags:\n  strict: yes\n  debug: no\n  rate: 0.25\norder:\n  - history\n",
        encoding="utf-8",
    )
    monkeypatch.setitem(sys.modules, "yaml", None)
    budget = Budgeter(str(path))
    assert budget.config["flags"] == {"strict": True, "debug": False, "rate": 0.25}
    assert budget.config["order"] == ["history"]
    assert repr(budget) == "<Budgeter total_tokens=900>"


def test_llamaindex_factory_keeps_native_retrieval_options_separate():
    events = []

    class Index:
        @classmethod
        def from_documents(cls, docs, **kwargs):
            events.append((docs, kwargs))
            return cls()

        def as_retriever(self, **kwargs):
            events.append(kwargs)
            return self

    docs = [{"text": "definition"}]
    wrapped = TokenPakIndex.from_documents(
        docs, budget=37, index_class=Index, keep_headers=False, region="local"
    )
    assert wrapped.budget == 37 and not wrapped.keep_headers
    assert wrapped.as_retriever(similarity_top_k=6) is wrapped.index
    assert events == [(docs, {"region": "local"}), {"similarity_top_k": 6}]
    with pytest.raises(ValueError):
        TokenPakIndex.from_documents(docs, budget=-1, index_class=Index)
    assert len(events) == 2
    with pytest.raises(RuntimeError):
        TokenPakIndex(None).as_retriever()


def test_mcp_self_test_with_unconfigured_project(monkeypatch, capsys):
    monkeypatch.delenv("TOKENPAK_VAULT_ROOT", raising=False)
    with pytest.raises(SystemExit) as done:
        mcp_server.main(["--self-test"])
    assert done.value.code == 0
    output = capsys.readouterr()
    assert not output.out
    assert "self-test PASSED" in output.err and "no-corpus" in output.err


def test_llamaindex_factory_adapts_mappings_for_native_index_only(monkeypatch):
    class NativeIndex:
        @classmethod
        def from_documents(cls, documents, **kwargs):
            return documents

    core = ModuleType("llama_index.core")
    core.VectorStoreIndex = NativeIndex
    core.Document = SimpleNamespace
    monkeypatch.setitem(sys.modules, "llama_index", ModuleType("llama_index"))
    monkeypatch.setitem(sys.modules, "llama_index.core", core)
    original = SimpleNamespace(text="native")
    data = {"id": 0, "content": "source", "metadata": {"path": ["a.py"]}}
    docs = TokenPakIndex.from_documents([data, original]).index
    assert docs[0].id_ == "0" and docs[0].text == "source"
    assert docs[1] is original
    docs[0].metadata["path"].append("extra")
    assert data == {"id": 0, "content": "source", "metadata": {"path": ["a.py"]}}
    for invalid in [
        {"metadata": {}},
        {"text": None},
        {"text": "a", "content": "b"},
        {"text": "a", "id": "one", "doc_id": "two"},
    ]:
        with pytest.raises(ValueError):
            TokenPakIndex.from_documents([invalid])
