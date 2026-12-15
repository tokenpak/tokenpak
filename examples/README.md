# TokenPak Python examples

## Start with a failing test

The examples live in the source tree. They are not bundled inside the
PyPI wheel. Use the matching checkout for new APIs. From a fresh virtual
environment, install the checkout and run the debugging workflow.

```bash
git clone https://github.com/tokenpak/tokenpak.git
cd tokenpak
python -m pip install -e .
python examples/coding_context.py
python examples/coding_context.py --json
```

You can also [download the source](https://github.com/tokenpak/tokenpak/archive/refs/heads/main.zip)
and run the last three commands from the extracted directory.
The first run needs no provider credentials or proxy. The JSON report shows
which blocks survived. Try `--budget 2` to see the compiler reject a prompt
that would cut the failing test.

To try real files or a pipe, see [Use your own project](../docs/guides/sdk-workflows.md#use-your-own-project).
The local command `python -m tokenpak.sdk --help` lists the required and
optional file options. `--report-only` lets you inspect the selection
without printing source code.

If you use the released package, run the basic example from its matching source version.

```bash
python -m pip install -U tokenpak
python examples/basic_compression.py
```

## Choose a workflow

All commands below start in the repository root. They run locally by default.
The optional tokenizer may need to download its encoding on first use.

| Run with `python examples/` followed by | What to check |
| --- | --- |
| `coding_context.py --budget 160` | The empty-cart assertion and refund constraint survive. Repeated log lines collapse. |
| `basic_compression.py --file README.md --budget 500` | Preview an excerpt. Pass `--output excerpt.txt` for a new file. Protected code must fit. |
| `streaming_compression.py` | The error stays visible across batches. Duplicate runs split at batch boundaries. |
| `cache_usage.py` | Two hits and two misses. Changing the budget invalidates reuse. |
| `metrics_collection.py` | Inspect included blocks under two budgets with the same input. |
| `with_proxy.py` | Compare the estimated cost of continuing an expired session with starting fresh. |
| `openai_wrapper/main.py` or `claude_integration/main.py` | Inspect the provider request without sending it. |
| `langchain_integration/main.py` | Keep the high-scoring policy document and its source. |
| `multi_turn_compression/main.py` | See what gets excerpted when conversation history fills. |

To query a running TokenPak proxy explicitly, use
`python examples/with_proxy.py --proxy http://127.0.0.1:8766`.
It sends synthetic data to the reroute endpoint with handoff generation
disabled. The printed costs are estimates. No model is called.

## Web integrations

- [HTTP compression service](api_server/README.md) for the TypeScript compression client
- [FastAPI middleware](fastapi_middleware/README.md) for JSON request bodies
- [Flask patterns](flask_integration/README.md) for route decorators and request hooks

For copyable Python snippets, provider integration and budgeting details, see
[SDK workflows](../docs/guides/sdk-workflows.md) and the
[Python API reference](../docs/API_REFERENCE.md).
