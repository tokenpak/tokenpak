# TokenPakGuard — User Guide

The **TokenPakGuard** is TokenPak's proxy-side circuit breaker. It blocks risky requests *before* they reach the upstream LLM provider — preventing runaway tool loops, accidental large prompts, and the death-by-1000-cuts pattern that killed two real-world sessions in early May 2026 ($101 and $99 in 88 minutes each, on what looked like normal coding traffic).

This is the canonical pre-send budget defense. Pair it with **[Session Reroute](reroute.md)** (`tokenpak reroute`) to automatically detect when continuing a bloated or off-topic session costs more than cold-starting fresh with a compact Handoff Pak.

> **Status:** Available since TokenPak v1.5.1.

---

## How it works (in 30 seconds)

When a client sends a request to the TokenPak proxy:

1. The proxy reads the request body.
2. Before forwarding upstream, the **estimator** projects total tokens and cost (using `tokenpak.models.get_rates(model)` as the single source of truth for pricing).
3. The **policy engine** checks projected input tokens against the model's context window. It also checks any applicable spend and rolling caps.
4. If the request is in the block band, the proxy returns an HTTP **402 Payment Required** with a structured JSON body. **Zero outbound bytes hit the provider.**
5. You release the held request by replying `yes` (or `no` to cancel), or by re-sending the request with a leading `[TPK: allow=once max=$X]` directive.
6. At the hard-stop threshold, the request **cannot** be released or bypassed.

