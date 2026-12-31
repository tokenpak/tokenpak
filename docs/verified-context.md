# Verified context for local tasks

Use `tokenpak context` when you have a source file and a specific question, or when you want to compare session plans before making a change. This experimental command is available by name through `tokenpak context --help` outside the default beta menu. It never switches sessions, sends prompts to a provider or enables a recipe. Inputs are UTF-8 regular files up to 2,000,000 bytes each, except explicitly supplied native logs, which are read by event. Local snapshot storage is opt-in.

## Try a paired comparison

Run the following in an empty directory. The sample is synthetic and contains one pair. No account or provider access is required.

```sh
tokenpak context pilot --example --billed > sample.csv
tokenpak context pilot --csv sample.csv --billed --read-weight 0.1 --output-weight 5
```

The example uses 45.45% fewer raw tokens and has 25% higher example charges. The status stays held. The optional `scenario` prices each read at one tenth of a fresh input token and each output token at five times that price. Both weights must be supplied together. It charges extra setup as fresh input and includes failed attempts. `break_even_read_weight` tells you where the two paths tie at that output price, or is null when there is no unique crossing between zero and one. Fees and separate write charges are outside this model. The scenario cannot change the screen or overwrite measured charges.

For a real pilot, start with the blank header at the end of this guide.

## Estimate work remaining from a session

Supply local Codex JSONL logs explicitly. Keep generated files private. Run these commands from a shell that writes UTF-8 output.

```sh
tokenpak context history --role build --log earlier-a.jsonl earlier-b.jsonl > history.json
tokenpak context progress --role build --log active.jsonl --history history.json
tokenpak context progress --role build --log active.jsonl --history history.json --plan checks.json
tokenpak context advise assumptions.json --role build --log active.jsonl --history history.json --plan checks.json
```

The first command accepts multiple logs for one role. It exports completed tasks with hashed session identifiers, timestamps, counters, request length and activity features. It excludes aborted tasks. It stores no prompt or output text. The reader expects one non-forked session per file, task boundaries, model and effort, an initial user message and monotone usage counters. It checks the latest active task only. A completed or aborted task has no active projection.

Run `progress` once to read the local session ID, start in Unix milliseconds and request digest. Check these against the original work item. To track specific deliverables, save those three values in a local plan and define exact, distinct result lines from the acceptance tools. Example `checks.json` follows.

```json
{
  "session":"s1","start":1767225600000,"request_sha256":"<digest from the applicable request>",
  "milestones":[
    {"id":"build","weight":3,"pass_line":"BUILD OK","reopen_line":"BUILD FAILED"},
    {"id":"test","weight":1,"pass_line":"TESTS OK","reopen_line":"TESTS FAILED"}
  ]
}
```

Only output matched to a tool call in the current task can change milestone status. A later reopening line removes the earlier credit. Use distinctive results from controlled tools. An echoed string in arbitrary tool output can match, so this is an observation, never authorization or proof of acceptance. A changed request invalidates a pinned plan. Without markers the command makes no claim about percentage complete.

Reopened checks keep handoff advice on hold until a later clean output passes the same check. Unrelated successes cannot clear a failure. A tool result containing both pass and reopen lines leaves the check open.

Weights represent expected effort. At three of four points, the linear scenario projects one third of the tokens and calls already used as remaining. This assumption is separate from the historical forecast. A milestone can be much more expensive than planned.

The history-based estimate requires 20 earlier completed tasks and at least 12 still active at this call number. It excludes the same session, other models and efforts, overlapping tasks and future results. It compares up to 15 similar tasks using the request size, tool activity, errors, usage, role and phase observed at that call. The percentiles are empirical scenarios. No estimate is issued on sparse history. Corrections reflected in the counters are included.

For session advice, use the assumptions below **without** `turns`. Omitting `resume_hit` and `later_hit` uses the measured cache-read share as an initial scenario. The command checks short through long empirical horizons plus the plan scenario when available. It holds on pending tools, a repair signal, changed scope, satisfied checks, absent evidence or unfavorable scenarios. Pass the same evidence flags as in `verify` to evaluate an actual handoff. The trusted manifest must also pin the active task's `request_sha256` and `start`. No switch occurs.

