# TokenPak — TypeScript SDK (source only)

> TypeScript client for the local **TokenPak TIP Control Plane** (`http://127.0.0.1:8766`) — pre-send spend forecasting, automatic Session Reroute, prompt-cache forensics, saved TIP Handoff Paks, typed HTTP 402 errors, and `[TIP: ...]` directive helpers — plus legacy standalone HTTP compression/cache/block clients. Not published to npm.

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

## Installation

This package is source-only (not published to npm). Build it from this repository (see [Development Setup](#development-setup)) and import from `dist/`.

## Requirements

- Node.js ≥ 18
- A running local TokenPak proxy (`tokenpak serve`, default `http://127.0.0.1:8766`) for `TokenPakControlClient`.
- Legacy clients (`CompressionEngine`, `CacheManager`, `BlockRegistry`, `TelemetryCollector`) target a standalone HTTP service on `http://localhost:8000` (e.g., [`examples/api_server`](../examples/api_server)).

---

## Development Setup

```bash
cd sdk/
npm ci
npm run build
npm test
```

---

## Quick Start — TIP Control Plane (`http://127.0.0.1:8766`)

```typescript
import {
  TokenPakControlClient,
  SpendGuardBlockedError,
  SessionRerouteError,
  parseRerouteHeaders,
  prependTipDirective,
} from './dist';

const tp = new TokenPakControlClient({
  baseUrl: 'http://127.0.0.1:8766',
  sessionId: 'auth-refactor',
});

// 1. Pre-send calibrated spend & latency forecast
const forecast = await tp.forecast({
  model: 'claude-sonnet-4-6',
  messages: [{ role: 'user', content: 'Refactor token refresh middleware' }],
});

// 2. Continue-vs-cold-start Session Reroute evaluation
const decision = await tp.reroute({
  model: 'claude-sonnet-4-6',
  messages: [{ role: 'user', content: 'Switch to Kubernetes ingress rules' }],
});

// 3. Prompt-cache forensics & saved TIP-1.x Handoff Paks
const audit = await tp.cacheAudit({ hours: 24 });
const handoffs = await tp.handoffs({ limit: 10 });

// 4. Canonical [TIP: ...] inline directives
const prompt = prependTipDirective('Continue anyway', {
  reroute: 'skip',
  maxCostUsd: 2.5,
});
```

### Handling HTTP 402 Interventions

```typescript
import {
  parseControlPlaneError,
  SpendGuardBlockedError,
  SessionRerouteError,
} from './dist';

const err = parseControlPlaneError(response.status, responseBody);
if (err instanceof SpendGuardBlockedError) {
  console.log(err.reason, err.projectedCostUsd, err.isHardStop);
} else if (err instanceof SessionRerouteError) {
  console.log(err.savingsUsd, err.handoffPakPath, err.seedPrompt);
}
```

---

## API Reference

### `TokenPakControlClient`

| Method | Proxy Endpoint | Purpose |
|---|---|---|
| `health(deep?)` | `GET /health` | Proxy health and circuit-breaker status |
| `status()` | `GET /status` | Runtime configuration and proxy status |
| `stats()` | `GET /stats` | Current session token/request statistics |
| `savings()` | `GET /savings` | Aggregated savings telemetry |
| `forecast(req)` | `POST /v1/messages/forecast` | Calibrated cost & latency bands before send |
| `reroute(req)` | `POST /v1/messages/reroute` | Continue-vs-cold-start math + TIP Handoff Pak |
| `sessionEconomics(req?)` | `POST /v1/messages/session-economics` | Deterministic session runway & guard state |
| `countTokens(req)` | `POST /v1/messages/count_tokens` | Local token count without upstream call |
| `cacheAudit(opts?)` | `GET /v1/cache-audit` | Prompt-cache hit rate & invalidation causes |
| `handoffs(opts?)` | `GET /v1/paks/handoffs` | Saved TIP-1.x reroute Handoff Paks |

### Legacy Standalone Clients (`http://localhost:8000`)

`CompressionEngine`, `CacheManager`, `BlockRegistry`, `TelemetryCollector`, and `TokenPakHttpClient` remain exported for backwards compatibility with standalone HTTP services implementing `/compress`, `/cache`, `/blocks`, and `/telemetry`.

## License

Apache-2.0 — see [LICENSE](../LICENSE)
