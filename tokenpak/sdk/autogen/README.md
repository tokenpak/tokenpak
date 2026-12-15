# AutoGen in the Python SDK

This module ships with the core package. Install it with `python -m pip install -e .` at the repository root.

```python
from tokenpak.sdk.autogen.message import compress_messages

messages = [
    {"role": "system", "content": "Keep refunds working."},
    {"role": "assistant", "content": "old logs " * 80},
    {"role": "user", "content": "Fix test_empty_cart."},
]
selected = compress_messages(messages, budget=16)
assert selected == [messages[0], messages[-1]]
print(selected)
```

`compress_messages` estimates content and keeps policy messages, the newest turn and complete tool exchanges. Use `TokenPakConversationHook` on a native AgentChat model context. The bundled `TokenPakAssistant` returns a list of loaded messages from `apply_handoff_wire`. The standalone package returns a pack.

See the [autogen-tokenpak package guide](../../../packages/autogen-tokenpak/README.md) for third-party dependencies, API details and budget limits.
