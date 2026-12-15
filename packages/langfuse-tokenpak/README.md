# Langfuse with TokenPak

Record the compiler’s actual input, output and decisions without exporting prompt text by default. This example substitutes a local observation sink.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/langfuse-tokenpak
```

```python
from types import SimpleNamespace
from tokenpak import ContextPack, PackBlock
from langfuse_tokenpak import TokenPakTracer

events = []
def observe(**fields):
    events.append(fields)
    return SimpleNamespace(end=lambda: events.append("ended"))

tracer = TokenPakTracer(SimpleNamespace(start_observation=observe))
pack = ContextPack(budget=48)
pack.add(PackBlock("test", "code", "assert cart([]) == 0", priority="critical"))
pack.add(PackBlock("old", "conversation", "debug " * 200, priority="low"))
result = pack.compile(strict=True)
with tracer.trace_pack(result, name="cart-review"):
    assert "cart([])" in result.text
assert events[-1] == "ended"
assert tracer.get_analytics()["tokens_saved"] == result.report.tokens_saved > 0
print(events[0]["metadata"])
```

Run `python packages/langfuse-tokenpak/examples/local_observations.py` from the repository root to compare two budgets. It also checks that the local observation contains no prompt text.

## Send observations intentionally

Install `"./packages/langfuse-tokenpak[langfuse]"` and pass a configured Langfuse client to `TokenPakTracer`. The tracer supports `trace` and `start_observation` clients. It closes each modern observation on exit. Call `tracer.flush()` before terminating a short script.

- `trace_pack` accepts a compiled result. Use `get_analytics()` to inspect local totals, even when the exporter fails. Check `last_error` for exporter errors. Exceptions from the application propagate.
- Set `trace_blocks=False` to omit individual block metadata. Review block IDs, tags, paths and session identifiers before sending them. `record_output` explicitly sends output and optional usage.
- For LangChain, use `TokenPakLangChainCallback` with your delegate and call `on_tokenpak_pack(result)` before the chain. `TokenPakLlamaIndexCallback` and `TokenPakCallbackHandler` also support explicit pack events.
- Savings compare token counts for the same compiled input. Prices and provider usage are separate measurements.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