## Check forecast quality on your own history

Keep the same session ID format across all files. The history exporter hashes session IDs. Combining a raw ID with its exported hash could make a single peer appear to be two independent sessions, so TokenPak rejects that combination in peer evidence. Use either the original history or the exported copy for each session.

Use one model and effort setting per evaluation. Export related logs in batches by role. Each history file must fit the 2,000,000-byte input limit. Repeat `--history` up to eight times in `evaluate`, `progress` or `advise`. Duplicate tasks are rejected.

```sh
tokenpak context evaluate --history earlier.json --history later.json \
  --since-ms 1767225600000 --at-call 5 --minimum-calls 4
```

Replace the example cutoff with the start of your test period in Unix milliseconds. Only tasks completed before that instant supply examples. Tasks starting at or after the cutoff are scored. Tasks spanning it are counted separately. Omit `--since-ms` for walk-forward evaluation, which allows newly completed tasks into later histories. Both modes exclude the current session, tasks that overlap the target and later completions. Use a later time period for the final test after selecting a method.

Each ongoing task contributes at most one prediction per invocation. `--at-call 5` uses the first five model calls and requires at least one more. Review the numbers of ended, finishing and sparse cases before interpreting the score. The same task can appear in multiple runs at different call numbers. Tasks from a shared session can be correlated.

- `historical` uses the median remaining tokens across eligible peers. `activity` uses the middle estimate from the closest activity matches. `blended_remaining` is an experimental second estimate, the integer square root of their product. It does not change the call horizons or control routing.
- `median_remaining_error_pct` uses actual remaining tokens as the denominator. `median_total_error_pct` divides the same absolute errors by actual task totals, including work already done. `within_25_pct_of_total` measures how frequently the total prediction was within 25% of actual usage. Lower error and higher hit rates are better. Check absolute token errors for expensive misses.
- Check how often actual remaining calls or tokens were at or below the activity P90 estimate in `p90_coverage_pct`. A result below 90% means the estimate ran short more often than the nominal percentile suggests.
- For a timing test, copy `timing.minimum_calls` from session advice. It is the first call count that makes a handoff strictly cheaper across modeled cache scenarios, up to 10,000 calls. A null value means no such threshold in range. The peer count that reached it describes historical observations. A single peer session cannot justify a handoff recommendation.
- `--minimum-calls 4` tests a hypothetical four-call threshold against actual calls remaining. Compare the lower quartile and median with always flagging and always staying. Precision measures how often flags had enough calls left. Recall measures how many qualifying opportunities received flags. Undefined rates are null. This isolates timing. No switch is executed, and a timing hit cannot prove savings or preserved accuracy.

### Compare forecast methods automatically

```sh
tokenpak context evaluate --history earlier.json --history later.json \
  --since-ms 1767225600000 --at-call 5 --minimum-calls 4 --adaptive
tokenpak context progress --log active.jsonl --history earlier.json --role build --adaptive
```

`--adaptive` adds a separate remaining-token estimate to `progress` and the outlook inside session `advise`. The default estimate and routing decision remain unchanged. Compare all four methods under `forecasts` in `evaluate`. Its `selection` section counts methods, scopes and fallback reasons.

For the same model, effort and call number, replay up to 24 recent tasks from distinct earlier sessions, preferring the same role if it has at least 12 candidate sessions. Each replay excludes both the live and replay sessions and sees only tasks completed before the replay task started. Fewer than 12 scoreable sessions gives `insufficient_validation` and preserves the activity estimate.

The selector measures each absolute miss divided by the larger of predicted and actual remaining tokens. An alternative must lower the mean relative miss by more than 5% relative to activity, improve both chronological halves and avoid increasing total absolute token error. It chooses the qualifying method with the smallest relative miss. These are conservative experimental thresholds. Compare performance on a later time window before relying on a selection.

## Select only what the task permits

Suppose `builds.csv` contains the following rows.

```csv
id,target,seconds
42,linux,15
43,windows,28
44,mac,18
```

Save the selector as `query.json`.

```json
{"id":"id","field":"seconds","keys":[44,42],"output":"pairs"}
```

