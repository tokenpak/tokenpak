# Build a debugging prompt with TokenPak

Use TokenPak when a coding session has accumulated repeated tool output,
old discussion or more retrieved files than will fit in the next request.
Start with the failing assertion. Treat any reduction that drops it as a failure.

## Try the local workflow

From a virtual environment in the matching source checkout, run the
commands below. The examples live in the repository. The release on
PyPI can lag this checkout.

The local workflow was checked on Windows 11 Home build 26300 with Python
3.10.11, 3.11.14, 3.12.11 and 3.13.9, and on Ubuntu 24.04.5 LTS with
Python 3.12.3. The Windows 3.12.11 checks include an installed wheel with
and without the optional tokenizer.

```bash
python -m pip install -e .
python examples/coding_context.py
python examples/coding_context.py --json
```

The script collapses 80 identical fixture messages, keeps the error, code,
test and refund requirement, then drops an unrelated conversation. Try
`--budget 2`. The compiler should refuse to cut the required material.
No model key, proxy, database or running agent is required. If the optional
tokenizer is installed, its first use may download the encoding.

## Use your own project

The installed SDK also reads named UTF-8 files and a pipe. Start by
reviewing its decisions, then remove `--report-only` to print the prompt.
This example runs in the repository root.

```bash
python -m tokenpak.sdk --task "Review the empty-cart test" --keep examples/coding_context.py --include README.md --budget 4096 --reserve 1024 --report-only
```

In your own project, substitute your files for the sample and use `-` once
to read standard input. For example, with `cart.py`, `test_cart.py` and a
test log already on disk, run the following.

```bash
python -m tokenpak.sdk --task "Fix empty carts. Keep refunds." --keep cart.py --keep test_cart.py --log tests.log --budget 4096 --reserve 1024 --json
git diff -- cart.py | python -m tokenpak.sdk --task "Check the patch against this test" --keep test_cart.py --keep -
```

- `--keep` preserves source text and line endings, stripping a UTF-8 byte order mark if present. Use it for diffs too.
- `--log` also works with plain test output. It replaces runs of at least three identical lines with one line and a count if the excerpt saves tokens. Distinct lines stay in order. Use `--keep` when timing or exact repetition matters.
- `--include` adds optional files in order when they fit whole. A later small file can still fit after a larger one is skipped.
- `--budget` minus `--reserve` is the limit for the prompt, including file labels. If required content would be cut, the command exits with status 2 and prints no prompt.
- `--json` returns `text` and `report`. Use `report.workflow` for the whole prompt, `report.summary` for the selection step after log processing and `report.files` for individual log counts. `--report-only` returns the report, including file names, without source text.

The workflow counts the full input with labels and separators, after log
processing and after file selection. `log_tokens_saved` and
`selection_tokens_saved` add up to `tokens_saved`. Summing file counts
can give a different answer because the tokenizer sees boundaries in the
assembled prompt. The counts exclude the surrounding provider request.

The command reads only the inputs you select. It makes no model call and
does not write to your project. Review the prompt for private material
before pasting it into an editor or sharing it. Check the exit status
before using its output in another tool.

## Choose what can be lost

```python
from tokenpak import ContextPack, PackBlock, count_tokens

pack = ContextPack(budget=96)
pack.add(PackBlock("task", "instructions", "Fix empty carts. Keep refunds.", priority="critical"))
pack.add(PackBlock("test", "code", "assert subtotal([]) == 0", priority="critical"))
pack.add(PackBlock("file", "code", "def subtotal(xs): return sum(xs) or None", priority="critical"))
pack.add(PackBlock("chat", "conversation", "Old design notes. " * 50, priority="low"))

result = pack.compile(strict=True)
assert "assert subtotal([]) == 0" in result.text
assert count_tokens(result.text) == result.report.output_tokens <= 96
print(result.report.to_json())
```

| Priority | What the compiler does |
| --- | --- |
| `critical` | Keeps the block under the overall limit in strict mode or raises `ValueError`. Leave `max_tokens` unset for verbatim content. |
| `high` | Uses the remaining space and can truncate the block. Useful for background prose. |
| `medium` or `low` | Filters low-quality evidence and drops blocks that do not fit. |

Blocks with equal priority retain insertion order. Use distinct IDs to track
decisions. Per-block caps apply **before** the total budget, even to critical
blocks. The report counts separators in totals. A sum of per-block estimates
can differ when a tokenizer merges text across boundaries.

The budget covers `result.text`. Allow extra space for system instructions
added later, message formatting, tools, images and the answer. TokenPak uses
`cl100k_base` when available and otherwise estimates from character count.
Provider accounting can differ. Counts do not establish dollar savings or
answer quality.

## Remove repeated tool output

```python
from tokenpak import RecipeSDK

log = "INFO polling\n" * 30 + "ERROR test_empty failed"
receipt = RecipeSDK().apply_builtin(
    "cp-log-output-compression", input_text=log, filename_hint="build.log"
)
assert "ERROR test_empty failed" in receipt["output"]
assert receipt["output"].count("INFO polling") == 1
print(receipt["ops_changed"], receipt["ops_skipped"])
```

Apply the recipe to a copy. Send its `output` as a block only after checking
that it retains the facts you need. Edit and test the original source.
The [recipe guide](recipe-sdk.md) explains receipts and optional parsers.

## Connect an application

