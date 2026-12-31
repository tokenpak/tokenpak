# REST API Reference

TokenPak exposes a REST API on the proxy port for telemetry, session management, and admin operations.

Base URL: `http://localhost:8766`

---

## Authentication

Most endpoints require no authentication for local use. Admin and team endpoints require the `X-Admin-Token` header:

```bash
curl -H "X-Admin-Token: your-admin-secret" http://localhost:8766/v1/...
```

---

## Telemetry

### `GET /v1/telemetry/summary`

Overall statistics summary.

**Response:**
```json
{
 "total_requests": 847,
 "total_tokens_in": 2140000,
 "total_tokens_saved": 891000,
 "total_cost_usd": 10.42,
 "compression_rate": 0.416,
 "since": "2026-01-01T00:00:00Z"
}
```

The `compression.enabled`, `mode`, and `threshold_tokens` fields in this legacy
status example report compatibility configuration. They do not indicate that
the default HTTP path compacts request bodies; that path does not call
`compact_request_body`.

---

### `GET /v1/telemetry/sessions`

List recorded sessions with optional filters.

**Query Parameters:**

| Param | Type | Description |
|-------|------|-------------|
| `since` | date | Start date (ISO 8601) |
| `until` | date | End date |
| `model` | string | Filter by model name |
| `agent` | string | Filter by agent name |
| `min_cost` | float | Minimum request cost (USD) |
| `compressed_only` | bool | Only compressed requests |
| `limit` | int | Max results (default: 100) |
| `offset` | int | Pagination offset |

**Response:**
```json
{
 "sessions": [
 {
 "id": "sess_abc123",
 "timestamp": "2026-03-05T14:23:11Z",
 "model": "claude-3-5-sonnet-20241022",
 "agent": "agent-alpha",
 "tokens_in": 4231,
 "tokens_in_compressed": 2847,
 "tokens_out": 612,
 "cost_usd": 0.0041,
 "compression_rate": 0.327,
 "recipe": "python-strip-comments",
 "latency_ms": 1243
 }
 ],
 "total": 23,
 "has_more": false
}
```

---

### `GET /v1/telemetry/export`

Export session data.

**Query Parameters:**

| Param | Type | Description |
|-------|------|-------------|
| `format` | string | `csv` or `json` (default: `json`) |
| `since` | date | Start date |
| `until` | date | End date |

**Response:** CSV or JSON file download.

---

### `GET /v1/telemetry/team`

Team-wide aggregated stats. Requires admin token.

**Response:**
```json
{
 "team_stats": {
 "total_requests": 1243,
 "total_cost_usd": 45.20,
 "total_tokens_saved": 3100000,
 "active_agents": 3
 },
 "by_agent": [
 {
 "agent": "agent-alpha",
 "requests": 542,
 "cost_usd": 19.40,
 "tokens_saved": 1320000
 }
 ]
}
```

---

### `GET /v1/telemetry/agents/{agent_id}`

Per-agent detail. Requires admin token.

**Response:**
```json
{
 "agent": "agent-alpha",
 "requests_today": 14,
 "cost_today_usd": 0.42,
 "requests_month": 542,
 "cost_month_usd": 19.40,
 "budget_remaining_usd": 80.60,
 "compression_rate": 0.41,
 "top_models": [
 { "model": "claude-3-5-sonnet", "requests": 380, "cost_usd": 14.20 }
 ]
}
```

---

## Session Replay

### `GET /v1/replay/list`

List replayable sessions.

**Query Parameters:**

| Param | Type | Description |
|-------|------|-------------|
| `last` | int | Return last N sessions |
| `agent` | string | Filter by agent |

---

### `POST /v1/replay/{session_id}`

Replay a session with optional overrides.

**Request body:**
```json
{
 "compress": false,
 "model": "gpt-4o-mini",
 "diff": true
}
```

**Response:** Replay result with optional diff vs original.

---

## Session Economics

### `POST /v1/messages/session-economics`

Build a versioned session-economics snapshot from completed local request
ledger rows. This endpoint never forwards a provider request.

