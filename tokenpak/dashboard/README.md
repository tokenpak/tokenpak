# TokenPak — TPK Control-Plane Dashboard

Embedded local web UI served directly by the TokenPak proxy at `http://127.0.0.1:8766/dashboard` (open with `tokenpak dashboard`).

## Purpose & Design

Built around TokenPak's **TPK Control Plane** for coding agents rather than legacy compression-ratio counters:

1. **Command Bar & OAuth-Aware Status Strip** — time-window switcher (`1h`, `24h`, `7d`, `All`), proxy health, OAuth/passthrough awareness (no false credential errors when Claude Code / Codex authenticate per-request), live in-flight count, and uptime.
2. **Executive KPI Strip** — **Estimated Cost at API List Rates** (with the ledger errors and the retry-boundary failure records, never added together), **Net Value of Cache Reads at List Rates & Hit Rate**, **TokenPakGuard Policy/Interventions**, and **Session Reroute Saveable USD**.
3. **Prompt-Cache Forensics** (`GET /v1/cache-audit`) — stacked token mix bar (cached read vs. cache write vs. uncached input), per-model hit rate & TTFB p50 table, and top cache-invalidation root causes with estimated USD rewrite impact.
4. **Session Reroute Radar & Handoff Paks** (`GET /v1/reroute/scan`, `GET /v1/paks/handoffs`) — live continue-vs-cold-start opportunities with 1-click CLI check copy, plus saved TPK-1.0 Handoff Paks with 1-click **Copy Seed** resume. If `TOKENPAK_PROXY_KEY` is set, the page shows the Paks only if it needs and has its access token (`TOKENPAK_DASHBOARD_AUTH=1`).
5. **Request Log, Top Sessions & TokenPakGuard Policy** — filterable log of the newest 20 requests (Uncached In, Cache Read, Cache Write, Output, Cost, Latency, Origin), the 20 sessions with the highest estimated cost in the window, TokenPakGuard bands & recent interventions with clickable `[TPK: ...]` directive chips, and Optional Context Compaction clearly separated.

## Architecture

- Self-contained `tokenpak/dashboard/index.html` with zero external CDN or third-party script requests.
- Non-blocking per-panel fetches with independent timeouts so one slow endpoint never blanks the dashboard.
- While visible, refreshes the totals and the newest requests every 10 seconds and the other panels every 30 seconds. It pauses when the tab is backgrounded.
