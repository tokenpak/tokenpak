# CrewAI with TokenPak

Preview what a later task will receive after long build logs. Keep a task requirement and an agent’s prefix or suffix whenever they fit.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/crewai-tokenpak
```

```python
from types import SimpleNamespace
from crewai_tokenpak import TokenPakCrewAIHook

task = SimpleNamespace(name="review", agent=SimpleNamespace(role="editor"))
hook = TokenPakCrewAIHook(
    total_budget=128, per_agent_budget=48,
    shared_context="Keep refunds working.",
    task_context={"review": "Reproduce the empty cart failure."},
    strict_instructions=True,
)
log = "waiting for fixture\n" * 150 + "assert cart([]) == 0"
text = hook.build_context(task, [], base_context=log)
assert "assert cart([]) == 0" in text and "Keep refunds" in text
assert text.endswith("Reproduce the empty cart failure.")
assert hook.last_report.compressed_tokens <= 48
print(text, hook.compression_report())
```

## Run with a crew

Wrap a configured crew with `TokenPakCrew(crew, hook=hook)`. Call `wrapper.kickoff(inputs={"file": "cart.py"})` or `await wrapper.akickoff(file="cart.py")`. The wrapper resets usage for each run and delegates once. It temporarily patches the crew’s `_get_context` method, a framework implementation detail. Verify the hook after upgrading CrewAI.

- A non-streamed run removes its automatic patch on exit. If you install the hook manually or consume a background stream, call `hook.restore_crew(crew)` after it finishes.
- The global limit covers each agent’s latest assembled context. By default each agent can use one quarter of the total. Use `AgentContextConfig` to override that share. Estimates use four characters per token.
- `strict_instructions=True` refuses oversized shared, agent or task instructions. With the default option the hook may shorten them when they alone exceed the allowance. Prior outputs can be clipped. Check `last_report` and `compression_report()` before enabling it on a production task.
- `TokenPakHandoff` transports state, evidence and follow-up instructions between roles. The rendered prompt and the metadata are separate.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
