# Verified context for local tasks

Use `tokenpak context` when you have a source file and a specific question, or when you want to compare session plans before making a change. This experimental command is available by name through `tokenpak context --help` outside the default beta menu. It never switches sessions, forwards data to a provider, enables a recipe, or modifies the input files. It takes UTF-8 regular files up to 2,000,000 bytes each.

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

## Verify a local TIP handoff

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
