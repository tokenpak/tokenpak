# TIP Spend Guard — User Guide

The **TIP Spend Guard** is TokenPak's proxy-side circuit breaker. It blocks risky requests *before* they reach the upstream LLM provider — preventing runaway tool loops, accidental large prompts, and the death-by-1000-cuts pattern that killed two real-world sessions in early May 2026 ($101 and $99 in 88 minutes each, on what looked like normal coding traffic).

This is the canonical pre-send budget defense. Pair it with **[TIP Session Reroute](reroute.md)** (`tokenpak reroute`) to automatically detect when continuing a bloated or off-topic session costs more than cold-starting fresh with a compact TIP Handoff Pak.

> **Status:** Available since TokenPak v1.5.1.
> **Authoritative contract:** [Standard 29 — TIP Spend Guard Agent Contract](https://github.com/tokenpak/docs/blob/main/standards/29-spend-guard-agent-contract.md)

---

## How it works (in 30 seconds)

When a client sends a request to the TokenPak proxy:

1. The proxy reads the request body.
2. Before forwarding upstream, the **estimator** projects total tokens and cost (using `tokenpak.models.get_rates(model)` as the single source of truth for pricing).
3. The **policy engine** checks projected input tokens against the model's context window. It also checks any applicable spend and rolling caps.
4. If the request is in the block band, the proxy returns an HTTP **402 Payment Required** with a structured JSON body. **Zero outbound bytes hit the provider.**
5. You release the held request by replying `yes` (or `no` to cancel), or by re-sending the request with a leading `[TIP: allow=once max=$X]` directive.
6. At the hard-stop threshold, the request **cannot** be released or bypassed.

---

## Defaults

```yaml
# config.yaml in your TokenPak home
spend_guard:
 enabled: true # global on/off
 default_basis: context_window_percent
 default_context_window_percent: 90 # hold at or above this point
 hard_stop_context_window_percent: 100 # terminal block at or above this point
 warn_tokens: 100000 # advisory only — no UX surface yet
 warn_cost_usd: 2.0
 block_tokens: 500000 # hold when the context window is unavailable
 hard_block_tokens: 1000000 # hard stop when the context window is unavailable
 block_cost_usd: 0.0 # opt-in per-request hold
 hard_block_cost_usd: 0.0 # opt-in per-request hard stop
 session_block_cost_usd: 0.0 # opt-in session cap
 session_window_seconds: 3600 # 1h sliding window
 pending_ttl_seconds: 600 # held requests expire after 10 min
```

Every key is overrideable via `TOKENPAK_SPEND_GUARD_*` environment variables (e.g. `TOKENPAK_SPEND_GUARD_BLOCK_COST_USD=5.0`).

To disable entirely: `TOKENPAK_SPEND_GUARD_ENABLED=0` or `spend_guard.enabled: false`.

The per-request and session dollar limits shown above are disabled at `0.0`.
Set a positive limit to opt in. Rolling caps are configured separately and
continue to apply to approved requests.

### Rolling caps

Rolling caps limit what one agent, and all traffic together, can use in a
sliding window (one hour by default):

| Setting under `spend_guard.rolling_caps` | Built-in value | Applies to |
|---|---|---|
| `per_agent.max_cost_usd`, `per_agent.max_tokens_total` | 20, 5,000,000 | Requests with an `X-TokenPak-Agent` header |
| `per_fleet.max_cost_usd`, `per_fleet.max_tokens_total` | 60, 15,000,000 | Requests with the header. Requests without it only when you set the value |

Most coding tools do not send the header, so the built-in caps do not block
them. To limit all traffic, set the `per_fleet` value that you want. Only the
values that you set apply to requests without the header:

```yaml
spend_guard:
  rolling_caps:
    per_fleet:
      max_cost_usd: 100
```

Use a plain number. `0` turns a cap off. A value that is not a number is ignored,
and the log says so. Environment variables override the file, for example
`TOKENPAK_SPEND_GUARD_ROLLING_PER_FLEET_COST_USD=100`.

The token caps count the input and output tokens of finished requests. Input that
the provider read from its cache is left out when the provider reported it, and a
request that the provider refused counts as zero. A request that is still running
counts with its full projected input and output. If the proxy gets no answer to a
request that reached the provider, for example after a lost connection, the
projection stays counted for up to 10 minutes.

After an answer, the numbers in the ledger count. An answer can come without its
usage: a Chat Completions stream without `stream_options.include_usage`, or a
stream that stops early. The ledger then has an estimate from the text of the
request and the text that arrived. Output that the provider does not send, such as
hidden reasoning, is not in it.

With `reservations_enabled`, the reservation store checks every request and
counts all input, cached input too. The same rules apply: a request without an
answer counts with its projection for up to 10 minutes
(`reservation_ttl_seconds`) and does not stop later requests. A request that
runs longer than that time is not counted until it ends.

No directive skips a rolling cap.

### Context-window thresholds

When the selected model has a known context window, Spend Guard compares the
**projected input token count** with the configured percentages of that window,
rounded down to whole tokens. At **90%** by default, the proxy holds the request
for approval. At **100%**, the hard stop takes precedence and no reply or TIP
directive can release the request.

| Model context window | Hold at 90% | Hard stop at 100% |
|---|---|---|
| 128,000 | 115,200 | 128,000 |
| 200,000 | 180,000 | 200,000 |
| 500,000 | 450,000 | 500,000 |
| 1,000,000 | 900,000 | 1,000,000 |
| 2,000,000 | 1,800,000 | 2,000,000 |

The audit field `threshold_hit` identifies the context check with
`default_context_window_percent>=90` or `hard_stop_context_window_percent>=100`
and includes the window size and projected input count.

### Legacy token fallback

When the model's context window is unavailable, the proxy uses the **sum of
projected input and output tokens**. By default it holds at 500,000 tokens
(`block_tokens_fallback>=500000`) and hard-stops at 1,000,000
(`hard_block_tokens>=1000000`). The hard stop takes precedence. These fixed
limits apply only to requests without a known context window.

The legacy `derive_block_threshold()` helper still exposes the 0.80 ratio
through `DEFAULT_BLOCK_RATIO` for custom integrations. The proxy uses the
context percentages above for known windows and the configured fixed token
bands when the window is unavailable.

---

## What you'll see when the guard fires

### Block (recoverable)

```json
{
 "error": {
 "type": "tokenpak_spend_guard_blocked",
 "message": "TIP Spend Guard blocked this request before provider send. Reply 'yes' to proceed, 'no' to cancel, or prepend '[TIP: allow=once]' to bypass.",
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
 "recovery_status": "user_action_required"
 }
}
```

HTTP status: **402 Payment Required**. Your client must surface the prompt to the operator (or pre-declare via `[TIP: ...]` if running headless) and **must not auto-retry** the same request body. The proxy enforces anti-loop dedup on the request hash for 30 seconds.

### Guard state unavailable (operator repair)

If Spend Guard cannot read or maintain its local guard state, it still blocks
before provider send, but no held request exists to release. The response keeps
`error.type=tokenpak_spend_guard_blocked` for client compatibility and carries
`reason=spend_guard_state_unavailable`, `pending_id=null`,
`approval_prompt=null`, `approval_prompt_available=false`, and
`recovery_status=operator_action_required`.

Do not show a Yes/No approval UI for this state and do not auto-proceed through
Continuum or another Pro automation path. Repair the local guard state, run
`tokenpak doctor`, and restart the TokenPak proxy before retrying.

### Hard-block (terminal)

HTTP status: **402 Payment Required** with
`error.type=tokenpak_spend_guard_hard_blocked`, `retryable: false`, and
`recovery_status: terminally_blocked`. At 200,000 projected input tokens in
the same 200,000-token window, the reason is
`projected_exceeds_context_window_hard_stop` and `threshold_hit` starts with
`hard_stop_context_window_percent>=100`. Even `[TIP: bypass=on]` cannot
release this request.

---

## Releasing a held request

See [media estimates and context approvals](spend-guard-estimates.md) for image
and PDF counting, observed usage anchors, late replies, and persistent context
approvals. A bare `yes` releases one unexpired held request.

### Interactive (Yes / No)

After receiving a block response, send a message that is **exactly** one of:

- **Yes:** `yes`, `y`, `ok`, `okay`, `proceed`, `continue`, `approve`, `sure`, `go`, `go ahead`, `do it`, `run it`, `ship it`, `confirm`, `yep`, `yeah`, `let's go`, …
- **No:** `no`, `n`, `nope`, `stop`, `cancel`, `abort`, `deny`, `don't`, `nevermind`, `skip`, …

Match is **strict whole-string** (case-insensitive, trims trailing punctuation). `"I'll go ahead and write..."` is **AMBIGUOUS** — it will not auto-approve. Ambiguous replies trigger a re-prompt; the held request stays.

After a refused request, some clients (Claude Code) merge your next message into the refused one. The guard compares the request with the held one, so it reads only what is new. The same applies to a `[TIP: ...]` directive.

`no` and `[TIP: cancel]` also work at the end of a message that the guard cannot compare, for example when you changed the held question. `yes` does not. Answer `no` there, and send your question again.

Only you can approve. Claude Code marks the requests of its subagents (`x-claude-code-agent-id`), whose messages a model writes. A `yes` or an approving directive in them approves nothing.

A request of a subagent is never held. The guard refuses it, and your main conversation goes on: it gets the text of the guard as the result of the subagent. For the context limit, `[TIP: allow=15m]` or `[TIP: allow=session]` in the main conversation also counts for subagents on the same model. Let the subagent try again after it. The cost of their requests counts in a `max=$N` of the grant. A request of a subagent above the `max` is refused, and the grant stays. For the other limits, change the setting. The guard checks a repeated request of a subagent again each time.

On Yes, the proxy replays the **original** held request byte-identically (with the original headers, including auth) — not the word `yes` itself.

### Programmatic (`[TIP: ...]` directive)

Prefix any provider-bound prompt with `[TIP: ...]` at the very front of your message (after optional whitespace). The directive is parsed, applied, and **stripped** before forwarding — the model never sees it.

```text
[TIP: allow=once max=$15 reason="planned deep refactor"]
<your actual prompt>
```

| Directive | Values | Effect |
|---|---|---|
| `allow` | `once` / `15m` / `session` | `once` releases a held request across context-percent, fallback token and dollar soft bands; persistent grants cover context-percent only. Hard stops, session and rolling caps still apply. |
| `bypass` | `on` (default if bare) / `off` | Skip the context-percent approval prompt; all caps still apply. |
| `max` | `$N` (cost USD) / `Nk_tokens` / `Nm_tokens` | Additional approval ceiling; it cannot raise a configured cap. With `accounting_basis: provider_tokens` the guard counts no money, so it asks about a message with `$N`. |
| `estimate` | `on` (default if bare) | Answer with the estimate, no provider call. |
| `cancel` | `on` (default if bare) | Discard any pending request for this session, and end a `15m` or `session` grant. With nothing held, the guard sends nothing for a bare `[TIP: cancel]`, and evaluates any text behind it as usual, with the `max` limit of the message. |
| `reroute` | `skip` | Continue the current session when Session Reroute (`enforce` mode) recommends starting fresh. |
| `reason` | `"text"` | Annotation written to the audit log. |

A directive works once for the message that you typed it in:

- `allow=once`, `bypass` and `max` approve one request.
- In a request with a session ID, the time of `allow=15m` starts with the first request of the message. Without a session ID, each request with the message starts it again.
- When the client sends the same message again (after an error, or in a tool loop), the directive does not start again. The same text with another file counts as the same message.
- In a request with a session ID, the directive counts for the text that comes with it. When a client merges your next message behind it, that message needs its own approval, also if the directive was refused before. The `max` limit of a refused directive stays, also after its held request has expired.

A script can send the same directive and text many times, with other data behind it. Give each run its own session ID, or send no session ID. Then each run with new data is a new message.

Mid-sentence `[TIP: ...]` is **not** a directive — it's content the model sees verbatim. Only the leading position is parsed.

The answer to `estimate`, `cancel` and `No` has the format of the provider (Messages, Chat Completions, Responses or Gemini `generateContent`, streamed or not), so every client can show it. Its `spend_guard` field has the details; a streamed answer has only the text. The header `X-TokenPak-Spend-Guard` is `estimate` or `cancel`. A request in another format gets HTTP 402 with the text as its error message.

Unknown directives are gracefully ignored (warning row in the audit log) so future TIP revisions remain backwards-compatible.

### Examples

```bash
# Estimate without sending
[TIP: estimate=on]
Refactor the auth flow.

# One-time bypass with cost ceiling
[TIP: allow=once max=$15 reason="planned auth refactor"]
Refactor the auth flow.

# Cancel any held request
[TIP: cancel]

# Token-based ceiling
[TIP: allow=once max=500k_tokens]
<long prompt>
```

---

## For headless cycles / agents

Background agents (cron jobs, scheduled cycles, automated pipelines) have no human at the prompt. They MUST follow the spend-guard agent contract:

1. **Pre-declare for known-large cycles.** Prepend the first prompt of any cycle expected to exceed $5 with:
 ```text
 [TIP: allow=once max=$8 reason="<cycle name>"]
 ```
2. **Or set a tighter session ceiling per-cycle:**
 ```bash
 TOKENPAK_SPEND_GUARD_SESSION_BLOCK_COST_USD=20 \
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
```

Event types: `block`, `hard_block`, `warn`, `allow`, `tip_bypass`, `approve_yes`, `cancel_no`, `cancel`, `replay`, `reprompt`, `estimate`, `expire`, `anti_loop_hit`, `pending_waiting`, `replay_race`.

The audit writer is best-effort and non-blocking — guard decisions never wait on the audit row, and IO errors are swallowed at DEBUG level.

---

## Threshold tuning

The 2026-05-07 v1.5.1 ship-defaults are intentionally conservative. The 7-day soak gate uses the standard threshold defaults:

- **Day 1–2:** monitor `spend_guard_audit` for `block` rows. If false-positive rate > 5%, raise `session_block_cost_usd` to 15.0.
- **Day 3–7:** review `tip_bypass` rows for repeating patterns that justify a permanent ceiling raise; or recommend per-cycle declared ceilings.
- **Day 8+:** thresholds locked unless a new Standard 29 review is invoked.

To override locally without waiting for the next default-tuning rollout: set the `TOKENPAK_SPEND_GUARD_*` env vars in your shell, or the `spend_guard:` block in `~/.tokenpak/config.yaml`.

---

## Troubleshooting

**"My request was hard-blocked but I really need to send it."**
Check `threshold_hit` to see which limit fired. For a context-window hard stop,
reduce the input or select a model with a larger context window. For an
unknown-window token stop or an opt-in dollar stop, check
`hard_block_tokens` or `hard_block_cost_usd` in your TokenPak config. A hard
stop cannot be bypassed at request time. If only the allowance for a file or image
of unknown size reaches the limit, the guard asks instead; see
[input estimates](spend-guard-estimates.md#sizes-that-the-request-does-not-show).

**"I get re-prompts even when I reply 'yes'."**
Your reply isn't matching the strict-whole-string vocab. Check `~/tokenpak/tokenpak/proxy/spend_guard/intent.py:_POSITIVE` for the exact accepted set. Anything with extra words around the keyword (e.g. `"yes please"`) is AMBIGUOUS by design.

**"The guard isn't firing — I see big requests going through."**
Check `tokenpak status`, then resolve the audit database using Python from the TokenPak installation and the same configuration, environment, and working directory as the proxy:

```bash
audit_db="$(python -c 'from pathlib import Path; from tokenpak.proxy.spend_guard.policy import load_config; print(Path(load_config().audit_db_path).expanduser().resolve())')" &&
  sqlite3 -readonly "$audit_db" "SELECT COUNT(*) FROM spend_guard_audit"
```

This uses the configured `audit_db_path` if set. Otherwise, it uses `spend_guard.db` in TokenPak's write home, which honors `TOKENPAK_HOME` and keeps using an active legacy home.

If zero rows: confirm `spend_guard.enabled=true` (`TOKENPAK_SPEND_GUARD_ENABLED=0` in env disables it), and that you restarted the proxy after upgrading. The proxy holds modules in memory — only restarts pick up code changes.

**"How do I know what session_id the proxy assigned me?"**
The proxy resolves session via the `X-Claude-Code-Session-Id` header (Claude Code), `X-TokenPak-Session` (configured clients), or falls back to the model name. To force a specific session id: send `X-TokenPak-Session: my-explicit-id` on every request.

**"My request is blocked because of session-cumulative — but my session has been quiet."**
The session window reads the proxy's wire-side cost log (every completed request). To find the monitor database it reads, use Python from the TokenPak installation with the same environment and working directory as the proxy:

```bash
python -c 'from tokenpak._paths import monitor_db; print(monitor_db(mode="read") or "No valid monitor database found")'
```

This uses the monitor database's own resolution order, including a valid explicit database override and the configured `TOKENPAK_HOME` when set.

If you ran an expensive cycle in the last hour under the same session id, that counts toward the cumulative. Either wait out the window, set a different session id, or temporarily raise `session_block_cost_usd`.

---

## See also

- **Standard 29:** [`29-spend-guard-agent-contract.md`](https://github.com/tokenpak/docs/blob/main/standards/29-spend-guard-agent-contract.md) — wire contract.
- **Reference implementation:** `tokenpak/proxy/spend_guard/`
- **Tests:** `tokenpak/tests/test_spend_guard_*.py` (149 tests including the canonical 2026-05-07 spike-replay).
- **Initiative record:** the spend-guard OSS initiative record in the project archive.
