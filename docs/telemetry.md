# Local data and telemetry

The proxy runs locally. A real model request still goes to a provider.
Understanding those two steps helps you decide what to index, capture or
share when debugging.

## What the proxy handles

A configured client sends request headers and a body to the local proxy.
The proxy routes the request and returns the upstream response to the client.
Routing, usage accounting and any enabled request transformations may inspect
the data in transit. The client continues to manage its sign-in.

Local reporting commands read recorded measurements. An offline demo or an
SDK call that only compiles a prompt does not send that prompt to a model.
Provider requests, configured exports and optional network services have
separate destinations.

## What you may find on disk

A fresh install normally uses `~/.tpk/`. An existing installation can retain
`~/.tokenpak/`. A nonblank `TOKENPAK_HOME` selects a profile. Inspect the
running configuration and explicit database overrides when locating a report.

| Store | Purpose | What to consider before sharing |
| --- | --- | --- |
| `monitor.db` | Proxy request history | Times, model names, status, token counts and cost estimates can reveal activity. |
| `budget.db` | Spend tracker | Recorded per-request costs and identifiers can reveal usage patterns. |
| `budget_config.yaml` | Saved thresholds | Daily and monthly targets can be private. |
| `registry.db` | Local search index | Paths and compressed source text may include an entire short file. |
| `requests.jsonl` and other configured logs | Event history | Review the actual fields and retention settings of each enabled feature. |

Optional capture, replay, debugging, plugins and external integrations can
change the data recorded. Keep local databases, sidecar files, logs and
backups out of source control. Use a synthetic example when reporting an issue.

The default monitor lookup checks `TOKENPAK_DB` first and then
`TOKENPAK_MONITOR_DB` when the first value is blank. A scoped home limits
the home lookup. Multiple active installations can have different histories.

## Read the reports

```console
tokenpak status
tokenpak cost --week
tokenpak savings --json
tokenpak cache-audit --hours 24
```

Read [usage reports](guides/telemetry.md) for interpretation and export
options. Cost estimates depend on available usage and rates. For model and
context-dependent pricing see [workload pricing](workload-pricing.md).

## Stats footer

Start a single foreground proxy with the receipt enabled.

```console
tokenpak serve --stats-footer
```

The receipt appears in the **proxy terminal**. The footer does not append
text to the provider's response stream. A request with preserved turns can
show `0 tokens saved`. See [the measured request walkthrough](first-receipt.md)
for the complete sequence.

## Optional exports

Review `TOKENPAK_METRICS_ENABLED` and any configured integrations before
enabling external metrics. Aggregate usage, model names and environment
details can still describe your workload.

Applications that explicitly call the [OpenTelemetry exporter](observability.md#opentelemetry-exporter)
can send request spans and metrics to the collector configured by
`TOKENPAK_OTEL_ENDPOINT`. Setting an endpoint alone does not instrument the
production proxy request path.

## Retention and troubleshooting

Check the active home, monitor database override and enabled recording
features before changing retention. A new profile leaves older files in
place. Pointing SQLite at a null device is not a supported way to turn off
recording. If a report looks empty, verify the selected paths and inspect
the [FAQ](faq.md) before changing any files.
