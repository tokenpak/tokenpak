# Token-counting method reconciliation

Choose an estimator based on which text or bytes you have and how the result
will be used. A local estimate can guide prompt sizing. The provider's usage
record tells you what was actually billed.

## The three methods

| Method | What it measures | Typical error vs. real provider tokenization |
|---|---|---|
| `tiktoken` | Real BPE tokenization via the `tiktoken` library | Exact for the chosen encoding and text. Model vocabularies and request framing differ |
| chars ÷ 4 | `len(text) // 4` over a Python string | Rough approximation, especially sensitive to code and non-English text |
| bytes ÷ 4 | `len(text.encode("utf-8")) // 4` (or a raw byte length already on hand) | Same as chars/4 on ASCII. Multibyte characters contribute more bytes, which may still overestimate or underestimate token counts |

## Estimating a request locally

You can use the same Messages, Chat Completions or Responses JSON for all
three local endpoints. By default they estimate text without sending the prompt
to a provider. The `X-TokenPak-Token-Counter` response header identifies the
estimator, and `POST /v1/messages/count_tokens` adds
`X-TokenPak-Token-Count-Source: local-estimate` so callers never mistake a
local estimate for a provider count.

To forward `POST /v1/messages/count_tokens` to Anthropic's native counter
instead, set `TOKENPAK_NATIVE_COUNT_TOKENS=native` (always forward) or
`TOKENPAK_NATIVE_COUNT_TOKENS=auto` (forward when Anthropic credentials are
available, falling back to a labelled `local-estimate` only when none are
supplied), or send `X-TokenPak-Count-Mode: local | native | auto` per request.
Successful native counts (`POST /v1/messages/count_tokens` in native mode,
`POST /v1/responses/input_tokens`, and Google `:countTokens`) return
`X-TokenPak-Token-Count-Source: provider` without `X-TokenPak-Token-Counter`.

| POST path | Where to find the estimate |
| --- | --- |
| `/v1/messages/count_tokens` | `input_tokens` |
| `/v1/messages/forecast` | `input_tokens`, with cost and timing estimates |
| `/v1/messages/reroute` | `tokens.total_input`, split into system and tools, history and current turn |

For example, try `{"model":"gpt-4o","input":"Explain this function","max_output_tokens":64}`.
Use a new session to compare the totals. Reroute can add earlier context
inferred from a session's last receipt when the request contains only the
current turn. Explicit simulation overrides also affect its estimate.

- `cl100k_base` means the optional tiktoken vocabulary loaded. Text that
  looks like a special token in a code sample counts as ordinary text.
- `chars/4` means each nonempty text component contributes its character
  count divided by four, rounded down with a minimum of one. This can
  underestimate multilingual text, code and dense JSON substantially.

The estimate includes system and message text, tool names and descriptions,
JSON schemas and arguments, nested tool results and text document sources.
A search result counts its source and title with its text. Citation
settings and `cited_text` do not count, because the provider does not bill
them as input.
System, developer and instruction text stay in the fixed portion of the
reroute estimate. Only the most recent message counts as the current turn.
The forecast honors `max_tokens`, `max_output_tokens` and `max_completion_tokens`.
It leaves out binary media, opaque signatures and provider message framing.
Other block types, such as server tool results and types added later, count
their `text` or `content` field as text, as earlier releases did. This
includes the encrypted content of web search results.
Use the provider's final usage for billing.

`GET /cache-stats` includes `token_cache_hits` and `token_cache_misses`.
These count reuse of local text counts across requests in this process.
A hit saves local work. It says nothing about a provider's cached input or
the cost of a request.

## Where `tiktoken` is load-bearing

`tiktoken` is used where an accurate count materially changes what gets sent
or kept, and the dependency cost is acceptable:

- **`tokenpak/telemetry/tokens.py`** — the shared `count_tokens()` /
  `truncate_to_tokens()` utility used across the transcript parser, vault
  index, SQLite backend, and MCP tools. Exposes `tokenizer_name()` so callers
  can disclose the active estimator.
- **`tokenpak/telemetry/budgeter.py`** — `Budgeter.allocate()` enforces a hard
  token budget across prompt-assembly buckets (state/recent/evidence/tools),
  trimming components that don't fit. An inaccurate count here would either
  overflow the real provider budget or trim more than necessary.
- **`tokenpak/compression/context_composer.py`**, **`span_extractor.py`**,
  **`pack.py`** — the compression pipeline's budget-fitting logic (which
  chunks/spans/blocks survive into the final packed prompt) is built on
  `tiktoken` counts, since these decisions directly shape the text sent
  onward to the provider.
- **`tokenpak/proxy/token_cache.py`** — a bounded cache of numeric estimates
  for local message counts and forecasts. It retains no prompt text.
