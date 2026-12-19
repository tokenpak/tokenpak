# TokenPak Observability

TokenPak provides comprehensive observability tools for monitoring proxy health, performance, and errors.

## Read local reports in a script

Each of these commands prints one JSON document and exits. You can run them
without starting a proxy or sending a provider request.

```sh
tokenpak usage --days 7 --json
tokenpak forecast --period 7d --alert 50 --json
tokenpak requests --limit 5 --json
tokenpak requests show REQUEST_ID --json
```

| Command | Source | What to read |
| --- | --- | --- |
| `usage` | `monitor.db` | Request counts and recorded input and output tokens by model. The period includes today and excludes failed requests. Latency is null when the column is absent. |
| `forecast` | `monitor.db`, or `budget.db` when `monitor.db` has no requests in the period and the one before it | Estimated USD spend by model and agent, and a 30-day projection of the daily average over 7, 30 or 90 local calendar days. A history in `monitor.db` that starts inside the period gives the average since its first day (`observed_days`). `unpriced` and `unpriced_before` count requests without a usable cost, in the period and the one before it; they are not part of the totals. The trend needs a complete earlier period, and a price for at least nine of ten requests in both. Without a request in these two periods, `source` is `monitor.db` when that file exists, and null when it does not; `observed_days` is null. |
| `requests` | `requests.jsonl` | One snapshot of the latest journal entries, oldest first, or one entry by ID. JSON omits request and response bodies and session IDs. Use `requests tail` without `--json` to follow new entries. |

`usage --days N` counts N local calendar dates, including today, and ignores
later dates. `savings --days N`, `leaderboard --days N` and the `days`
parameter of the telemetry API's `/cost-summary`, `/model-usage`, `/savings`
and `/daily-trend` endpoints count the same dates, so `--days 1` means today.
`/savings/history` still counts `days` as elapsed 24-hour periods back from
now. `usage` accepts at most the number of days back to 1 January of year 1.

A journal entry's ID is its `id`, or `request_id` when `id` is absent or
null. Token counts are read the same way from `input_tokens` or `tokens_in`,
`output_tokens` or `tokens_out`, and `cache_read` or `cache_read_tokens`. An
ID is text or a whole number, and a lookup matches it as text, so
`requests show 42` finds `"id": 42`. A count that is negative, true or false,
or larger than a signed 64-bit integer reads as 0.

These stores can have different coverage. A proxy receipt can exist without a
corresponding budget entry or JSONL record. Check `available` before using a
report. For usage and requests it indicates the source exists and is readable.
For forecast it indicates spend records in the selected period. A recorded
zero produces a zero projection. An empty period produces a null projection.

`week_over_week_trend` compares the selected period with the preceding period
of equal length. It is a percentage and is null without a nonzero baseline.
`alert_exceeded` is true only when the projection exceeds the supplied USD
threshold. It is null without a threshold or projection. Alerts leave the
exit status at zero so scripts can choose their own policy.

A read error exits with code 1. Spend or token totals too large to show as
numbers also exit with code 1, and the message says so. Invalid options exit
with code 2. A missing request ID in a lookup exits with code 5. An empty
snapshot succeeds.

## OpenTelemetry Exporter

For code that calls `tokenpak.telemetry.otel_exporter.record_request`, install the `otel` extra (`pip install 'tokenpak[otel]'`) and set `TOKENPAK_OTEL_ENDPOINT` before the process starts. Use an OTLP/HTTP collector base URL such as `http://localhost:4318`. The exporter appends `/v1/traces` and `/v1/metrics`.

The exporter initializes on the first `record_request` call. It can send request spans and metrics with model, token counts, status, duration, cache result, and compression ratio. The production proxy request path does not call this exporter, so setting the endpoint alone does not export production proxy requests.

The SDK dashboard shows whether the endpoint is configured in its process. It does not check SDK initialization, collector connectivity, or delivery.

## Error Telemetry Logging

The error logger captures exceptions with full context for post-mortem analysis and troubleshooting.

### Basic Usage

```python
from tokenpak.telemetry.error_logger import log_error

try:
 result = call_provider(model="gpt-4", input=user_prompt)
except Exception as e:
 log_error(
 e,
 request_id="req-123",
 model="gpt-4",
 provider="OpenAI",
 input_size=2048,
 cost_estimate=0.015
 )
```

### Log Files

Logs are stored in `~/.tokenpak/logs/` as JSON Lines:

```
errors-2026-03-23.jsonl # Today's errors
errors-2026-03-22.jsonl # Yesterday's errors
archive/ # Logs >7 days old (gzipped)
```

Each line is a valid JSON object:

```json
{
 "timestamp": "2026-03-23T15:30:00.123456",
 "error_type": "TimeoutError",
 "message": "Request timeout after 30s",
 "stack_trace": "Traceback (most recent call last):\n ...",
 "context": {
 "request_id": "req-123",
 "model": "gpt-4",
 "provider": "OpenAI",
 "input_size": 2048,
 "cost_estimate": 0.015
 }
}
```

### CLI Commands

View error summary:
```bash
tokenpak logs error-report
```

List errors for a specific date:
```bash
tokenpak logs list --date 2026-03-23
```

### Automatic Rotation

Logs older than 7 days are automatically archived (gzipped) and moved to `archive/`. This is triggered on the first log write after midnight daily.

### Prometheus Metrics

Error counts are tracked in-memory and can be exported via:

```python
from tokenpak.telemetry.error_logger import get_error_summary

summary = get_error_summary()
# {"TimeoutError": 5, "RateLimitError": 2, "AuthenticationError": 1}
```

## Integration with Proxy

Exceptions raised during proxy operation are automatically logged:

```python
# In proxy request handler
try:
 response = await proxy.handle_request(request)
except Exception as e:
 log_error(
 e,
 request_id=request.id,
 model=request.model,
 provider=request.provider,
 input_size=len(request.input)
 )
 raise
```

## Thread Safety

The error logger is thread-safe for concurrent requests. Log writes use file-level locking; metrics are protected by a threading.Lock.

## Best Practices

1. **Always include request_id** — Enables tracing across components
2. **Log context early** — Before the exception propagates
3. **Use meaningful messages** — "Provider timeout after 30s" > "Error"
4. **Estimate cost** — Helps identify expensive failure patterns
5. **Archive manually** — `rm errors-*.jsonl.gz` to free disk space if needed
