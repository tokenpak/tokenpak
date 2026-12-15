# LlamaIndex with TokenPak

Compress retrieved nodes before synthesis and inspect the retained source labels. Without an LLM the synthesizer returns evidence and a receipt.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/llamaindex-tokenpak
```

```python
from llamaindex_tokenpak import TokenPakSynthesizer

nodes = [
    {"id": "test", "text": "assert cart([]) == 0", "score": 0.97,
     "metadata": {"file_name": "test_cart.py"}},
    {"id": "log", "text": "building " * 200, "score": 0.2},
]
synth = TokenPakSynthesizer(budget=96, system_prompt_reserve=16)
result = synth.synthesize("Which test failed?", nodes)
assert "assert cart([]) == 0" in result["response"]
stats = result["compression_stats"]
assert stats["prompt_tokens"] <= 80
print(result["response"], stats)
```

## Connect a query engine

Wrap a configured engine in `TokenPakQueryEngine(engine, budget=...)` and call `query` or `aquery`. For an engine with retrieval and synthesis methods, the wrapper selects nodes first and passes native nodes to the synthesizer. Check `compression_stats["mode"]`. A query-only engine uses `passthrough` and can already have incurred generation cost.

- `query_as_tokenpak` and `aquery_as_tokenpak` export evidence. Direct retrieval skips answer generation when available. A query-only fallback calls the engine.
- The local renderer estimates four characters per token. The default system reserve is a quarter of the budget up to 500 tokens. `output_tokens` measures selected content. `prompt_tokens` includes rendered headings. Native templates may add more text.
- `TokenPakIndex.from_documents` can use an installed LlamaIndex embedding model. Configure it explicitly before indexing. `MultiIndexFusion` combines evidence from multiple indexes.
- `llamaindex_node_to_block` and `block_to_llamaindex_node` carry source metadata and scores between representations.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
