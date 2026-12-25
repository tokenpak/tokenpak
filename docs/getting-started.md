# Getting Started (Day 1 Quick Start)

Get TokenPak running in under 5 minutes.

> **Want the full journey?** This page covers Day 1 only. For Day 3 through Day 30 — savings reports, recipe customization, budgets, and production deployment — see the [full Onboarding Guide](onboarding.md).

---

## Requirements

- Python 3.10+
- An existing authenticated LLM client (Codex, Claude Code, an SDK, etc.)

Provider API keys and explicit model overrides are optional client-specific
choices, not TokenPak installation requirements. The first-receipt reference
path reuses an existing Codex OAuth login and its normal model selection.

---

## Install

=== "pip"
 ```bash
 pip install tokenpak
 ```

=== "From source"
 ```bash
 git clone https://github.com/tokenpak/tokenpak
 cd tokenpak
 pip install -e .
 ```

=== "With optional extras"
 ```bash
 # Semantic/vector search
 pip install tokenpak[retrieval]

 # LLMLingua compression engine
 pip install tokenpak[compression]

 # Exact OpenAI-compatible token counts
 pip install tokenpak tiktoken
 ```

---

## Record One Measured Request

For the canonical first-use path, follow
[First Measured Request Receipt](first-receipt.md). It installs TokenPak, starts
one receipt-enabled foreground proxy, and records one real project request with
truthful zero-savings attribution. Complete that path before starting another
proxy or applying a client integration.

## Explore a sample without provider traffic

Run `tokenpak demo` to see a built-in example. To inspect cache hits across
models, generate 20 synthetic requests from the past hour and open their report.

```console
tokenpak demo --seed --seed-count 20 --seed-hours 1
tokenpak demo --report
tokenpak demo --report --json
```

**With hits** counts requests that reused cached input. **Read tokens** counts
the tokens they reused. A single large hit can account for more reused tokens
than several small ones. The JSON field `cache_hit_rate` is a fraction from 0 to 1.

Each seed appends marked samples to the active `compression_events.jsonl` log.
The report includes previous samples in that log and excludes real requests.
It creates no provider receipts. Use `tokenpak demo --clear` to remove all
entries marked `"is_demo": true` from the active log. Rotated logs stay unchanged.
The seed and clear commands also accept `--json`.

---

## Save a local proxy configuration

Use `tokenpak setup` for the interactive wizard. For a new profile you can
also choose the profile and port in one command.

```bash
tokenpak setup --profile balanced --port 8766
tokenpak start
tokenpak status
```

Setup saves your choices. A fresh installation uses `~/.tpk/config.yaml`.
Existing installations can keep their current home. Authenticated clients
can use their existing credentials. Setup leaves client settings unchanged
and keeps provider keys out of the file.

`tokenpak start` runs the proxy in the background. You can combine setup and
startup by adding `--start` to the setup command. Use `tokenpak restart` to
reload your settings and `tokenpak stop` to shut it down. In a script, pass
`--yes` to setup only when you intend to overwrite an existing configuration.

For a different port, replace `8766` in the setup command and the client
examples below. Both `start` and `serve` prefer an explicit `--port`, then
`TOKENPAK_PORT`, then the saved setting. A top-level `port` takes precedence
over the wizard's `proxy.port`. Without a selection the default is 8766.
For a temporary override shared by several commands, set `TOKENPAK_PORT`
in the shell where you run them.

---

## Run a foreground session without setup

For a single session, run this in a separate terminal. Stop any previous
proxy on the same port first.

```bash
tokenpak serve --port 8766
```

Wait for the startup message, then connect your client to
`http://localhost:8766`. Press Ctrl+C in the proxy terminal to stop it.

---

## Connect Your LLM Client

Review detected integrations and client-specific instructions first:

```bash
tokenpak integrate
```

You can also configure a client manually:

=== "Claude Code"
 Configure in `~/.claude/settings.json`:
 ```json
 {
 "env": {
 "ANTHROPIC_BASE_URL": "http://localhost:8766"
 }
 }
 ```
 Or set in your shell config:
 ```bash
 export ANTHROPIC_BASE_URL=http://localhost:8766
 ```

=== "OpenAI Python"
 ```python
 from openai import OpenAI

 client = OpenAI(
 base_url="http://localhost:8766/v1",
 api_key="your-key-here"
 )
 ```

=== "OpenAI CLI"
 ```bash
 export OPENAI_BASE_URL=http://localhost:8766/v1
 ```

=== "Codex OAuth"
 ```bash
 tokenpak codex
 ```
 When the local proxy is healthy, the TokenPak launcher supplies the base-URL
 override for this invocation. Codex retains ownership of its OAuth login and
 selected/default model.

=== "Any HTTP client"
 Replace your provider base URL with `http://localhost:8766`, keeping any path
 suffix your client expects: OpenAI-compatible clients append `/chat/completions`
 to the base URL, so they need `http://localhost:8766/v1`; Anthropic-native
 clients append `/v1/messages` themselves, so they use `http://localhost:8766`
 with no `/v1`.
 TokenPak auto-detects the provider from the `Authorization` header and routes accordingly.

Client-supplied credentials pass through unchanged. TokenPak never stores them.

---

## Verify Ongoing Traffic

```bash
tokenpak status
```

Expected output:
```
✓ Proxy: running on :8766
✓ Compression: enabled (balanced mode)
✓ Cost tracking: active
✓ Session: 0 requests
```

Make a normal request through your client, then:

```bash
tokenpak cost
# Requests today: 1 | Cost today: <your measured total>
# Run tokenpak savings after real traffic for receipt-backed savings.
```

---

## Index Your Vault (Optional, Zero Tokens)

If you work with a large codebase or notes vault, index it for instant semantic search:

```bash
tokenpak index ~/notes
tokenpak vault repair # Check index health and rebuild stale entries
```

This uses a local SQLite registry — no LLM calls, no cost.

---

## Auto-Calibration (Recommended)

Let TokenPak calibrate optimal parallelism for your hardware:

```bash
tokenpak calibrate ~/notes --max-workers 8 --rounds 2
```

This runs once and saves a profile to `~/.tokenpak/calibration.json`. Future indexing runs use it automatically.

---

## Set a Budget (Optional)

Protect yourself from runaway costs:

```bash
tokenpak budget set --monthly 50 # $50/month limit
tokenpak budget alert --at 80% # warn at 80%
```

---

## Next Steps

- [Onboarding Guide](onboarding.md) — Day 3 through Day 30: savings reports, custom recipes, budgets, production deployment
- [Companion & MCP Setup](companion-mcp.md) — run Claude Code / Codex with the companion (budget, journal, vault tools) and the first-run MCP cold-start fix
- [Proxy Setup](guides/proxy-setup.md) — advanced proxy configuration, SSL, multi-provider
- [CLI Reference](cli-reference.md) — full command reference
- [Recipe Development](guides/recipes.md) — custom compression recipes
