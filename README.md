# TokenPak — X-Ray Vision & Circuit Breakers for Coding Agents

[![PyPI version](https://img.shields.io/pypi/v/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![Python 3.10+](https://img.shields.io/pypi/pyversions/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-green.svg)](LICENSE)

> **The open logistics layer for AI context.**

TokenPak is a local proxy for Claude Code, Codex, and SDK-driven coding agents. It gives you real-time visibility and pre-send control over every request:

- **Prompt-cache forensics (`tokenpak cache-audit`)** — see your prompt-cache hit rate, net provider cache savings, median TTFB, and the exact event (`tools_changed`, `mcp_server_added`, `system_changed`, `cache_control_position_changed`) that just busted your cached prefix.
- **Calibrated spend & time forecasting** — per-request p50/p90 output token, USD cost, TTFB, and duration estimates blended from your own session + model history (`/v1/messages/forecast`), plus walk-forward split-conformal session runway in the Claude Code footer, Codex pane, and `tokenpak status`.
- **Pre-send Spend Guard** — stops runaway spikes and cumulative session drain *before* the upstream provider call, with inline `[TIP: allow=once max=$X]` release so you keep your session alive.
- **Cache-safe ICA context packs (`tokenpak ica`)** — structured hybrid packs, lazy content-addressed `ctx://` resolution (`tokenpak ica hook`), calibrated deferral routing, and multi-arm fidelity gating.

**Know how far your agent can go.** Forecasts are empirical ranges derived from your own recorded history, not guarantees; cells without enough local history honestly show `learning`. Provider-bound requests go straight to your chosen provider with no TokenPak cloud relay, and default passthrough preserves conversation turns byte-for-byte.

---

## First measured receipt & cache audit in three commands

Prerequisites: Python 3.10+ and an already authenticated supported client. The
reference path below uses Codex (or `tokenpak claude` for Claude Code) and
reuses your existing OAuth login and normal default model. An API key or
explicit model override is optional. Run it from a real project; provider usage
may count against your subscription or incur provider charges.

```bash
uv tool install tokenpak                         # or: python -m pip install tokenpak
tokenpak serve --profile balanced --stats-footer # terminal 1; leave running
tokenpak codex                                   # terminal 2 (or: tokenpak claude)
```

After a few turns, inspect your prompt-cache health and what busted your cache:

```bash
tokenpak cache-audit --hours 24
```

In this unmodified passthrough setup, conversation turns stay intact (so
explicit compression truthfully reports `0 tokens saved` until you opt in),
while you immediately get live request receipts, prompt-cache hit/invalidation
forensics, calibrated turn/cost/time forecasts, and pre-send Spend Guard.

See the [first receipt guide](docs/first-receipt.md) for prerequisites and
separate explicit compression surfaces.

## Offline fixture demo

To inspect compression without credentials or provider spend:

```bash
tokenpak demo
```

```
┌──────────────────────────────────────────────────────┐
│  TokenPak — Offline Fixture Demo                     │
├──────────────────────────────────────────────────────┤
│  Scenario              DevOps agent (config + logs)  │
│  Data source                built-in sample fixture  │
│  Savings drivers                      dedup + alias  │
├──────────────────────────────────────────────────────┤
│  Original                                747 tokens  │
│  Compressed                              502 tokens  │
│  Fixture delta                  245 tokens  (32.8%)  │
│  Fixture cost delta            $0.00073 per fixture  │
│  Receipt status               not a savings receipt  │
├──────────────────────────────────────────────────────┤
│  Stages: dedup, alias, segmentize, directives        │
└──────────────────────────────────────────────────────┘
```

> This is an illustrative fixture, not a measured first-request receipt. Token
> counts vary by route and workload. Measure your own with `tokenpak savings`;
> inspect provider-cache vs. TokenPak attribution with
> `tokenpak status --tip-cache`.

---

## Works with

- **Tested SDK adapters:** OpenAI SDK, Anthropic SDK and LiteLLM.
- **First-class integrations:** Claude Code and Codex.
- **Compatibility targets, not yet independently verified:** Cursor, Cline,
  Continue.dev and Aider.

Run `tokenpak integrate` to see the full client list with setup guides for each.

---

## Install

```bash
uv tool install tokenpak      # or: pipx install tokenpak
```

Either one installs the `tokenpak` command into its own isolated environment.
To use TokenPak as a library inside a project, `pip install tokenpak` into an
activated virtual environment instead.

See [docs/install-guide.md](docs/install-guide.md) for per-installer detail,
optional extras, and the `externally-managed-environment` (PEP 668) error.
See [docs/quickstart.md](docs/quickstart.md) for per-client configuration.

Requirements: Python 3.10+.

Exposing the proxy beyond `127.0.0.1`? Set `TOKENPAK_PROXY_AUTH_TOKEN` to a
shared secret to require `Authorization: Bearer <token>` on remote requests
(see [docs/configuration/proxy-auth.md](docs/configuration/proxy-auth.md)).

---

## Runnable examples

The PyPI wheel keeps the install slim and does not bundle the repository's
top-level examples. To run them after a normal package install, clone or
download the source tree for the example files:

```bash
git clone https://github.com/tokenpak/tokenpak.git
cd tokenpak
python -m venv .venv
source .venv/bin/activate
python -m pip install -U tokenpak
python examples/basic_compression.py
```

`examples/basic_compression.py` is local-first and does not require provider
credentials. See [examples/README.md](examples/README.md) for the full examples
index and developer editable-install path.

---

## What's included

> **Dispatch (v0.1-alpha preview):** a scoped, resumable, reviewable workflow-control surface. Released packages include the CLI and runtime modules; runtime commands require the optional `[dispatch]` dependencies. Live station execution and delivery receipts are not wired yet. See the [Dispatch guide](docs/guides/dispatch.md).

- **Prompt-cache forensics (`tokenpak cache-audit`)** — inspect hit rate, net provider cache savings, median cache-read share, median TTFB, and top cache-invalidation causes (`tools_changed`, `mcp_server_added`, `system_changed`, `cache_control_position_changed`).
- **Session trip computer & calibrated forecasting** — measured usage, empirical per-request cost/output/TTFB/duration bands (`/v1/messages/forecast`), and walk-forward split-conformal session burn and runway, on by default in the Claude Code footer and Codex pane. Forecasts are estimates shown as ranges, not guarantees, and appear only when local history clears the calibration floor; the rest show `learning`.
- **Context tools and truthful receipts** — explicit compression operations can
  reduce eligible content. The built-in Pak builder preserves role-bearing
  conversation turns; byte-preserved routes report zero product-attributed
  reduction. Inspect recorded usage with `tokenpak savings` and cache attribution
  with `tokenpak status --tip-cache`. `make benchmark-headline` exercises a fixed
  fixture; its result is not a default-proxy savings receipt.
- **Client integration** — setup guides and helpers for the compatibility tiers above
- **Routing policy** — configuration and observe-mode records; automatic model
  changes and fallback enforcement are not active by default
- **Cost tracking** — per model, per session, per agent; local SQLite, adds no cloud service
- **TIP Spend Guard** — pre-send circuit breaker; blocks runaway requests before provider call. Yes/No release or `[TIP: allow=once max=$X]` directive. Catches both single-request spikes and the death-by-1000-cuts pattern via session-cumulative tracking. See [docs/spend-guard.md](docs/spend-guard.md).
- **Vault indexing + semantic search** — index your codebase; search without an LLM call
- **Context Paks (`tokenpak pak`)** — read-only Vault Pak adapter, companion journal promotion-candidate marking, `tokenpak pak` CLI, and `/pak/v1/*` proxy routes. See [docs/multipak.md](docs/multipak.md).
- **ICA Protocol (`tokenpak ica`)** — hybrid structured context packs, lazy content-addressed context store, calibrated model-tier routing, and multi-arm fidelity gating.
- **CLI + proxy server** — `tokenpak serve`, `tokenpak cost`, `tokenpak savings`
- **Value proof** — `tokenpak prove run` benchmarks direct API vs. TokenPak on your own prompt workload and prints a side-by-side cost/token report. See the [value proof guide](docs/guides/value-proof.md).
- **A/B testing and replay/debug** — compare compression configs, replay past requests
- **57 built-in compression recipes** — YAML, customizable

Provider cache reuse is distinct from TokenPak context reduction. A provider cache hit does not mean the proxy omitted that context from the request. See [docs/quickstart.md](docs/quickstart.md) and [docs/api-tpk-v1.md](docs/api-tpk-v1.md) to get started.

---

## Support

- **Docs:** [docs/quickstart.md](docs/quickstart.md) · [API reference](docs/api-tpk-v1.md) · [examples/README.md](examples/README.md)
- **Issues:** [github.com/tokenpak/tokenpak/issues](https://github.com/tokenpak/tokenpak/issues)
- **Discussions:** [github.com/tokenpak/tokenpak/discussions](https://github.com/tokenpak/tokenpak/discussions)
- **Email:** hello@tokenpak.ai

---

## License

TokenPak is licensed under the Apache License 2.0 — see [LICENSE](LICENSE).

### Trademark

"TokenPak", the TokenPak name, logo, and brand assets are trademarks of TokenPak and are **not** licensed under Apache-2.0 (Apache-2.0 §6 grants no trademark rights). Nominative and reference use — for example "works with TokenPak" or "a plugin for TokenPak" — is fine. Using the name or logo in a way that implies endorsement, sponsorship, or affiliation, or naming a fork, product, or service "TokenPak" (or something confusingly similar), is not.
