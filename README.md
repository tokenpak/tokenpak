# TokenPak — The TIP Control Plane for Coding Agents

[![PyPI version](https://img.shields.io/pypi/v/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![Python 3.10+](https://img.shields.io/pypi/pyversions/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-green.svg)](LICENSE)

> **The open logistics layer for AI context — built on the TokenPak Integrity Protocol (TIP): pre-send Spend Guard, automatic Session Reroute, prompt-cache forensics, calibrated forecasting, and portable Knowledge Paks.**

TokenPak sits locally between Claude Code, Codex, or your LLM SDK and your upstream provider. Default passthrough preserves conversation turns byte-for-byte so provider prompt caches stay intact, while giving you real-time visibility and pre-send control over every request:

- **Automatic Session Reroute (`tokenpak reroute`)** — calculates exact continue-vs-cold-start break-even economics across warm cache reads, expired-cache `1.25×` TTL rewrite penalties, and off-topic pivots. Even when your session cache is warm, switching subjects on a large thread can cost more than cold-starting cleanly; TokenPak runs the math automatically (`advise` headers or `enforce` HTTP 402 circuit breaker) and generates a compact **TIP Handoff Pak** (`[TIP: reroute=skip]` to continue anyway).
- **Pre-Send Spend Guard** — stops runaway token spikes and rolling session drain *before* the upstream provider call with structured HTTP 402 responses and inline `[TIP: allow=once max=$X]` release, keeping your session alive without surprise bills.
- **Prompt-Cache Forensics (`tokenpak cache-audit`)** — reads your local SQLite flight recorder (`monitor.db`) to show true prompt-cache hit rates, net provider cache savings vs. write overhead, median TTFB, and the exact event (`tools_changed`, `mcp_server_added`, `system_changed`, `cache_control_position_changed`) that busted your cached prefix.
- **Calibrated Spend & Time Forecasting (`/v1/messages/forecast`)** — empirical-Bayes p50/p90 output token, USD cost, TTFB, and duration bands blended from your own session + model history, plus split-conformal session runway in the Claude Code footer, Codex pane, and `tokenpak status`.
- **TIP Spine — Portable Knowledge Paks & Lazy `ctx://` Context** — structured, local-first TIP-1.x Paks (Handoff Paks, Vault Paks, and content-addressed `ctx://` chunks via `tokenpak pak` and `tokenpak ica`) plus optional cache-safe context tools when you explicitly opt in.

**Know how far your agent can go — and exactly when to start fresh.** Forecasts are empirical ranges derived from your own local history, not guesses; models without enough history honestly report `learning`. Provider-bound requests travel directly to your configured provider with no TokenPak cloud relay.

---

## Who benefits from TokenPak?

- **Developers who switch between projects** can carry a short decision record into the next session. A useful handoff names the revision, what changed and where to verify it.
- **Developers who run long coding sessions** can compare continuing a thread with starting fresh. Cache history helps explain why two similar requests can cost different amounts.
- **People running unattended agents** can set spending limits and check whether a run is consuming its budget faster than expected.
- **Teams sharing work across tools** can pass along a portable Pak with the task, key decisions and remaining checks. The next developer can verify those details against the current code.

If you usually finish a task in one conversation, resuming that thread or keeping a short project note may be enough.

## Up and running in three commands

Want to try it offline first? After installing, run `tokenpak demo`. It uses a
built-in example and needs no provider credentials. To check a prompt of your
own, run `tokenpak optimize --file prompt.txt --show-diff` for suggested edits
and estimated token counts. The file stays on your machine and is left intact.

Prerequisites: Python 3.10+ and an already authenticated coding-agent client (Claude Code, Codex, or an Anthropic/OpenAI SDK workflow).

```bash
uv tool install tokenpak                         # or: python -m pip install tokenpak
tokenpak serve --profile balanced --stats-footer # terminal 1; leave running
tokenpak codex                                   # terminal 2 (or: tokenpak claude)
```

After the first turn, run `tokenpak last` to see the model, HTTP status, token
counts, latency and estimated cost. The [local receipt](docs/first-receipt.md)
works even after you stop the proxy. After a few turns, compare requests and
check how much of your input came from the provider cache.

```bash
tokenpak last --limit 5 --line
tokenpak cache-audit --hours 24
tokenpak reroute status --hours 24
```

You can also simulate warm-cache vs. expired-cache vs. off-topic break-even math offline with zero API calls:

```bash
tokenpak reroute simulate --history-tokens 80000 --cache expired
tokenpak reroute simulate --history-tokens 95000 --cache warm --drift 0.85
```

In the default passthrough setup, conversation turns stay byte-preserved (keeping provider prompt caches intact and truthfully reporting `0 tokens saved` for explicit compression until you opt in), while you immediately get local request receipts, prompt-cache forensics, calibrated cost/time forecasts, Spend Guard, and Session Reroute.

---

## Works with

- **First-class integrations:** Claude Code and Codex.
- **Tested SDK adapters:** Anthropic SDK, OpenAI SDK, and LiteLLM.
- **Compatibility targets (not yet independently verified):** Cursor, Cline, Continue.dev, and Aider.

Run `tokenpak integrate` for client-specific setup steps.

---

## Install

```bash
uv tool install tokenpak      # or: pipx install tokenpak
```

To use TokenPak as a Python library inside a project, run `pip install tokenpak` inside an active virtual environment. Requires Python 3.10+.

See [docs/install-guide.md](docs/install-guide.md) and [docs/quickstart.md](docs/quickstart.md) for installer options and per-client configuration.

Exposing the proxy beyond `127.0.0.1`? Set `TOKENPAK_PROXY_AUTH_TOKEN` to require `Authorization: Bearer <token>` on remote requests (see [docs/configuration/proxy-auth.md](docs/configuration/proxy-auth.md)).

---

## Core capabilities

- **TIP Session Reroute (`tokenpak reroute`, `POST /v1/messages/reroute`)** — real-time continue-vs-cold-start cost curve modeling (warm cache reads, expired 5-min TTL `1.25×` rewrite penalties, cold rates, topic-pivot detection), automatic TIP-1.x Handoff Pak generation, `advise` headers, and opt-in `enforce` HTTP 402 circuit breaking. See [docs/reroute.md](docs/reroute.md).
- **TIP Spend Guard** — pre-send circuit breaker that stops runaway single requests and cumulative session drain before provider send, with interactive release or `[TIP: allow=once max=$X]` directives. See [docs/spend-guard.md](docs/spend-guard.md).
- **Prompt-Cache Forensics (`tokenpak cache-audit`)** — read-only `monitor.db` audit of cache hit rates, net provider cache savings vs. write overhead, median TTFB, and exact cache-invalidation causes (`tools_changed`, `mcp_server_added`, `system_changed`, `cache_control_position_changed`).
- **Session Trip Computer & Calibrated Forecasting (`POST /v1/messages/forecast`)** — empirical per-request output/cost/TTFB/duration bands and walk-forward split-conformal session burn and runway, visible in the Claude Code footer, Codex pane, and `tokenpak status`.
- **TIP Spine — Portable Paks & Lazy `ctx://` Context (`tokenpak pak`, `tokenpak ica`)** — local-first TIP-1.x Paks (Handoff Paks, Vault Paks), content-addressed lazy `ctx://` resolution (`tokenpak ica hook`), calibrated deferral routing, and multi-arm fidelity gates. See [docs/multipak.md](docs/multipak.md).
- **Local Flight Recorder & Causal Attribution (`monitor.db`)** — per-model, per-session, and per-agent cost and latency telemetry stored locally in SQLite with no cloud relay. Provider cache reuse is always reported separately from explicit context reduction.
- **Vault Indexing & Semantic Search** — index local codebases and search without an LLM call.
- **Optional Cache-Safe Context Tools** — explicit compression commands (`tokenpak compress`, `tokenpak preview`, `tokenpak demo`), customizable YAML recipes, A/B replay, and side-by-side workload proof (`tokenpak prove run`).
- **Dispatch (v0.1-alpha preview)** — scoped, resumable workflow-control runtime (`[dispatch]` optional extra). See [docs/guides/dispatch.md](docs/guides/dispatch.md).

<details>
<summary>Offline TIP Control-Plane demo (<code>tokenpak demo</code>)</summary>

Run `tokenpak demo` to inspect Session Reroute break-even math, Spend Guard, Cache Audit, and optional compaction on a built-in fixture without provider credentials or spend:

```
┌──────────────────────────────────────────────────────────────┐
│  TokenPak — TIP Control Plane (Offline Fixture Demo)         │
├──────────────────────────────────────────────────────────────┤
│  Data source                        built-in sample fixture  │
│  Receipt status                       not a savings receipt  │
├──────────────────────────────────────────────────────────────┤
│  Session Reroute        80k stale history, 5m cache expired  │
│    Verdict                     REROUTE (break-even: turn 1)  │
│    6-turn cost            $0.51 vs $0.10 (save $0.42 / 81%)  │
│    Handoff Pak                      ~250 tok (sheds 79,750)  │
├──────────────────────────────────────────────────────────────┤
│  Spend Guard    HTTP 402 pre-send pause + [TIP: allow=once]  │
│  Cache Audit           tracks hit rate & tools/system busts  │
├──────────────────────────────────────────────────────────────┤
│  Optional compaction                      747 -> 502 tokens  │
│  Fixture delta                          245 tokens  (32.8%)  │
│  Fixture cost delta                    $0.00073 per fixture  │
└──────────────────────────────────────────────────────────────┘
```

This is an illustrative offline fixture, not a measured request receipt. For local runnable scripts (which are not bundled in the PyPI wheel), clone `https://github.com/tokenpak/tokenpak.git`, run `python examples/basic_compression.py`, or browse [examples/README.md](examples/README.md).

</details>

---

## Support

- **Docs:** [docs/quickstart.md](docs/quickstart.md) · [Session Reroute](docs/reroute.md) · [Spend Guard](docs/spend-guard.md) · [API reference](docs/api-tpk-v1.md)
- **Issues:** [github.com/tokenpak/tokenpak/issues](https://github.com/tokenpak/tokenpak/issues)
- **Discussions:** [github.com/tokenpak/tokenpak/discussions](https://github.com/tokenpak/tokenpak/discussions)
- **Email:** hello@tokenpak.ai

---

## License

TokenPak is licensed under the Apache License 2.0 — see [LICENSE](LICENSE).

### Trademark

"TokenPak", the TokenPak name, logo, and brand assets are trademarks of TokenPak and are **not** licensed under Apache-2.0 (Apache-2.0 §6 grants no trademark rights). Nominative and reference use — for example "works with TokenPak" or "a plugin for TokenPak" — is fine. Using the name or logo in a way that implies endorsement, sponsorship, or affiliation, or naming a fork, product, or service "TokenPak" (or something confusingly similar), is not.
