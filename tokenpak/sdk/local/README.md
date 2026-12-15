# Local models in the Python SDK

This module ships with the core package. Install it with `python -m pip install -e .` at the repository root.

```python
from tokenpak.sdk.local import Block, TokenPak, auto_budget

pack = TokenPak(budget=40, instructions="Keep refunds working.")
pack.add(Block(type="log", content="old build " * 80, quality=0.1))
pack.add(Block(type="code", content="assert cart([]) == 0", quality=1))
prompt = pack.compile().to_messages()[0]["content"]
assert "cart([])" in prompt and "old build" not in prompt
assert len(prompt) <= 40 * 4
print(prompt)
print(auto_budget("local", context_length=4096, output_fraction=0.25))
```

The bundled local pack renders trusted blocks as a system message. Only calling a client contacts a server. Use an explicit context length when server settings differ from the model defaults.

See the [tokenpak-local package guide](../../../packages/tokenpak-local/README.md) for third-party dependencies, API details and budget limits.
