# CrewAI in the Python SDK

This module ships with the core package. Install it with `python -m pip install -e .` at the repository root.

```python
from tokenpak.sdk.crewai import TokenPakContext

ctx = TokenPakContext(total_budget=24)
ctx.register_agent("reviewer", budget=20)
accepted = ctx.add_context("reviewer", "Keep refunds. Run test_cart.py")
extra = ctx.add_context("reviewer", "old logs " * 80)
assert accepted and not extra
print(ctx.get_context("reviewer"), ctx.get_usage("reviewer"))
```

The bundled `TokenPakContext` stores per-agent text under a shared ceiling. Check the boolean returned by `add_context`. The standalone package provides a hook for automatic CrewAI context assembly and a separate usage tracker.

Pass an existing crew to `TokenPakCrew(crew)` to delegate a run. The wrapper accepts an `inputs={...}` dictionary or named task variables such as `kickoff(file="cart.py")`. It dispatches once, and an exception from the crew propagates. A real kickoff may call a model.

See the [crewai-tokenpak package guide](../../../packages/crewai-tokenpak/README.md) for third-party dependencies, API details and budget limits.