```sh
tokenpak context view builds.csv --mode select --contract query.json
tokenpak context view builds.csv --mode select --contract query.json --body-only
```

The second command writes `[["44","18"],["42","15"]]`. CSV values stay strings. A JSON array of objects preserves integer and string keys separately. Use unique keys, unambiguous column names and integer, boolean or string values. Missing and duplicate keys block the request.

Choose the narrowest output that the next step can interpret.

| Output | What travels with the values |
| --- | --- |
| `records` (default) | Both field names and each ID |
| `pairs` | Each ID |
| `values` | Only the values, ordered by the requested keys |

When an application already does a direct lookup, compare against its result. The same compact pairs can be just as small. A deterministic lookup may answer the entire question without a model call.

### Other supported views

| Mode | Input and result |
| --- | --- |
| `auto` (default) | Chooses the smallest byte-verified candidate or keeps the original. Candidates include consecutive identical lines with counts and line endings, canonical JSON, uniform tables, grouped search hits and structured event logs. |
| `errors` | Lists each `ERROR` with its one-based source line in a strictly labelled log. Other accepted levels are INFO, WARN, WARNING, DEBUG and TRACE. |
| `build` | Adds FAILED, FAIL and FATAL to the failure list. Also accepts PASS, PASSED, SKIPPED and OK. Each line must have a level, a space and a message. Convert multiline traces to single records first. |
| `changes` | Indexes ordinary Git text patches with matching unquoted paths, file and hunk line numbers, headings and insertion/deletion counts. Rejects unsupported headers, renames, binary files and incomplete hunk counts. Use the original patch for code review. |

Auto verifies the reconstructed bytes before choosing a smaller representation. It can change the syntax, so use the original for execution, copying or editing. All other modes are partial views. A requested subset may be larger on a tiny source. Selection never falls back to disclosing the whole file.

For compact or two- or four-space JSON arrays with identical ordered keys, the table form keeps nested values in their original rows. It distinguishes booleans from integers. Simple CSV headers and single-line timestamped `LEVEL key=value` events can also use the table form. Consecutive `file:line:match` hits may share a filename header. Record order is preserved. Formats that fail reconstruction are ineligible. Retain the original file for byte recovery.

By default the JSON result includes the exact source SHA-256, scope, method, size unit, before/after sizes and body. Only the body is measured. Keep metadata locally. Use `--cl100k` for optional tiktoken counts instead of bytes. It may fetch its vocabulary on first use. Counts are specific to this tokenizer. Check real provider receipts separately.

To read the exact original again, keep the original file and supply the digest from a trusted earlier read. The same `--sha256` check is available on `view`. The command stores no source cache.

```sh
tokenpak context recover builds.csv --sha256 "$EXPECTED_SHA256" --body-only
```

On invalid input, a failed check, or an unsupported selection, the command exits 2 with a blocked result. With `--body-only`, failures write to stderr and stdout stays empty.

### Evaluate repeated text and irregular tables

```sh
tokenpak context view records.txt --patterns --cl100k --cache cache.json
```

In auto mode, `--patterns` tries a template for repeated text blocks and encodings for JSON tables with different record layouts or runs of shared string values. Each candidate must reconstruct the original UTF-8 exactly and beat the smallest existing encoding. A schema index preserves missing fields separately from explicit nulls. Grouped records retain source order. Expect the largest benefits on recurring records. Complete code files and free-form prose can see little benefit. Exact reconstruction alone cannot establish downstream task accuracy.

A more conservative example for `cache.json` follows.

```json
{
  "cached_tokens": 0, "read_weight": 0.1, "overhead_tokens": 24,
  "downstream_cached_tokens": 500, "recovery_probability": 0.2,
  "recovery_tokens": 200, "minimum_savings": 25,
  "require_recovery_margin": true
}
```

Use `cached_tokens` for the source itself. Include only later cached input that rewriting would invalidate in `downstream_cached_tokens`. The extra cost of those later reads is their lost cache discount. Supply unconditional overhead and the additional cost of one recovery separately in fresh-input equivalents. Set both recovery fields together. Defaults assume no extra recovery or downstream cost.

