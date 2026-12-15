# Agent handoffs with TokenPak

Send a failing test and an explicit next action to a second role. The example uses disposable tracking storage and no model call.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/tokenpak-agents
```

```python
from tempfile import TemporaryDirectory
from tokenpak.orchestration.handoff import HandoffManager
from tokenpak_agents.autogen import TokenPakAssistant

with TemporaryDirectory() as folder:
    manager = HandoffManager(folder)
    author = TokenPakAssistant("author", budget=48, manager=manager)
    author.receive_message("debug " * 200, sender_name="build")
    author.receive_message("assert cart([]) == 0", sender_name="tester")
    wire = author.prepare_handoff("reviewer", whats_next="Run test_cart.py")
    reviewer = TokenPakAssistant("reviewer", manager=manager)
    prompt = reviewer.apply_handoff_wire(wire).to_prompt()
    assert "cart([])" in prompt and "Run test_cart.py" in prompt
    assert "debug" not in prompt and len(prompt) <= 48*4
    print(prompt)
```

## Pick the right interface

- `tokenpak_agents.autogen.TokenPakAssistant` shares its implementation with `autogen_tokenpak`. `get_messages()` returns budgeted copies. `prepare_handoff` requires room for the latest turn, next action, summary, evidence and rendered headings. `apply_handoff_wire` returns a pack. Pass a delegate exposing `generate_reply(messages=...)` to run a model.
- `tokenpak_agents.crewai.TokenPakHandoff` transfers recent state and evidence with `whats_next` in the envelope metadata. Read it alongside the prompt. `TokenPakContext` accounts for each agent’s latest usage. Pass `crew=` to `TokenPakCrew` to run an existing crew. For automatic context assembly use the separate [CrewAI hook](https://github.com/tokenpak/tokenpak/blob/main/packages/crewai-tokenpak/README.md).
- `tokenpak_agents.semantic_kernel.TokenPakMemory` searches bounded local entries by words and code identifiers. It uses no embeddings or persistent store. Use `compaction_mode="whole"` when partial snippets would be misleading.

The default assistant and crew previews issue a warning and simulate replies. Handoff tracking uses a local directory by default. Pass an explicit `HandoffManager` for a project-specific location. Budgets use character estimates. The wire envelope is separate from the model prompt.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
