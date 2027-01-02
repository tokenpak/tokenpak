# Session Reroute — Continue vs. Cold-Start Forecasting

**Session Reroute** is TokenPak's automatic continue-vs-cold-start advisor and circuit breaker. On every coding-agent turn, it computes whether continuing your current session (with a warm, expired, or cold prompt cache) beats cold-starting a fresh session seeded with a compact **Handoff Pak**.

---

## Why continuing a cached session is not always cheaper

Prompt caching reduces repeated prefix reads by up to 90%, so continuing a warm session often wins on short on-topic follow-ups. Continuing **loses** in three common real-world situations:

1. **Expired cache TTL rewrite penalty:** Once a prompt cache expires, the next turn writes the entire accumulated history again, at more than the input price (see [Cache lifetimes](#cache-lifetimes)). Starting fresh with a compact Handoff Pak wins on **Turn 1**.
2. **Off-topic pivots on a warm session:** Even while your cache is warm, switching to an unrelated task or subsystem drags 50k–150k stale tokens into every single turn while diluting model attention. Shedding that history breaks even in 1–4 turns and improves response focus.
3. **Uncached routes or deep context bloat:** Without active caching, or once accumulated history pushes past 70% of the context window, re-sending raw history compounds cost on every turn.

---

## Reroute and `/compact`

`/compact` and automatic compaction are features of your client. They shorten the history inside the session that you are in. Session Reroute does not run them and does not shorten your history. Its forecast compares two choices only: continue the session as it is, or start a new session with a Handoff Pak. It does not estimate what compaction would cost or save.

- Stay in the session, and compact it if your client offers that, when you are still on the same task and need more than a handoff keeps.
- Start a new session with a Handoff Pak when the task has changed or the forecast says `reroute`. A handoff is a selection of your conversation, not all of it: see [What a Handoff Pak holds](#what-a-handoff-pak-holds).

---

## Modes (mirrors TokenPakGuard)

> **GPT-6 and GPT-5.6:** TokenPak now knows the context window of these models. From 70% of it,
> a cold start that meets your savings limits is a `reroute`. Before, without another reason, it was only a
> `warn_reroute`. So `enforce` can now pause a request that it only warned about.

| Mode | Behavior |
|------|----------|
| `advise` *(default)* | Evaluates every proxied request locally with zero upstream calls, emits `X-TokenPak-Reroute*` response headers, and writes a ready-to-paste Handoff Pak when cold-starting wins. Never blocks traffic. |
| `enforce` | A limit of TokenPakGuard that no approval can release (hard stop, rolling cap, session cap, reservation cap) answers first with its own refusal. Otherwise pauses before provider send with HTTP `402` (`error.type = "tokenpak_reroute_recommended"`) carrying exact continue-vs-cold-start costs, break-even turns, and the generated `seed_prompt`. In the main conversation, prepend `[TPK: reroute=skip]` or `[TPK: allow=once]` to continue the current session anyway. For a sub-agent, see [Sub-agents in `enforce` mode](#sub-agents-in-enforce-mode). |
| `off` | Disabled (`TOKENPAK_REROUTE_ENABLED=0` or `reroute.mode: off`). |

---

## Configuration

Add a `reroute:` block to your TokenPak `config.yaml` (or use `TOKENPAK_REROUTE_*` environment variables):

```yaml
reroute:
  enabled: true
  mode: advise                 # off | advise | enforce
  subagents: enforce           # enforce | advise, only with mode: enforce, see "Sub-agents in `enforce` mode"
  handoff_mode: confirm        # advise | confirm | auto, see "Handoff preference"
  horizon_turns: 6             # lookahead turns for break-even calculation
  min_history_tokens: 12000    # ignore short sessions below this history size
  min_savings_usd: 0.02        # minimum projected USD savings over horizon
  min_savings_pct: 15.0        # minimum % savings over horizon
  drift_threshold: 0.72        # topic-pivot score threshold (0.0–1.0)
  cache_ttl_seconds: 300       # cache lifetime to assume when it is not known
  write_handoff_pak: true      # save Handoff Paks under <home>/paks/handoffs/checked/
```

Environment variable overrides:

- `TOKENPAK_REROUTE_ENABLED=1|0`
- `TOKENPAK_REROUTE_MODE=off|advise|enforce`
- `TOKENPAK_REROUTE_SUBAGENTS=enforce|advise`
- `TOKENPAK_REROUTE_HANDOFF_MODE=advise|confirm|auto`
- `TOKENPAK_REROUTE_HORIZON_TURNS=6`
- `TOKENPAK_REROUTE_MIN_HISTORY_TOKENS=12000`
- `TOKENPAK_REROUTE_MIN_SAVINGS_USD=0.02`
- `TOKENPAK_REROUTE_MIN_SAVINGS_PCT=15.0`
- `TOKENPAK_REROUTE_DRIFT_THRESHOLD=0.72`
- `TOKENPAK_REROUTE_CACHE_TTL_SECONDS=300`
- `TOKENPAK_REROUTE_WRITE_HANDOFF=1|0`

An unknown mode, for example `enforced`, counts as `advise`: no request is paused. An unknown value of `reroute.subagents` counts as `enforce`, the default: sub-agents are still paused. For both, the user then sees the setting, the value and the valid values:

- for the variable and the file: in `tokenpak doctor`, `tokenpak config doctor`, `tokenpak start`, `tokenpak restart` and, for the one that applies, in one line of the proxy log at start.
- for the file alone: in `tokenpak config validate`, `tokenpak validate-config FILE`, `tokenpak config-check FILE`, `tokenpak home validate` and `tokenpak diagnose`. These commands do not check variables.

A value that is not a short plain word is not shown. `off` can stand with or without quotes. The variable wins over the file, also when its value is empty or unknown.

---

## Handoff preference

`reroute.handoff_mode` sets what the HTTP `402` of a held request offers besides `yes` and `no`:

| Value | What the `402` adds |
|-------|---------------------|
| not set | Nothing. The answer is the same as in earlier versions. |
| `advise` | The command that previews a handoff to a new session. |
| `confirm` *(written by a new setup)* | The same. If the forecast for the held request says `reroute`, also the estimated saving, how many requests the handoff lists to choose from, its size, and the command that confirms the transfer. |
| `auto` | Not available in this version. It works as `confirm` and says so. |

- `reroute.mode: off` wins over each value: the `402` then adds nothing. `tokenpak reroute transfer` still works when you type it.
- Each command that makes the first configuration file writes `confirm`: `tokenpak setup`, `init`, `config init`, `home init`, `config set` and `doctor --fix`. An existing file does not get it, also when one of these commands replaces the file. `setup` and `init` then keep the value that it has. Without a configuration file the `402` offers nothing: run `tokenpak config set reroute.handoff_mode confirm` if you want the offer. `tokenpak doctor` names this command in one line while the setting is absent, with or without a file. It has no such line with `reroute.mode: off` or when the file cannot be read.
- A value that is not known is an error in `tokenpak config validate`. The proxy then uses `advise`.
- `tokenpak reroute status` shows which preference applies and why.
- The `402` offers nothing for a request without a thread name while a request of a named agent thread of the same session is held. The guard refuses a reply to it until the named one is answered.
- TokenPak starts no client and sends nothing by itself. The commands name the database and the handoff folder of the proxy, so they do not depend on the folder or the variables of your terminal. On Windows they are for PowerShell: Git Bash and `cmd` read some paths in another way. The one confirmation is the command that you run, see [Move a held request into a new session](#move-a-held-request-into-a-new-session).

The `402` never repeats text of your request. For a held request above 2 MiB it has only the preview command, because TokenPak then makes no forecast. The limit covers the forecast only: the hold and the preview still read the whole request. The forecast and its handoff also have a time budget of 0.25 seconds. It is no guarantee: TokenPak looks at the time between the steps, and a step that has begun ends first. So the answer can come a little later than that. The credential check is the longest step. It starts only in the first half of the budget, so a recommendation can also be missing when less than 0.25 seconds have passed. When the budget is used up, the `402` has only the preview command and says `No recommendation: the forecast for this request takes too long`. The same goes for a request with more than 100,000 characters that you typed or pasted yourself. The hold, its price and each answer to it stay the same, and the preview command has no time limit. The first forecast of a process can also load the vocabulary of the token counter from the disk, outside the budget. TokenPak downloads none for it: without a copy on the disk it counts four characters as one token. When `reroute.mode: enforce` pauses a request, the answer keeps its own two choices and offers no transfer. If the forecast fails, or if the credential check refuses the handoff, the answer stays as it is without a preference. If your request had `[TPK: reroute=skip]`, TokenPak does not recommend a new session for it.

Measured on Windows 11 with a 13th-generation Intel desktop processor, Python 3.12.11 and tiktoken 0.14.0, with 40 first holds of a Codex conversation for each size, while other programs ran:

| Size of the request | Time to the `402` with `advise`, median (95%) | With `confirm`, median (95%) | With a recommendation |
|---|---|---|---|
| 100 KB | 38 ms (57 ms) | 58 ms (81 ms) | 40 of 40 |
| 250 KB | 63 ms (82 ms) | 108 ms (125 ms) | 40 of 40 |
| 500 KB | 103 ms (126 ms) | 201 ms (221 ms) | 40 of 40 |
| 750 KB | 142 ms (165 ms) | 285 ms (308 ms) | 40 of 40 |
| 1 MB | 201 ms (253 ms) | 379 ms (510 ms) | 36 of 40, in two other runs 11 and 8 of 30 |
| 1.9 MB | 369 ms (438 ms) | 549 ms (642 ms) | none |

The aim of at most 100 ms for the forecast is not met above about 500 KB. On a slower computer, only smaller requests get a recommendation.

---

## What a Handoff Pak holds

The preview (`tokenpak reroute pack`, the local endpoint and the `402` answer) and the saved file use the same selection:

- **Your requests.** The first one and the four newest ones, and up to three later messages that add to the newest one, the latest of them first. If there are more, the handoff says how many it leaves out. A reply such as `yes`, `no`, `stop` or `[TPK: allow=once]` is not listed, also when the client puts the reply into the message of an earlier request. If you wrote one after the first listed request, a notice says that some of your words are not listed. A short request such as `Run pytest` is kept.
- **Progress.** The last statements of the assistant, marked as not verified, and the names of tool calls that have a recorded result.
- **Limits, unfinished work and uncertain tool effects.** Limits that you wrote, open items of the last plan, and tool calls that have no result or returned an error. Check these calls before you repeat them.

TokenPak omits the handoff when its credential check finds a credential and replaces the e-mail addresses and US phone numbers that its rules find. The rules do not find each form, and with `TOKENPAK_DLP_PII_EMAIL=0` e-mail addresses stay. It leaves out reasoning, tool output, tool arguments and earlier approvals. A tool call shows only its name with a file, a description or the names of the programs.

The handoff never chooses the task, also when there is only one request. Only you know whether a request is finished, stopped or replaced. The handoff says `Not selected`, lists the requests in their order and asks the reader to let you choose. You can also answer "none of these". If no request is visible, it says `Not selected. No request is visible.` and lists nothing.

- **For programs.** `reroute_metadata.objective_status` is always `needs_selection`, `next_task` is empty, and the requests are in `candidates`. `objective_reason` says what the list looks like (`single_request`, `request_with_additions`, `several_requests` and others) or that an instruction changed. It never says that a task was selected. TokenPak holds back the portable Pak of each handoff and sets `authorization_required`. The text in `seed_prompt` needs no such check. For the Pak, give `tokenpak reroute pack` the files `--reader-capabilities` and `--authorization-record`, and the session with `--session`.
- **Private instructions.** A handoff leaves out the instructions of your client and says so. Claude Code and Codex send such instructions with each request.
- **Words at a tool call.** Claude Code marks what you type when you refuse a tool call or while the agent works. The handoff lists these words too. They take no earlier request out, and they give no permission. The same is true for such text of the client that you quote.
- **Shell commands.** A command that you run with `!` in Claude Code or Codex is not listed. What it writes never counts as your words, so it takes no request out and gives no permission.
- **A withdrawal or a new task.** A message of its own such as `Don't deploy.` takes the earlier requests out: the handoff then says `Instructions changed`. To start a new task clearly, begin with words such as `New task:` or `Switch gears to`. The handoff then does not list the earlier requests.
- **Permissions.** Words that give a permission, such as `You can deploy build 42` or `I allow you to deploy`, are not listed. If the sentence also asks for something or holds a question, only the permission is left out: of `Run the tests, but you may deploy`, the handoff lists `Run the tests`. Of `Go ahead and fix the parser`, it lists the request without `Go ahead and`. The same notice says so. A limit such as `You can only edit files in src/` or `You may use nothing but pytest` is no permission, so it is listed as you typed it. A permission with the limit in a later part of the sentence, such as `You may deploy, but not to staging`, is left out. If a Responses request shows that you did not approve an MCP tool call, a notice says that too.

If a later request of the same session shows no task, for example only `yes`, TokenPak normally keeps a saved handoff that already holds a task or candidate requests. It can still replace it, for example if the request has private instructions or withdraws a permission.

---

## CLI Usage

```bash
# Inspect active config and scan recent monitor.db sessions for saveable reroutes
tokenpak reroute status --hours 24

# Simulate warm vs. expired vs. off-topic break-even economics offline
tokenpak reroute simulate --history-tokens 80000 --cache expired
tokenpak reroute simulate --history-tokens 95000 --cache warm --drift 0.85

# Evaluate a live session or /v1/messages JSON payload and print a Handoff Pak
tokenpak reroute check --request-json request.json --pack

# Generate and save a validated Handoff Pak (.pak.json)
tokenpak reroute pack --request-json request.json --out handoff.pak.json
```

---

## Move a held request into a new session

When TokenPakGuard holds a request, you can continue its task in a new session instead of sending the large request. The hold must still be open (10 minutes by default).

```bash
# 1. List the open holds. The 402 answer also names the hold in `pending_id`
tokenpak reroute transfer

# 2. Preview the handoff. This sends nothing and changes nothing
tokenpak reroute transfer --hold-id tpg_0123456789abcdef --destination new-session

# 3. Run the command that the preview prints. It ends with --confirmation-digest ... --confirm

# 4. Show the confirmed handoff again
tokenpak reroute transfer --hold-id tpg_0123456789abcdef --retrieve
```

The confirm closes the hold, so the old request can no longer be sent, and prints the handoff. Paste it into a **new session**, or ask the agent there to call `load_pak` with the hold ID. A new conversation in the old session is not enough, because an `allow=15m` or `allow=session` approval counts for the whole session. `--destination` is a name that you choose. TokenPak refuses the ID of the held session, but it cannot check where you paste the text.

- **The digest binds the preview.** It covers the hold, its expiry, the handoff text and the destination. If one of these four differs, the confirm is refused and the hold stays as it was. The handoff has no estimate of the saving, because that depends on the time and your usage. Only the `402` shows one. The handoff says `savings not estimated`, or nothing about it after a change of topic.
- **Decline or cancel.** Without a confirm the hold stays open, and `yes` still sends the request. `--cancel` ends the hold and the approvals of its session.
- **No task.** If the handoff lists no request, the confirm is refused and the hold stays open.
- **Gemini.** A held request in Google's own format (`generateContent` or `streamGenerateContent`) moves in the same way. TokenPakGuard holds such a request only if your client sends a header that names its session, for example `X-TokenPak-Session`. `tokenpak gemini` (with Gemini CLI or Antigravity) and `GOOGLE_GEMINI_BASE_URL` alone send no such header. Then a request above a limit gets a `402` without a hold, and there is nothing to move. If the request names `cachedContent`, the handoff says that earlier messages or files are missing.
- **A failed delivery.** If the file of `--out` cannot be written, the hold is closed, but the handoff is saved. The command prints it, and `--retrieve` shows it again. `--json` and `--out` need `--reader-capabilities` and `--authorization-record`, because you have not chosen the task yet. The plain output does not.
- **Approvals.** None move to the new session.
- **Spending.** The preview shows the recorded cost of the held session. This total stays with the old session. A session limit (`session_block_cost_usd`) starts again in the new session. Rolling limits continue.
- **The same request again.** If the old session sends the full request again after a transfer, it gets a new hold and a new question. A `yes` to it can repeat work that has moved.
- **An older version.** It does not send a transferred request either.

A confirmed handoff stays in `transfers` in the folder of the checked handoffs until you delete it. If a confirm stops before it closes the hold, the hold stays open and a file with the handoff text can stay. A later confirm removes that file after the proxy has recorded the end of its hold. It removes only a file that TokenPak made under that exact name, never a copy. If `--transfer-dir` names another folder than the one in your settings, an unfinished file `.tpk-handoff-*.tmp` stays until you delete it.

---

## Cache lifetimes

A cached prefix expires a certain time after its last use. Reroute takes the lifetime from the cache markers of the request, or else from the last cache write that the provider reported in this session. `tokenpak reroute status` has no request, so it uses only the report.

The forecast for a request of the main conversation takes its size and model from the request itself. The history of the session counts only if the provider keeps it (`previous_response_id`, `conversation` or an `item_reference` in the input), or for a question without earlier messages. For the state of the cache, TokenPak uses the latest request of the same model in the session, whatever its size.

The usage database keeps the sub-agents and the main conversation under one session. The column `is_subagent` says who sent a request:

| Value | Sender |
|-------|--------|
| `1` | A sub-agent, as TokenPakGuard recognizes it from the headers |
| `0` | The main conversation of Claude Code 2.1.139 or later, or of Codex |
| empty | Not known: another client, an earlier Claude Code, or a request from before this column |

A request with `1` counts for the size, idle time and cache of a session only if the session has no other request. This is also true for `tokenpak reroute status`, `tokenpak reroute check --session` and the [session economics](REST_API.md#session-economics). The totals of tokens and cost count each request. A sub-agent without the mark, from before this column or of a client that does not name its sub-agents, can still hide that the cache of the main conversation has expired.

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

If you send both names of a field, the first one counts, unless it is `null`. A request from a web page, or from a program with the `User-Agent` of a browser, gets an answer, but TokenPak writes no file for it. The headers that mark a [sub-agent](#sub-agents-in-enforce-mode) count here too: the answer then comes from the question alone, and TokenPak writes no file for it. The companion tool and the SDK send no such header. A question about a session that has only one message does not replace the Handoff Pak that a live request of this session wrote. A live request replaces it, unless that request shows no task and the saved handoff of this session already holds a task or candidate requests.

### Credentials in a handoff

A handoff repeats text of your conversation in a file, in an answer and in a seed prompt. So TokenPak makes no handoff when its credential check finds something. The check reads the whole request, not only the part that the handoff repeats: the system text, all messages, tool calls and tool results, repeated fields, and directives such as `[TPK: ...]` that TokenPak removes before it sends the request. It reads four things: the text of the request, that text without its escapes, each value of the request alone, and the finished handoff with each of its values. It uses the rules of the DLP scanner, in each `TOKENPAK_DLP_MODE` and also with `TOKENPAK_DLP_ENABLED=0`. An e-mail address or a phone number alone does not stop a handoff. The check takes less than a second for most requests of 5 MB. A request with hundreds of thousands of different values that each have a word such as `password` or `token` can take about 10 seconds.

After a finding, or when the check or the build fails, there is no file and no `seed_prompt`. `reasons` has `handoff_omitted_by_credential_check`, and `model`, `session_id` and the file names in `topic_drift` are empty. The recommendation stays the same. For live requests, the proxy writes one line for each session and reason to its log, without text of the request. A small record takes the place of the older handoff file of the session, so nobody continues with an old task. If the record cannot be written, TokenPak deletes the older file, but only if its content is still the same. If it cannot delete the file, or another process has changed it, `reasons` and the log have `older_handoff_could_not_be_replaced`, and the file that is there can still be loaded. The record has a title, the reason, the time, and whether a live request made it. TokenPak checks each conversation again. While the credential is still in it, also an example key in a document or a test, there is no handoff. After you rewind or compact the conversation, or start a new session, handoffs can come again. A request that a scan or a limit refuses gives no handoff.

The check reads each text alone. If a password or key is split over several messages, or over several parts of one message, the check does not find it, and the parts can be in the handoff file, in the answer and in the seed prompt. The check knows only what the scanner knows. It misses, for example, a password without a name before it, and a short key such as `X-TokenPak-Key:` with 12 characters, so keep the files private. On Linux and macOS only your user can read a file. On Windows a file has the access rights of its folder: a folder that TokenPak makes with a recent Python is private, and an older one has the rights of your TokenPak home.

The name of an automatic file has a digest of the session ID, not the ID, so each session has its own file. `latest` and the session ID find a handoff. The name of its file and the ID of its Pak do not. A file that cannot be read, or that is no regular file, is listed as not readable, and no older file takes its place. `count` in the listing has only the handoffs that are shown.

TokenPak writes and reads checked files only in `<home>/paks/handoffs/checked/`, or in `checked` in the folder that you set. Versions up to 1.37.1 did not check handoffs. They wrote files in the folder above `checked` and cannot find the new files.

`tokenpak cleanup --apply` deletes an automatic handoff 30 days after TokenPak wrote it. A later handoff of the same session starts the 30 days again. Without `--apply` the command only lists what can go. It looks only at the files that TokenPak names itself (`reroute_*.pak.json`) in `<home>/paks/handoffs/checked/`. Confirmed transfers, files that you made or renamed, links, files without a readable time and files in a folder that you set stay until you delete them. If you edit an automatic handoff, save it under another name: under its own name it still counts as automatic.

TokenPak leaves those older files untouched. Because they can contain credentials, `GET /v1/paks/handoffs` (in `older_files`) and the companion report only their count and location. Neither `latest` nor a session ID finds an older handoff. To use one, open the file yourself. To remove them, delete only the `reroute_*.pak.json` files in `<home>/paks/handoffs/` and replace any credentials they contained. Keep the `checked` folder. Run `tokenpak reroute status` to find it.

While the proxy runs, each program on this computer can read the saved handoffs at `GET /v1/paks/handoffs`. To prevent this, set `TOKENPAK_PROXY_KEY` in the environment of the proxy and start the proxy again. Then a request needs the same value in the header `X-TPK-Key`. The web dashboard shows the handoffs then only if it asks for its [access token](configuration/proxy-auth.md#token-of-the-web-dashboard). The key protects this address, not the files: a program that can read your files can read the handoffs there.

`TOKENPAK_REROUTE_WRITE_HANDOFF=0` stops automatic files. TokenPak still checks a `seed_prompt` in the response. `tokenpak reroute pack --out` still writes the file you request if the check finds nothing. That file has the access rights you or the folder gave it.

### Response Headers (live proxy & endpoint)

- `X-TokenPak-Reroute`: `continue` | `warn_reroute` | `reroute`
- `X-TokenPak-Reroute-Mode`: `advise` | `enforce`
- `X-TokenPak-Reroute-Cache-State`: `warm` | `expired` | `cold`
- `X-TokenPak-Reroute-Drift`: `on_topic` | `partial_shift` | `topic_pivot`
- `X-TokenPak-Reroute-Savings-USD`: projected net USD savings over the horizon
- `X-TokenPak-Reroute-Break-Even-Turns`: first turn where cold-starting beats continuing
- `X-TokenPak-Reroute-Handoff-Path`: local path to the generated Handoff Pak (when written)

### Advisory headers on a replay

In `advise` mode, a successful replay can return `X-TokenPak-Reroute` headers for the stored request. The forecast uses the held model and conversation. Replays never create a new handoff file. If the advisory forecast is unavailable, the approved request can still proceed without those headers.

### Approving a held request in `enforce` mode

If TokenPakGuard already holds a request, it checks the current reroute policy on the stored request before sending it. This includes holds found after a model change. A plain `yes` approves the spending question alone. If a new reroute pause also applies, the original request stays pending and the HTTP `402` pause carries the same `X-TokenPak-Reroute*` headers (including `X-TokenPak-Reroute-Mode: enforce`) computed on the held request, without `X-TokenPak-Reroute-Handoff-Path` because replays never write a handoff file.

If the usage database path cannot be resolved while forecasting a held request, TokenPak evaluates the pause without history so `enforce` still produces the normal pause when applicable. If the forecast still fails, TokenPakGuard keeps the hold pending and returns HTTP `402` naming `[TPK: allow=once reroute=skip] continue` as the way out.

Reply `[TPK: allow=once reroute=skip] continue` to proceed once, or `no` to cancel. This combined reply deliberately requires a single-use approval. Neither `allow=15m` nor `allow=session` resolves this pause or grants ongoing approval through it. Mandatory limits still apply.

### Inline Bypass in `enforce` Mode

This is for the main conversation. In a sub-agent these words do not skip the pause, see [Sub-agents in `enforce` mode](#sub-agents-in-enforce-mode).

When `reroute.mode: enforce` pauses a request with HTTP `402`, either start a fresh session, or prepend `[TPK: reroute=skip]` (or `[TPK: allow=once]`) to the latest user message to continue the current session. The answer has a `seed_prompt` for the fresh session in its data, unless the [credential check](#credentials-in-a-handoff) found something or could not finish. Then there is no handoff, and the text says so. Claude Code and Codex show only the text, so write a short summary there. This works the same for Messages, Chat Completions and Responses requests, including a Responses `input` string. TokenPak strips the `[TPK: ...]` prefix before forwarding upstream. Claude Code merges your next message into the one that was paused; the directive also works there, but the model then sees its text.

### Sub-agents in `enforce` mode

With `reroute.mode: enforce`, a sub-agent can be paused too, and nobody can answer there. TokenPak recognizes a sub-agent as TokenPakGuard does: Codex sends `x-openai-subagent: collab_spawn` or `review`, and Claude Code sends `X-Claude-Code-Agent-Id`.

- Text of an agent is no decision of yours. `[TPK: reroute=skip]`, `[TPK: allow=...]` and `[TPK: bypass]` in a request of a sub-agent do not skip the pause.
- The HTTP `402` for a sub-agent has `retryable: false` and `bypass_directive: null`. The lead agent sees its text. It says what works: start a new sub-agent with a short summary of the work so far or with a smaller task. The `seed_prompt` is only in the data of the answer, which Claude Code and Codex do not show. To start the same task again unchanged does not help.
- The forecast for a sub-agent takes its size, model and cache state only from its own request, in each mode. The expected length of an answer comes from the recent requests of all sessions with the same model. Without any, it is 500 tokens, or the output limit of the request if that is lower. The usage database does not say which sub-agent sent a request, so the session does not count for a sub-agent. For the same reason TokenPak cannot see that the cache of a sub-agent has expired. A request with cache markers counts as warm, also on its first turn. If the provider caches without markers, a request with an earlier turn counts as warm. Each other request counts as cold.
- To let sub-agents go on, set `reroute.subagents: advise`. Their requests are then sent as with `mode: advise`, with the headers and the saved handoff, and the recommendation is only recorded. The main conversation is still paused. The setting changes nothing in the modes `advise` and `off`.
- Each pause of a sub-agent is a `reroute_pause` row in the [audit log](tokenpak-guard.md#monitoring--audit) of TokenPakGuard, and each request that `reroute.subagents: advise` let go in place of a pause is a `reroute_advice` row. Codex repeats a paused request some times, and each repeat has its own row. The record is best effort: if the row cannot be written, the answer to the request stays the same.
- A request without one of these headers, with an empty `X-Claude-Code-Agent-Id`, or with another value of the Codex header counts as the main conversation.

The limits of TokenPakGuard count in each case.
