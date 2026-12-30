# Telemetry: Data Privacy & Metrics

TokenPak records usage locally so you can track costs and debug issues.
Local command checks used TokenPak 1.37.1, CPython 3.12.11 and Windows build 10.0.26300.0.

---

## Privacy Model

### What TokenPak sees

The proxy sits between your LLM client and your provider. It reads:

- **Request metadata**: model name, token counts, timestamps, HTTP status codes
- **Sizes**: raw token count, compressed token count, cost estimate
- **Routing**: which provider was used

### What recent receipts omit

- Your prompts or message content
- Your API keys
- LLM responses
- File contents

Other functions store text on your computer: requests that TokenPakGuard holds, the companion's journal and summaries, and the [vault index](cache.md#vault-registry-semantic-index-cache). [This list](guides/enterprise/compliance-mapping.md#what-tokenpak-stores) has the files.

### What leaves your machine

Reading local receipts does not send a new model request. Other actions can
use the network.
1. Your LLM request, forwarded to your provider (Anthropic, OpenAI, Google)
2. `tokenpak update` asks the Python package index (`pypi.org`) for the latest version. A check once per day runs only if you allowed it

### Optional anonymous metrics

If you want to help improve TokenPak, you can opt in to anonymous usage metrics:

```bash
TOKENPAK_METRICS_ENABLED=1 tokenpak serve
```

What anonymous metrics include:
- Aggregate token counts (not content)
- Compression ratio distribution (not individual requests)
- Model names
- OS/Python version
- TokenPak version
- **Active profile** — the loaded workflow profile name (e.g. `balanced`, `agentic`, `claude-code-cli`).
 This is an anonymous categorical string that tells us which mode users adopt most.
- **Consumption mode** — the auto-detected invocation mode (one of `cli`, `tui`, `tmux`, `sdk`, `ide`, `cron`).
 Detected from environment variables at runtime; no user-identifying information.

- **Installation ID** — a random value that stays the same for this installation.

What they never include: prompts, responses, file names, API keys, names or accounts.

To opt out (default): don't set `TOKENPAK_METRICS_ENABLED`, or set it to `0`.

### Optional OpenTelemetry export

Applications that explicitly call the [OpenTelemetry exporter](observability.md#opentelemetry-exporter) can send request spans and metrics to the collector configured by `TOKENPAK_OTEL_ENDPOINT`. The production proxy request path does not call the exporter.

---

## Local Telemetry Storage

### Schema

The proxy stores request history in `monitor.db`, normally in `~/.tpk/` for
new installs. Existing installations may use `~/.tokenpak/`. Check `TOKENPAK_HOME`
and any database override. `TOKENPAK_DB` takes precedence over `TOKENPAK_MONITOR_DB`
when nonblank. The budget tracker uses a separate `budget.db`.

The following sketch illustrates separate telemetry events and usage data.
For proxy receipts, use `tokenpak last`, which reads the `requests` table in
`monitor.db`.

```sql
-- One row per LLM request
tp_events (
 trace_id TEXT, -- unique per request
 request_id TEXT,
 event_type TEXT, -- e.g. "completion"
 ts REAL, -- unix timestamp
 provider TEXT, -- "anthropic" | "openai" | "google"
 model TEXT, -- e.g. "claude-opus-4-6"
 agent_id TEXT,
 duration_ms REAL,
 status TEXT, -- "ok" | "error"
 error_class TEXT
)

-- Token counts and compression stats
tp_usage (
 trace_id TEXT,
 input_tokens INT, -- tokens sent to provider (after compression)
 output_tokens INT,
 tokens_saved INT, -- how many were compressed away
 savings_pct REAL,
 cache_hit BOOLEAN -- provider-level cache hit if applicable
)

-- Cost estimates
tp_costs (
 trace_id TEXT,
 cost_usd REAL, -- estimated cost based on pricing catalog
 cost_saved_usd REAL
)

-- Per-block segment breakdown
tp_segments (
 trace_id TEXT,
 segment_type TEXT, -- "code" | "markdown" | "text" | etc.
 tokens_raw INT,
 tokens_after INT
)
```

### Pricing catalog

Cost estimates depend on the identified model, reported usage and available
rates. A missing estimate does not mean a request was free.

For context-dependent rates and explicit verified quotes, see [Workload pricing](workload-pricing.md).

---

## What You Can Do With Telemetry

### Cost reports

```bash
tokenpak cost
tokenpak cost --week
tokenpak cost --month
tokenpak savings
```

### Session stats

```bash
tokenpak status --full
tokenpak cache-audit --hours 24
```

### Receipt inspection

Read the newest local receipt, then compare the five most recent requests.

```bash
tokenpak last --verbose
tokenpak last --limit 5 --line
```

The verbose view includes the provider, session ID and cost basis when
available. A provider cache hit and explicit compression are separate measures.
Check the [usage reports](guides/telemetry.md) before comparing totals.

### Export

```bash
tokenpak last --limit 100 --json > report.json
```

### Dashboard

With the default port, open `http://localhost:8766/dashboard`. In
**Recent Requests**, filter by model or session to inspect usage, cost and
latency. See the [dashboard guide](guides/telemetry.md#dashboard-views).

---

## Stats Footer

To see receipts in the terminal, start a single foreground proxy.

```bash
tokenpak serve --stats-footer
```

The footer appears in the **proxy terminal**. The provider response stays
unchanged by the display. A request with preserved turns can show zero savings.

```
⚡ TokenPak: 0 tokens saved
```

Omit `--stats-footer` and unset `TOKENPAK_STATS_FOOTER` to turn the display off.

---

## Data Retention

The request ledger (`monitor.db` in the TokenPak home) keeps a row for each
request. TokenPak deletes none by itself. Preview old records first. Before
stopping the proxy, close clients that use it or restore their usual routing.

```bash
tokenpak cleanup --older-than 90d            # show what can go, change nothing
tokenpak stop                                # the proxy must not use the ledger
tokenpak cleanup --older-than 90d --apply    # delete, after a question
```

Do not start TokenPak or one of its clients until the command has ended. Reports then
no longer show the deleted days. The requests of this month always stay, because the
monthly budget counts them, and so do the requests in the time window of your spend
limits. If you still have an old home (`~/.tokenpak`), a later `tokenpak home migrate
--apply` brings its requests back. Without `--older-than`, no request is
deleted: `cleanup` then removes only old launch folders and free space in the
databases, and marks old handoffs as expired.

If you switch on `estimate_pairs.enabled`, `estimate_pairs.db` keeps
[numbers about token estimates](spend-guard-estimates.md#compare-estimates-with-provider-counts)
in at most 20,000 rows. A new row and each start of the proxy remove the rows that are older than
90 days, the start also when the setting is off.

---

## Keep No Records

No setting turns the ledger off. For an isolated test, use an empty temporary
home and clear database overrides in a subshell. This scopes the proxy ledger
for that run. Clients and other integrations may still keep their own records.

```bash
(
  scratch=$(mktemp -d) || exit 1
  unset TOKENPAK_DB TOKENPAK_MONITOR_DB
  export TOKENPAK_HOME="$scratch"
  tokenpak serve   # Ctrl+C when you are done
  printf 'Review the temporary files in %s\n' "$scratch"
)
```

After the proxy exits, remove only the temporary folder you created for this test.

`TOKENPAK_DB=/dev/null` does not do this. The proxy then writes to the usual ledger.
