# Telemetry & Dashboard Guide

Track costs, view savings, and understand your LLM usage — all locally.

Local command checks used TokenPak 1.37.1, CPython 3.12.11 and Windows build 10.0.26300.0.

---

## Overview

TokenPak records request telemetry locally in a SQLite database by default. The telemetry system provides:

- **Cost tracking** — period totals and per-model breakdowns
- **Token savings** — what compression saved you (tokens and $)
- **Session history** — inspect recent request receipts
- **Export** — CSV/JSON for your own analysis

---

## Cost Tracking

### Quick View

```bash
tokenpak cost
tokenpak cost --week
tokenpak cost --month
```

The default covers today. The weekly report covers seven calendar days
including today. The monthly report starts on the first of this month.
A live session can overlap those periods. Use `tokenpak cost --local` to
skip the live session lookup.

### Breakdowns

```bash
tokenpak cost --by-model
tokenpak cost --month --by-model --json
```

### Export

```bash
tokenpak cost --month --export-csv > costs.csv
tokenpak cost --month --json > costs.json
```

CSV contains rows and JSON contains a summary. Check `available` before using
`spent_usd`. Review identifying details before sharing either file.

The CSV and JSON exports of the dashboard have the stored values. A value that
nobody stored is empty in CSV and `null` in JSON, also the baseline and the
savings percentage. The FinOps page always shows a baseline: it calculates the
actual cost plus the savings.

---

## Savings Reports

```bash
tokenpak savings
tokenpak cache-audit --hours 24
```

Check token reductions separately from provider cache reuse. Preserved
requests can show zero compression savings.

---

## Budget Management

### Set Limits

```bash
tokenpak budget set --monthly 50 --alert-at 80
```

This saves a monthly target of $50 for the active profile. The 80% threshold
corresponds to $40 of recorded spend. It does not configure provider limits,
automatic model switching or external notifications. Review
[TokenPakGuard](../spend-guard.md) separately for pre-send checks.

### Check Status

```bash
tokenpak budget status
tokenpak budget history --month --limit 10
```

---

## Dashboard (Web UI)

Start the proxy only if it is not already running.

```bash
tokenpak serve
```

With the default port, open the local dashboard in your browser.

```
http://localhost:8766/dashboard
```

### Dashboard Views

Use **Recent Requests** to filter by model or session. **Top Sessions**
shows the 20 sessions with the highest estimated cost in the selected
window. The other tabs cover spend policy decisions and optional
compaction. For application-level export, see
[OpenTelemetry Exporter](../observability.md#opentelemetry-exporter).

The cards at the top show estimates and local records:

- **Estimated cost at API list rates** is the recorded usage at public
  prices. It is not an invoice. If the ledger has no valid price for
  some requests, the amount says "At least". If it has no amount at all,
  the card says "Unknown". In both cases it shows how many requests have
  no valid price. The card also shows which part is marked as
  subscription use, where the billed cost is unknown. Only Codex traffic
  carries this mark, so that part is a lower bound.
- **Errors in the ledger** and **retry-boundary failure records** are two
  separate counts. The same failure can be in both, so do not add them.
  Other failures may be missing from both.
- **Net value of cache reads at list rates** is the provider's discount
  for cached input minus the extra price of cache writes. Most of it can
  come from your client or the provider and not from TokenPak. In each
  window, the label in **Prompt-Cache Forensics** shows how many cached
  tokens came from TokenPak, your client, the provider or an unknown
  origin. Requests without a valid cache-read count are in none of these
  numbers. If there are any, the card says "Incomplete".
- **Reroute** scans the answered requests with a session name in a selected
  window. For **All**, it scans the newest 100,000 of them. If there are
  older ones, the card shows the date of the first request in the scan.

For a model that is not in its price list, TokenPak uses default rates in
all these amounts. They can differ from the real price, and the dashboard
does not show which part they are.

A value that TokenPak cannot read is shown as unknown or unavailable,
not as zero.

---

## Session Filtering

Inspect recent local receipts. Replace the model name with an exact ID
from your own receipts.

```bash
tokenpak last --limit 5 --verbose
tokenpak last --limit 50 --model claude-3-5-sonnet
```

The proxy's `GET /v1/sessions` endpoint accepts these query parameters.

| Parameter | Example | Description |
|-----------|---------|-------------|
| `from` | `2026-01-01` | Start date |
| `to` | `2026-03-31` | End date |
| `model` | `gpt-4o-mini` | Filter by model |
| `status` | `success` | Filter by request status |
| `limit` | `20` | Maximum rows |
| `offset` | `0` | Pagination offset |

---

## Export API

The running proxy serves a summary at `GET /v1/dashboard/summary` and
accepts export requests at `POST /v1/export/csv`. For a local period report,
use the [cost export commands](#export).

See [REST API Reference](../REST_API.md) for full endpoint docs.

---

## Replay

Inspect the local replay store. Only entries with captured messages support
simulation. Replace `abc123` with an ID from the list and use synthetic data
when reviewing a diff, which may print message content.

```bash
# List recent captures
tokenpak replay list --limit 20

# Replay without compression (get baseline)
tokenpak replay run abc123 --no-compress

# Change the model label for the local simulation
tokenpak replay run abc123 --model gpt-4o-mini

# Compare compressed vs uncompressed
tokenpak replay run abc123 --diff
```

---

## Debug Mode

Check debug state and list any existing captures locally.

```bash
tokenpak debug status
tokenpak debug list
tokenpak logs --lines 25
```

Captures and logs can reveal private data. Review the
[local storage guidance](../telemetry.md) before sharing any output.

---

## Database

The proxy records requests in a local SQLite database (default: `~/.tpk/monitor.db`).
The budget tracker has its own `budget.db`. The two histories can differ.

```bash
# Another folder for this database and all other data of TokenPak
export TOKENPAK_HOME=~/my-tokenpak
tokenpak serve
```

`TOKENPAK_DB` names a ledger that already exists. If there is no ledger at that
path, TokenPak uses the default. If TokenPak cannot read the ledger there, it
records in the default one, and the dashboard says that requests can be missing.

### Pruning Old Data

```bash
tokenpak cleanup --older-than 30d
```

This previews eligible records. Review the [retention rules](../telemetry.md#data-retention)
before applying changes. The current month and active spend windows are protected.

---

## Zero-Token Principle

All telemetry operations — viewing costs, searching sessions, generating reports — are free. They query the local SQLite database directly without making any LLM API calls.

This is intentional. Understanding your spending should never cost you money.