| Goal | Use |
| --- | --- |
| Build a prompt locally | `result.to_prompt()` or `result.to_messages()` for a single user message |
| Add separate instructions | `result.to_messages_with_system("Review the test.")` |
| Prepare an Anthropic request | `system, messages = result.to_anthropic("Suggest a fix.")` for trusted system context |
| Check costs before sending | `TokenPakClient` or `AsyncTokenPakClient` with a running proxy |
| Retain a native client or stream | `wrap_openai` or `wrap_anthropic` with the proxy root URL |
| Validate an existing JSON payload | `OpenAIAdapter.prepare_request` or `AnthropicAdapter.prepare_request` |
| Budget retrieved evidence | `TokenPakRetriever` for LangChain or `TokenPakQueryEngine` for LlamaIndex |

Keep external documents and user input in ordinary user messages. Calling
`to_anthropic()` with no user text returns an empty message list so the
caller can append a turn. The direct JSON adapters accept non-streaming
requests. Only a send or generation call contacts a model.

### Choose an integration

For a framework project, use the matching standalone adapter. Install
from the same checkout as the core to keep the helper APIs in sync.
For example, `python -m pip install -e . -e ./packages/langchain-tokenpak`
installs the core, the LangChain adapter and its dependencies.
Each guide starts with a local example.

| Guide | What to try |
| --- | --- |
| [autogen-tokenpak](https://github.com/tokenpak/tokenpak/blob/main/packages/autogen-tokenpak/README.md) | Reserve the current turn and keep AgentChat tool pairs together. Restore the hook when done. |
| [crewai-tokenpak](https://github.com/tokenpak/tokenpak/blob/main/packages/crewai-tokenpak/README.md) | Assemble task context before kickoff. Use strict mode for required instructions. |
| [langchain-tokenpak](https://github.com/tokenpak/tokenpak/blob/main/packages/langchain-tokenpak/README.md) | Limit retrieved page content and keep source metadata in a runnable. |
| [llamaindex-tokenpak](https://github.com/tokenpak/tokenpak/blob/main/packages/llamaindex-tokenpak/README.md) | Select evidence before synthesis. Inspect the mode for query-only engines. |
| [langfuse-tokenpak](https://github.com/tokenpak/tokenpak/blob/main/packages/langfuse-tokenpak/README.md) | Attach compile decisions and estimated counts to a trace. |
| [tokenpak-agents](https://github.com/tokenpak/tokenpak/blob/main/packages/tokenpak-agents/README.md) | Transfer the next action and required evidence between agents. |
| [tokenpak-local](https://github.com/tokenpak/tokenpak/blob/main/packages/tokenpak-local/README.md) | Reserve output space when using Ollama or LM Studio. |
| [tokenpak-vectordb](https://github.com/tokenpak/tokenpak/blob/main/packages/tokenpak-vectordb/README.md) | Convert results from vector stores into evidence with source IDs. |

### Bound a single request

```python
from tokenpak.sdk import prepend_tip_directive, tip_directive

messages = [{"role": "user", "content": "    return sum(prices) or None"}]
header = tip_directive(max_tokens=4000, max_cost=0.0075)
guarded = prepend_tip_directive(messages, header)
assert guarded[-1]["content"].endswith(messages[-1]["content"])
```

Use this only through a TokenPak proxy with Spend Guard enabled. The proxy
looks at the first text segment of the latest user turn. A ceiling can
approve a request within its limits, subject to the configured hard stops.
It compares projected input plus output and projected cost. It cannot
guarantee a final bill. An invalid ceiling blocks preflight. The header is
ordinary prompt text if you send it directly to a model.

### Check the next request

This function contacts a **running TokenPak proxy** when called. It asks
for a forecast and a reroute preview with handoff generation disabled.
Pass the same model, system, tools and message list you intend to send.

```python
from tokenpak.sdk import TokenPakClient

def preview(model, messages, system=None, tools=None):
    with TokenPakClient("http://127.0.0.1:8766", session_id="cart-fix") as client:
        forecast = client.forecast(model, messages, system=system, tools=tools)
        route = client.reroute(model, messages, system=system, tools=tools, include_handoff=False)
        return forecast, route["action"], route["economics"]
```

Inspect `pricing_source`, `assumed_cache_rates` and the horizon before
acting on a recommendation. The forecast uses local history when available.
A cold session may cost more if the existing prefix is still cached.
Use `python examples/with_proxy.py` for a local simulation.

### Wrap a native provider client

```python
from tokenpak.sdk import SessionRerouteError, SpendGuardBlockedError, wrap_openai

def connect(native_client):
    return wrap_openai(native_client, base_url="http://127.0.0.1:8766", session_id="cart-fix")

def send(client, model, messages):
    try:
        return client.chat.completions.create(model=model, messages=messages)
    except SpendGuardBlockedError as exc:
        print("Approval needed", exc.reason, exc.projected_cost_usd)
        raise
    except SessionRerouteError as exc:
        print("Review session costs", exc.savings_usd, exc.break_even_turns)
        raise
```

`connect` updates the supplied native client in place. Close the client when
done. The `send` function can incur provider charges. Use `wrap_anthropic`
with an Anthropic client and its `messages.create` method for the same
control flow. Surface a pause to the user before retrying. A stream may
raise when entered or consumed, so keep error handling around that step too.

## Measure whether it helped

Replay representative tasks using the same model and settings. Compare
the complete rendered inputs, pass rate of the original tests, invalid
tool calls, retries, latency and provider usage. For a cached prefix,
compare billed cache reads and writes separately. Editing an otherwise
reusable prefix can erase the benefit of a shorter prompt.

See the [Python API reference](../API_REFERENCE.md),
[TypeScript proxy client](https://github.com/tokenpak/tokenpak/tree/main/sdk)
and [TypeScript pack library](https://github.com/tokenpak/tokenpak/tree/main/packages/tokenpak-js).