These steps are for model requests (messages, chat completions, completions, responses and
`generateContent`) and for other `POST` requests below `messages`, such as a new Anthropic batch.
TokenPakGuard does not check other requests, for example embeddings, token counts, cached contents,
images, files, the cancel of a batch, OpenAI and Google batches, and other addresses that TokenPak
does not know. What TokenPak sends of them goes out without a hold and without a row in
`monitor.db`, and no limit counts it, also when the provider charges for it. The
[secret scan](guides/enterprise/security-architecture.md#content-of-requests) still reads the text
that goes out.

---

## Defaults

```yaml
# config.yaml in your TokenPak home
tokenpak_guard:  # legacy alias: spend_guard:
 enabled: true # global on/off
 default_basis: context_window_percent
 default_context_window_percent: 90 # hold at or above this point
 hard_stop_context_window_percent: 100 # terminal block at or above this point
 warn_tokens: 100000 # advisory only: the request is sent, and the dashboard shows why
 warn_cost_usd: 2.0
 block_tokens: 500000 # hold when the context window is unavailable (see "Fixed token limits")
 hard_block_tokens: 1000000 # hard stop when the context window is unavailable
 block_cost_usd: 0.0 # opt-in per-request hold
 hard_block_cost_usd: 0.0 # opt-in per-request hard stop
 session_block_cost_usd: 0.0 # opt-in session cap
 session_window_seconds: 3600 # 1h sliding window
 pending_ttl_seconds: 600 # held requests expire after 10 min
```

Every key is overrideable via `TOKENPAK_GUARD_*` (legacy alias: `TOKENPAK_SPEND_GUARD_*`) environment variables (e.g. `TOKENPAK_GUARD_BLOCK_COST_USD=5.0`).

To disable entirely: `TOKENPAK_GUARD_ENABLED=0` or `tokenpak_guard.enabled: false`. The guard then holds and
refuses nothing. Its [directives](#programmatic-tpk--directive) have no effect, but TokenPak still removes them.

The per-request and session dollar limits shown above are disabled at `0.0`.
Set a positive limit to opt in. Rolling caps are configured separately and
continue to apply to approved requests.

### Provider counts and estimates

TokenPakGuard makes no request to a provider to count tokens. When Anthropic,
OpenAI or Google itself gave an input count with a complete, successful answer,
the guard uses that count again for later requests with the same session ID and
model that continue the conversation, as long as it still holds the count and the
request still names the stored content that the count includes (such as
`cachedContent`). The counted part then has the provider's number, and only the
new part is an estimate. If a request has another history, for example after a
compaction or from a new subagent, the guard estimates all of it, and the earlier
count can only raise that estimate. An OpenAI request with
`previous_response_id` or `conversation` continues a history that OpenAI stores:
the guard adds an estimate of the new input to the latest count that it holds for
the session and model, also if that count came from another conversation.

An answer through a gateway or a custom provider sets no count, but a count from
an earlier direct answer in the same session still applies there. The guard only
estimates when it has no count that applies: for example for the first request of
a session or of a model in it, without a session ID, for each request of an
Anthropic batch, and after a restart of the proxy. The text of a request never
counts for less than the guard's own estimate. Tokens of a file or an image that
the guard cannot work out from the request are a separate allowance until the
provider has counted them.

[Observed usage anchors](spend-guard-estimates.md#observed-usage-anchors) has the details.

### Context-window thresholds

When the selected model has a known context window, TokenPakGuard compares the
**projected input token count** with the configured percentages of that window,
rounded down to whole tokens. At **90%** by default, the proxy holds the request
for approval. At **100%**, the hard stop takes precedence and no reply or
directive can release the request.

| Model context window | Hold at 90% | Hard stop at 100% |
|---|---|---|
| 128,000 | 115,200 | 128,000 |
| 200,000 | 180,000 | 200,000 |
| 500,000 | 450,000 | 500,000 |
| 922,000 | 829,800 | 922,000 |
| 1,000,000 | 900,000 | 1,000,000 |
| 2,000,000 | 1,800,000 | 2,000,000 |

The audit field `threshold_hit` identifies the context check with
`default_context_window_percent>=90` or `hard_stop_context_window_percent>=100`
and includes the window size and projected input count.

Of the GPT-5 and later models, only the GPT-6 and GPT-5.6 models with a published maximum
input of 922,000 tokens have a window in TokenPak. It counts for the exact name and its dated
versions. A new name that only starts like a known one has none. All other GPT-5 models use the
[fixed token limits](#fixed-token-limits):

- `gpt-5.5`, `gpt-5.4` and others: their pages state only a total of input and output.
- `gpt-5.6-cyber`, `gpt-5.4-mini`, `gpt-5.4-nano`, `gpt-5.3-codex`, `gpt-5.2-codex`, `gpt-5`,
 `gpt-5-mini` and `gpt-5-nano`: their maximum input is 272,000 tokens, but encrypted reasoning is
 counted too high. With this window, TokenPakGuard would hold long sessions too early.

### Encrypted reasoning

Codex sends the encrypted reasoning of earlier turns back to OpenAI. Its size in
tokens is not visible, so TokenPakGuard takes one token for each 4 characters. That is
most often too high. This part of the estimate can hold a request, and you can
answer `yes`, but it never causes a hard stop by tokens, with a window or with fixed limits.
Limits in dollars, rolling caps and the session cap count it.

It is the `encrypted_content` of each item with `"type": "reasoning"` in the `input` list of a
Responses request to an OpenAI model (a name that starts with `gpt-`, `chatgpt-`, `codex-`, or `o` and
a number). Other encrypted items, such as `"type": "compaction"`, count as normal input, also for
a hard stop. The rule is the same for older OpenAI models with a window, such as `o3` and `gpt-4o`:
encrypted reasoning alone can hold a request at their window, but does not refuse it.

The answer to a held request shows the number in
`input_breakdown.encrypted_reasoning_tokens`. Its message says so when the request would stay
below the limit that holds it without this part. A long session with much reasoning can be held before its real
size needs it, and then for each request. For a model with a window, `[TPK: allow=session]` in front of
a message approves the window hold for the session. The hard stop and all other limits still apply.

### Fixed token limits

When the model's context window is unavailable, the proxy uses the **sum of
projected input and output tokens**. By default it holds at 500,000 tokens
(`block_tokens_fallback>=500000`) and hard-stops at 1,000,000
(`hard_block_tokens>=1000000`). The hard stop takes precedence.

A model on fixed limits can have a smaller maximum input than these limits. For example,
`gpt-5.3-codex` accepts 272,000 tokens. The provider can then refuse a request before the default
limits hold it. Set a lower `block_tokens` if you want a hold before that point.

For the GPT-6 and GPT-5.6 models **with** a window, a fixed limit that you set
yourself, in the config file or the environment, applies in addition to the
window. It can only make the limits stricter, because the window still counts.
It counts input plus output. Each limit counts on its own: if you set only `block_tokens`, the built-in hard stop of 1,000,000 does
not apply, and if you set only `hard_block_tokens`, the built-in hold does not. A
value counts as set also when it is equal to the default. A `hard_block_tokens`
counts as you wrote it for these models, also below 500,000 or below your `block_tokens`; 0
switches this hard stop off. It refuses a request only if the
input without encrypted reasoning and the allowance, plus the output, reaches it; else the request is held.
For a model without a window, a `hard_block_tokens` of 0 gets the value of `block_tokens`. Any other
hard stop that you wrote, in tokens or in dollars, counts as written, also when it is below the hold.
Requests between the two are then refused, not held. `tokenpak config validate`, `tokenpak config set <name> <value>`
and `tokenpak doctor` say so.
A `block_tokens` of 0 holds each request that it applies to.

A limit is a number of 0 or more, and a whole number for tokens and seconds. Any other value, such as
`"600,000"`, `false`, `0.5` tokens or `.inf`, never replaces a valid one. Until you
repair it, the strictest valid value counts from the earlier sections, the config file, an older
config file and, with durable reservations, the start of the proxy: the lowest limit that is not
off, or the longest window, but not less than the built-in 3,600 seconds. A `block_tokens` of 0
counts as the lowest one. A `hard_block_tokens` of 0 never switches a damaged hard stop off: it
counts as the built-in 1,000,000 there, also when the hold is higher.

If a token or dollar limit of a request or a session, or `session_window_seconds`, has text that is
no number, such as `"600,000"` or `"$5"`, and no other valid value, `tokenpak start` names the
setting and does not start the proxy. A limit of `.inf` tokens stops the start too. In the earlier
section `tip_spend_guard` such text does not stop the start: the built-in limit counts.

An environment variable of such a setting stops the start when its value cannot be read as a number,
for tokens and seconds as a whole number: `600,000`, `false`, `0.5` or `1e6` tokens. This is so also
with a valid value in the file. A variable that can be read but is no limit, such as `-1`, leaves the
value that counts without it, but a window of less than 3,600 seconds becomes 3,600.

If the proxy runs and `block_tokens` or `hard_block_tokens` has no valid value anywhere, the
built-in 500,000 and 1,000,000 also count for the GPT-6 and GPT-5.6 models, for each of the two
that you did not set. A dollar limit without a valid value is off, as when it is not set. The log
names a limit that is ignored, and `tokenpak config validate` finds it.

For all other models with a known window, such as Claude and Gemini, the fixed
limits do not apply, also when you set them.
So `TOKENPAK_GUARD_BLOCK_TOKENS`, and its earlier name `TOKENPAK_SPEND_GUARD_BLOCK_TOKENS`, holds nothing
for a Claude model with a known window. To hold earlier there, lower `TOKENPAK_GUARD_CONTEXT_WINDOW_PERCENT`.

`tokenpak doctor`, the dashboard (TokenPakGuard tab) and `model_limits` in
`GET /v1/guard/summary` show which rules apply to the models that you used last:
`window_percent`, `user_fixed_limit` (yours) or `default_fixed_limit`. A secret in the name of a
model is hidden. The dashboard and the summary use the settings that decide a request at that
time: with `reservations_enabled`, the current config file, else the settings from the start of
the proxy. `tokenpak doctor` asks the running proxy for the rules. If it gets no answer, or
if the proxy is an older version without `model_limits`, it uses the config file and its own environment.
If the running proxy says that the guard is off, doctor says so and shows no rules. `model_limits` is
`null` if the request ledger cannot be read, or if the settings do not work and the proxy refuses requests.

The legacy `derive_block_threshold()` helper still exposes the 0.80 ratio
through `DEFAULT_BLOCK_RATIO` for custom integrations. The proxy uses the
context percentages above for known windows and the configured fixed token
bands when the window is unavailable.

### Rolling caps

Rolling caps add up the spending of the last hour, for each agent and for all agents together.
These are the built-in values:

```yaml
tokenpak_guard:
 rolling_caps:
  per_agent:
   max_cost_usd: 20.0 # 0 switches a cap off
   max_tokens_total: 5000000 # input and output, without cache reads
  per_fleet: # all agents together
   max_cost_usd: 60.0
   max_tokens_total: 15000000
```

The caps for each agent need the header `X-TokenPak-Agent` with the name of the agent on its
requests. A request counts for the agent that it names, with or without a session ID, and also
after a restart of the proxy.

A request without this header counts for all agents together. It also counts for the agent that
used the same session last, within the last hour. If another agent takes over the session, these
requests move to that agent, and the requests that name an agent stay with theirs. A restart of the
proxy ends this until an agent sends a request in that session again. Only a `per_fleet` cap that you write into your settings yourself
refuses a request without the header. With durable reservations (`reservations_enabled`, off by
default), the built-in `per_fleet` caps refuse it too.

While a request with the header runs, its estimate counts for up to 600 seconds. Then its recorded
usage counts. For a moment while the usage is written, both can count. The same is true for a
request without the header if you wrote a `per_fleet` cap. Without such a cap, only its recorded
usage counts. With durable reservations, the estimate counts for `reservation_ttl_seconds` instead.

No reply releases a request that a rolling cap refuses. To let each agent spend 40 dollars:

```bash
tokenpak config set tokenpak_guard.rolling_caps.per_agent.max_cost_usd 40
tokenpak restart
```

The variables `TOKENPAK_GUARD_ROLLING_PER_AGENT_COST_USD` and
`TOKENPAK_GUARD_ROLLING_PER_AGENT_TOKENS` count before the file.

---

## What you'll see when the guard fires

### Block (recoverable)

```json
{
 "error": {
 "type": "tokenpak_spend_guard_blocked",
 "message": "TokenPakGuard blocked this request before provider send.\n184,000 estimated input + 4,000 estimated output = 188,000 projected total tokens.\nThe built-in limit of 90% of the context window (180,000 input tokens) requires approval.\nNothing was sent.\nLast measured input: 171,500 tokens. Uncertain part of the input: none.\nReply 'yes' to send it once.\nReply 'no' to cancel it.\nReply '[TPK: allow=once]' to send it once.\nWhile the hold is open, words after the directive are not sent.",
 "reason": "projected_exceeds_context_window_percent",
 "threshold_hit": "default_context_window_percent>=90 max_context=200000 projected_input=184000",
 "projected_input_tokens": 184000,
 "projected_output_tokens": 4000,
 "projected_cost_usd": 0.62,
 "model": "claude-opus-4-7",
 "pending_id": "tpg_a1b2c3d4...",
 "expires_at": 1715126400.0,
 "approval_prompt": "Proceed? Yes / No",
 "retryable": true,
 "recovery_status": "user_action_required",
 "explanation": {
 "state": "approval_required",
 "sent": "no",
 "last_measured_input_tokens": 171500,
 "estimated_input_tokens": 184000,
 "uncertain_input_tokens": 0,
 "output_allowance_tokens": 4000,
 "projected_total_tokens": 188000,
 "limit": {
 "kind": "context_window_percent",
 "counts": "input_tokens",
 "source": "built_in",
 "value": 180000,
 "compared": 184000,
 "setting": "default_context_window_percent",
 "scope": "request",
 "leaves_out": null,
 "already_used": null,
 "percent": 90,
 "window_tokens": 200000,
 "window_seconds": null,
 "reserved_input_tokens": null,
 "reserved_output_tokens": null
 }
 }
 }
}
```

HTTP status: **402 Payment Required**. Your client must surface the prompt to the operator (or pre-declare via `[TPK: ...]` if running headless; the proxy accepts both `[TPK: ...]` and the earlier prefix `TIP:`, which messages before 1.40 show) and **must not auto-retry** the same request body. The proxy enforces anti-loop dedup on the request hash for 30 seconds.

### Why, and whether something was sent

Each refusal of the guard has the field `explanation` for programs, and its `message` says the same
in short lines. An answer to `[TPK: estimate=on]` has both too, in `spend_guard`; a streamed answer
has only the text.

| Field | Meaning |
|---|---|
| `state` | `warning`, `approval_required`, `hard_stop` (no approval releases the request, or none with the limit of your directive when `limit.source` is `directive`), `blocked` (nobody can answer here, or a check was not possible) or `estimate` |
| `sent` | `no`, `yes` or `unknown`: whether the provider got the request |
| `last_measured_input_tokens` | what the provider counted for the matching earlier request of this session |
| `estimated_input_tokens` | the estimate for the next input, with its uncertain part |
| `uncertain_input_tokens` | the part of that estimate whose size the request does not show: files, images and encrypted reasoning |
| `output_allowance_tokens` | the output in the estimate: the output limit in the request, or 4,096 tokens for each answer without one |
| `projected_total_tokens` | estimated input plus estimated output |
| `limit` | the limit that applied: its `value`, what it `counts`, the number that reached it (`compared`), its `setting` and its `source`: `user_setting`, `built_in`, `directive` or `unknown`. Only when TokenPak cannot read the `max` of a directive, `unreadable` has what you wrote, without secrets |

`null` means that the number is not known. The text then says "unknown". A 0 is a real 0. A hard stop
leaves out the uncertain part. Then `limit.leaves_out` says so, and the text has the number that was
compared. For a batch, `limit.scope` is `largest_request_of_batch` when the limit counts for each
request in it. `limit.source` is `user_setting` for each value that you set, also when it equals the
built-in one.

Examples of the lines about the limit:

```text
499,274 estimated input + 4,096 estimated output = 503,370 projected total tokens.
Your 500,000-token limit (block_tokens) requires approval.
Nothing was sent.
```

```text
Your $5.00 limit for one session (session_block_cost_usd) stops this request.
$4.20 already counted + $1.10 for this request = $5.30.
Nothing was sent.
```

```text
Your 9,000,000-token limit for all agents in 3,600 seconds (rolling_caps.per_fleet.max_tokens_total) stops this request.
8,600,000 already counted + 503,370 projected total = 9,103,370 tokens for this limit.
Nothing was sent.
```

With durable reservations (`reservations_enabled`), a limit like the last one compares what TokenPak
reserves before the send. That can be more than the estimate, and the text then says how much and
why: up to 32,000 tokens for the output of a request without an output limit, all of the input for
a limit on cached input, and with `accounting_basis: provider_tokens` the full context window of the
model for the input. `limit.reserved_input_tokens` and `limit.reserved_output_tokens` have these
numbers. The text offers only what can release such a request. When the reservation alone is above
the limit and does not depend on the request, that is only a higher limit.

A request that you repeat within 30 seconds after you cancelled it is refused without a question,
because a `yes` could not send it. The text says what works: wait 30 seconds, or put the `[TPK: allow=once ...]`
that it names in front of the request.

### Warning

A request that reaches only `warn_tokens` or `warn_cost_usd` is sent. The answer of the provider then
has the header `X-TokenPak-Guard-Notice` with the same record as JSON, also when the provider answers
with an error. Without an answer of the provider there is no such header.

The dashboard and the `recent_events` of `GET /v1/guard/summary` show the record (`explanation`) and
its text (`text`) for each warning, for each refusal by a limit, and for each later answer about a
held request (a repeat, an unclear reply, an approval that is refused, an expired hold), as the answer to the
client has them.
Other rows, such as a cancellation, have only their `reason`. The row of a warning is written
before the request is sent. So there `sent` is `unknown`, unless durable reservations
(`reservations_enabled`) recorded the send of exactly this request. The `X-Request-ID` of a client is
not used for that, and the row of a warning does not have it. Each audit row has the session ID, and
the directive of the request, if there is one, with its `reason` text after the removal of secrets.
The summary does not show the directive.

### Guard state unavailable (operator repair)

If TokenPakGuard cannot read or maintain its local guard state, it still blocks
before provider send, but no held request exists to release. A request that was held before
stays held, and a limit in the refused message possibly does not count for it: send the limit
again before you approve. The response keeps
`error.type=tokenpak_spend_guard_blocked` for client compatibility and carries
`reason=spend_guard_state_unavailable`, `pending_id=null`,
`approval_prompt=null`, `approval_prompt_available=false`, and
`recovery_status=operator_action_required`.

Do not show a Yes/No approval UI for this state and do not auto-proceed through
Continuum or another Pro automation path. Repair the local guard state, run
`tokenpak doctor`, and restart the TokenPak proxy before retrying.

### Limit that cannot be measured

If a limit that you set cannot be checked, the request is not sent, no approval
is used, and the response carries `reason=limit_unmeasurable`. This includes
spend that could not be recorded: a session cap or a rolling cap that you set
then refuses the next request until the proxy has written every such row. A
stream that the provider breaks off records no cost, so a cap does not count it. The rolling caps
answer with `cap_dimension=rolling_cap_unmeasurable`. When the guard cannot start, a message
with `estimate` or `cancel` is not sent either. In most cases the usage
database (`monitor.db`) is the cause; the message and the proxy log name it:

| Cause | What to do |
|---|---|
| Another program keeps the file locked | Close that program and send the request again. |
| The proxy may not read or write the file | Correct the permissions of the file and its folder and send the request again. |
| The folder of the file is missing, or the disk is full | Make the folder or free some space, and send the request again. |
| The file is damaged, or it has lost a table or column | Stop the proxy, move the file away, start the proxy again. |

Each refused request makes the proxy try again to write the rows that it could
not record, or it opens the file again within a few seconds. Rows that are not
written yet are gone after a restart, so repair the cause and send a request
before you restart the proxy.

The table of an older version, without the newer columns, is updated by the next
write or by a restart of the proxy.

A file that you move away no longer counts: the caps then use the next older
usage database, for example `~/.tokenpak/monitor.db`, or a new file. Without a
limit of your own the proxy does the same at its start when it cannot read a
file. With one, it refuses until you repair or move that file. `tokenpak doctor` does not repair the file.

### Hard-block (terminal)

HTTP status: **402 Payment Required** with
`error.type=tokenpak_spend_guard_hard_blocked`, `retryable: false`, and
`recovery_status: terminally_blocked`. At 200,000 projected input tokens in
the same 200,000-token window, the reason is
`projected_exceeds_context_window_hard_stop` and `threshold_hit` starts with
`hard_stop_context_window_percent>=100`. Even `[TPK: bypass=on]` cannot
release this request.

---

## Releasing a held request

See [media estimates and context approvals](spend-guard-estimates.md) for image
and PDF counting, observed usage anchors, late replies, and persistent context
approvals. A bare `yes` answers the spending question for one unexpired held request.
If [Session Reroute](reroute.md#approving-a-held-request-in-enforce-mode) also
pauses that request, reply `[TPK: allow=once reroute=skip] continue` to proceed
once or `no` to cancel. Mandatory limits still apply.

### Continue in a new session

If the held request is too large to be worth its price, move its task instead of sending it. `tokenpak reroute transfer`
lists the open holds, shows a preview and prints the command that confirms it. The confirm closes the hold and prints
a short handoff for a new session. No approval moves with it, and the recorded cost stays with the old session.
See [Move a held request into a new session](reroute.md#move-a-held-request-into-a-new-session).

With `reroute.handoff_mode` set, the `402` itself offers this. Its text names the same three choices as the
field `actions`, for clients that show only `error.message`:

```json
"actions": [
  {"id": "continue_once", "label": "Send this request once", "reply": "yes"},
  {"id": "cancel", "label": "Cancel this request", "reply": "no"},
  {"id": "reroute", "label": "Continue in a new session",
   "preview_command": "tokenpak reroute transfer --hold-id tpg_... --destination new-session --db ... --transfer-dir ...",
   "command": "tokenpak reroute transfer --hold-id tpg_... --destination new-session --confirmation-digest ... --db ... --transfer-dir ... --confirm"}
],
"handoff": {"configured": "confirm", "effective": "confirm", "source": "reroute.handoff_mode",
            "reason": "set in reroute.handoff_mode", "auto_available": false, "recommended": true,
            "has_task": true, "messages": 42, "characters": 2310, "savings_usd": 0.41}
```

`command` is there only with `confirm`, a recommendation and a task. The `reply` of `continue_once` is the one that
the text offers: after an estimate it is `[TPK: allow=once]`, and above a `max` of your directive it has a `max` that
is enough. A reply that you used before in the session has another text, see [Each reply counts once](#each-reply-counts-once). When only a new request can get another limit, there is no `continue_once`. A pause of Session Reroute
(`mode: enforce`), hard stops of a setting, caps and blocks of a subagent have no `actions`. See [Handoff preference](reroute.md#handoff-preference).

#### Implementation notes

- **Mark of a new setup.** A new configuration file has `handoff_mode: confirm` written in it. That value is the
  mark. `sdk_policy_version` is not used for it, because files of earlier versions can have it too.
- **No value.** Without a value the answer does not change, not even by the offer that `advise` makes. So an upgrade
  changes nothing until you write a preference.
- **One confirmation.** It is a command in a terminal, not a button, because no client has such a button today.

### Interactive (Yes / No)

After receiving a block response, send a request whose last user-message content is **exactly** one of:

- **Yes:** `yes`, `y`, `ok`, `okay`, `proceed`, `continue`, `approve`, `sure`, `go`, `go ahead`, `do it`, `run it`, `ship it`, `confirm`, `yep`, `yeah`, `let's go`, …
- **No:** `no`, `n`, `nope`, `stop`, `cancel`, `abort`, `deny`, `don't`, `nevermind`, `skip`, …

Match is **strict whole-string** (case-insensitive, trims trailing punctuation). `"I'll go ahead and write..."` is **AMBIGUOUS** — it will not auto-approve. Ambiguous replies trigger a re-prompt; the held request stays.

Once the checks pass, the proxy sends the **held** request, not your answer. The held request is your request as the
proxy prepared it for the provider, with the same changes as each other request. For example, with an older
configuration the proxy can sort the tools. After your approval, the proxy changes nothing more in it.

While a request is held, you can also send `[TPK: max=$5]` alone, without other words. Then each approval
sends the held request only within that limit. Of several limits the lowest counts. If the request is above
it, nothing is sent and the request stays held. For a higher limit, reply `no` and send the request again.
After `[TPK: estimate]` alone, a `yes` sends nothing. Reply `[TPK: allow=once]` to send the held request.
TokenPak stores such a limit or estimate before it answers. If it cannot, the answer is the one of an
[unavailable guard state](#guard-state-unavailable-operator-repair). Then send the limit again.
A limit or an estimate can also arrive while TokenPak processes your approval. Then nothing is sent, the request
stays held, and the answer names what works now.

A request above the `max` in its own directive is held too, and it is not sent with that limit. The answer
names an approval with a `max` that is enough, for example `[TPK: allow=once max=$6]`. A plain `yes` is an
approval without a limit, so it sends that request once.

#### Each reply counts once

A repeated request must not approve something new, so each reply releases one held request. Most clients send the
conversation with each message, so the next `yes` is a new reply. A client that sends only your newest text sends
the same request for each `yes`. The answer then does not offer a `yes` that you used for another question, or the
same `[TPK: allow=once]`. It offers an approval with a part of the hold ID, for example
`[TPK: allow=once reason=1a2b3c4d]`. Copy it as it is. You can also write a `reason` of your own that you did not
use before. Behind the same question a `yes` counts again. For this, TokenPak compares what you typed, and not
fields of the request such as `max_tokens`.

### Programmatic (`[TPK: ...]` directive)

Prefix any provider-bound prompt with `[TPK: ...]` at the very front of the first user-text segment (after optional whitespace). The directive is parsed, applied, and **stripped** before forwarding.

TokenPak removes each directive at the front of a text in your newest message, also a second one, one that
counts for nothing, and one in a request that is not held. A text that was only a directive goes away with it.
If nothing is left of a message behind a tool result, the message in front of it counts as the newest.
The rest of the request keeps its bytes, also on a route that TokenPak does not change otherwise. TokenPak does
not change the other earlier messages. So when your client sends the conversation again, the model can see a directive
of an earlier message there. Do not write a secret in a `reason`.
A directive ends at its first `]`, also between quotes. What you write behind it, such as the rest of a `reason`
or a `max`, is part of your question. So write no `]` in a `reason`.
TokenPak reads and removes directives only in a request in UTF-8 without a byte order mark, as coding clients
send it. In another encoding, a directive has no effect and goes out with the request.

A message with only a directive, when no request is held, sends nothing. TokenPak answers it itself and asks
for your question. `cancel` and `estimate` have answers of their own, and a hard limit answers first. If your
client sends a file or the result of a tool with it, those go out without the directive. When a question needs
a directive, write both in one message, with the directive in front.

Claude Code puts words of its own around what you type at a refused tool call, or while it works. An approval
does not count there, and its directive does not go out either.

```text
[TPK: allow=once max=$15 reason="planned deep refactor"]
<your actual prompt>
```

| Directive | Values | Effect |
|---|---|---|
| `allow` | `once` / `15m` / `session` | `once` releases a held request across context-percent, fallback token and dollar soft bands; persistent grants cover context-percent only. Hard stops, session and rolling caps still apply. |
| `bypass` | `on` (default if bare) / `off` | Skip the context-percent approval prompt; all caps still apply. |
| `max` | `$N` (cost USD) / `Nk_tokens` / `Nm_tokens` | Additional approval ceiling; it cannot raise a configured cap. Of more in one directive, the lowest in each unit counts. |
| `estimate` | `on` (default if bare) | Return RiskEstimate JSON, no provider call. |
| `cancel` | `on` (default if bare) | Discard any pending request of this agent thread, and end the persistent grants of the session. |
| `reroute` | `skip` | Continue the current session when Session Reroute (`enforce` mode) recommends starting fresh. In a sub-agent it does not skip that pause. |
| `reason` | `"text"` | Annotation written to the audit log. |

Mid-sentence `[TPK: ...]` is **not** a directive — it's content the model sees verbatim. Only the leading position is parsed.

Claude Code puts words of its own around what you type when you refuse a tool call, and around a
message that you send while it works. There `max`, `estimate`, `cancel` and a plain `no` at the
start of your words count, in each of these messages. When you send an `estimate` and a `cancel` and
then more text, nothing is sent and the hold ends. A `max` there approves nothing. It only lowers
what you approve in your other messages. An approval (`allow`, `bypass`, `yes`) and `reroute=skip`
do not count: send them as a message of their own.

An approval with a `max` that TokenPak cannot read, such as `max=5$` or `max=100k`, sends nothing, also when
there is a second, correct `max` beside it. The answer names that value, or another limit that already stops the
request. An approval with only a correct `max` sends the request within that limit. In a new request, a correct
`max` in front of your question is an approval too. Without an approval, a `max` that TokenPak cannot read has no
effect on a new request: only your other limits count.

Of more than one `[TPK: ...]` at the front, only the first one counts, with one exception: the `max` in each of
them counts, and the lowest one is the limit.

In a new request, TokenPak reads the directives at the front of the first and of the last text block of your newest
message. One in a block between them has no effect, and it does not go out either. TokenPak reads and removes no
directive in the `prompt` of a completions request or in an Anthropic batch: the provider gets it as you wrote it.

Unknown directives other than a `max` are gracefully ignored (warning row in the audit log) so future TokenPak Protocol revisions remain backwards-compatible.

### Examples

```bash
# Estimate without sending
[TPK: estimate=on]
Refactor the auth flow.

# One-time bypass with cost ceiling
[TPK: allow=once max=$15 reason="planned auth refactor"]
Refactor the auth flow.

# Cancel any held request
[TPK: cancel]

# Token-based ceiling
[TPK: allow=once max=500k_tokens]
<long prompt>
```

### Another URL for the same session

A hold and its approval belong to the route of the request. This includes a
[named provider route](REST_API.md#named-provider-routes) such as `/p/anthropic/v1/messages`:

- A `yes` through another route sends nothing, and the held request still waits.
- An `allow=15m` or `allow=session` approval counts for one endpoint of one provider name, with
  the same parameters in the URL, or for the URLs without a name. The other ones ask again, and so does a
  name that gets another address.
- The [model gateway](REST_API.md#model-gateway) is a route of its own for each provider and endpoint.
- A directive that is used is used for every URL.
- `no` and `[TPK: cancel]` work through every URL, but only for the request that they answer.

---

## For headless cycles / agents

**Headless callers are held like all others.** The guard has no way to verify that no person waits for
an answer. A URL, a header or a client name is not a proof, so none of them turns a hold into an advisory.

Background agents (cron jobs, scheduled cycles, automated pipelines) have no human at the prompt. They MUST follow the spend-guard agent contract:

1. **Pre-declare for known-large cycles.** Prepend the first prompt of any cycle expected to exceed $5 with:
 ```text
 [TPK: allow=once max=$8 reason="<cycle name>"]
 ```
2. **Or set a tighter session ceiling per-cycle:**
 ```bash
 TOKENPAK_GUARD_SESSION_BLOCK_COST_USD=20 \
 ANTHROPIC_BASE_URL=http://127.0.0.1:8766 \
 claude -p "..."
 ```
3. **Tolerate clean-exit on block.** Receive the structured 402, log it, terminate. **Never retry-loop** — the proxy enforces 30s anti-loop dedup, but a well-behaved agent shouldn't need that protection.

A reference cron-prompt example lives in the operational cron-prompt examples for this deployment.

---

## Monitoring + audit

Every guard decision writes one row to `~/.tokenpak/spend_guard.db`:

```sql
-- Last 50 decisions for any session
SELECT
 datetime(ts, 'unixepoch', 'localtime') AS local_time,
 session_id, event_type, decision,
 projected_cost_usd, projected_tokens,
 pending_id, tip_directive_json
FROM spend_guard_audit
ORDER BY ts DESC LIMIT 50;

-- Decision counts by event_type, last 24h
SELECT event_type, COUNT(*) AS n
FROM spend_guard_audit
WHERE ts > strftime('%s','now') - 86400
GROUP BY event_type
ORDER BY n DESC;

-- Sessions that hit the block band (with running cost when blocked)
SELECT session_id, COUNT(*) AS blocks,
 MAX(projected_cost_usd) AS max_projected
FROM spend_guard_audit
WHERE event_type = 'block'
GROUP BY session_id
ORDER BY blocks DESC;

-- Cause of each hold and of each request that met an open hold
SELECT
 datetime(ts, 'unixepoch', 'localtime') AS local_time,
 session_id, event_type, pending_id,
 COALESCE(json_extract(NULLIF(extra_json, ''), '$.cause'), 'unknown') AS cause
FROM spend_guard_audit
WHERE event_type IN ('block', 'anti_loop_hit', 'pending_waiting')
ORDER BY id DESC LIMIT 50;
```

Event types: `block`, `hard_block`, `warn`, `allow`, `tip_bypass`, `approve_yes`, `cancel_no`, `cancel`, `replay`, `reprompt`, `estimate`, `expire`, `anti_loop_hit`, `pending_waiting`, `replay_race`, `rolling_cap_block`, `limit_unmeasurable`, `reservation_block`, `reroute_pause`, `reroute_advice`.

`reroute_pause` and `reroute_advice` are for sub-agents only: Session Reroute paused the request, or `reroute.subagents: advise` let it go. `extra_json` has the sub-agent and the estimated saving. See [Sub-agents in `enforce` mode](reroute.md#sub-agents-in-enforce-mode).

`tip_bypass` is a request that went on with a directive that approves (`allow=`, `bypass` or `max=`). A directive that approves nothing, because it is invalid or has only a `reason=`, gives `allow` instead. That does not count as an approval.

The `cause` says what the held request was:

- `question`: its newest item is a text of the user.
- `tool_result`: its newest item is the result of a tool, so the agent went on with its task.
- `retry`: it is the held request again, with no new item.
- `unknown`: TokenPak cannot tell. Rows of earlier versions have no cause, and the query above shows `unknown` for them too.

Repeats of a request with an open hold write an `anti_loop_hit` row in the first 30 seconds. After that they write at most one `pending_waiting` row for each hold and cause in 30 seconds.

The row of an approval has the ID of the request that it released, as `request_id` in `extra_json`. This is the `replay` row, or the `tip_bypass` row for a directive in the request itself and for a late reply to an expired hold. With durable reservations, `budget_reservations` has the same `request_id`. A later request that a `15m` or `session` grant lets through has no such row.

The audit writer is best-effort: an IO error is logged at DEBUG level and changes no decision. The rows of warnings and grants go to a background queue. The rows of a held, refused or approved request are written before its answer, which can wait up to 3 seconds when another process locks the database.

---

## Threshold tuning

The 2026-05-07 v1.5.1 ship-defaults are intentionally conservative. The 7-day soak gate uses the standard threshold defaults:

- **Day 1–2:** monitor `spend_guard_audit` for `block` rows. If false-positive rate > 5%, raise `session_block_cost_usd` to 15.0.
- **Day 3–7:** review `tip_bypass` rows for repeating patterns that justify a permanent ceiling raise; or recommend per-cycle declared ceilings.
- **Day 8+:** thresholds locked unless updated in a future policy revision.

To override locally without waiting for the next default-tuning rollout: set the `TOKENPAK_GUARD_*` (legacy alias: `TOKENPAK_SPEND_GUARD_*`) env vars in your shell, or the `tokenpak_guard:  # legacy alias: spend_guard:` block in `~/.tokenpak/config.yaml`.

---

## Troubleshooting

**"My request was hard-blocked but I really need to send it."**
Check `threshold_hit` to see which limit fired. For a context-window hard stop,
reduce the input or select a model with a larger context window. For an
fixed token stop or an opt-in dollar stop, check
`hard_block_tokens` or `hard_block_cost_usd` in your TokenPak config. A hard
stop cannot be bypassed at request time.

**"I get re-prompts even when I reply 'yes'."**
Your reply isn't matching the strict-whole-string vocab. Check `~/tokenpak/tokenpak/proxy/spend_guard/intent.py:_POSITIVE` for the exact accepted set. Anything with extra words around the keyword (e.g. `"yes please"`) is AMBIGUOUS by design. If the answer says that you already used `yes`, copy the reply that it offers: [each reply counts once](#each-reply-counts-once).

**"The guard isn't firing — I see big requests going through."**
Check `tokenpak status`, then resolve the audit database using Python from the TokenPak installation and the same configuration, environment, and working directory as the proxy:

```bash
audit_db="$(python -c 'from pathlib import Path; from tokenpak.proxy.tokenpak_guard.policy import load_config; print(Path(load_config().audit_db_path).expanduser().resolve())')" &&
  sqlite3 -readonly "$audit_db" "SELECT COUNT(*) FROM spend_guard_audit"
```

This uses the configured `audit_db_path` if set. Otherwise, it uses `spend_guard.db` in TokenPak's write home, which honors `TOKENPAK_HOME` and keeps using an active legacy home.

If zero rows: confirm `tokenpak_guard.enabled=true` (`TOKENPAK_GUARD_ENABLED=0` in env disables it), and that you restarted the proxy after upgrading. The proxy holds modules in memory — only restarts pick up code changes.

**"How do I know what session_id the proxy assigned me?"**
The proxy resolves session via the `X-Claude-Code-Session-Id` header (Claude Code), `X-TokenPak-Session` (configured clients), or falls back to the model name. To force a specific session id: send `X-TokenPak-Session: my-explicit-id` on every request.

**"Which agent of a session can answer a held request?"**
Only the thread that caused the hold. A thread is the conversation of one agent in the session. The others go on, and each of their requests is checked on its own. Limits and the `15m` and `session` grants still count for the whole session, and a one-time directive that was used is used for the whole session.

- **Codex:** `session-id` names the session and `thread-id` the thread. Each thread has its own holds. A `yes`, `no` or `[TPK: cancel]` with no `thread-id`, or with a malformed one, gets HTTP 402 and changes nothing while a hold of a named thread is open. The same is true for `[TPK: allow=...]` and `[TPK: bypass]`, also in front of a new question. Only a directive that came before that hold still counts for its own tool calls. `[TPK: max=...]` without a `yes` is no answer to a hold: it approves only the request that it is in. First answer `yes` or `no` in the thread of the hold, and then send the message again. The same bare `yes` can answer one hold in each thread. A one-time directive with the same words cannot: change its words in the second thread.
  - **Sub-agents.** Nobody can type in a sub-agent of Codex or in `/review`, so their requests are never held. Codex marks them with `x-openai-subagent: collab_spawn` or `review`. A request that would need your approval gets HTTP 402 at once. The text says what you can do: give the sub-agent a smaller task, raise the limit, or, when it helps, write `[TPK: allow=15m]` in the main conversation. The lead agent sees this text. Codex repeats the request five times before the sub-agent ends. Nothing of this goes to the provider.
  - Nothing in a sub-agent approves or cancels a hold, also not a `yes` that the lead agent sends to it. The limits (`max=`) in each text block of its message still count, and an `estimate=on` in the first or the last one.
  - After an upgrade from an earlier version, a hold that is still open for a sub-agent gets no answer there. It expires, and it stops no other conversation.
  - With another marker or none, the thread has its own holds, as described above.
- **Claude Code:** a request with `X-Claude-Code-Agent-Id` is from a sub-agent. It is never held for an answer and cannot answer the hold of the main agent. The limits (`max=`) in each text block of its message count, and an `estimate=on` in the first or the last one, as in the main conversation. A `cancel` in its text stops only its own request.
- **Grants and sub-agents:** a `15m` or `session` grant in the main conversation also covers the sub-agents of the same session on the same model, in Codex and in Claude Code. It releases the context limit only, not a limit in tokens or dollars and not the hard stop. A sub-agent above the `max` of a grant is refused and does not end the grant.
- **Other clients:** without one of these headers, all requests with the same session ID are one thread. To separate two agents, give each its own `X-TokenPak-Session`. Their session limits are then separate too.
- **Gemini:** the guard finds no conversation and no sub-agent in a Gemini request. Without an `X-TokenPak-Session` or another header that names a session, it holds nothing for an answer, and a directive approves only the request that it is in.

Before you go back to version 1.38.0 or earlier, answer or cancel the open holds of all agents. Those versions do not know a thread, so a `yes` of one agent answers the newest hold of the session.

The `conversation` field of a Responses request is a second, separate check. A reply in the right thread also gets HTTP 402 and changes nothing if it names another `conversation` than the held request.

**"A backup put back my TokenPak folder. Are my held requests still right?"**
Not always. If a backup or sync program puts back an older copy of the guard database (`spend_guard.db`), TokenPakGuard cannot know what happened after that copy. A request that was already sent or transferred can be open again until its 10 minutes end, and a newer hold can be gone. After such a restore, check the conversation and any handoff before you answer `yes`. Do not put the TokenPak folder (`.tpk` in your home folder, in older installations `.tokenpak`) into a sync folder.

**"My request is blocked because of session-cumulative — but my session has been quiet."**
The session window reads the proxy's wire-side cost log (every completed request). To find the monitor database it reads, use Python from the TokenPak installation with the same environment and working directory as the proxy:

```bash
python -c 'from tokenpak._paths import monitor_db; print(monitor_db(mode="read") or "No valid monitor database found")'
```

This uses the monitor database's own resolution order, including a valid explicit database override and the configured `TOKENPAK_HOME` when set.

If you ran an expensive cycle in the last hour under the same session id, that counts toward the cumulative. Either wait out the window, set a different session id, or temporarily raise `session_block_cost_usd`.

---

## See also

- **Reference implementation:** `tokenpak/proxy/spend_guard/`
- **Tests:** `tokenpak/tests/test_spend_guard_*.py` (149 tests including the canonical 2026-05-07 spike-replay).
- **Initiative record:** the spend-guard OSS initiative record in the project archive.
