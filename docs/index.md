# TokenPak

> **The TIP control plane for coding agents — Spend Guard, Automatic Session Reroute, Prompt-Cache Forensics, Calibrated Forecasting, and Portable Knowledge Paks.**

TokenPak is a local proxy for Claude Code, Codex, and SDK-driven coding agents. It preserves conversation turns byte-for-byte by default so provider prompt caches stay intact, while giving you real-time session forecasting, automatic continue-vs-cold-start rerouting (`tokenpak reroute`), pre-send Spend Guard circuit breakers, and prompt-cache forensics (`tokenpak cache-audit`).

**Know how far your agent can go — and exactly when to start fresh.** Forecasts are empirical ranges derived from your own local history, not guarantees, and models without enough local history report `learning`. Provider-bound requests travel directly to your configured provider with no TokenPak cloud relay.

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://python.org)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

---

## Why TokenPak?

LLM APIs charge per token. Install TokenPak, launch your agent through it, and get a measured receipt on the first request, then see your session's usage and runway as you work, without changing your code.

| Metric | Value |
|--------|-------|
| Average token reduction | **measure on your workload with `tokenpak savings`** |
| Local operations | **status, search, cost, and route checks read local state** |
| Cold start overhead | **< 100ms** |
| Indexing throughput | **2,700+ files/sec** |

---

## Core Principles

=== "Local Data"
 Prompts are handled by your local proxy, then forwarded only to your configured provider.

=== "Zero Credentials"
 Pure passthrough proxy — your API keys go directly to providers and are not stored by TokenPak.

=== "Zero Lock-in"
 Downgrade anytime. Keep all your data. No vendor dependencies.

=== "Zero Tokens for Ops"
 Status, search, and cost reports read local state instead of calling the LLM.

---

## Quick Start

```bash
pip install tokenpak
tokenpak serve --port 8766
```

Then point your LLM client at `http://localhost:8766` (OpenAI-compatible clients: `http://localhost:8766/v1`). That's it. See [Getting Started](getting-started.md) for the full walkthrough.

---

## What's Inside

<div class="grid cards" markdown>

- :material-fast-forward: **[Getting Started](getting-started.md)**

 Install TokenPak and record your first measured request in 5 minutes.

- :material-console: **[CLI Reference](cli-reference.md)**

 Every command, every flag, with examples.

- :material-lan: **[Proxy Setup](guides/proxy-setup.md)**

 Connect Claude Code, Codex, or the OpenAI SDK, Anthropic SDK and LiteLLM adapters. Cursor, Cline, Continue.dev and Aider are compatibility targets, not yet independently verified.

- :material-chef-hat: **[Recipe Development](guides/recipes.md)**

 Build custom compression recipes for your domain.

- :material-chart-bar: **[Telemetry & Dashboard](guides/telemetry.md)**

 Track costs, view savings, export reports.

- :material-server: **[Team Server](guides/team-server.md)**

 Planned architecture for a shared proxy, not a shipped feature.

</div>

---

## Documentation Reference

### Quick Links

| Document | Description |
|----------|-------------|
| [Getting Started](getting-started.md) | 5-minute setup guide |
| [TIP Session Reroute](reroute.md) | Continue-vs-cold-start forecasting & TIP Handoff Paks |
| [TIP Spend Guard](spend-guard.md) | Pre-send circuit breaker & rolling session caps |
| [CLI Reference](cli-reference.md) | All commands and flags |
| [REST API Reference](REST_API.md) | REST endpoints |
| [Embedding API Reference](embedding-api-reference.md) | Embedding proxy: providers, failover, env vars |
| [Python SDK Reference](API_REFERENCE.md) | Python API for programmatic use |
| [Runnable Examples](https://github.com/tokenpak/tokenpak/blob/main/examples/README.md) | Clone/download path for examples used with a package install |
| [FAQ](faq.md) | Common questions and troubleshooting |

---

### Architecture & Design

| Document | What It Covers |
|----------|----------------|
| [ARCHITECTURE.md](architecture.md) | System design, compression pipeline, block registry |
| [Compression Deep Dive](compression.md) | How compression works, modes, recipes |
| [Cache System](cache.md) | LRU cache, vault registry, change detection |

### Operations & Deployment

| Document | What It Covers |
|----------|----------------|
| [DEPLOYMENT.md](DEPLOYMENT.md) | Production deployment, systemd, Docker, scaling |
| [Troubleshooting](troubleshooting.md) | Symptom-first problem solving with copy-paste commands |
| [Error Codes](errors.md) | Full error code reference (TP-Exxx) |
| [Telemetry](telemetry.md) | Cost tracking, privacy model, data retention |
| [FAQ](faq.md) | Common questions, budget, log reading, vault |

### Guides

| Guide | What You'll Learn |
|-------|-------------------|
| [Proxy Setup](guides/proxy-setup.md) | Multi-provider routing, SSL, authentication |
| [Recipe Development](guides/recipes.md) | Custom compression recipes |
| [Telemetry Dashboard](guides/telemetry.md) | Cost reports, export, alerts |
| [Team Server](guides/team-server.md) | Planned shared-proxy architecture (not shipped) |

---

### CLI Reference

```bash
# Core
tokenpak serve # Start proxy
tokenpak status # Health check
tokenpak cost # Cost report
tokenpak savings # Token savings

# Compression
tokenpak compress # Dry-run compression
tokenpak demo # Offline fixture demo
tokenpak debug list # View recent request traces

# Vault
tokenpak index # Index directory
tokenpak vault search # Semantic search
tokenpak calibrate # Auto-tune performance

# Routing
tokenpak route add # Add routing rule
tokenpak route list # List rules
```

See [CLI Reference](cli-reference.md) for complete documentation.

### Python SDK

```python
from tokenpak import pack_prompt

prompt = pack_prompt(
    system="Keep the existing public API.",
    docs="Failing test: assert subtotal([]) == 0",
    history="Older design notes. " * 80,
    budget=128,
    strict=True,
)
print(prompt)
```

The [SDK workflows](guides/sdk-workflows.md) show how to protect the failing
test too, inspect the compiler's decisions and preview provider requests.
See the [Python SDK reference](API_REFERENCE.md) for function signatures.

---

### Contributing

| Document | What It Covers |
|----------|----------------|
| [CONTRIBUTING.md](https://github.com/tokenpak/tokenpak/blob/main/CONTRIBUTING.md) | Development setup, testing, PR process |
| [Recipe SDK](guides/recipe-sdk.md) | Building custom compression recipes |

Quick dev setup:

```bash
git clone https://github.com/tokenpak/tokenpak
cd tokenpak
pip install -e ".[dev]"
pytest
```

---

### Performance

| Metric | Value |
|--------|-------|
| Average token reduction | **measure on your workload with `tokenpak savings`** |
| Local operations | **status, search, cost, and route checks read local state** |
| Indexing throughput | **2,700+ files/sec** |
| Search latency | **~23ms** |
| Cold start overhead | **< 100ms** |

See [ARCHITECTURE.md](architecture.md) for benchmarks.

---

### External Links

- **GitHub:** [github.com/tokenpak/tokenpak](https://github.com/tokenpak/tokenpak)
- **PyPI:** [pypi.org/project/tokenpak](https://pypi.org/project/tokenpak/)
- **Issues:** [GitHub Issues](https://github.com/tokenpak/tokenpak/issues)
- **Discussions:** [GitHub Discussions](https://github.com/tokenpak/tokenpak/discussions)
