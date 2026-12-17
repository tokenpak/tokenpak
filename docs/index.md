# TokenPak

Find out how much context your coding agent sends, what the provider reuses,
and which parts of a prompt fit your budget. TokenPak can run as a local
proxy for an authenticated client or as a Python library inside your app.

## Choose a first task

| I want to… | Start here | What to look for |
| --- | --- | --- |
| Try TokenPak without an account | [Run the offline demo](getting-started.md#install) | A before-and-after example on sample text |
| Check one real request | [Record a receipt](first-receipt.md) | A receipt in the proxy terminal, even when savings are zero |
| Fit project context into a prompt | [Compile a pack](quickstart.md#sdk-path-protocol-first) | Which blocks were kept, shortened or dropped |
| Find a design decision | [Index a folder](getting-started.md#index-a-folder) | A source path and the matching passage |
| Understand a long session | [Read the reports](guides/telemetry.md) | Request counts, cost estimates and cache reads |
| Decide when to start fresh | [Session reroute](reroute.md) | The trade-off between continuing and rebuilding context |
| Review a request before sending | [Spend Guard](spend-guard.md) | Which policy applies and what would trigger a warning or block |

## Try the CLI

Use a Python 3.10 or newer environment.

```console
python -m pip install tokenpak
tokenpak demo
```

The demo uses a built-in example. It makes no provider request and adds
no evidence of savings to your own usage history.

For a real measurement, follow [First Measured Request Receipt](first-receipt.md).
Your client keeps its existing sign-in. The proxy sends the request to the
configured provider, where normal usage limits and charges can apply. The
default path preserves conversation turns. A receipt showing **0 tokens saved**
is expected when the request goes through unchanged.

## Try the library

Build a prompt in a local Python process. You can inspect the result before
choosing whether to send it to a model.

```python
from tokenpak import count_tokens, pack_prompt

prompt = pack_prompt(
    system="Explain the migration in one sentence.",
    docs="The new schema stores timestamps in UTC.",
    budget=128,
)
print(prompt)
print(count_tokens(prompt))
```

Use [ContextPack](quickstart.md#sdk-path-protocol-first) when you need a
per-block limit or a report. Counts depend on the installed tokenizer.

## Reference

- [CLI reference](cli-reference.md) and `tokenpak <command> --help` for the installed version
- [Python SDK](API_REFERENCE.md) and [Runnable Examples](https://github.com/tokenpak/tokenpak/blob/main/examples/README.md)
- [Proxy setup](guides/proxy-setup.md), [HTTP endpoints](REST_API.md) and [embedding requests](embedding-api-reference.md)
- [Token counting and local search](cache.md), [compression](compression.md) and [recipes](guides/recipes.md)
- [FAQ](faq.md), [troubleshooting](troubleshooting.md) and [error codes](errors.md)
- [Architecture](architecture.md), [deployment](DEPLOYMENT.md) and [edition boundaries](multipak.md)

[Source](https://github.com/tokenpak/tokenpak) · [PyPI](https://pypi.org/project/tokenpak/) · [License](https://github.com/tokenpak/tokenpak/blob/main/LICENSE) · [Contributing](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md) · [Report an issue](https://github.com/tokenpak/tokenpak/issues)
