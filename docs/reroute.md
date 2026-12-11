# TIP Session Reroute — Continue vs. Cold-Start Forecasting

**TIP Session Reroute** is TokenPak's automatic continue-vs-cold-start advisor and circuit breaker. On every coding-agent turn, it computes whether continuing your current session (with a warm, expired, or cold prompt cache) beats cold-starting a fresh session seeded with a compact **TIP Handoff Pak**.

---

## Why continuing a cached session is not always cheaper

Prompt caching reduces repeated prefix reads by up to 90%, so continuing a warm session often wins on short on-topic follow-ups. Continuing **loses** in three common real-world situations:

1. **Expired cache TTL rewrite penalty:** Once an ephemeral prompt cache expires (e.g., 5 minutes idle on Anthropic), the next turn rewrites the entire accumulated history at `1.25×` input cost. Starting fresh with a compact TIP Handoff Pak wins on **Turn 1**.
2. **Off-topic pivots on a warm session:** Even while your cache is warm, switching to an unrelated task or subsystem drags 50k–150k stale tokens into every single turn while diluting model attention. Shedding that history breaks even in 1–4 turns and improves response focus.
3. **Uncached routes or deep context bloat:** Without active caching, or once accumulated history pushes past 70% of the context window, re-sending raw history compounds cost on every turn.

---

## Modes (mirrors TIP Spend Guard)

| Mode | Behavior |
|------|----------|
| `advise` *(default)* | Evaluates every proxied request locally with zero upstream calls and emits `X-TokenPak-Reroute*` response headers. It can save a TIP Handoff Pak when cold-starting wins and persistence is enabled. Never blocks traffic. |
| `enforce` | Pauses before provider send with HTTP `402` (`error.type = "tokenpak_reroute_recommended"`) carrying exact continue-vs-cold-start costs, break-even turns, and a redacted `seed_prompt`, including when persistence is disabled. Prepend `[TIP: reroute=skip]` or `[TIP: allow=once]` to continue the current session anyway. |
| `off` | Disabled (`TOKENPAK_REROUTE_ENABLED=0` or `reroute.mode: off`). |

---

## Configuration

Add a `reroute:` block to your TokenPak `config.yaml` (or use `TOKENPAK_REROUTE_*` environment variables):

```yaml
reroute:
  enabled: true
  mode: advise                 # off | advise | enforce
  horizon_turns: 6             # lookahead turns for break-even calculation
  min_history_tokens: 12000    # ignore short sessions below this history size
  min_savings_usd: 0.02        # minimum projected USD savings over horizon
  min_savings_pct: 15.0        # minimum % savings over horizon
  drift_threshold: 0.72        # topic-pivot score threshold (0.0–1.0)
  cache_ttl_seconds: 300       # ephemeral prompt-cache TTL window
  write_handoff_pak: false     # set to true to save TIP-1.x Handoff Paks
```

Environment variable overrides:

- `TOKENPAK_REROUTE_ENABLED=1|0`
- `TOKENPAK_REROUTE_MODE=off|advise|enforce`
- `TOKENPAK_REROUTE_HORIZON_TURNS=6`
- `TOKENPAK_REROUTE_MIN_HISTORY_TOKENS=12000`
- `TOKENPAK_REROUTE_MIN_SAVINGS_USD=0.02`
- `TOKENPAK_REROUTE_MIN_SAVINGS_PCT=15.0`
- `TOKENPAK_REROUTE_DRIFT_THRESHOLD=0.72`
- `TOKENPAK_REROUTE_CACHE_TTL_SECONDS=300`
- `TOKENPAK_REROUTE_WRITE_HANDOFF=1|0`

Set `write_handoff_pak: true` or `TOKENPAK_REROUTE_WRITE_HANDOFF=1` to enable proxy-managed
handoff files. TokenPak applies its DLP and credential redaction rules to the seed text,
session label and model in the handoff. The default directory is `<home>/paks/handoffs/`.
Files for named sessions use a stable session digest in the filename. On POSIX systems, the handoffs
directory uses mode `0700` and saved JSON files use mode `0600`, including on reuse.

---

## CLI Usage

```bash
# Inspect active config and scan recent monitor.db sessions for saveable reroutes
tokenpak reroute status --hours 24

# Simulate warm vs. expired vs. off-topic break-even economics offline
tokenpak reroute simulate --history-tokens 80000 --cache expired
tokenpak reroute simulate --history-tokens 95000 --cache warm --drift 0.85

# Evaluate a live session or /v1/messages JSON payload and print a TIP Handoff Pak
tokenpak reroute check --request-json request.json --pack

# Generate and save a validated TIP-1.x Handoff Pak (.pak.json)
tokenpak reroute pack --request-json request.json --out handoff.pak.json
```

---

## Local HTTP Endpoint (`POST /v1/messages/reroute`)

Evaluate any `/v1/messages`-shaped request locally with zero upstream provider calls:

```bash
curl -s http://127.0.0.1:8766/v1/messages/reroute \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "Switch gears to Kubernetes ingress TLS"}],
    "history_tokens": 85000,
    "system_tokens": 8000,
    "cache_state": "warm",
    "drift": 0.85
  }'
```

By default, a reroute recommendation can include a redacted `seed_prompt` and
`tip_handoff_pak` in the JSON response. To save a file from this endpoint, enable
server persistence and send the JSON boolean `"include_handoff": true`. A successful
write includes the local path in `handoff_pak_path`. Omitting the field keeps the
handoff in the response only. Sending `false` or a non-boolean value skips handoff
generation. The endpoint omits the wildcard `Access-Control-Allow-Origin` header.

### Response Headers (live proxy & endpoint)

- `X-TokenPak-Reroute`: `continue` | `warn_reroute` | `reroute`
- `X-TokenPak-Reroute-Mode`: `advise` | `enforce` on proxied requests
- `X-TokenPak-Reroute-Cache-State`: `warm` | `expired` | `cold`
- `X-TokenPak-Reroute-Drift`: score and label, such as `0.85:topic_pivot`
- `X-TokenPak-Reroute-Savings-Usd`: projected net USD savings over the horizon
- `X-TokenPak-Reroute-Savings-Pct`: projected percentage savings over the horizon
- `X-TokenPak-Reroute-Break-Even-Turns`: first turn where cold-starting beats continuing
- `X-TokenPak-Reroute-Handoff-Path`: local path to the TIP Handoff Pak when written

### Inline Bypass in `enforce` Mode

When `reroute.mode: enforce` pauses a request with HTTP `402`, either start a fresh session using the returned `seed_prompt`, or prepend `[TIP: reroute=skip]` (or `[TIP: allow=once]`) to the message to continue the current session. TokenPak strips the `[TIP: ...]` prefix before forwarding upstream.
