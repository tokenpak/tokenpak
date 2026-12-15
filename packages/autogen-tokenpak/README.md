# AutoGen with TokenPak

Reserve policy and the latest request before trimming older messages. Try the reversible hook on a dictionary, then attach it to an AgentChat assistant.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/autogen-tokenpak
```

```python
from types import SimpleNamespace
from autogen_tokenpak import AgentContextConfig, TokenPakConversationHook

history = [
    {"role": "system", "content": "Keep refunds working."},
    {"role": "assistant", "content": "stale log " * 100},
    {"role": "user", "content": "Fix test_empty_cart."},
]
agent = SimpleNamespace(name="editor", get_context=lambda: {"messages": history})
hook = TokenPakConversationHook()
hook.compress_agent(agent, AgentContextConfig(max_tokens=48, preserve_recent_messages=1))
try:
    messages = agent.get_context()["messages"]
    assert messages == [history[0], history[2]]
    print(hook.get_report("editor"))
finally:
    hook.restore_agent(agent)
assert len(agent.get_context()["messages"]) == 3
```

## Connect an agent

Call `hook.compress_agent(assistant, config)` before the run, await the agent normally and call `hook.restore_agent(assistant)` in `finally`. With AgentChat the hook temporarily wraps `assistant.model_context.get_messages()`. It returns the original message objects, groups tool calls with results and leaves stored history untouched. Restore before switching hooks or sharing a model context.

The native estimate covers the serialized history at four characters per token. Reserve room separately for tools, system messages appended by the agent and the reply. In dictionary mode the estimate covers the whole returned dictionary. Preserved turns that cannot fit raise `ValueError`. `get_report(name)` reports the last successful selection for a display name.

For offline transfer, `TokenPakAssistant` shares the [standalone handoff API](https://github.com/tokenpak/tokenpak/blob/main/packages/tokenpak-agents/README.md). Its `generate_reply` delegates to a supplied method. The default preview makes no model request.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