By default the rewrite must beat the original after expected recovery cost and meet `minimum_savings`. Enabling `require_recovery_margin` charges one full recovery instead. Ties retain the original. Read `cache_decision.reason` for the deciding factor and compare the expected and full-recovery savings before choosing a setting. The estimates use your assumptions. They cannot detect real cache hits or predict whether a later question will need the original.

### Keep cached input and recover selected values

With `--cl100k`, pass `--cache cache.json` in auto mode. For example, use `{"cached_tokens":120,"read_weight":0.1,"overhead_tokens":40}` for a source with 120 existing cached tokens and 40 extra tokens of retrieval overhead. Use counts for this source only. If a cold rewrite plus overhead costs at least as much as retaining the prefix, the viewer keeps the original. This local calculation does not inspect provider cache state.

Use a separate SQLite store in a private directory only when retaining the **entire original** is appropriate, including any fields omitted by a selector. A scope file contains `{"workspace":"repo","revision":"r42","session":"s1","recipient":"desk-b"}`.

```sh
tokenpak context view builds.csv --store local.sqlite --scope scope.json --ttl 3600
tokenpak context recall --store local.sqlite --scope scope.json --ref "$REFERENCE" --contract query.json
```

A source with a complete provider key is not stored: the answer is `blocked` with the reason `credential_check`. Without `--store` you can still view it. `TOKENPAK_DLP_MODE=warn` switches the check off.

To withdraw a stored source before its end, run `tokenpak context store withdraw --store local.sqlite --scope scope.json --sha256 "$REFERENCE"`. It removes the text, or says why the text stays: another writer or a signed handoff can share it. For an object of `context store put` or `context hook`, give `--writer` with the name that stored it, not `--scope`. The command ends with 1 for an object that is unknown, belongs to another writer or has ended already. It does not withdraw a signed handoff.

Use the returned `ctx://` reference. Other selectors are `--lines 5:8`, `--match "literal"` and `--pointer /3/version` for nested JSON. Line matching returns complete matching lines. Use a pointer for a single large JSON line. Exactly one selector is required. Oversized results are rejected, with a default limit of 16,384 UTF-8 bytes and maximum of 65,536. The maximum lifetime is 24 hours. Expiry prevents resolution at once. The next write to the store erases the text and the summary of expired artifacts, a few in each call. A withdrawal erases them immediately. If another process reads the store at that moment, they go when the last reader has ended and TokenPak uses the store again. Names, times and the audit stay. The local store is plaintext. Scope labels do not authenticate the operator. Protect the database and its sidecars with local file permissions. Never use an input file as the database.

## Verify a local TPK handoff

Use the existing reroute handoff Pak and an independently trusted work-item manifest. The receiving application supplies the current workspace, revision and source session. A local record store must bind the approved work item to the exact Pak file bytes. Hashing an untrusted download yourself cannot establish its origin.

```sh
tokenpak context verify --pak handoff.json --manifest trusted.json \
  --workspace repo --revision r42 --session s1 --records facts.json
```

The trusted manifest has the following shape. Replace the placeholders with lowercase SHA-256 hex digests. Choose a short expiry appropriate to the task.

```json
{
  "workspace":"repo","revision":"r42","session":"s1",
  "sha256":"<exact file digest including any final newline>",
  "expires":"<ISO timestamp with UTC offset>",
  "required":{"DEC-5":"<digest of UTF-8 text DEC-5 keep target 42>"}
}
```

Optional recovery records are supplied separately.

```json
{"workspace":"repo","revision":"r42","session":"s1","facts":{"DEC-5":"DEC-5 keep target 42"}}
```

The local profile accepts proposed, local-only, session-lifetime reroute handoffs with matching source hash and source session. The builder uses the source session as `scope.project`. The trusted manifest provides the independent workspace and revision binding. No content paths are followed. Required facts are standalone labelled lines of at most 500 characters, optionally prefixed by a bullet. An ID uses 1–80 ASCII letters, digits, underscores or hyphens. Missing facts can be recovered only from matching records. Repeated or conflicting labelled facts block the handoff. Only checked facts are returned.

