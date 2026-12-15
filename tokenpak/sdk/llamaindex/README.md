# LlamaIndex in the Python SDK

This module ships with the core package. Install it with `python -m pip install -e .` at the repository root.

```python
from tokenpak.sdk.llamaindex import TokenPakSynthesizer

nodes = [
    {
        "id": "test",
        "text": "assert cart([]) == 0",
        "score": 0.97,
        "metadata": {"file_name": "test_cart.py"},
    },
    {"id": "log", "text": "building " * 200, "score": 0.2},
]
synth = TokenPakSynthesizer(budget=96, system_prompt_reserve=16)
result = synth.synthesize("Which test failed?", nodes)
assert "assert cart([]) == 0" in result["response"]
stats = result["compression_stats"]
assert stats["prompt_tokens"] <= 80
print(result["response"], stats)
```

The synthesizer works with plain mappings. With a native engine, check `TokenPakQueryEngine.compression_stats` to distinguish pre-synthesis selection from passthrough. The standalone package installs LlamaIndex Core.

See the [llamaindex-tokenpak package guide](../../../packages/llamaindex-tokenpak/README.md) for third-party dependencies, API details and budget limits.
