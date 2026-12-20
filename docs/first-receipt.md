# First Measured Request Receipt

This is TokenPak's supported reference path from a clean install to a measured
receipt from your own real request. Its reference target is three shell
commands and no more than five minutes.

## Before you start

Have these available:

- Python 3.10 or newer.
- A supported client that is already authenticated. The reference path uses
  Codex with its existing OAuth login.
- A real project with enough context for a multi-turn request.
- Outbound provider access. Real usage may count against a subscription or
  incur provider charges.

An API key and an explicit model override are **not requirements**. TokenPak
preserves the authentication and model selection owned by the client. If you
choose an SDK or provider that requires an API key, that key is an optional
client-specific alternative and is forwarded without being persisted.

## The three commands

1. Install TokenPak:

   ```bash
   python -m pip install tokenpak
   ```

2. In terminal 1, start one proxy session with the local per-request receipt
   enabled:

   ```bash
   tokenpak serve --profile aggressive --stats-footer
   ```

3. From the real project in terminal 2, launch the already-authenticated client:

   ```bash
   tokenpak codex
   ```

   Do not add an API key or `--model` unless you intentionally want to override
   the client's normal choices. `tokenpak codex` routes through the local proxy
   when its health check passes; otherwise it states that the client is using
   its configured upstream.

## Produce the first measured request

Inside that Codex session, ask for a substantive project review, for example:

```text
Review this project for release readiness. Read the relevant project files and
give me a detailed, evidence-based assessment.
```

Then continue the same topic:

```text
Turn that assessment into a prioritized release checklist with owners and
verification steps.
```

The proxy prints a receipt shaped like:

```text
⚡ TokenPak: 0 tokens saved
```

That zero is the expected contract for this unmodified reference request. The
built-in Pak builder preserves every system, user, and assistant conversation
turn regardless of its age, length, or selected profile. With no other request
transform configured, the ledger records equal raw and sent token counts, with
zero actual and would-have-saved tokens.

## Read the receipt again

Run `tokenpak last` in another terminal or after the proxy exits. It reads
metadata from the local `monitor.db` in reverse recording order. It omits
prompt and response bodies. Add `--verbose` to include the provider, cost
basis and session ID. Leave that flag off when sharing a report.

```bash
tokenpak last --limit 5 --line
tokenpak last --model my-model --json
tokenpak cache-audit --hours 24
tokenpak models
tokenpak stats --local --json
```

Replace `my-model` with the exact model from your receipt. Use `--session` to
isolate one conversation. The default limit is one request and the maximum is
100. The `last`, `stats` and `cache-audit` commands accept `--db PATH` for a particular
monitor database.

`tokenpak models` compares input reuse, latency and estimated cost across
models over the past 30 days. For scripts, `tokenpak models --raw` returns a
JSON list.

`tokenpak stats` shows live request counts and uptime. After shutdown it
reads the latest 100 local receipts. Use `--local` to skip the live check
or `--db PATH` to select a saved database. Both `--json` and `--raw` return
the source and measurements. A local average of zero means TokenPak
measured zero. A missing measurement has a null value.

Local averages use successful requests with valid measurements. The savings
ratio is the mean fraction removed from each request's original input. It
excludes rows where spend-guard accounting can replace the original count.
Check `ratio_samples` and `latency_samples` for coverage. If any status is
missing, `requests_errors` is null and `observed_errors` counts recorded
HTTP errors among the `status_samples` known statuses.

- **Input and output** show provider counts when available. A `monitor`
  label means the local record supplied the count, which may be an estimate.
- **Cache** shows how much input the provider reused or wrote. A request can
  reuse 900 of 1,000 input tokens while TokenPak removes zero. The audit counts
  that as one hit and 90% input reuse. It reports how many requests had enough
  data to calculate the share.
- **Savings** distinguishes activity from attribution. A cache read arranged
  by your client counts as a hit in `tokenpak cache-audit`. On monitors that
  record cache origin, `tokenpak savings` estimates reductions only for
  proxy-managed requests. Older databases use an average-rate estimate.
- **Cache writes** for one hour cost more than those for five minutes. The audit
  uses the price of each lifetime and each prompt size, if the monitor recorded them.
- **Cost** is an estimate. Unknown amounts, including subscription charges
  without a recorded per-request price, appear as `n/a` in text and `null` in
  JSON.

For scripts, `tokenpak last --json` returns `state`, `requests` and `message`.
Exit code 0 means receipts were found, 5 means no matching data and 1 means
TokenPak could not read the selected database. Check each receipt's
`status_code` for the outcome of the upstream request.

## What this proves and where compression lives

- This is a real request receipt proving local routing, upstream completion,
  ledger persistence, and truthful zero-savings attribution.
- `tokenpak compress --file request.json` reports before/after counts offline.
  Text that is not JSON stays as it is, unless you add `--lossy`.
  Use `tokenpak compress --file request.json --raw > compact.json` for just
  the UTF-8 result. Provider request objects retain fields, tool arguments
  and string contents. With `--lossy`, a standalone array of plain role/content
  messages keeps only the last one of exact copies. Review that result before
  using it.
- Companion `prune_context` and `POST /tpk/v1/compress` explicitly reduce
  caller-selected verbose text and report their measured token reduction. They
  are separate from provider-request savings receipts.
- `tokenpak demo` is an offline fixture, not proof from your request.
- `--stats-footer` is session-scoped. It prints in the proxy terminal and does
  not modify the provider response.
- A more aggressive profile does not override role-bearing conversation
  preservation.
- Already-authenticated Codex OAuth is the zero-key reference route. OpenAI,
  Anthropic, and other SDK/API-key routes remain supported alternatives when a
  user chooses them; their keys and explicit model arguments are not TokenPak
  onboarding requirements.

Stop the foreground proxy with `Ctrl-C` when finished. For other application
integrations, run `tokenpak integrate`, review the detected clients, and apply
only the changes you approve.