- **`tokenpak/proxy/intelligence/server.py`** — backs the `/v1/compress` and
  `/v1/budget` endpoints' trim-to-budget loop.
- **`tokenpak/compression/evidence_pack.py`** — reporting/stats only (total
  tokens across evidence items).

Every one of the above falls back to chars ÷ 4 when `tiktoken` is not
installed (it's an optional dependency) — see next section.

## Where chars ÷ 4 is load-bearing

This is the dominant method by call-site count. Two flavors exist:

1. **The `tiktoken`-unavailable fallback** for every module listed above —
   same function, same call site, `except ImportError` branch.
2. **Standalone estimators**, used where a full tokenizer dependency isn't
   worth it for the decision being made: CLI command reports
   (`tokenpak/cli/commands/compress_cmd.py`, `optimize_prompt.py`, `pak.py`),
   SDK/integration adapters (`tokenpak/sdk/*`), vault retrieval/injection
   sizing (`tokenpak/vault/*`), most compression-engine estimators
   (`tokenpak/compression/*`), provider request-token approximations
   (`tokenpak/proxy/providers/{anthropic,openai,google}.py`), and TokenPakGuard's pre-flight cost projection (`tokenpak/proxy/spend_guard/estimator.py`,
   which defines the module's own `_CHARS_PER_TOKEN = 4` constant).

Two call sites are worth calling out because they gate something other than
a report:

- **`tokenpak/companion/hooks/pre_send.py`** — the pre-send hook's prompt-text
  branch deliberately avoids `tiktoken` to stay well under its latency
  budget; the resulting estimate feeds the pre-send allow/block decision. The
  conversation before the prompt has the provider's own token counts.
- **`tokenpak/proxy/app_endpoints.py`**'s `/tokens/estimate` handler labels
  its fallback response `estimator: "chars-per-4-heuristic"` with an explicit
  user-facing note that the count is approximate — the disclosure pattern
  other estimators should follow when they surface a number externally.
- **`tokenpak/proxy/server.py`**'s `_estimate_tokens_from_body()` and
  **`tokenpak/proxy/server_async.py`**'s `_estimate_tokens()` — their primary
  parsed-JSON paths use chars ÷ 4. The synchronous estimator counts strings
  in recognized `messages`, `input`, or `contents` structures; the asynchronous
  estimator counts `messages` or `input` plus `system`. They use raw bytes ÷ 4
  only when JSON parsing or recognized-structure traversal fails.

There is no single shared constant for chars ÷ 4 across the codebase; each
module defines its own `4` (or a locally named `_CHARS_PER_TOKEN`). That is a
known inconsistency, not a defect this note is fixing — see "Out of scope"
below.

## Where bytes ÷ 4 is load-bearing

Rarer, and used specifically where a byte length is already on hand (a raw
request body, a file's on-disk size) and re-decoding to a string first would
be wasted work, or where multibyte correctness matters more than raw speed:

- **`tokenpak/telemetry/tokens.py`**'s exported `estimate_tokens()` — a
  public-API convenience function distinct from `count_tokens()`; counts
  UTF-8-encoded byte length rather than character count so multibyte text is
  handled correctly.
- **`tokenpak/companion/hooks/usage.py`** and
  **`tokenpak/companion/codex/usage.py`** — `os.path.getsize(...) // 4` of the
  session file, only before the session has a first answer with token counts.
- **`tokenpak/proxy/server.py`**'s `_estimate_tokens_from_body()` and
  **`tokenpak/proxy/server_async.py`**'s `_estimate_tokens()` — bytes ÷ 4 is
  their fallback when JSON parsing or recognized-structure traversal fails;
  their primary parsed-string paths are listed in the chars ÷ 4 section above.
- **`tokenpak/proxy/capsule_integration.py`** — the outer fallback when the
  request body doesn't parse as JSON (the primary path there is a chars ÷ 4
  walk of the parsed JSON, promoted to bytes ÷ 4 only on parse failure).
- **`tokenpak/proxy/cache_invalidation_alerts.py`** — estimates tokens lost
  to a cache-prefix invalidation, feeding a lost-savings dollar figure shown
  to the user.
- **`tokenpak/cli/cli_diagnose.py`** — runs the ratio in reverse (tokens × 4
  → estimated bytes) purely to size a diagnostic cache-memory display; not a
  token count at all, included here for completeness since it uses the same
  4:1 constant.

## Out of scope for this note

- Consolidating the ~2 dozen independent chars ÷ 4 implementations behind one
  shared constant/helper. That's a real cleanup opportunity but a separate,
  larger change — this note only maps what exists today.
- Changing which method any call site uses. Every call site above keeps its
  existing method unchanged.
