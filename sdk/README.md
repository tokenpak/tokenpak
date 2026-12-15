# TokenPak TypeScript proxy client

Preview a coding request against the local TIP control plane. Check cost and session estimates, inspect prompt-cache reuse and handle HTTP 402 pauses in application code. This SDK is source-only and is not published to npm.

For offline prompt compilation, the editable browser lab and JSON packs, see the [JavaScript pack library](../packages/tokenpak-js/README.md). Both private packages use the local name `tokenpak`. Use separate built paths to import both.

## Development setup

Start at the repository root. The clean builds and tests used Windows 11
Home build 26300 with Node.js 18.20.8 / npm 9.9.4, Node.js 20.18.0 / npm
10.9.0, Node.js 22.18.0 / npm 10.9.3 and Node.js 24.18.0 / npm 11.16.0.

```bash
cd sdk
npm ci
npm run build
npm test -- --runInBand
```

## Try it without a server

From `sdk`, use CommonJS as shown or import the named exports from `./dist/index.js` in TypeScript.

```js
const { prependTipDirective, parseControlPlaneError, SpendGuardBlockedError } =
  require('./dist/index.js');

const text = prependTipDirective('Review cart.py', { estimate: true, maxTokens: 600 });
console.log(text);

const pause = parseControlPlaneError(402, {
  error: { type: 'tokenpak_spend_guard_blocked', reason: 'request limit' },
});
if (pause instanceof SpendGuardBlockedError) {
  console.log(pause.reason, pause.isHardStop);
}
```

`tipDirective` builds a leading TIP directive. `prependTipDirective` adds it to user text. Formatting a directive does not contact the proxy.

## Preview a real request

Start the matching local TokenPak proxy with `tokenpak serve`. The function below contacts that proxy only when called. Pass the model, system, tools and messages intended for the next request.

```typescript
import {
  TokenPakControlClient, SessionRerouteError, SpendGuardBlockedError,
  type ForecastRequest,
} from './dist/index.js';

export async function preview(request: ForecastRequest) {
  const client = new TokenPakControlClient({
    baseUrl: 'http://127.0.0.1:8766',
    sessionId: 'cart-fix',
  });
  try {
    const forecast = await client.forecast(request);
    const route = await client.reroute({
      ...request, horizonTurns: 6, emitHandoffPak: false,
    });
    return { forecast, route };
  } catch (error) {
    if (error instanceof SpendGuardBlockedError) {
      console.log(error.reason, error.projectedCostUsd, error.isHardStop);
    } else if (error instanceof SessionRerouteError) {
      console.log(error.savingsUsd, error.breakEvenTurns, error.handoffPakPath);
    }
    throw error;
  }
}
```

- `emitHandoffPak: false` previews without saving a handoff file. `horizonTurns` accepts 1 through 1,000. `cacheWarmth` accepts `warm`, `expired` or `cold`. Use explicit `historyTokens`, `systemTokens` or `drift` only when you have a measured or simulated value.
- Let the caller review an intervention before retrying. `parseControlPlaneError(status, body)` also accepts parsed responses from other clients. `parseRerouteHeaders` extracts recommendations from response headers.
- Estimates depend on pricing assumptions, cache reuse and local history. A new session can cost more if the previous prefix is still cached.

## Proxy endpoints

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

## Standalone HTTP examples

The older `CompressionEngine`, `CacheManager`, `BlockRegistry`, `TelemetryCollector` and `TokenPakHttpClient` target a separate service at `http://localhost:8000` by default. See [the example server](../examples/api_server/README.md) for the routes it implements. Point these clients at a service implementing the corresponding APIs.

Licensed under [Apache-2.0](../LICENSE).
