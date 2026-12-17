# Reconcile local cost reports

Use the same period for the total, model breakdown and export. These commands
run without contacting a provider. The first command also skips the live proxy
lookup, so you can run all three after the proxy exits.

```bash
tokenpak cost --month --local --json
tokenpak cost --month --by-model --json
tokenpak cost --month --by-model --export-csv
```

For individual priced requests, omit `--by-model` from the last command.
The CSV uses UTF-8. Check model names, agent names and request IDs before
sharing the file. It excludes prompt and response bodies.

## Check where the total came from

The default period is today. `--week` covers today and the previous six
calendar days. `--month` starts on the first of the current month. The reader
uses the calendar date in each stored timestamp and excludes later dates.

The `source` field identifies the store for that period.

| Source | What it means |
| --- | --- |
| `monitor` | The proxy recorded requests in this period, or the request store is present and there are no records in either store for the period. |
| `budget` | There were no proxy records in this period and the spend ledger has entries. |
| `none` | No usable measurements for this period. |

The reader selects one store per period. It never adds the two histories
because the same request can appear in both. A ledger-only application may
have costs outside the proxy's view. A daily and monthly report can select
different stores. Compare the source as well as the date range.

The optional `live_session` field refers to the currently running proxy.
Keep this number separate from saved spend. For a reproducible local report,
use `--local`.

## Decide whether you have a complete estimate

Two priced requests for $7 and $1.25 give `spent_usd` of 8.25.
If another successful request has no usable price, the total stays at 8.25,
`unpriced` becomes 1, and `complete` becomes false. Treat that result as a
subtotal. The CSV and model breakdown contain the priced records only.

| Field | How to interpret it |
| --- | --- |
| `available` | The reader has a number to report. A measured zero is a number. |
| `complete` | The selected source has a result and no unpriced records in this period. This does not guarantee that every provider request reached the proxy. |
| `records` | All selected records before filtering by price or applying a display limit. |
| `priced` | Records with usable cost estimates, including measured zeroes. |
| `failed` | Requests with a recorded error or redirect status. They do not contribute to the estimate. |
| `unpriced` | Records that could not be priced reliably. |

Check `available` before consuming totals. If no estimate can be made,
`spent_usd` is `null`. Use provider billing records to reconcile actual charges.

## Inspect a saved target

```bash
tokenpak cost show-budget --json
```

For a monthly target of $10 with an alert at 80%, a complete $8.25 estimate
shows 82.5% used, the alert active and $1.75 remaining. The alert adds and
compares the decimal amounts and includes its threshold. $4.52 of a $5.65
target, or records of $0.70 and $0.10 against a $1.00 target, is exactly 80%
and activates an 80% alert. The spent amount shown is the float sum of the
records. If prices are missing,
the remaining amount can be unknown. When the known subtotal already reaches
the threshold, the report can still show that the alert is active.

This command reads the current profile. With `--config PATH` it inspects a
legacy JSON file's `cost_budget` settings instead. Saving a reporting target
or a hard-stop preference alone does not block traffic. Check your client's
enforcement settings separately.

For a separate project, set `TOKENPAK_HOME` to a dedicated directory before
collecting and reading records. Explicit database overrides can select files
outside that directory. Keep the same overrides for every comparison. When
`TOKENPAK_DB` names a file that does not exist yet, the proxy keeps writing to
the profile's existing monitor database, and the reports read that database.