Only the generated established-state section can supply a fact directly. Requests and topic pivots cannot establish decisions. Conflicting labelled facts in requests still block verification. Verification is limited to the manifest's required IDs. It cannot identify contradictions in arbitrary prose, authenticate an issuer, or detect an incomplete manifest. Scope must be established independently at the receiving workstation.

### Verify the issuer and recover a missing fact

The optional local profile `tokenpak.local.handoff.v1` adds `profile`, `issuer`, `recipient` and a timezone-aware `issued` timestamp to the trusted manifest. The issuer signs its exact UTF-8 bytes with Ed25519 and supplies a detached base64 signature. Keep signing keys outside TokenPak. On the receiver, provision a separate registry such as `{"issuers":{"builder":"<base64 raw public key>"},"revoked":[]}`. Remove a retired key from the registry or add a revoked Pak file digest to the list. Keep this policy independent of the received files.

```sh
tokenpak context verify --pak handoff.json --manifest trusted.json \
  --workspace repo --revision r42 --session s1 --recipient desk-b \
  --trust local-issuers.json --signature manifest.sig --fact-store local.sqlite
```

A receiver can limit an issuer to specific workspace and recipient pairs. In the local registry, replace the issuer's public key string with the object below. Use the raw public key encoded as base64. The receiver checks the complete pair and the signed lifetime from issue to expiry. An empty list grants nothing. Wildcards and unknown policy fields are rejected. The original string form grants that key all pairs, subject to the other manifest checks.

```json
{
  "key": "<base64 raw public key>",
  "grants": [{"workspace": "repo", "recipient": "desk-b"}],
  "max_lifetime_seconds": 3600
}
```

The optional Node interoperability test in `tests/tip/test_signed_manifest_profile.py` checks detached signatures in both directions, including non-ASCII text and line endings. It uses fresh test keys in local processes. This covers the signature envelope only.

Add `--receipt-only` to `verify` to return only status, trust mode, exact Pak and manifest digests, and counts of checked and recovered facts. All ordinary checks still run. The receipt omits fact text and labels. It is a local diagnostic and does not replace a signature, grant permission to share a Pak, or authorize a switch. Treat digests as potentially linkable metadata.

To compare two installations, run `python -m pytest -q tests/tip/test_portable_receipt.py` on each checkout. This replays the same public synthetic Node-generated vector against a historical time in the test only. It checks the exact receipt, changed bytes and expiry. The example is expired outside the test and its public key is for testing only. No private content or keys should travel between installations.

Always supply the trust, signature and recipient flags at a boundary requiring authentication. The unsigned mode assumes the operator independently pinned the manifest. To enable local recovery, the signed manifest may include `"references":{"DEC-5":"ctx://<digest>"}`. The receiver resolves just missing IDs from the explicitly named store, checks exact labels and compares each line with its independently declared digest. The store must already contain the snapshot with the same scope and recipient. This command does not transfer files or change the Pak's local-only privacy policy.

## Compare a warm resume with a handoff

```sh
tokenpak context advise assumptions.json
tokenpak context advise assumptions.json --pak handoff.json --manifest trusted.json \
  --workspace repo --revision r42 --session s1 --records facts.json
```

Example assumptions, in tokens and fractions, for four more requests follow.

```json
{"system":1000,"history":9000,"seed":1000,"turns":4,"resume_hit":1,"seed_hit":0,"later_hit":1,"read_weight":0.1,"preparation":100,"recovery":30}
```

Count the complete serialized seed and add recovered context separately. Include one-time extraction, summary creation, retrieval and retry costs in preparation, converted to fresh-input equivalents. The caller supplies all counts and relative weights. A read weight of zero ignores cached reads. One counts them as full inputs. The first two hit fractions cover each complete first prefix, including system text. Later hit rates and future appends are assumed equal for both paths.

Each prefix costs `tokens × (1 − hit × (1 − read_weight))`. The command compares both paths over the chosen horizon and reports the first favorable turn. The `first_hit_range` varies the first two hit fractions. The `cache_range` also varies the shared later hit rate from zero to one. The CLI suggests considering a handoff only if the worst case across that range is favorable and evidence passes. Recovered facts require a positive recovery count. Without evidence the result remains `continue`.

