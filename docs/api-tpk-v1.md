# TokenPak REST API — `/tpk/v1/*`

The proxy exposes application-level REST endpoints under `/tpk/v1/*`, distinct
from the `/v1/*` LLM passthrough that Anthropic/OpenAI clients hit. These are
the endpoints the companion MCP server calls — and that external tooling
(dashboards, language-agnostic clients, CI scripts) can call directly.

## Auth

- **Localhost-only by default.** Requests from anything other than
 `127.0.0.1` / `::1` / `localhost` are rejected with `401`.
- **Optional key auth.** If `TOKENPAK_PROXY_KEY` is set in the proxy's
 environment, all `/tpk/v1/*` requests must include the header
 `X-TPK-Key: <same-value>`. The list of saved handoffs, `GET /v1/paks/handoffs`,
 then needs this header too, or the token of a web dashboard that asks for one.
- **The token of the web dashboard.** With `TOKENPAK_DASHBOARD_AUTH=1` and without
 `TOKENPAK_PROXY_KEY`, a browser or a forwarded request must include the header
 `X-TokenPak-Dashboard-Token` (otherwise `401`). See
 [proxy-auth.md](configuration/proxy-auth.md#token-of-the-web-dashboard).
- **Guard snapshots require this key.** The session guard snapshot route
 rejects access when the key is unconfigured, including loopback requests.
- **Loopback-only proxy.** Setting `TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST=1`
 makes the proxy refuse every request from another host with `403`, even one
 with a correct `TOKENPAK_PROXY_AUTH_TOKEN`. `0`, `false`, `no`, `off` or an
 empty value leave it off; any other value turns it on.
- **State-changing requests must come from a local tool, not a web page.**
 Every `POST` under `/tpk/v1/*` and `/pak/v1/*` (except the guard snapshot
 routes below, which have their own checks) must send
 `Content-Type: application/json` (otherwise `415`) and a `Host` of
 `127.0.0.1`, `localhost` or `[::1]` with an optional port (otherwise `403`).
 A request with an `Origin` header is refused with `403` unless the origin is
 `http://<the same Host>` or is listed in `TOKENPAK_PROXY_CORS_ORIGINS`.
- **Reads need a loopback `Host` too.** Every `GET` under `/tpk/v1/*` and
 `/pak/v1/*` with any other `Host`, or none, returns `403` with
 `forbidden_host`, so a page on a DNS-rebinding name cannot read journal
 entries, capsules or vault blocks. `GET` has no `Origin` or `Content-Type`
 check.
- No CORS today; this is a dev-host API. For remote use, put a reverse proxy
 in front of it that handles TLS + auth.

## Error shape

4xx / 5xx responses use an error code and may include a detail:

```json
{"error": "<machine-readable-code>", "detail": "<human message>"}
```

Status codes follow HTTP semantics: `400` malformed, `401` unauthorized,
`404` not found, `500` internal, `503` index not loaded / dependency missing.

## Endpoint reference

### `POST /tpk/v1/sessions/guard-snapshot`

Observe the serving proxy's rolling guard accounting for an explicit session.
Send `Content-Type: application/json`, the configured `X-TPK-Key`, and exactly
`{"session_id":"your-session-id"}`. The body is limited to 4096 bytes; session
identifiers are limited to 512 characters and retain their exact identity.
Recognized session headers must agree with the body. Query parameters, extra
fields, duplicate JSON keys, caller clocks and database paths are rejected.
Browser `Origin` requests are refused. Responses use `Cache-Control: no-store`.

The `native-guard-snapshot/1` response contains the explicit `session_id`, an
opaque `owner_instance_id`, `scope: serving_proxy_process`, `observed_at` and
`produced_at` timestamps, the effective `rolling_policy` and a fingerprint of
the full effective policy. `recorded_usage` and `pending_projected_usage` each
contain per-agent and overall cost, input-plus-output tokens, and cache-read tokens.
Recorded costs retain their ledger estimate semantics. Pending costs are
existing admission estimates. These components can overlap during settlement;
`components_may_overlap` is always true. Do not add them as exact billed usage.

`session_observed` means the ledger contains a row for the supplied identifier.
`agent_attribution_available` requires durable attribution to agree with the
serving process's current mapping. Unavailable agent values are `null`, as is
an unreadable or invalid recorded component. Expired reservations are reported
in `expired_pending_count`; observing them does not remove them.

Every version 1 response has `guard_evidence_eligible: false` and explicit
`reason_codes`: accounting cannot prove coverage across all request paths,
other proxy processes or ledger ownership. Missing data adds further reasons.
This endpoint cannot authorize spending, create a production recommendation,
or replace fresh guard validation at confirmation. It creates no application
record and makes no provider request. SQL opens read-only with fresh WAL
visibility; SQLite may coordinate readers through WAL sidecars. There is no
claim of zero filesystem effects from that coordination.

Errors include `400 invalid_snapshot_input`, `401 unauthorized`,
`403 browser_origin_forbidden`, `413 snapshot_body_size`, and
`503 snapshot_auth_unconfigured`, `snapshot_owner_unavailable` or
`snapshot_resolution_unavailable`. No config path, credential, prompt, other
session identifier or raw exception is returned.

With `spend_guard.reservations_enabled: true`, the response uses
`native-guard-snapshot/2` and `scope: configured_monitor_domain`. This opt-in
is off by default. Requests reserve projected cost and tokens in the existing
guard database before provider send, including requests without an agent tag.
One monitor ledger binds to one reservation store, so separate proxy processes
using that ledger serialize against the same budget. Replacing the monitor
database changes its accounting identity; a conflicting store binding refuses.

Version 2 adds an opaque `ledger_scope_sha256`, `accounting_generation` and
`agent_caps_applicable`. It correlates committed monitor rows with their holds,
so `components_may_overlap` is false. The values retain the guard's token and
rate-estimate semantics; they are not provider billing statements. Unknown
agent dimensions are null while overall caps still apply.

`guard_evidence_eligible` can be true after a fully measured, attributed request
has finished and its monitor row has committed. In-progress requests, unknown
usage, retries with unmeasured attempts, unsupported forwarding, alternate
backends and opaque tunnels prevent complete evidence. Missing cache counts
are not assumed to be zero. Expired unresolved reservations make this snapshot
unavailable; expiry does not prove that no spend occurred. They do not stop
later requests (see [Rolling caps](spend-guard.md#rolling-caps)). The configured
domain does not measure traffic sent outside these proxy instances. A true
flag supplies guard accounting evidence only; economic recommendations and
confirmation still need their own complete, fresh inputs.

Finished reservation and request metadata is retained for 30 days by default, or the
rolling window if longer. TokenPak then deletes it during later writes. A reservation is
finished when it is settled or released. A request is finished when it has ended and its
reservation is not open.

TokenPak never deletes unfinished records by itself, whatever their age. With the proxy
stopped, `tokenpak cleanup --unfinished-spending` shows how many are older than 30 days (or
the longest window of a limit) and the sum of their estimates. The time starts when the
reservation expires or its request ends, whichever is later. For a request without an open
reservation it starts with the request. With `--apply` the command asks, and then deletes
them. `--apply --yes` does not ask.

A record stays when the request ledger has usage of it inside this time and one more day,
because a limit still counts that usage. If the command does not find the ledger of a record,
it cannot check this, and the record stays for twice the time. The command deletes nothing
while a proxy uses the same TokenPak home, on any port, or when it cannot take the lock that
shows this (`run/proxy.lock` in the home). It deletes only in the store that the present
settings use. For each other store, also the one in `~/.tokenpak` beside `~/.tpk`, it only
shows the records: set `TOKENPAK_HOME` to the home of that store and run it again, because only
those settings tell how long a limit looks back. It sees a proxy of 1.39 or earlier only by its
PID file or on the configured port, so stop such a proxy first. An unfinished record has these
effects while it stays:

- With `accounting_basis: priced_usage` (the default), it does not count against a cap after
  it expires, and it does not stop later requests.
- With token-only accounting (`accounting_basis: provider_tokens`), an expired unresolved reservation refuses each
  new request until you remove it. The refusal names the number and age of these records,
  the cleanup command and, for records that are too young for it, the time when it can
  remove them. To switch this accounting off, set `reservations_enabled: false` and
  `accounting_basis: priced_usage` and restart the proxy.
- The snapshot stays unavailable or ineligible, as described above.
- Older held requests of the same session stay protected from `tokenpak cleanup --guard-record`.

Each table has a default limit of 100,000 records for each ledger, and unfinished records
count. A full table first gives up the finished records that are older than the rolling
window, and then refuses new admission. The refusal names the cleanup command. Configure
`reservation_history_seconds` and `reservation_max_records` in the `spend_guard` block to
change these limits.

Versions before 1.40 delete unfinished records after the same time, without a question. This
also applies after a downgrade, or when a proxy of such a version uses the same store: its
next request deletes the unfinished records that are old enough. The layout of the store is
the same in both.

`reservation_ttl_seconds` defaults to 600; its environment override is
`TOKENPAK_SPEND_GUARD_RESERVATION_TTL`. The feature switch also accepts
`TOKENPAK_SPEND_GUARD_RESERVATIONS_ENABLED`. Observing a snapshot does not
provision, prune or change permissions on these records.

### `GET /tpk/v1/health`

Returns proxy version + uptime + vault status.

```json
{
  "version": "1.42.1",
 "uptime_s": 336.5,
 "vault": { "available": true, "blocks": 13443, "ready": true }
}
```

### `GET /tpk/v1/vault/search?q=<query>&limit=<N>`

BM25 search over the indexed vault. `limit` defaults to 5, capped at 20.

```json
{
 "query": "credential refresh",
 "count": 2,
 "results": [
 { "block_id": "...", "path": "...", "score": 14.437,
 "tokens": 312, "preview": "..." }
 ]
}
```

### `GET /tpk/v1/vault/block/{block_id}`

Full content + metadata of a specific block. A block ID is `<path>#<hash>`, so
percent-encode all of it, also `/` and `#`:
`/tpk/v1/vault/block/docs%2Fguides%2Fexample.md%231a2b3c4d`.

```json
{
 "block_id": "docs/guides/example.md#1a2b3c4d",
 "path": "docs/guides/example.md",
 "tokens": 312,
 "content": "---\ntitle: ...\n..."
}
```

### `GET /tpk/v1/budget`

Session + daily cost snapshot. `remaining_usd` is `null` when no budget is
set (`TOKENPAK_COMPANION_BUDGET` not configured).

```json
{
 "session_cost_usd": 0.0,
 "daily_cost_usd": 0.0,
 "daily_budget_usd": 0.0,
 "remaining_usd": null,
 "session_requests": 0,
 "budget_set": false
}
```

### `GET /tpk/v1/journal/sessions?limit=<N>`

Recent companion sessions with basic counts.

```json
{
 "sessions": [
 { "session_id": "...", "project_dir": "...",
 "total_requests": 12, "total_cost_usd": 0.34, "entry_count": 5 }
 ]
}
```

### `GET /tpk/v1/journal/{session_id}?entry_type=<type>&limit=<N>`

Entries for a specific session. `entry_type` optionally filters to e.g.
`auto`, `user`, `companion_savings`.

An entry with an unreadable field includes an `unavailable` object mapping field names to reason codes.
`metadata` becomes `{}` (`not_json`, `not_object`, `not_finite`, `invalid_text`, or `too_deep`). `content` and `entry_type` become `""` for `invalid_text`.

```json
{
 "session_id": "abc-123",
 "entries": [
 { "timestamp": 1776462567.9, "type": "user", "content": "..." }
 ]
}
```

### `POST /tpk/v1/journal/{session_id}/entry`

Add a journal entry. Body:

```json
{ "content": "<required text>", "entry_type": "user" }
```

Returns: `{"status":"ok", "session_id":"...", "entry_type":"user"}`.

A session ID is 1 to 200 ASCII letters, digits, `.`, `_` or `-`, starts with
a letter or digit and does not contain `..`. Other IDs, including
percent-encoded ones, return `400` with `invalid_session_id` and write nothing.

The scan mode of the proxy (`TOKENPAK_DLP_MODE`, `security.dlp_mode`) also applies
to notes. By default, a note with a complete provider key or a private key block is
not stored as it is:

- A handoff note (`entry_type` `handoff`, or a text with `HANDOFF_MARKER`) with one
  returns `400` with `credential_in_note` and writes nothing. The answer names the
  rule, not the text.
- In each other entry, `[REDACTED:<rule>]` takes the place of the key, and of a
  password beside it. The answer names the rules in `redacted`.

A password alone stays in the note. `block` treats it like a key, and `redact`
replaces it. With `warn` or `TOKENPAK_DLP_ENABLED=0`, each note is stored as it is.

The name of the client in a handoff (`X-TokenPak-Client`, `X-TokenPak-Tool` or
`TOKENPAK_TOOL`) follows the same rule. A name with a credential is left out, and the
note is stored. The next name counts, or `unknown`.

### `GET /tpk/v1/capsules?limit=<N>` / `GET /tpk/v1/capsules/{session_id}`

List available memory capsules / fetch a specific capsule's content. When
fetching a specific capsule, passing `?caller_session_id=<sid>` (or the
`X-TPK-Session` header) attributes a `load_capsule` savings event to the
caller's journal.

### `POST /tpk/v1/compress`

Head/tail truncate to fit `max_tokens`. Body:

```json
{
 "text": "<required>",
 "max_tokens": 2000,
 "session_id": "optional-caller-session-for-savings-attribution"
}
```

Returns `pruned_text`, `original_tokens`, `pruned_tokens`, `tokens_avoided`,
`cost_avoided_usd`, `reduction_pct`.

### `POST /tpk/v1/optimize`

Offline prompt linter. Body:

```json
{ "text": "<required>", "source": "<optional label for report>" }
```

Returns an `OptimizationReport` with `findings[]` (whitespace, repeated
phrases, verbose phrasings) and estimated savings.

### `POST /tpk/v1/tokens/estimate`

Token count for inline text. Body:

```json
{ "text": "..." }
```

The proxy does not read files. A body with a `file_path` field returns `400`
with `file_path_unsupported`; read the file in the client and send its text.
The companion's `estimate_tokens` tool still accepts `file_path` and reads the
file itself.

Returns `{"chars": N, "tokens": M, "chars_per_token": R}`.

### `GET /tpk/v1/session/info`

Proxy-side snapshot of mode, profile, cache TTL, in-flight session
counters, and vault availability. Used by the companion's `session_info`
MCP tool to merge with local companion state. `requests` counts all requests.
`refused_requests` says how many of them the provider refused; the tokens and
the costs leave those out.

```json
{
  "version": "1.42.1",
 "uptime_s": 71.4,
 "mode": "hybrid",
 "profile": "balanced",
 "cache_ttl": "1h",
 "session": { "requests": 2, "refused_requests": 0, "input_tokens": 136417,
 "output_tokens": 475, "cost_usd": 1.51,
 "cost_saved_usd": 0.0, "errors": 0 },
 "vault": { "available": true, "blocks": 13443 }
}
```

## Design notes

- Every endpoint is **fail-soft**: backend-missing conditions return `503`
 with a `detail` string, never a 500 / stack trace.
- **Strict JSON**: responses use `allow_nan=False`; unbounded floats (e.g.
 infinite `remaining_usd` when no budget is set) serialize as `null`.
- State locations: vault index from `proxy/vault_bridge.py` singleton,
 budget + journal at `~/.tokenpak/companion/{budget,journal}.db`,
 capsules at `~/.tokenpak/companion/capsules/*.md`.

## Using from a non-Python client

The companion MCP tools are the reference consumer — see
`tokenpak/companion/mcp/tools.py` for the wire pattern. Essentially every
tool is: build params → `urlopen` with `X-TPK-Key` if set → parse JSON →
return to the MCP caller.

A Node or Rust companion can implement the MCP server in the host language
and call these endpoints over HTTP without needing to `pip install tokenpak`.
