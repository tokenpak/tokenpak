# TokenPak — TypeScript SDK (source only)

> TypeScript client for the local **TokenPak TPK Control Plane** (`http://127.0.0.1:8766`) — pre-send spend forecasting, automatic Session Reroute, prompt-cache forensics, saved Handoff Paks, typed HTTP 402 errors, and inline directive helpers — plus legacy standalone HTTP compression/cache/block clients. Not published to npm.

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

## Quick Start — TPK Control Plane (`http://127.0.0.1:8766`)

```typescript
import {
  TokenPakControlClient,
  SpendGuardBlockedError,
  SessionRerouteError,
  parseRerouteHeaders,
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

// 3. Prompt-cache forensics & saved Handoff Paks
const audit = await tp.cacheAudit({ hours: 24 });
const handoffs = await tp.handoffs({ limit: 10 });

// 4. Inline directives
const directive = await tp.tpkDirective({ reroute: 'skip', maxCostUsd: 2.5 });
const prompt = `${directive} Continue anyway`;
```

A cost limit is sent without rounding. `NaN` and infinity are refused.

A proxy before 1.38 does not read a directive that starts with `[TPK:`. It sends the text to the model
and applies none of its limits. So `tp.tpkDirective()` asks the proxy for its version with `GET /health`
and writes `[TPK: ...]` from 1.38.0 on. With an earlier version, an unclear one or no answer it writes
the earlier form, which each version reads. The client remembers only an earlier version and otherwise
asks each time, because another proxy can take the place of the first. Call it just before you send the
message, and send the message to the same proxy.

A proxy with its guard switched off (`tokenpak_guard.enabled`) sends the directive to the model too. So
`tp.tpkDirective()` also asks for the state of the guard and fails with a `TokenPakError` if it is off. Only
`{ reroute: 'skip' }` alone needs no guard. If the proxy does not say it, there is no error.

The functions `tpkDirective(options)` and `prependTpkDirective(text, options)` ask no proxy. They always
write the earlier form, and they do not know whether the guard is on. `tipDirective`, `prependTipDirective` and the type `TipDirectiveOptions` are the
earlier names of the same functions and of `TpkDirectiveOptions`.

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

`err.retryable` of a `SpendGuardBlockedError` says whether the same request can still pass. It is not an instruction to
send it again: after HTTP 402, a program must not repeat a request by itself.

| Answer | `retryable` | What to do |
|---|---|---|
| HTTP 402 with an `approvalPrompt` | `true` | Ask the user. The answer releases or cancels the request. |
| HTTP 402, `tokenpak_spend_guard_reservation_blocked` | `true` | Nobody can approve it. Other requests that still run hold a part of the cap. Send it again when they have ended. `retry_after_seconds` in `err.cause.error` says how long to wait. |
| HTTP 402, another type or without an `approvalPrompt` | `true` | Follow `err.message`, then send the request again. |
| HTTP 503, `tokenpak_spend_guard_unavailable` | `true` | The guard is busy. Send the same request again after `retry_after_seconds` in `err.cause.error`. |
| Each type of `SpendGuardBlockedError` | `false` | `isHardStop` is `true`. The same submission cannot simply be repeated. Change first what `err.message` names, or, for a rolling cap, wait until usage has left the window. A request that is still held can be answered on its own route (model, provider and endpoint). |

Some answers do not have the field. The SDK then uses `false` for the
types that no answer releases, such as `tokenpak_spend_guard_rolling_cap_blocked`, and `true`
for the others.

For a `SessionRerouteError`, `err.retryable` stays `true` until a major version, whatever the proxy
says. The true signals are `err.wireRetryable` and an empty `err.bypassDirective`, which says that no
directive skips this pause. The answer for a sub-agent now has `wireRetryable` `false` and an empty
directive, and `err.message` names what works. Without the field in the answer, `wireRetryable` is
`true`. This error has no `isHardStop`.

---

## API Reference

### `TokenPakControlClient`

| Method | Proxy Endpoint | Purpose |
|---|---|---|
| `health(deep?)` | `GET /health` | Proxy health and circuit-breaker status |
| `status()` | `GET /status` | Runtime configuration and proxy status |
| `stats()` | `GET /stats` | Current session token/request statistics |
| `savings()` | `GET /savings` | Aggregated savings telemetry |
| `tpkDirective(options)` | `GET /health`, `GET /v1/spend-guard/summary` | An inline directive in the form that the proxy reads |
| `forecast(req)` | `POST /v1/messages/forecast` | Calibrated cost & latency bands before send |
| `reroute(req)` | `POST /v1/messages/reroute` | Continue-vs-cold-start math + Handoff Pak |
| `sessionEconomics(req?)` | `POST /v1/messages/session-economics` | Deterministic session runway & guard state |
| `countTokens(req)` | `POST /v1/messages/count_tokens` | Local token count without upstream call |
| `cacheAudit(opts?)` | `GET /v1/cache-audit` | Prompt-cache hit rate & invalidation causes |
| `handoffs(opts?)` | `GET /v1/paks/handoffs` | Saved reroute Handoff Paks. Sends `TOKENPAK_PROXY_KEY` as `X-TPK-Key` if it is set, directly and not through `HTTP_PROXY` |

### Legacy Standalone Clients (`http://localhost:8000`)

`CompressionEngine`, `CacheManager`, `BlockRegistry`, `TelemetryCollector`, and `TokenPakHttpClient` remain exported for backwards compatibility with standalone HTTP services implementing `/compress`, `/cache`, `/blocks`, and `/telemetry`.

## License

Apache-2.0 — see [LICENSE](../LICENSE)