The `break_even_read_weight` is the read-to-fresh price ratio where both projections tie under the supplied hit fractions. The `projected_benefit_at_weight` field says which side favors a handoff. A null threshold means there is no unique crossing between zero and one. These are scenario estimates. Outputs, future retries, cache writes and fees that differ across paths must be accounted for separately.

## Forecast an ongoing task

Run `tokenpak context forecast counters.json` only when another model call is required. The following small example intentionally returns `insufficient_history`.

```json
{
  "current":{"session":"s2","role":"build","model":"example","effort":"high","start":3000,"calls":[4300,5200]},
  "history":[{"session":"s1","role":"build","model":"example","effort":"high","start":1000,"end":2000,"calls":[4100,5000,6000]}]
}
```

Times are Unix milliseconds. Each positive call count includes total input once, including cached input, plus output. Include corrections. Use a consistent task definition. Supply completed historical tasks only. Future, overlapping, same-session and other model or effort records are excluded. The command reads no session logs.

The experiment requires at least 20 prior tasks and 12 continuing peers at the same call number. During the first 15 calls, it selects up to 25 peers by cumulative and last-call usage plus a role mismatch penalty. The prefix estimate scales remaining usage by cumulative usage. Recent pace uses the geometric mean of that scale and the last three calls' scale. Reported percentiles describe projected task totals. The reserve uses the higher of the recent-pace P90 and the existing calibration engine's one-sided upper estimate on this cohort. It can overallocate. These experimental estimates set no hard limit.

Compare the point estimates with `historical_median`, which adds the median remaining tokens across all eligible continuing tasks to the current spend. The `reserve_to_median` ratio shows how much higher or lower the upper allowance is than that baseline. A large reserve can cover most outcomes even when point predictions are poor. Track the fraction within a tolerance such as 25% of actual usage, and measure errors on the remainder separately.

For a rollout decision, compare paired, independently graded accepted tasks. Include corrections, failed attempts, recovery, cache behavior, latency and operator time. Evaluate on later dates and separate customers before relying on a savings estimate.

## Screen a paired customer pilot

```sh
tokenpak context pilot --header > pairs.csv
tokenpak context pilot --csv pairs.csv
```

Use a blank destination for the header. Record two rows per pseudonymous team and task. Match cohort (`fixture`, `internal` or `external`), use case, model, effort, client, cache condition, comparator and randomized first arm. The two arm values are `control` and `candidate`. Use 0 or 1 for consent, source verification, acceptance, first pass and incident. External rows require consent. Avoid customer names, paths and content.

Count all input including reads, recovery and retries once in `input_inclusive`. Record the cached subset separately. Include all output. The retry field is a subset for diagnosis. Only setup tokens outside the receipts belong in `setup_extra_raw`. Charge failed tasks to the numerator and divide by accepted tasks. Use separate files for distinct comparisons. The exploratory screen checks paired correctness, order balance, at least three teams and 30 paired tasks, at least 10% raw savings and a positive lower resampling bound. With zero losses it takes at least 59 independent control successes to bound the loss risk below 5% at one-sided 95% confidence. Clustered tasks can require more. Even a passing screen requires independent review and cannot activate a route.

### Compare actual charges as well as tokens

```sh
tokenpak context pilot --header --billed > charges.csv
tokenpak context pilot --csv charges.csv --billed
```

The extended CSV adds `currency` and `charge_micros`. Use the same three-letter uppercase currency code throughout. Supply the actual measured total charge in millionths of a currency unit for each arm. For example, 125000 means 0.125 units. Include all attempts, cache reads and writes, preparation, output and recovery once. Use the ordinary header when you lack matched charges. Zero means a verified zero charge. The command cannot verify an invoice or allocate a subscription for you.

The optional `billing` object reports measured savings per accepted task and a separate resampling interval. The existing top-level savings field always counts raw tokens. Both include failed work in the numerator. The report also shows aggregate elapsed seconds per accepted task. Any missing denominator or zero control charge makes the corresponding savings rate undefined. Higher or uncertain billed cost holds the billed screen even when token counts fall. The ordinary screen provides no price evidence.
