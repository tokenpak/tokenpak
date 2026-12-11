# TokenPak TIP Control-Plane Dashboard

Embedded local web UI served directly by the TokenPak proxy at `http://127.0.0.1:8766/dashboard` (open with `tokenpak dashboard`).

## What It Shows

- **Today's Savings & Status Strip**: Live proxy health (`Healthy`, `Idle`, `Degraded`, `Error`), credential check, last request timestamp, and queue depth.
- **Spend Guard & Session Runway** (`POST /v1/messages/session-economics`): Live Spend Guard status pill, session spend & turn count, token breakdown, and remaining runway.
- **Prompt-Cache Forensics (24h)** (`GET /v1/cache-audit?hours=24`): Provider vs. TokenPak cache hit rates, net USD cache savings after write overhead, and top prefix invalidation causes (`system_changed`, `tools_changed`, etc.) with estimated USD rewrite impact.
- **Session Reroute Handoff Paks** (`GET /v1/paks/handoffs`): Saved TIP-1.x Handoff Paks with one-click **Copy seed** to resume work cleanly in a fresh session.
- **Recent Requests, Consumption Mode Lenses & Session Rollup**: Last 20 proxied requests, per-mode telemetry views (`CLI`, `TUI`, `tmux`, `SDK`, `IDE`, `cron`), and top sessions by request count.

## Architecture

- Served from `tokenpak/dashboard/index.html` with zero external CDN or third-party script dependencies.
- Auto-refreshes every 5 seconds while the browser tab is active (automatically pauses when backgrounded).
- All data stays local on `127.0.0.1:8766` (read from local SQLite telemetry and proxy state).

## Quick Start

```bash
tokenpak start
tokenpak dashboard
```
