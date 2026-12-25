# TIP Session Reroute — Continue vs. Cold-Start Forecasting

**TIP Session Reroute** is TokenPak's automatic continue-vs-cold-start advisor and circuit breaker. On every coding-agent turn, it computes whether continuing your current session (with a warm, expired, or cold prompt cache) beats cold-starting a fresh session seeded with a compact **TIP Handoff Pak**.

---

## Why continuing a cached session is not always cheaper

Prompt caching reduces repeated prefix reads by up to 90%, so continuing a warm session often wins on short on-topic follow-ups. Continuing **loses** in three common real-world situations:

1. **Expired cache TTL rewrite penalty:** Once a prompt cache expires, the next turn writes the entire accumulated history again, at more than the input price (see [Cache lifetimes](#cache-lifetimes)). Starting fresh with a compact TIP Handoff Pak wins on **Turn 1**.
2. **Off-topic pivots on a warm session:** Even while your cache is warm, switching to an unrelated task or subsystem drags 50k–150k stale tokens into every single turn while diluting model attention. Shedding that history breaks even in 1–4 turns and improves response focus.
3. **Uncached routes or deep context bloat:** Without active caching, or once accumulated history pushes past 70% of the context window, re-sending raw history compounds cost on every turn.

---

## Session Reroute vs. `/compact` and Auto-Compaction

Client-side compaction (`/compact` or automatic compaction) and TokenPak **Session Reroute** share the goal of shrinking a bloated prompt prefix, but they solve different problems and trigger at different points:

| Mechanism | Scope & Trigger | Prompt Cache Impact | Best Fit |
|-----------|-----------------|---------------------|----------|
| **Manual `/compact`** | Summarizes prior turns **in-place** inside the current session when you choose. | One-time prefix reset (single cache miss/rewrite), then cache warms back up on the smaller summary. | Staying on the **same task/thread** at a clean milestone boundary before hitting auto-compaction. |
| **Auto-compaction** | Summarizes prior turns **in-place** automatically once the client nears its context-window ceiling (e.g., 90%+). | Same one-time prefix reset, but triggered reactively — often mid-edit and only after dragging a huge prefix for many turns. | Safety net when you don't compact manually. |
| **TokenPak Session Reroute** | Cold-starts a **fresh session** seeded with a structured **TIP Handoff Pak** when expired cache TTL, topic drift, or deep history makes continuing more expensive. | One-time fresh prefix write on a minimal seed prompt, with **zero residual summary noise** from prior unrelated tasks. | **Topic pivots**, **expired-cache rewrites**, **cross-model / cross-client handoffs**, or starting a clean follow-up task with only durable decisions carried forward. |

### Key benefits of Reroute over compaction alone

- **Acts before context-ceiling bloat:** Auto-compaction waits until the window is nearly full; Session Reroute evaluates continue-vs-cold-start economics on every proxied turn and catches expired-cache rewrite penalties and off-topic pivots early.
- **No residual topic noise:** Compaction compresses everything in the current thread into one rolling summary, which still carries stale context after a task pivot. A cold-start Handoff Pak keeps only the active goal, decisions, and references.
- **Portable across models and clients:** Because a TIP Handoff Pak is stored locally (`<home>/paks/handoffs/`), you can resume in a different session, model tier, or agent client rather than staying tied to the original conversation.
- **Predictable cache tradeoffs:** Both `/compact` (manual or automatic) and Session Reroute invalidate the old prefix once — the win is paying a small cache write on a compact prefix instead of paying repeated reads or a full `1.25×` expired-cache rewrite on a 90%-full history.

---

## Modes (mirrors TIP Spend Guard)

| Mode | Behavior |
|------|----------|
| `advise` *(default)* | Evaluates every proxied request locally with zero upstream calls, emits `X-TokenPak-Reroute*` response headers, and writes a ready-to-paste TIP Handoff Pak when cold-starting wins. Never blocks traffic. |
| `enforce` | A limit of TokenPakGuard that no approval can release (hard stop, rolling cap, session cap, reservation cap) answers first with its own refusal. Otherwise pauses before provider send with HTTP `402` (`error.type = "tokenpak_reroute_recommended"`) carrying exact continue-vs-cold-start costs, break-even turns, and the generated `seed_prompt`. Prepend `[TIP: reroute=skip]` or `[TIP: allow=once]` to continue the current session anyway. |
| `off` | Disabled (`TOKENPAK_REROUTE_ENABLED=0` or `reroute.mode: off`). |

---

## Configuration

Add a `reroute:` block to your TokenPak `config.yaml` (or use `TOKENPAK_REROUTE_*` environment variables):

```yaml
reroute:
  enabled: true
  mode: advise                 # off | advise | enforce
  horizon_turns: 6             # lookahead turns for break-even calculation
  min_history_tokens: 12000    # ignore short sessions below this history size
  min_savings_usd: 0.02        # minimum projected USD savings over horizon
  min_savings_pct: 15.0        # minimum % savings over horizon
  drift_threshold: 0.72        # topic-pivot score threshold (0.0–1.0)
  cache_ttl_seconds: 300       # cache lifetime to assume when it is not known
  write_handoff_pak: true      # save TIP-1.x Handoff Paks under <home>/paks/handoffs/checked/
```

Environment variable overrides:

- `TOKENPAK_REROUTE_ENABLED=1|0`
- `TOKENPAK_REROUTE_MODE=off|advise|enforce`
- `TOKENPAK_REROUTE_HORIZON_TURNS=6`
- `TOKENPAK_REROUTE_MIN_HISTORY_TOKENS=12000`
- `TOKENPAK_REROUTE_MIN_SAVINGS_USD=0.02`
- `TOKENPAK_REROUTE_MIN_SAVINGS_PCT=15.0`
- `TOKENPAK_REROUTE_DRIFT_THRESHOLD=0.72`
- `TOKENPAK_REROUTE_CACHE_TTL_SECONDS=300`
- `TOKENPAK_REROUTE_WRITE_HANDOFF=1|0`

---

## CLI Usage

```bash
# Inspect active config and scan recent monitor.db sessions for saveable reroutes
tokenpak reroute status --hours 24

# Simulate warm vs. expired vs. off-topic break-even economics offline
tokenpak reroute simulate --history-tokens 80000 --cache expired
tokenpak reroute simulate --history-tokens 95000 --cache warm --drift 0.85

# Evaluate a live session or /v1/messages JSON payload and print a TIP Handoff Pak
tokenpak reroute check --request-json request.json --pack

# Generate and save a validated TIP-1.x Handoff Pak (.pak.json)
tokenpak reroute pack --request-json request.json --out handoff.pak.json
```

---

## Cache lifetimes

A cached prefix expires a certain time after its last use. Reroute takes the lifetime from the cache markers of the request, or else from the last cache write that the provider reported in this session. `tokenpak reroute status` has no request, so it uses only the report.

| Cache | Expires after | Price of a write |
|-------|---------------|------------------|
| Claude, default | 5 minutes | 1.25 × input |
| Claude, `"ttl": "1h"` (Claude Code can use it) | 1 hour | 2 × input |
| GPT-5.6 and later | 30 minutes | 1.25 × input |
| GPT-5.6 and later, `prompt_cache_options.ttl: "12h"` | 12 hours after the write | 2.5 × input |
| GPT-5.5, 5.4, 5.2, 5.1, 5 and GPT-4.1 | about 30 minutes | input price |
| The same with `prompt_cache_retention: "in_memory"`, and other models | `cache_ttl_seconds` | input price (Claude: 1.25 × input) |

Every model has its own cache. A request that used no cache, such as a title or a short prompt, does not change the state. A request with both Claude lifetimes counts as 5 minutes. Sources: [Claude prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching), [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching).

---

## Local HTTP Endpoint (`POST /v1/messages/reroute`)

Evaluate any `/v1/messages`-shaped request locally with zero upstream provider calls:

```bash
curl -s http://127.0.0.1:8766/v1/messages/reroute \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "Switch gears to Kubernetes ingress TLS"}],
    "history_tokens": 85000,
    "system_tokens": 8000,
    "cache_state": "warm",
    "drift": 0.85
  }'
```

Optional fields:

| Field | Value |
|-------|-------|
| `cache_state` (or `cache_warmth`) | `warm`, `expired` or `cold`. Without it, the ledger decides |
| `include_handoff` (or `emit_handoff_pak`) | `true` (default) or `false`. With `false`, or with `null` as `include_handoff` and no value in `emit_handoff_pak`, the answer has no Handoff Pak and no file is written. Another value gives HTTP 400 |
| `session_id` | The session that the ledger looks up: at most 256 printable characters, another value gives HTTP 400. A header that names a session, such as `X-TokenPak-Session`, wins |
| `horizon_turns`, `drift`, `history_tokens`, `system_tokens` | Numbers that replace the ones TokenPak finds |

If you send both names of a field, the first one counts, unless it is `null`. A request from a web page, or from a program with the `User-Agent` of a browser, gets an answer, but TokenPak writes no file for it. A question about a session that has only one message does not replace the Handoff Pak that a live request of this session wrote. A live request always replaces it.

### Credentials in a handoff

A handoff repeats text of your conversation in a file, in an answer and in a seed prompt. So TokenPak makes no handoff when its credential check finds something. The check reads the whole request, not only the part that the handoff repeats: the system text, all messages, tool calls and tool results, repeated fields, and directives such as `[TPK: ...]` that TokenPak removes before it sends the request. It reads four things: the text of the request, that text without its escapes, each value of the request alone, and the finished handoff with each of its values. It uses the rules of the DLP scanner, in each `TOKENPAK_DLP_MODE` and also with `TOKENPAK_DLP_ENABLED=0`. An e-mail address or a phone number alone does not stop a handoff. The check takes less than a second for most requests of 5 MB. A request with hundreds of thousands of different values that each have a word such as `password` or `token` can take about 10 seconds.

After a finding, or when the check or the build fails, there is no file and no `seed_prompt`. `reasons` has `handoff_omitted_by_credential_check`, and `model`, `session_id` and the file names in `topic_drift` are empty. The recommendation stays the same. For live requests, the proxy writes one line for each session and reason to its log, without text of the request. A small record takes the place of the older handoff file of the session, so nobody continues with an old task. If the record cannot be written, TokenPak deletes the older file, but only if its content is still the same. If it cannot delete the file, or another process has changed it, `reasons` and the log have `older_handoff_could_not_be_replaced`, and the file that is there can still be loaded. The record has a title, the reason, the time, and whether a live request made it. TokenPak checks each conversation again. While the credential is still in it, also an example key in a document or a test, there is no handoff. After you rewind or compact the conversation, or start a new session, handoffs can come again. A request that a scan or a limit refuses gives no handoff.

The check reads each text alone. If a password or key is split over several messages, or over several parts of one message, the check does not find it, and the parts can be in the handoff file, in the answer and in the seed prompt. The check knows only what the scanner knows. It misses, for example, a password without a name before it, and a short key such as `X-TokenPak-Key:` with 12 characters, so keep the files private. On Linux and macOS only your user can read a file. On Windows a file has the access rights of its folder: a folder that TokenPak makes with a recent Python is private, and an older one has the rights of your TokenPak home.

The name of an automatic file has a digest of the session ID, not the ID, so each session has its own file. `latest` and the session ID find a handoff. The name of its file and the ID of its Pak do not. A file that cannot be read, or that is no regular file, is listed as not readable, and no older file takes its place. `count` in the listing has only the handoffs that are shown.

TokenPak writes and reads checked files only in `<home>/paks/handoffs/checked/`, or in `checked` in the folder that you set. Version 1.37.0 does not find them there. Versions up to 1.37.0 did not check a handoff and wrote into the folder above it. TokenPak does not read, change or delete their files. `GET /v1/paks/handoffs` (in `older_files`) and the companion say only how many there are and in which folder, because they can hold credentials. So `latest` and a session ID do not find a handoff of an earlier version. To use one, open the file yourself. To remove them, delete the `reroute_*.pak.json` files in `<home>/paks/handoffs/`, but not the folder `checked` (`tokenpak reroute status` shows it), and replace each credential that was in one. `TOKENPAK_REROUTE_WRITE_HANDOFF=0` stops the automatic files: TokenPak builds and checks no handoff for a file. An answer that has a `seed_prompt` still has one, and TokenPak checks what is in the answer, once. `tokenpak reroute pack --out` still writes the file that you ask for, if the check finds nothing. That file has the access rights that you or the folder gave it.

### Response Headers (live proxy & endpoint)

- `X-TokenPak-Reroute`: `continue` | `warn_reroute` | `reroute`
- `X-TokenPak-Reroute-Mode`: `advise` | `enforce`
- `X-TokenPak-Reroute-Cache-State`: `warm` | `expired` | `cold`
- `X-TokenPak-Reroute-Drift`: `on_topic` | `partial_shift` | `topic_pivot`
- `X-TokenPak-Reroute-Savings-USD`: projected net USD savings over the horizon
- `X-TokenPak-Reroute-Break-Even-Turns`: first turn where cold-starting beats continuing
- `X-TokenPak-Reroute-Handoff-Path`: local path to the generated TIP Handoff Pak (when written)

### Advisory headers on a replay

In `advise` mode, a successful replay can return `X-TokenPak-Reroute` headers for the stored request. The forecast uses the held model and conversation. Replays never create a new handoff file. If the advisory forecast is unavailable, the approved request can still proceed without those headers.

### Approving a held request in `enforce` mode

If TokenPakGuard already holds a request, it checks the current reroute policy on the stored request before sending it. This includes holds found after a model change. A plain `yes` approves the spending question alone. If a new reroute pause also applies, the original request stays pending.

Reply `[TPK: allow=once reroute=skip] continue` to proceed once, or `no` to cancel. This combined reply deliberately requires a single-use approval. Neither `allow=15m` nor `allow=session` resolves this pause or grants ongoing approval through it. Mandatory limits still apply.

### Inline Bypass in `enforce` Mode

When `reroute.mode: enforce` pauses a request with HTTP `402`, either start a fresh session using the returned `seed_prompt`, or prepend `[TIP: reroute=skip]` (or `[TIP: allow=once]`) to the latest user message to continue the current session. This works the same for Messages, Chat Completions and Responses requests, including a Responses `input` string. TokenPak strips the `[TIP: ...]` prefix before forwarding upstream. Claude Code merges your next message into the one that was paused; the directive also works there, but the model then sees its text.
