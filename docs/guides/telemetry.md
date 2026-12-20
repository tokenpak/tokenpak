# Reading your usage reports

Start with one [measured request](../first-receipt.md). Leave the proxy
running while you check its status. Run the reporting commands from the same
TokenPak home as the proxy.

## Which report answers my question?

| Question | Command | Interpretation |
| --- | --- | --- |
| Can my client reach the proxy? | `tokenpak status` | Check the port and service health, then confirm a receipt for the request. |
| How much was recorded today? | `tokenpak cost` | The amount is an estimate. A missing record cannot prove usage was free. |
| Did a transformation save tokens? | `tokenpak savings` | Compare the recorded input and sent counts. Preserved turns can show zero. |
| Did the provider reuse input? | `tokenpak cache-audit --hours 24` | A hit on a small request can have little effect on total token cost. |
| How close am I to a configured target? | `tokenpak budget status` | Check the period, recorded spend and alert threshold. |

## Read a period total

```console
tokenpak cost
tokenpak cost --week
tokenpak cost --month
tokenpak cost --month --json
```

The weekly report covers the last seven calendar days, including today.
The monthly report starts at the beginning of this month. A live session can
overlap the period. Adding the two together would count some requests twice.

In JSON, check `available` before using `spent_usd`. An unavailable total
can be `null`. If an empty store reports zero, check whether requests actually
arrived before drawing conclusions. Compare the same dates, account, model and
pricing assumptions when reconciling a report against a provider invoice.

## Inspect an apparent discrepancy

```console
tokenpak cost --month --by-model --json
tokenpak budget history --month --limit 10
tokenpak savings --json
tokenpak cache-audit --hours 24
```

1. Check the selected home and port. A second shell can point at a different
   profile or a different database.
2. Compare matching periods. A one-day cache report and a monthly cost report
   can include different traffic.
3. Check where the records came from. Proxy request metadata lives in
   `monitor.db`. The budget tracker has its own `budget.db` ledger. Their
   coverage can differ, especially after importing records or changing profiles.
4. Separate the number of requests with cache hits from the number of reused
   input tokens. If one of two requests reused 900 tokens out of 2,500 input
   tokens in total, half the requests hit the cache and 36% of input was reused.
5. Check whether the model and its pricing are known. A local estimate can
   differ from a provider's billed amount. See [workload pricing](../workload-pricing.md).

## Set a budget threshold

Use this example only if you intend to change the active monthly target.

```console
tokenpak budget set --monthly 50 --alert-at 80
tokenpak budget status
```

The threshold is a percentage. This example reaches it at $40 of recorded
spend. Check the reported status before relying on a budget. A saved threshold
does not configure a Slack webhook, an automatic model switch or a provider
account limit. Review [Spend Guard](../spend-guard.md) separately for
pre-send decisions.

## Export a report

```console
tokenpak cost --month --json
tokenpak cost --month --export-csv
```

The first command emits one JSON summary. The second prints rows in CSV
format. Choose one output format per invocation. Inspect the headers and
remove identifying details before sharing an export.

## Troubleshoot missing data

- If `status` reports an unreachable proxy, check the port and the process
  that started it. If it is reachable, confirm the client used that port.
- If you only ran `tokenpak demo`, there is no real provider receipt yet.
- If you enabled capture or replay, review [local data and telemetry](../telemetry.md)
  before sharing logs, archives or screenshots.
- To investigate an error, inspect `tokenpak logs --lines 25` locally.
  See [the FAQ](../faq.md) for connection and configuration checks.
