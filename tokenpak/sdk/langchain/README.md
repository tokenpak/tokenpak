# LangChain in the Python SDK

This module ships with the core package. Install it with `python -m pip install -e .` at the repository root.

```python
from tokenpak.sdk.langchain import TokenPakMemory

memory = TokenPakMemory(budget=32)
memory.add_message("system", "Keep refunds working.")
for i in range(12):
    memory.add_message("assistant", f"Run {i} finished")
memory.add_message("user", "Fix test_empty_cart.")
history = memory.get_history()
assert history[0]["role"] == "system"
assert history[-1]["content"] == "Fix test_empty_cart."
assert memory.token_usage["used"] <= 32
print(history, memory.token_usage)
```

The bundled `TokenPakMemory` reserves the current turn and policy messages, then uses spare space for a history excerpt. `TokenPakRetriever` budgets retrieved documents and supports `invoke` and `ainvoke`. The standalone package also exports converter aliases and LangGraph state.

See the [langchain-tokenpak package guide](../../../packages/langchain-tokenpak/README.md) for third-party dependencies, API details and budget limits.
