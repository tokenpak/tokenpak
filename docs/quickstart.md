# TokenPak Quick Start Guide

Use the proxy to record real traffic, or start with a local Python example.

| Path | Best for |
|------|----------|
| [**Proxy Path**](#proxy-path-first-measured-receipt) | First measured receipt from a real provider request |
| [**SDK Path**](#sdk-path-protocol-first) | New projects or when you want protocol-level control |

---

## Proxy Path: First Measured Receipt

**You already write prompts. TokenPak routes them and records measured receipts.**

The supported reference path is three commands. Before starting, sign in to a
supported client. The reference path uses Codex OAuth and its selected model.
API keys and explicit model overrides are optional. Run it from a real
project. Provider use may count against a subscription or incur charges.

### Command 1: Install

```bash
python -m pip install tokenpak
```

### Command 2: Start the receipt-enabled proxy

Run this in the first terminal.

```bash
tokenpak serve --profile aggressive --stats-footer
```

Leave it running. The flags apply only to this proxy process. The receipt is
printed in this terminal and is not injected into the provider response.

### Command 3: Launch the authenticated client

Run this in a second terminal.

```bash
tokenpak codex
```

Make a substantive project request. Terminal 1 prints the measured receipt
`⚡ TokenPak: 0 tokens saved`. In the unmodified reference setup, the built-in Pak builder preserves every
system, user, and assistant conversation turn, including long history. See
[First Measured Request Receipt](./first-receipt.md) for the five-minute
reference target and the separate explicit compression surfaces.

This zero-savings receipt proves the request traversed the proxy and was
recorded without a false reduction claim. `tokenpak compress` and companion
`prune_context` provide supported positive compression measurements. `tokenpak
demo` uses an offline fixture.

### Connect your normal client afterward

```bash
tokenpak integrate # list clients and detection status
```

Review the suggested client-specific changes and rollback instructions
before choosing whether to apply any of them. The three-command receipt
path needs no persistent integration change.

### Editions, security, and compliance

The Apache-2.0 local proxy and CLI are available in the open-source package.
Public enrollment for TokenPak Pro is closed. See [edition boundaries](./multipak.md)
for the features in each.

For trust review, start with
[security architecture](./guides/enterprise/security-architecture.md) and
[compliance mapping](./guides/enterprise/compliance-mapping.md). Those docs map
deployment controls and reports. They do not change the beta support
model or imply hosted processing by the OSS package.

---

## SDK Path: Protocol-First

Install the same Python package as in the proxy walkthrough. The following
examples use only the local library. They do not start a server or send prompts.

### Make the important text fit

Suppose a support engineer wants to explain a failed migration. The task and
the error message matter more than the rest of the build log.

```python
from tokenpak import ContextPack, PackBlock, count_tokens

pack = ContextPack(budget=128)
pack.add(PackBlock(
    id="task", type="instructions", priority="critical",
    content="Explain the failure and suggest a safe next step.",
))
pack.add(PackBlock(
    id="error", type="knowledge", priority="high",
    content="Migration stopped because the timezone column is missing.",
))
pack.add(PackBlock(
    id="log", type="knowledge", priority="low", max_tokens=24,
    content="Running the database migration checks. " * 80,
))

compiled = pack.compile()
print(compiled.to_prompt())
print(compiled.report)
assert "timezone" in compiled.to_prompt()
assert count_tokens(compiled.to_prompt()) <= 128
```

Read the report alongside the returned prompt. The repeated log should be
shorter, while the task and missing column remain visible. Rerun with a lower
budget to see how the decision changes. Even a critical block needs room.

The default count estimates tokens from text length. Installing
`python -m pip install "tokenpak[tokens]"` enables the optional `cl100k_base`
counter when its data is available. A provider using another tokenizer or
adding message formatting can count differently.

### Prepare the result for your client

```python
from tokenpak import ContextPack, PackBlock

pack = ContextPack(budget=128)
pack.add(PackBlock("task", "instructions", "Summarize the migration."))
compiled = pack.compile()

text = compiled.to_prompt()
messages = compiled.to_messages()
print(text)
print(messages)
```

`to_prompt()` gives you a single string. With the default arguments,
`to_messages()` wraps that text in a user message. Inspect the roles before
adding it to an existing conversation. `to_anthropic()` returns the compiled
text as the system string and an empty message list. Add the user's actual
message in your client before sending a request.

## Use an existing client

Check `tokenpak status`, then run `tokenpak integrate` to see the clients
detected on this machine. For the default proxy port, an OpenAI-compatible
client that appends `/chat/completions` needs `http://127.0.0.1:8766/v1`.
An Anthropic-native client that appends `/v1/messages` needs
`http://127.0.0.1:8766`.

Keep the client's usual authentication. Before sending traffic, check that the
proxy is healthy and that the selected client is pointing at the same port.
For connection problems see [Getting started](getting-started.md#connect-your-llm-client)
and the [FAQ](faq.md).

## Next steps

- [Explore the Python SDK](API_REFERENCE.md) for public imports and methods.
- [Find a local passage](getting-started.md#index-a-folder) before building a prompt.
- [Measure a request](first-receipt.md) and [interpret the reports](guides/telemetry.md).
- [Set up a companion](companion-mcp.md) or review the [companion HTTP API](api-tpk-v1.md).
- [Get the runnable examples](https://github.com/tokenpak/tokenpak/blob/main/examples/README.md) when using a package install.