The optional additive `recorded_usage` object exposes provider-observed
subtotals: `requests_observed`, `requests_total`, `failed_requests`, and a
`facts` object with the same token and cost provenance types as session facts.
Its denominator includes every completed request, including failed responses,
and equals `session.turns_observed`. A failed request without a provider token
count (for example HTTP 429) used nothing, so the session facts, context, burn,
model, runway and forecast leave it out; it stays visible in `failed_requests`.
Only requests with all four valid provider token counters enter this subtotal;
missing counters are never treated as zero. These are partial measurements
when coverage is incomplete, not full-session totals or inputs to burn,
runway, or calibration. Older v1 consumers may ignore this object.

A session can have sub-agents. `state` and the limits for one request in
`runway` describe the main conversation: a request that the ledger marks as one
of a sub-agent does not count there, unless the session has no other. The totals
and the caps on the spend count each request. See
[Cache lifetimes](reroute.md#cache-lifetimes) for the mark.

The proxy computes two of these requests at a time. Another one gets HTTP 503
with the type `session_economics_busy` and `Retry-After`. Keep the last value
and ask again later. A request body that takes longer than 5 seconds gets HTTP
408.

Supply the stable session identity in `X-Claude-Code-Session-Id` or as
`session_id` in the JSON body. If both are present, they must match. `model` is
an optional hint when the ledger does not identify a model unambiguously.

**Request body:**

```json
{
 "session_id": "session-abc",
 "model": "claude-sonnet-4-5"
}
```

**Selected response fields:**

```json
{
 "schema_version": "session-economics/1",
 "as_of": "2026-08-12T00:00:00Z",
 "session": {
   "id": "session-abc",
   "identity_state": "observed",
   "turns_observed": 12,
   "model": {"id": "claude-sonnet-4-5", "effort": "unknown"}
 },
 "runway": {
   "status": "available",
   "turns": 8,
   "binding_constraint": "context_soft",
   "guard_state": "amber"
 },
 "advisory": null
}
```

The full immutable response also includes truth-preserving `facts`, `state`,
and `forecast` objects. Missing measurements use explicit `no_data`,
`unavailable`, or `error` states and `null` values; they are never represented
as measured zero. Runway can be `learning`, `unavailable`, or `error` when the
local facts are insufficient or invalid.

#### `time_forecast`: wall-clock time-remaining bands

The response also includes a `time_forecast` object — a calibrated,
wall-clock time-remaining estimate, distinct from the token-based `runway`
and `forecast` fields above. It ships **disabled by default** and its
`status` is `"unavailable"` (both interval fields `null`) until explicitly
turned on:

```json
{
 "time_forecast": {
   "status": "unavailable",
   "remaining_time_likely_50_ms": null,
   "remaining_time_ceiling_90_ms": null
 }
}
```

Enable it with the `TOKENPAK_TIME_FORECAST_BANDS` environment variable, or
the `time_forecast_bands.enabled` key in `config.yaml` (env var takes
precedence when both are set — the same resolution order as other
default-off TokenPak flags):

```bash
TOKENPAK_TIME_FORECAST_BANDS=1 tokenpak serve
```

```json
{
 "time_forecast_bands": {"enabled": true}
}
```

Turning the flag on does not, by itself, produce a band for every session:
each `(model, effort, stream_mode)` cell only serves `status: "available"`
once that cell has cleared its own independent walk-forward calibration
review. A cell that has not yet been reviewed still reports
`"insufficient_data"` even with the flag on; a cell with early, below-
threshold evidence reports `"learning"` (band still populated, but not yet
at full confidence). The evidence covers the first 15 requests of a session;
after that the status is `"insufficient_data"`. `status` is always one of `unavailable` /
`insufficient_data` / `unknown` / `learning` / `available` — never a bare
number standing in for missing data.

---

## Proxy Status

### `GET /v1/status`

Proxy health and stats.

**Response:**
```json
{
 "status": "ok",
 "version": "1.41.0",
 "uptime_seconds": 86400,
 "compression": {
 "enabled": true,
 "mode": "hybrid",
 "threshold_tokens": 1500
 },
 "session": {
 "requests": 23,
 "tokens_saved": 18341,
 "cost_usd": 0.042
 }
}
```

---

### `GET /health`

Returns the proxy's current operational snapshot. The basic response is built
for each request; it is not served from the legacy route-local cache.

Loopback clients (`127.0.0.1`, `::1`, and IPv4-mapped loopback) are trusted and
do not need a proxy-auth credential. Non-loopback access fails closed: set
`TOKENPAK_PROXY_AUTH_TOKEN` in the proxy environment and send the same value as
`Authorization: Bearer <token>` or `X-TokenPak-Auth: <token>`. This proxy-auth
token is timing-safely compared and removed before forwarding; it is distinct
from any upstream provider credential.

If `TOKENPAK_PROXY_AUTH_TOKEN` is not configured, every non-loopback request is
rejected with `403` even if it sends an `Authorization` header. When the setting
is configured, a missing, malformed, or incorrect token is rejected with
`401`.

**HTTP status codes:**
- `200` — snapshot returned; inspect `status`, `is_degraded`, and
  `is_shutting_down`
- `401` — non-loopback proxy authorization is configured, but the token
  is missing, malformed, or incorrect
- `403` — non-loopback access is attempted without
  `TOKENPAK_PROXY_AUTH_TOKEN` configured on the proxy

**Response:**
```json
{
 "status": "ok",
 "uptime_seconds": 3600,
  "version": "1.41.0",
 "requests_total": 42,
 "requests_errors": 0,
 "compression_ratio_avg": 0.72,
 "is_degraded": false,
 "is_shutting_down": false,
 "in_flight_requests": 0,
 "memory_guard": {
   "enabled": false,
   "state": "disabled",
   "thread_alive": false,
   "callback_policy": "disabled",
   "configuration": {
     "source": "default",
     "mode": "off",
     "plan_sha256": null,
     "managed_config_path": "/home/user/.tokenpak/memory-optimization.json",
     "managed_file_present": false,
     "managed_file_ignored": false,
     "triggering_env": [],
     "warning": null
   },
   "callbacks": { "compact": false, "token": false, "semantic": false }
 },
 "admission": { "limit": 16, "available": 16, "rejected": 0 },
 "agent_concurrency": {
   "enabled": true,
   "max_parallel_subagents": 2,
   "effective_cap": 2,
   "degraded_serial": false,
   "in_flight": 0,
   "queued": 0,
   "queue_depth_max": 14,
   "admitted_total": 0,
   "queued_total": 0,
   "rejected_queue_full": 0,
   "rejected_wait_timeout": 0,
   "source": "config"
 },
 "timestamp": "2026-07-23T19:10:00Z",
 "connection_pool": {
   "http2_enabled": true,
   "active_providers": [],
   "total_requests": 0,
   "reused_connections": 0,
   "new_connections": 0,
   "errors": 0,
   "evicted_clients": 0,
   "reuse_rate": 0.0,
   "cleanup_pending_close": 0,
   "cleanup_queued": 0,
   "cleanup_in_progress": 0,
   "cleanup_retrying": 0,
   "cleanup_failures_total": 0,
   "cleanup_worker_start_failures_total": 0,
   "cleanup_completed_total": 0,
   "cleanup_oldest_pending_seconds": 0.0,
   "cleanup_workers_alive": 0,
   "client_slots_used": 0,
   "client_slots_max": 64,
   "client_capacity_rejections_total": 0,
   "cleanup_saturated": false,
   "retired_pending_close": 0
 },
 "circuit_breakers": {
   "enabled": true,
   "any_open": false,
   "providers": {}
 }
}
```

**`status` values:**

| Value | Meaning |
|-------|---------|
| `ok` | No problem is known |
| `degraded` | `GET /ready` lists one or more problems. The HTTP status stays `200` |
| `shutting_down` | Graceful shutdown is in progress |

Only `GET /ready` looks for the problems of TokenPakGuard, because this can need
a short wait.

Add `?deep=true` for additive provider, process-memory, and disk diagnostics.
On a base installation where the optional process-memory dependency is absent,
the endpoint still returns JSON and marks that measurement unavailable rather
than reporting zero. Deep fields are diagnostic additions and are not present
in the basic response.

Example unavailable probes:

```json
{
  "memory": {
    "rss_mb": null,
    "available": false,
    "reason": "optional_dependency_unavailable"
  },
  "disk": {
    "available_gb": null,
    "available": false,
    "reason": "probe_failed"
  }
}
```

`memory.reason` is `optional_dependency_unavailable` when `psutil` is not
installed and `probe_failed` when an installed probe fails. `disk.reason` is
`probe_failed` when disk inspection fails. Successful probes set `available`
to `true`, return a measured number, and omit `reason`.

On Windows and macOS, run `python -m pip install "tokenpak[serve]"`
in the environment running the proxy to include `psutil`. Restart the
proxy and check `/health` again. Linux Memory Guard reads `/proc`. The
`memory` probe above uses `psutil` when available on any platform.
Installing the probe leaves the Memory Guard policy unchanged.

The importable `ProxyRoutesMixin` retains its deprecated v1.13 compatibility
payload and one-second route-local cache for one deprecation window. The
running `ProxyServer` does not use that mixin for `GET /health`; its canonical
response above remains uncached.

---

### `GET /ready`

Says whether the proxy can serve a request now, and lists its problems. The
access rules are the same as for `GET /health`. It sends no request to a
provider. It opens the TokenPakGuard store like a request, so it makes the store
if there is none. The answer can take some seconds when another program locks the store.

- `200` — the proxy can serve requests. `problems` can still name a problem that
  stops only some requests or functions.
- `503` — a problem with `"blocking": true` stops new requests.

```json
{
  "ready": false,
  "status": "not_ready",
  "problems": [
    {
      "code": "request_stalled",
      "message": "A request has waited 75 seconds inside the proxy.",
      "blocking": true
    }
  ]
}
```

`status` is `ready`, `not_ready` or `shutting_down`.

| `code` | Blocking | Meaning |
|--------|----------|---------|
| `shutting_down` | yes | The proxy stops |
| `request_stalled` | yes | The proxy has had a request for more than 60 seconds and has not sent it. A slow provider does not count |
| `no_free_connection` | yes | All connections to providers are in use or still closing |
| `too_many_open_files` | yes | More than 90% of the open files that the system allows are in use (Linux only) |
| `spend_guard_settings_invalid` | yes | TokenPakGuard cannot use its settings, so it refuses model requests |
| `spend_guard_store_unavailable` | yes | TokenPakGuard is on and cannot use its store or, with `reservations_enabled`, the ledger, so it refuses model requests |
| `provider_failures` | no | A provider had many failures, and the proxy refuses its requests for a short time. This includes the time when one request tests the provider |
| `provider_rate_limits` | no | A provider had many rate limits, and the proxy refuses its requests for a short time |
| `ledger_rows_lost` | no | The ledger lost a request in the last 10 minutes |
| `memory_guard_stopped` | no | The memory guard is on and does not run |
| `function_failed` | no | A function such as compression failed in the last 10 minutes. See `GET /degradation` |

---

### `GET /v1/health`

> **Deprecated** — use `GET /health` instead (see above).

Detailed health check (legacy).

**Response:**
```json
{
 "proxy": "ok",
 "database": "ok",
 "index": "ok",
 "compression_pipeline": "ok",
 "version": "1.41.0"
}
```

---

## Budget

### `GET /v1/budget/status`

Current budget status.

**Response:**
```json
{
 "monthly_usd": 50.0,
 "spent_usd": 23.4,
 "remaining_usd": 26.6,
 "pct_used": 46.8,
 "alert_at_pct": 80,
 "on_exceeded": "warn"
}
```

---

## Models

### `GET /v1/models`

List of distinct models seen in session history.

**Response:**
```json
{
 "models": [
 "claude-3-5-sonnet-20241022",
 "gpt-4o",
 "gpt-4o-mini"
 ]
}
```

---

## Routing

### `GET /v1/routing/rules`

List active routing rules.

**Response:**
```json
{
 "rules": [
 {
 "pattern": ".*test.*",
 "model": "gpt-4o-mini",
 "created": "2026-03-01T10:00:00Z"
 }
 ]
}
```

---

### `POST /v1/routing/test`

Test which model a prompt would be routed to.

**Request:**
```json
{
 "prompt": "write unit tests for auth.py"
}
```

**Response:**
```json
{
 "model": "gpt-4o-mini",
 "matched_rule": ".*test.*",
 "fallback": "claude-3-5-sonnet-20241022"
}
```

---

## Named Provider Routes

`/p/<provider>/<path>` sends a request to the provider that you name. Without a name, TokenPak
finds the provider from the path, the headers and the model.

```bash
curl http://localhost:8766/p/anthropic/v1/messages \
  -H "x-api-key: $ANTHROPIC_API_KEY" -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": [{"role": "user", "content": "Hi"}]}'
```

| Name | Provider |
|---|---|
| `anthropic`, `openai`, `google` (or `gemini`) | The API of that provider, or the address in `TOKENPAK_UPSTREAM_*` |
| `openai-codex` (or `codex`) | The ChatGPT backend, with a ChatGPT sign-in |
| A name below `providers:` in `config.yaml` | That endpoint, also as `custom-<name>` |

Upper and lower case are equal in a name. The proxy reads the names when it starts.

- **Credentials.** Send one credential of the provider. For a provider in `config.yaml` you can send
  none, and TokenPak uses the key in its `api_key_env`. A client that needs some value can send
  `tokenpak`; the proxy removes it. `openai` never uses a ChatGPT sign-in that is stored on the computer.
  The credential router (`TOKENPAK_CREDS_ROUTER_ENABLED`) selects nothing for a name, except `openai-codex`.
- **Paths.** The rules for paths such as `/v1/files` also apply below a name. Local endpoints, such as
  `/health` or `/v1/messages/forecast`, have no name in front of them. A path with a percent-encoded
  character gets a `404`.
- **Spending approvals.** A name changes no limit. See
  [Another URL for the same session](tokenpak-guard.md#another-url-for-the-same-session).

TokenPak sends nothing in these cases:

| Status | `error.type` | Reason |
|---|---|---|
| `404` | `unknown_provider` | No provider had this name when the proxy started. |
| `400` | `ambiguous_provider_route` | Two providers have the name or the address, or the `Host` header names another provider. |
| `400` | `ambiguous_credential` | The request has two credentials, or a placeholder as a key in its URL. |
| `400` | `credential_vendor_mismatch` | The key is one of another provider. |

---

## Model Gateway

`/gateway/v1` is one base URL with the OpenAI API for models of several providers. It is off until
`config.yaml` has a list of models:

```yaml
gateway:
  models:
    - openai/gpt-4o
    - my-provider/meta/llama-3.3-70b
```

A model has the name `<provider>/<model>`. The provider is a name from
[Named Provider Routes](#named-provider-routes) that has the OpenAI format and an API key or no key.
It ends at the first slash. The proxy reads the list when it starts, and its log names each entry that
it leaves out by number.

| Endpoint | Answer |
|---|---|
| `GET /gateway/v1/models` | The listed models that this request can use |
| `POST /gateway/v1/chat/completions` | The answer of the provider of the model |
| `POST /gateway/v1/responses` | The answer of the provider of the model |

```bash
curl http://localhost:8766/gateway/v1/chat/completions -H "content-type: application/json" \
  -d '{"model": "my-provider/meta/llama-3.3-70b", "messages": [{"role": "user", "content": "Hi"}]}'
```

- **Model.** The provider gets the model without the provider name, here `meta/llama-3.3-70b`. No other
  byte of the body changes at this step. After it, the request is the same as one to
  `/p/my-provider/v1/chat/completions`, with the same limits, scan and records. TokenPak itself selects no
  other model or provider. A request hook that you install still can select another model.
- **Credentials.** A key that you send goes to the provider that you name in the model. A key that is
  recognizably one of OpenAI, Anthropic or Google goes only to that company. Other keys do not show their
  owner, so send them only with a model of their provider. Without a key, TokenPak uses the key in
  `api_key_env` of a custom provider. OpenAI itself always needs a key from you. The
  gateway uses no stored sign-in, also not with the credential router. A web page gets no configured key.
- **Who sees the list.** Every client that the proxy accepts, but only the models that the same request
  could use. The list comes from the configuration. TokenPak does not ask the providers.
- **Spending approvals.** See [Another URL for the same session](tokenpak-guard.md#another-url-for-the-same-session).

TokenPak sends nothing in these cases, or in those of a named provider route:

| Status | `error.type` | Reason |
|---|---|---|
| `404` | `model_not_found` | The model is not in the list. |
| `401` | `credential_required` | The provider needs a key, and there is none for this request. |
| `400` | `credential_vendor_mismatch` | The key is one of another provider than the model. |
| `400` | `invalid_request_body` | The body is not one JSON object, or it has a name twice. |
| `400` | `unsupported_query` | An inference request has a query. |
