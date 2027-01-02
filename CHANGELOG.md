# Changelog

All notable changes to TokenPak are documented in this file.

This project follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.42.1] — 2027-01-02

The local dashboard no longer shows an unknown value as zero, and it says what each cost is. `tokenpak uninstall` says when something of TokenPak stays in the files of Codex. There is no new setting, and no stored data changes. The [release log](docs/release-log/v1.42.1.md) has the details.

### Fixed

- The dashboard shows failed sends at the retry boundary apart from the errors in the ledger, and zero errors are no longer green. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- The dashboard names cost and cache value as amounts at list rates, shows the part that is marked as subscription use, and in each window names the cache reads of TokenPak, the client, the provider and unknown origins. Their sum is the number of cache reads of the card. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- The dashboard no longer counts a request without a valid price as 0 USD, and it says that a model without a listed price counts at default rates. It shows the cost as a lower bound or as unknown, and Recent Requests and Top Sessions show each missing price, token count and latency as unknown. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- The dashboard says "Incomplete" when the cache audit skipped requests, and it says when the proxy could not read its preferred request ledger. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- The guard card counts all events of the window, including stops by a rolling or durable cap. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- Top Sessions follows the selected window and shows the 20 sessions with the highest estimated cost. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- A reroute scan without a time window reads the newest 100,000 answered requests with a session instead of the 2,000 oldest, and the dashboard and `tokenpak reroute status --all` name the period. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- The dashboard shows a store that it cannot read as unknown or unavailable instead of zero, also a folder in the place of a store and a time window on a ledger without request times. `tokenpak reroute status` does the same for the request ledger, also for a damaged one in `TOKENPAK_DB`. When the proxy stops, the number of requests in flight is unknown. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- `tokenpak uninstall` and `tokenpak codex uninstall` end with 1 and say so if a damaged `hooks.json` of Codex still has hooks of TokenPak. This includes a file with the name `hooks` twice, and a hook that an edit moved to a wrong place. Before, they ended with 0. ([#990](https://github.com/tokenpak/tokenpak/pull/990))
- If Codex is missing or does not answer, `tokenpak uninstall` looks for the TokenPak server in `config.toml`. If the entry stays, it ends with 1 and names the entry and the file. Before, it ended with 0. ([#990](https://github.com/tokenpak/tokenpak/pull/990))
- An uninstall after a stopped uninstall removes the empty skill folders that the first one left. ([#990](https://github.com/tokenpak/tokenpak/pull/990))
- `tokenpak uninstall` names a permission of an old version that stays in the settings of Claude Code before it changes them. So the warning is there also if the uninstall is stopped. ([#990](https://github.com/tokenpak/tokenpak/pull/990))

### Compatibility

- `/v1/guard/summary` gives null instead of 0 for counts that cannot be read, `/v1/dashboard/summary` gives null for a cost without any valid price, `/metrics/dashboard` gives null for an unknown cost, token count or latency of a session and orders its sessions by estimated cost, and `/v1/cache-audit` gives an error for a time window on a ledger without request times. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- `tokenpak uninstall` and `tokenpak codex uninstall` end with 1 when hooks or the server entry of TokenPak stay in the files of Codex, also when Codex does not answer within 10 seconds while the entry is in `config.toml`. ([#990](https://github.com/tokenpak/tokenpak/pull/990))

### Known issues

- Cost reports cover answered requests. A request without an answer is not in them, and the provider may charge for it. ([#989](https://github.com/tokenpak/tokenpak/pull/989))
- On Linux and macOS, TokenPak makes a settings file private (mode 600) when it changes it: the files of Claude Code, Gemini, Antigravity, Aider, Continue and Cursor, and the `config.toml` of Codex. The file stays private after a revert or an uninstall. If another account needs to read it, set the mode again yourself. Earlier versions do the same. ([#990](https://github.com/tokenpak/tokenpak/pull/990))
- The [release log](docs/release-log/v1.42.1.md#known-issues) has the full list.

## [1.42.0] — 2027-01-01

When TokenPakGuard stops a request, it now says which limit applied, with its numbers, and that nothing was sent. A limit or an estimate that you send alone while a request is held now counts for your next approval. Codex says once when a conversation is nearly full. Texts that you share between agents are checked for provider keys, and a Pak can have an end. The [release log](docs/release-log/v1.42.0.md) has the details.

**Read this before you upgrade:**

- **You approve with a limit that TokenPak cannot read:** `[TPK: allow=once max=100k]` or `max=5$` sends nothing now. Before, it sent the request without a limit. Write `max=100000_tokens` or `max=$5`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- **You send `[TPK: estimate]` alone while a request is held:** a later `yes` sends nothing then. Reply `[TPK: allow=once]`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- **You send `[TPK: allow=session]` alone while no request is held:** it approves nothing then. Write it in front of your question, in the same message. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- **A script uses `tokenpak pak create --ttl`:** the value must be a duration, such as `12h`, `7d` or `2w`. After its end, the Pak cannot be exported. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- **You use `tokenpak cleanup --apply`:** it now also deletes the automatic handoffs of Session Reroute in the TokenPak home that were written and last changed at least 30 days ago. `tokenpak cleanup` lists them first and deletes nothing. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- **You use Codex on Windows with the session mode `workspace` or `isolated`:** `tokenpak codex` refuses these modes at the start. They never worked there. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

### Added

- A refusal of TokenPakGuard says which limit applied, with its numbers, what the estimate is made of, and whether something was sent. The field `explanation` has the same facts for programs. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The dashboard and `GET /v1/guard/summary` show why a request was warned about or refused. The answer after a warning has the header `X-TokenPak-Guard-Notice`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- TokenPak says once in Codex that a conversation is nearly full, at 80% and at 90% of the window that Codex reports. It blocks nothing. `TOKENPAK_COMPANION_SHOW_COST=0` turns it off. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak context store withdraw` ends the grant of one writer for a stored object before its time, and removes the text. The text stays while another writer or a signed handoff shares it. If another program reads the store at that moment, the text goes at the next use after that. The command says which of these it is. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

### Fixed

- `[TPK: max=...]` or `[TPK: estimate]`, sent alone while a request is held, now counts for a later `yes`. The held request is sent only within the lowest limit, and after an estimate a `yes` sends nothing. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- An approval with a `max` that TokenPakGuard cannot read, such as `[TPK: allow=once max=5$]` or `max=100k`, no longer sends the request without a limit. Nothing is sent, and the answer names the value and shows a correct form. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- When several `[TPK: ...]` are at the front of a message, the `max` of each one counts, and the lowest one applies. Before, only the first one counted. The same is true for more than one `max` in one directive, where the last one counted. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- Each `[TPK: ...]` at the front of a text of your newest message is removed before the request goes to the provider, also with TokenPakGuard off. Before, only the first one was removed, and with TokenPakGuard off none, so the provider got the others with their reasons. In a client that sends its history again, older messages still have theirs. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- A message with only a `[TPK: ...]`, while no request is held, sends nothing. TokenPak answers it itself and asks for your question. A hard limit answers first. Before, an empty text or the directive itself went to the provider. With TokenPakGuard on, `estimate` and `cancel` have answers of their own, as before. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- When you used a reply such as `yes` before, TokenPakGuard now offers an approval that still works. Before, it offered the same reply again and refused it. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- An approval that TokenPakGuard refuses is now in its log and in the summary, and a `max` of 0 stays in the log. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- A refusal no longer offers an approval that cannot release the request. A refusal by durable reservations offers only what can. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- When TokenPakGuard cannot write its records, its refusal now also reaches a client that is still sending a large request. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- Two proxies that open the same new guard store or usage database at the same moment no longer refuse a request because of that. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- A request with text that UTF-8 cannot write, such as half of a surrogate pair, keeps its compression. Before, it went on uncompressed, and the proxy reported a fault. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- With `spend_guard.rolling_caps` off, the proxy kept the agent of each session in memory until it stopped. It now forgets sessions that are older than the window. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The preview of a transfer to a new session says that a session limit starts again there and that rolling limits continue. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak agent handoff create` keeps the text of `--next`, and keeps a URL or a Windows path in `--ref` whole. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- On Windows, `tokenpak codex uninstall` no longer calls the TokenPak folder unsafe, and removes the skills of TokenPak. On each system, it keeps them while a private Codex home in a TokenPak folder that is still read can use them. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- With `TOKENPAK_DLP_MODE=warn`, the log of the proxy has a warning when the secret scan fails and the request goes on unread. Before, there was only a line in the debug log, or none. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

### Changed

- Above your own `max`, TokenPakGuard says that the request will not be sent with this limit, and offers only what works. `explanation.state` is then `hard_stop`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak cleanup --apply` deletes the automatic handoffs of Session Reroute in the TokenPak home that were written and last changed at least 30 days ago. Without `--apply` it only lists them. Confirmed transfers, files that you made or renamed, and files in a handoff folder that you set stay. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The guides and the tool description of `load_pak` say what `verified` means in its answer: the signed manifest of a handoff, its scope and the authorization, and not the bytes of its artifacts. `resolve_ctx` checks those. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The guides say which requests TokenPakGuard does not check, such as embeddings, images and files, and that the secret scan reads no headers. The storage policy says what stays in records of earlier versions and in older copies. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak pak create --ttl` sets the end of the Pak. After that time, `tokenpak pak export` refuses the Pak. A Pak from an earlier version keeps its note and has no end. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

### Compatibility

- `tokenpak pak export` refuses a Pak with an unknown privacy class, also with `--allow-secrets`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak pak create --ttl` refuses a text that is no duration, for example `1 month`, `1y` or `30m`. Earlier versions kept any text as a note. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- An approval with a `max` that TokenPakGuard cannot read, such as `[TPK: allow=once max=100k]`, is refused. Earlier versions sent it without a limit. Write `max=$5` or `max=100000_tokens`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- An approval for a longer time, such as `[TPK: allow=session]` or `[TPK: allow=15m]`, sent alone while no request is held, no longer starts. Write it in front of your question. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- After `[TPK: estimate]` alone, a later `yes` no longer sends the held request. Use `[TPK: allow=once]`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- On Windows, `tokenpak codex` refuses the session modes `workspace` and `isolated` at the start, with one line that says what to do. `tokenpak codex uninstall` does this too while such a mode is set. These modes never worked there: they stopped with "Permission denied". Linux, macOS and WSL do not change. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

### Known issues

- An approval answers a limit that is in the question itself. So a plain `yes` sends a request that was held because of its own `max`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- A `max` that TokenPakGuard cannot read has no effect on a new request without an approval. Only your other limits count. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- A `[TPK: ...]` ends at its first `]`, also between quotes, as before. What is behind it goes to the provider, and a `max` there does not count. Write no `]` in a `reason`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- Shared texts that were stored before the update are not checked again. In the default scan mode, a password alone in a shared text is stored. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The [release log](docs/release-log/v1.42.0.md#known-issues) has the full list.

### Security

- Agent handoffs, templates, blocks of the shared vault and stored objects with a complete key are refused before they are stored. In Python, this is a `ValueError`. A refusal does not repeat the text. In the default mode, a password alone is still stored. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- `tokenpak home migrate` now takes signed handoffs together with their revocations and texts. Before, it left them out, so a handoff that was revoked in the old home could stay valid in the new one. If you migrated with an earlier version and use signed handoffs, run `tokenpak home migrate` once more, and then with `--apply` if it lists `ctx_store.db`. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The WebSocket server that you can start in your own code scans the text again after compression, except in the mode `warn`. No `tokenpak` command starts it. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The errors of `tokenpak pak create`, `pak export` and `context store` leave out a key that was typed as a name or a path. ([#985](https://github.com/tokenpak/tokenpak/pull/985))
- The lock file of the JavaScript SDK has glob 15.0.20. Older versions have an advisory of medium severity (GHSA-ph72-6qx5-m2gq). Only the test tools of the SDK use glob, and no published package has it. ([#985](https://github.com/tokenpak/tokenpak/pull/985))

## [1.41.0] — 2026-12-31

Session Reroute judges a sub-agent by its own request, and the text of an agent can no longer skip an enforced pause. A handoff lists your requests and lets you choose, and never names one as the task. The footers of Claude Code, Codex and Antigravity have the same form. In texts, guides and commands, the short name of the TokenPak Protocol is now TPK. The earlier name TIP still works. TokenPak stores less of your text, and `tokenpak uninstall --hard` also deletes your stored provider keys and names what stays.

**Read this before you upgrade:**

- **You use `reroute.mode: enforce` with sub-agents of Codex or Claude Code:** a directive in the request of a sub-agent no longer skips the pause. If your sub-agents must go on, set `reroute.subagents: advise`. `advise`, the default mode, pauses nothing, as before.
- **You use `TOKENPAK_DLP_MODE=redact`, or `block` with `TOKENPAK_DLP_PII_EMAIL=1`:** more requests with an e-mail address are refused, because the rule now also finds an address before a full stop. In `redact` mode this concerns only requests that TokenPak must not change, for example with a Claude subscription. `TOKENPAK_DLP_PII_EMAIL=0` turns the e-mail rule off.
- **A program of yours reads handoffs:** `objective_status` is always `needs_selection`, and TokenPak holds back the portable Pak of more requests. See "Compatibility".
- **You use `tokenpak uninstall --hard`:** it now also deletes the provider keys in `credentials.toml`. Copy them first, or add `--keep-data`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))

### Added

- **Session Reroute**
  - The setting `reroute.subagents: advise` (or `TOKENPAK_REROUTE_SUBAGENTS=advise`) lets requests of sub-agents go on in `enforce` mode and only records the recommendation. Without it, sub-agents are still paused. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak doctor` names the command that turns on the offer of a new session for held requests, while `reroute.handoff_mode` is not set. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Footers**
  - The default footers of Claude Code, Codex and Antigravity show when TokenPak last saw you send something, in your local time, for example `last-sent 7:20a`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **SDK**
  - The Python and TypeScript clients have a new method, `tpk_directive()` or `tpkDirective()`. It asks the proxy for its version and writes `[TPK: ...]` only if the proxy reads it, else the earlier form. It gives an error if the directive needs TokenPakGuard and the guard is off. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - In Python, `prepend_tpk_directive` puts a spending limit or an estimate also in front of a message that has only an image, a file or a tool result. It gives an error when no message can hold it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `SessionRerouteError` of the TypeScript SDK has `wireRetryable`, which says whether the proxy lets the same request pass. Its `retryable` stays `true` until a major version. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Uninstall**
  - In `tokenpak uninstall --json`, a step in `operations` can have the field `report`, with the lines that the text report shows for this step. It also has the reason when a step stops early. ([#981](https://github.com/tokenpak/tokenpak/pull/981))

### Fixed

- **Sub-agents**
  - The Session Reroute forecast for a Codex or Claude Code sub-agent takes the size, model and cache state only from its own request. Before, a new sub-agent with a short task could get the recommendation or the pause of a large main conversation. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - A new request of a sub-agent no longer causes a pause of a small request in the main conversation, and no longer hides that the cache of the main conversation has expired. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The status line, `tokenpak status`, the dashboard, the session economics and the `tokenpak reroute` commands show the main conversation, also after a request of a sub-agent. Totals and spending limits still count each request. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Handoff to a new session**
  - A handoff that leaves out the private instructions of Claude Code or Codex no longer says that instructions changed when they did not. It says that private instructions are left out. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The handoff of a held request says `savings not estimated`, where it showed a saving of 0 dollars that nobody had calculated. After a change of topic it still says nothing about a saving. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - When a possible credential stops a handoff, the text of the pause says so and tells you what to do. The text no longer refers to a `seed_prompt`, which Claude Code and Codex do not show. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - A handoff no longer lists a permission such as `I allow you to deploy` as a request, also behind a list mark, beside a question or with a limit after it. Of `Run the tests, but you may deploy`, it lists only `Run the tests`. It now lists a limit such as `You can only edit files in src/` as you typed it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The output of a shell command that you run with `!` in Claude Code or Codex no longer counts as your words. Before, a handoff could list it as a request of yours. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Held requests**
  - The HTTP 402 of a held request has each reply and each command on its own line. The offer of a new session no longer ends with the command, so you can copy it from Codex. The text also says that words after `[TPK: allow=once]` are not sent while the hold is open. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **TokenPakGuard**
  - In Claude Code, `[TPK: max=...]`, `[TPK: estimate]`, `[TPK: cancel]` and a plain `no` count in each message that you type when you refuse a tool call or while the agent works, also if the directive is your only text. Before, a limit there was lost. A `max` there approves nothing. It only lowers what you approve in your other messages. An approval there still does not count, and the answer to a held request says so. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `[TPK: cancel]` and a plain `no` also end a held request when the client sends background information or a file after them. `[TPK: cancel]` at the start of your text also counts when the client puts background information in front of it. Before, the hold and an approval of the session stayed open. Such a cancel lifts no limit of the message, and next to an estimate nothing is sent. An approval such as `[TPK: allow=once]` there still does not count. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - When TokenPak applies a limit from your newest text, the directive no longer goes to the provider, also when the client puts background information in front of it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - When the guard cannot start, a message with a limit, `estimate` or `cancel` is not sent, also when Claude Code puts its own words around it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - When the proxy takes out a directive or adds vault text, it no longer changes a number in the rest of the request. The escapes and spaces around a directive stay too, also when your text has an example such as `[TPK: ...]` in the middle of a sentence. TokenPak adds no vault text if a number would get another value, for example `1e400`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Session titles**
  - A notification of a background task no longer names a Claude Code session. The first prompt that you write does. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Codex**
  - `tokenpak codex uninstall` now also refuses beside a Codex that the Windows launcher or `tokenpak codex --receipt-only` started in the same Codex home, and beside one whose launcher was ended. On macOS, it no longer refuses because of a session that has ended. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - In the default mode, `tokenpak codex` waits up to ten seconds for a running uninstall in the same Codex home, and then stops with a message. Before, a new session could lose its hooks. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - An isolated or workspace session of Codex also starts when another launch of TokenPak made its folders first. If the TokenPak part for skills in a readable `config.toml` is damaged or there twice, the next start repairs it. If that would change a setting of yours, the file stays as it is, and TokenPak says so. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - In such a session, a TokenPak skill that you turn off in Codex stays off. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak codex` and `tokenpak permissions` keep the line ends of `config.toml` and change no example in a long text. `tokenpak permissions` also keeps a comment behind `approval_policy` or `sandbox_mode`, and it writes no file if nothing changes. If another setting would change, or the file is not readable, it leaves the file as it is and says so. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - If `hooks.json` has one name twice, `tokenpak codex` keeps a copy with all of its text and names it. The uninstall names this copy too. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Uninstall**
  - `tokenpak uninstall --hard` now also deletes the files with your provider keys, and these first. It also deletes the logs of `tokenpak prove`, `tokenpak test` and the proxy, recovery records, and files that a home migration archived. It names each path that stays. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak uninstall --hard` looks at each private Codex home on its own. A home with content that can be yours, such as your settings in `config.toml`, a login or notes, stays, and the report says why. Before, it was deleted. The TokenPak entries go, and so do the other homes. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak uninstall` keeps all your settings in `config.toml` and `hooks.json` of Codex. This includes a setting that Codex writes between the TokenPak lines, for example an MCP server or the trust of a project. Before, the uninstall and the next start of an isolated or workspace session deleted it. If a setting would get lost, the uninstall does not change the file and says what to do. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak uninstall` no longer stops for all clients when you changed the `AGENTS.md` of Codex. It takes out the TokenPak section and keeps your text. If the section itself was changed, it stays, the other clients are disconnected, and the report says what to do. If you moved a TokenPak sentence of five words or more in `AGENTS.md` or `GEMINI.md`, the sentence stays, and the report names it when the uninstall cleans that file. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak codex uninstall` no longer reports success while the section of `tokenpak integrate codex --default on` is still there. It names the command that removes it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - If a TokenPak command is stopped while it writes a settings file of a client, no text is lost. The next install or uninstall for this file completes it, if needed, and deletes the unfinished copy. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - After a stopped uninstall, the next one goes on. On Windows, you no longer need to delete `codex.pid`. The records that TokenPak left in the folders of Gemini CLI and Antigravity go too. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Privacy**
  - A handoff note with a complete provider key is refused. In each other journal entry, the key is replaced. This includes a key between marks, quotes or brackets. A client name with a key is left out. The scan mode `warn` and `TOKENPAK_DLP_ENABLED=0` turn this off. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - A first prompt that holds a password, a token or a key gives no session title. A later prompt can give it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The usage ledger stores the address of a request without its query. Only `?beta=true` stays. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - When nobody can read a shared object in the context store any more, each summary of it goes too, also that of another writer. If another process reads the store at that moment, the text goes at the next use after that. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The log of the proxy has no request address with a query and no headers, also at the log levels `info` and `debug`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - On Windows, only you, the system and administrators can read `credentials.toml`. An existing file gets these rights when you next add or remove a key. `tokenpak creds doctor` reports a file that other accounts can read. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - `tokenpak cleanup --policy` names each store with its real place and period, and says whether `tokenpak uninstall --hard` deletes it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Scan for secrets**
  - A settings file that is damaged, locked or half-written no longer gives a weaker scan mode. The scan keeps the mode that it read before, or uses `block`. Before, it used the default mode, so a password could go out although you had set `block`. This also applies to a damaged `config.json` of an earlier version. `tokenpak doctor` names the file. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The scan finds more complete keys: a key that is written with escapes in the name of a JSON field, or in a tool input, a tool result or metadata that looks like encrypted content of the provider, and a SendGrid, Google or AWS key with `_` or `-` directly after it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The scan reads a JSON request with a byte order mark. The WebSocket and async servers also read UTF-16 and UTF-32. Before, the scan could miss a key in such a request. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - A file name that starts like a key, for example with `glpat-` or `sk-proj-`, no longer counts as a key when it has words such as GitLab, OAuth2 or macOS. Before, the default mode refused the request. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The mode `redact` refuses a request with a complete key or another secret in the name of a JSON field, because it does not change names. Before, the request went out with it. An e-mail address, a phone number or a social security number that TokenPak finds in a name stays, and the request goes out, as before. Where TokenPak must not change the request, such a finding refuses it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Speed**
  - TokenPak looks up the full name of your computer only when a request needs it. A request with a name that starts with the name of your computer and a dot waits for the answer, as before. A request with each other unknown name is refused after at most 2 seconds. Before, it could wait 35 seconds on a Mac. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The redaction of a long list under a long field name, and a message with thousands of opening tags without an end, no longer take many seconds. The handoff of a conversation with one very long answer takes less time. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **E-mail addresses**
  - The e-mail rule now also finds an address before the full stop at the end of a sentence. It is replaced in a handoff, in a diagnostic report and in `redact` mode. On a route where TokenPak must not change the request, `redact` refuses the request. The rule does not find each form of an address, for example a quoted address with the full stop inside the quotes. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - The e-mail rule no longer takes image names with a pixel ratio, such as `@2x.png` or `@2x-dark.png` at the end, for an address. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **SDK**
  - The Python and TypeScript SDKs no longer show a directive that skips the pause of a sub-agent, because none does. If the proxy sends `bypass_directive: null`, the directive of `SessionRerouteError` is now empty. In Python, a `retryable` of `false` is kept too. An answer of an earlier proxy is read as before. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - In TypeScript, a `]` in the reason of a directive no longer lets the rest of the reason reach the provider. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Guides**
  - The guard guide says that `TOKENPAK_GUARD_BLOCK_TOKENS` holds nothing for a Claude model with a known window, and which setting to use there. ([#981](https://github.com/tokenpak/tokenpak/pull/981))

### Changed

- **Sub-agents**
  - With `reroute.mode: enforce`, a directive in a request of a Codex or Claude Code sub-agent no longer skips the pause of Session Reroute. The HTTP 402 for a sub-agent names what works there: a new sub-agent with a short summary or a smaller task, or the new setting. TokenPak writes each such pause to the audit log of TokenPakGuard, if the log can be written. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Handoff to a new session**
  - A handoff never names one of your requests as the current task, also when there is only one. It lists the requests and asks which one to continue. "None of these" is an answer too. The HTTP 402 says how many requests it lists. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - A handoff lists your first and your four newest requests and says how many it leaves out. It also lists what you typed when you refused a tool call or while the agent worked. If some of your words, such as `yes`, `no`, `stop` or a permission, are not listed, it says so. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Footers**
  - The footers of Claude Code, Codex and Antigravity have the same default row, with two spaces between the fields. `Sub Session` is the total at API prices for a subscription, and `API Session` the total for an API key. The total is rounded to cents, and the cost of the last turn is gone from this field. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
  - On Linux and macOS, the footer of Claude Code shows this row in place of the forecast line, as on Windows. The preset `economics` shows the forecast. The footer refreshes each 5 seconds. `TOKENPAK_STATUS_REFRESH_SECONDS` sets another interval, from 1 to 300. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **The name TPK**
  - Texts, guides, commands and SDK helpers say TPK where they said TIP. New names are `tokenpak status --tpk-cache`, `tpk_directive`, `prepend_tpk_directive`, `tpkDirective` and `prependTpkDirective`. The earlier names still work. The [release log](docs/release-log/v1.41.0.md#the-name-tpk) has the list. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- **Uninstall**
  - TokenPak never deletes an unfinished copy with a name from an earlier version, because it can be yours. Each uninstall report names these copies, and you can delete them yourself. ([#981](https://github.com/tokenpak/tokenpak/pull/981))

### Compatibility

- The HTTP 402 of Session Reroute for a sub-agent has `retryable: false`, `bypass_directive: null` and another text. In Python, `SessionReroutePayload.bypass_directive` is then `None`. The answer for the main conversation has the same fields as before. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- In the data of a handoff, `objective_status` is always `needs_selection`. The value `selected` no longer occurs, `next_task` is empty, and the requests are in `candidates`. `objective_reason` never says that a task was selected. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- `tokenpak reroute pack` and `tokenpak reroute check --pack` with `--json`, `pack --out` and `POST /v1/messages/reroute` no longer return the portable Pak for a request without system text, as already for Claude Code and Codex. They return `authorization_required: true` and the text in `seed_prompt`. The two commands still give the Pak with `--reader-capabilities`, `--authorization-record` and the matching `--session`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- For each handoff, `tokenpak reroute transfer` needs `--reader-capabilities` and `--authorization-record` for `--confirm --out`, for `--retrieve` with `--json` or `--out`, and for the `pak` in a preview with `--json`. A refused confirm leaves the hold open. The plain output needs neither. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- The text of an HTTP 402 for a held request has line breaks and other words. Read the fields, not the text, in a script. In the data of its handoff, `estimated_savings_usd` is `null`, not 0. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- A `--confirmation-digest` from a preview before the upgrade can be refused, because the text of the handoff is different. The hold stays open. Run the preview again. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- In Python, `prepend_tip_directive` and `prepend_tpk_directive` give a `TokenPakConfigError` when no message can hold a limit or an estimate. Before, the messages came back without it. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- The usage database gets the new column `is_subagent`. An earlier version ignores it. New rows have the address of the request without its query, except `?beta=true`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- If the settings file cannot be read and the proxy read no scan mode before, the mode is `block`, not `block-keys`. A request with a password or a phone number then gets HTTP 403. The answer names the reason. A mode in `TOKENPAK_DLP_MODE` still counts. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- `POST /tpk/v1/journal/{session_id}/entry` answers HTTP 400 with `credential_in_note` for a handoff note with a complete key. If it replaced a key in another entry, the answer has the field `redacted`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))

### Known issues

- With `reroute.mode: enforce`, a sub-agent is still paused although nobody can answer there, unless you set `reroute.subagents: advise`. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- TokenPak cannot see that the prompt cache of a sub-agent has expired. A request with cache markers counts as warm, also on its first turn. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- Requests from before the upgrade, and requests of a Claude Code before 2.1.139, have no mark in the usage database. A sub-agent among them can still hide that the cache of the main conversation has expired. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- If you send `[TPK: max=...]` or `[TPK: estimate]` alone in an ordinary message while a request is held, and then `yes`, the held request can be sent without the limit or the estimate. Send `[TPK: allow=once max=$5]` in one message. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- `tokenpak codex uninstall` can miss a Codex that starts at the same moment. Close Codex first. The [limits page](docs/KNOWN_LIMITATIONS.md) names the cases. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- The e-mail rule takes some names for an address, for example the SSH address of a Git server, or an image name with `@2x.png.bak` at the end. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- Session titles, notes and usage rows from before the update stay as they are. `tokenpak cleanup --policy` says how to delete them. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- A password under 8 characters, or one that looks like a plain word, can still be in a session title. In the default scan mode, a password alone in a note is stored. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- `tokenpak uninstall --hard` deletes whole folders of TokenPak, such as `cache`, `paks` and `templates`, also with files of yours in them. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- The [release log](docs/release-log/v1.41.0.md#known-issues) has the full list.

### Security

- In the mode `redact`, a request went out with an AWS secret key that only the name of its JSON field shows, for example in a tool input or in metadata. The default mode, `block-keys`, refused it. `redact` now replaces the key. It also refuses each request in which a complete key is left that `block-keys` refuses, for example in a signed thinking block. If you used `redact` and an AWS secret key can have been in a request, replace that key at AWS. ([#981](https://github.com/tokenpak/tokenpak/pull/981))
- The lock files of the two JavaScript packages now have js-yaml 3.15.3 and semver 6.3.2 and 7.8.6. js-yaml 3.15.2 had an advisory of high severity (GHSA-2xrw-5p2q-h55j). Only the test tools of these packages use them. They are in no published package, and you do not need to do anything. ([#980](https://github.com/tokenpak/tokenpak/pull/980))

## [1.40.1] — 2026-12-30

This is the first published version of 1.40. The tag `v1.40.0` exists, but 1.40.0 was never published: its release run stopped, because two test files needed FastAPI, which a plain install does not have. 1.40.1 repairs these tests ([#978](https://github.com/tokenpak/tokenpak/pull/978)). The program is the same.

TokenPak now needs Python 3.11 or newer. TokenPakGuard knows the context window of the GPT-6 and GPT-5.6 models, counts each hard stop as you wrote it, and refuses a Codex sub-agent at once in place of a hold that nobody can answer.

**Read this before you upgrade:**

- **You use Python 3.10:** stay on 1.39, or install Python 3.11 or newer first.
- **You use plain `codex` with only `OPENAI_BASE_URL`:** Codex CLI 0.119.0 and later ignore this variable, so your requests did not go through TokenPak and had no limits. Start Codex with `tokenpak codex`, or run `tokenpak integrate codex` to see the line for its settings.
- **You set limits yourself:** run `tokenpak config validate` after the upgrade. It names a hard stop below its hold and each value that is not valid.
- **You use a bundled recipe:** 47 of the 57 are gone. See "Compatibility". ([#977](https://github.com/tokenpak/tokenpak/pull/977))

### Added

- **TokenPakGuard**
  - `tokenpak cleanup --unfinished-spending` shows the spending records that never got a result and are older than 30 days or the longest window of your limits, whichever is longer. It deletes them only with `--apply` and your yes. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - `tokenpak doctor`, the TokenPakGuard tab of the dashboard and `GET /v1/guard/summary` show which token limits apply to the models that you used last. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - The audit log of the guard has the cause of each hold: a question, a tool result, a retry or unknown. The row of an approval names the request that it released. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - An optional setting, `estimate_pairs.enabled`, records how far the estimates of the guard were from the token counts of the provider. It is off by default, stores no text, and changes no decision. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Guides**
  - The deployment guide has optional systemd settings that show why a stop of the proxy hangs. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - The guard guide says when the guard uses a token count of the provider and when it only estimates. ([#977](https://github.com/tokenpak/tokenpak/pull/977))

### Fixed

- **Codex**
  - `tokenpak integrate codex` no longer recommends `OPENAI_BASE_URL`, which Codex CLI 0.119.0 and later ignore. It recommends `tokenpak codex`, and shows the line `openai_base_url` for the Codex settings as the manual way. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - Text in a Codex sub-agent can no longer approve or cancel anything, also not a `yes` that the lead agent sends to it. Its `max` and `estimate` still count. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Claude Code**
  - In a Claude Code sub-agent, a `max` in each text block of a message counts, and an `estimate` in the first or the last one. Before, only the first block counted. A sub-agent that repeats its `max` text and has grown above it is now refused, as in the main conversation. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Limits and costs**
  - A limit or time window that is not valid, such as `false`, `0.5` tokens, `.nan` or `"1d"`, no longer replaces a valid one. Until you repair it, the strictest valid value from the earlier settings counts. An earlier hard stop of 0 tokens counts as the built-in 1,000,000 there. The log names each value that is ignored. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - A finished answer counts in the cost reports and limits also when the client left before it arrived. This is for requests without streaming. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - The budget, its alerts and the reports no longer read a spend that is too large to add up as zero. The telemetry answers have `null` for such a total, not invalid JSON or an error 500. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - With durable reservations, a request is now recorded as not sent when every attempt to connect fails before the request is sent. This is for the accounting basis `priced_usage`. With `provider_tokens` such a request keeps its reservation open, as before. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Held requests**
  - With `reroute.handoff_mode: confirm`, the first answer to a large held request no longer waits for a long forecast. The forecast has a time budget of 0.25 seconds. When it is used up, the answer has only the command for a preview. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Cleanup and uninstall**
  - `tokenpak cleanup` and `tokenpak uninstall --hard` see a running proxy on any port, also one started with `tokenpak serve`. Cleanup changes no database when it cannot tell whether a proxy runs. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Dashboard and exports**
  - The exports of the dashboard have the stored times, tokens, costs and names. Before, the times were empty, the numbers were 0, and the export of a single trace had no names. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - On the engineering page, the CSV button and the sorting of the tables work. Refresh keeps a filter, and an empty filter no longer hides all traces. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Proxy**
  - A request stays as the client sent it when TokenPak would write a number in it in another way, for example `0.70` or a long decimal number. Before, the sorting of tools and the setting of cache marks could change such a number. This was only for API key clients with an old profile or without a settings file. Such a request now gets no cache marks of TokenPak, so it can lose the cache discount. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - Two clients that take turns no longer cause a false warning that the prompt cache becomes invalid. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Recipes**
  - The Python recipes use the parser of Python. They leave text unchanged that does not compile or has a line over 10,000 characters. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - Clear errors for a wrong group reference, an unusable `compression_hint` or `--ext`, and an input text together with an input file. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Windows**
  - `tokenpak usage` and other commands that read open databases at extended-length (`\\?\`) and network paths. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Other clients**
  - `tokenpak integrate aider --apply` writes settings that Aider accepts. The [offline repair guide](docs/offline-repair.md) says how to repair an old file. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - `tokenpak integrate continue --apply` writes the right address for Anthropic models, and changes nothing and ends with exit code 1 if Continue would ignore the file. ([#977](https://github.com/tokenpak/tokenpak/pull/977))

### Changed

- **Token limits of GPT-6 and GPT-5.6**
  - The models with a published maximum input of 922,000 tokens have a context window. TokenPakGuard holds a request at 90% of it (829,800 tokens) and refuses it at 100%. Before, it held at 500,000 and refused at 1,000,000 tokens of input and output. All other GPT-5 models keep these fixed limits. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - Token limits that you set yourself still count for these models, beside the window. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
  - Encrypted reasoning, which Codex sends back with each turn, can still hold a request, but it alone no longer causes a hard stop by tokens. It still counts in each dollar limit. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Codex sub-agents**
  - A request of a Codex sub-agent, or of `/review`, that would need your approval gets HTTP 402 at once. Nobody can type there, so such a hold could only expire. The answer names the limit and says what you can do. An approval for 15 minutes or for the session in the main conversation still counts for its sub-agents on the same model. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Spending records**
  - TokenPakGuard no longer deletes an unfinished spending record by itself. Before, it did so after 30 days, and in a full store earlier. When such records fill the store or stop new requests, the refusal names the cleanup command. This applies only if you use durable reservations, which are off by default. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Names**
  - Messages, headings and help texts use the current names: TokenPakGuard, Session Reroute and `[TPK: ...]`. The earlier form `[TIP: ...]` still works. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **Repair and uninstall**
  - In a terminal, `tokenpak-repair` and `tokenpak uninstall` ask about each old Aider or Continue route that has no record. The default is No. ([#977](https://github.com/tokenpak/tokenpak/pull/977))

### Compatibility

- **Python 3.10 is no longer supported.** TokenPak 1.39 is the last minor version for it. On Python 3.10, `pip install --upgrade tokenpak` keeps you on 1.39 without an error. The SDK adapters also need Python 3.11. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **47 of the 57 bundled recipes are gone.** 36 used operations that no code carries out, 10 could damage the text, and 1 left most files unchanged. TokenPak never applied recipes to your requests: only the `recipe` and `demo` commands and the SDK use them. A command with a removed name says so. Your own recipe with the same name still works. The [recipe guide](docs/guides/recipes.md#recipes-that-are-no-longer-included) says where the old files are. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **A hard stop below its hold counts as you wrote it.** Before, TokenPak raised it to the hold. With a hold of 10 dollars and a hard stop of 5 dollars, a request of 6 dollars is now refused. This is so for dollars with all models, and for tokens with models that use token limits. A hard stop of 0 tokens still means the value of the hold for models without a window. `tokenpak config validate`, `config set` and `doctor` name such a pair. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- **An approval for the session or for 15 minutes from before the upgrade** also releases the new hold at 90% of the window for a GPT-6 or GPT-5.6 model. Send `[TPK: cancel]` in that conversation first if you do not want this. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- With `reroute.mode: enforce`, Session Reroute can now pause a GPT-6 or GPT-5.6 request from 70% of the window. Before, it often only warned. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- `tokenpak cleanup` deletes nothing from a database, and `tokenpak uninstall --hard` stops, while a proxy uses the same TokenPak home, on any port. Stop the proxy first. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- In exports of the dashboard, a number that nobody stored is empty in CSV and `null` in JSON, not 0. The export of an unknown trace answers HTTP 404. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- In CSV exports, a text that a spreadsheet could run as a formula starts with an apostrophe. Numbers do not change. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- The field `bypass_directive` and the texts of a refusal have `[TPK: ...]` in place of `[TIP: ...]`. Change a script that looks for the old text. ([#977](https://github.com/tokenpak/tokenpak/pull/977))

### Known issues

- The estimate of encrypted reasoning is most often too high, so a long Codex session can be held too early. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- For GPT models on fixed limits, the provider can refuse a request before the default limits hold it. For example, `gpt-5.3-codex` accepts 272,000 tokens. Set a lower `block_tokens` if you want a hold before that. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- At about 1 MB, the answer to a held request often has no recommendation, only the command for a preview. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- If a backup puts back an older copy of the guard database, a request that was already sent or moved can be open again for up to 10 minutes. Check the conversation before you answer `yes`. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- A proxy of 1.39 or earlier on the same home still deletes old unfinished spending records by itself. `tokenpak cleanup` sees such a proxy only by its PID file or on the configured port. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- With `reroute.mode: enforce`, a sub-agent can be paused although nobody can answer there, and text of an agent can skip the pause. The limits of TokenPakGuard still count. `advise` is the better choice with sub-agents for now. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- The handoff of a held request can say "Not selected" although the answer said that it has a task. Name the task yourself in the new session. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- `tokenpak start` still says "already routed" when only `OPENAI_BASE_URL` is set for Codex. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- The filters for days and status do not change the trace table or its exports. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- The [release log](docs/release-log/v1.40.1.md#known-issues) has the full list.

### Security

- The telemetry server and the dashboard hide a known key that is part of a stored model, provider, agent or status name: on the pages, in JSON answers, metrics, filters, addresses and exports. This also finds a key that is joined to a name with an underscore, or that was stored in lower case. ([#977](https://github.com/tokenpak/tokenpak/pull/977))
- A name in a CSV export can no longer run as a formula in a spreadsheet program. ([#977](https://github.com/tokenpak/tokenpak/pull/977))

## [1.40.0] — not published

Tagged on 2026-12-30, but never published: the [release run](https://github.com/tokenpak/tokenpak/actions/runs/52777017269) failed in a test. All its changes are in 1.40.1.

## [1.39.2] — 2026-12-29

This release repairs `tokenpak update`, the prices of new models and the reading of databases. It adds no new feature. **Install it if you use Claude Opus 5.6 or Sonnet 5.6, or `tokenpak update`, above all with Python 3.10.** TokenPak 1.40 will need Python 3.11 or newer. When it is out, `tokenpak update` of 1.39.1 or earlier can say on Python 3.10 that it installed 1.40, although pip installed an older version or nothing. From 1.39.2 on, the command names the version that is really installed.

You do not need to change a setting or convert stored data. If a script of yours runs `tokenpak update`, read "Compatibility" below first. ([#975](https://github.com/tokenpak/tokenpak/pull/975))

### Fixed

- **Update**
  - `tokenpak update`, `--check`, `--dry-run` and the daily notice offer the newest release that your Python can install. If a newer release needs another Python, one line names it and the Python that it needs. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
  - After the installation, `tokenpak update` reads which version is installed. It reports a completed update, and names a version in the lock file, only for that version. Before, it reported a completed update also when pip, pipx or uv changed nothing. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
  - If no version changed, `tokenpak update` no longer restarts the proxy. With `--force` it still does. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
  - If PyPI has no release for your Python, `tokenpak update` says so and installs nothing. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- **Prices**
  - Claude Opus 5.6, Claude Sonnet 5.6 and GPT-5.6 Cyber have their own prices. Before, TokenPak used the prices of Claude Opus 5, Claude Sonnet 5 and GPT-5: too high for Opus 5.6 and for cache reads of Sonnet 5.6, too low for GPT-5.6 Cyber. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- **Stored data**
  - `tokenpak reroute`, `tokenpak reroute status`, `tokenpak reroute check --session` and the notices of the telemetry dashboard no longer move the write-ahead log into a database that no program has open. ([#974](https://github.com/tokenpak/tokenpak/pull/974))
  - On Linux and macOS, commands that only read open the right database when its path has `..` after a linked folder. ([#974](https://github.com/tokenpak/tokenpak/pull/974))

### Compatibility

- `tokenpak update` ends with exit code 1 when a newer release fits your Python but the installed version did not change ("Not updated"), when it cannot read the installed version, and when PyPI has no release for your Python. Before, it could end with 0 in all of these cases. A script that relied on 0 must handle this. `--check` and `--dry-run` do not fail for these reasons. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- `tokenpak update --force` without a new version still installs and restarts a running proxy, but it ends with "TokenPak X is still installed", not with "Update complete". ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- If PyPI does not answer, and the package manager ends without an error but changes no version, `tokenpak update` ends with exit code 0 and "No change", and does not restart the proxy. With TokenPak Pro installed, it installs nothing in that case and ends with exit code 1, because it cannot check that Pro fits. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- Dollar limits use the new prices at once. Costs that TokenPak already stored do not change. Savings, and the comparison with and without TokenPak, are calculated with the new prices, so for older requests of these models the figures can disagree. ([#975](https://github.com/tokenpak/tokenpak/pull/975))

### Known issues

- The known issues of 1.39.1 still apply, except the one about `tokenpak reroute` and the write-ahead log. The [release log](docs/release-log/v1.39.2.md#known-issues) has them.
- With 1.39.1 or earlier, the update to this version still runs the old command, so its last messages can be wrong. Check the result with `tokenpak --version`. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- If `tokenpak update` cannot read the installed version, or if PyPI offers a newer version but the package manager installs one that is older than before, it does not restart the proxy. Restart it yourself then. ([#975](https://github.com/tokenpak/tokenpak/pull/975))
- Installations that share one TokenPak home also share the one daily request to PyPI. One with an older Python can then show no notice on that day. `tokenpak update --check` asks PyPI each time, unless an installed or prepared update still waits to be loaded. ([#975](https://github.com/tokenpak/tokenpak/pull/975))

## [1.39.1] — 2026-12-29

This release repairs faults and adds no new feature. **If you use 1.39.0, you usually only upgrade and start the proxy again.** You do not need to change a setting or convert stored data. Read "Compatibility" below first if one of these is true:

- You use the Python or TypeScript SDK or its adapters in your own code. The TokenPak clients no longer follow a redirect, and a client from `wrap_openai` or `wrap_anthropic` raises `TokenPakAdapterError` in more methods.
- A script of yours runs `tokenpak recipe`. The command now refuses recipes, samples and file names that it accepted before.

If 1.39.0 could not remove the text of an old held request, run `tokenpak cleanup` again after the upgrade. ([#970](https://github.com/tokenpak/tokenpak/pull/970))

### Fixed

- **Limits and costs**
  - TokenPakGuard counts each dollar limit in whole micro-dollars (millionths of a dollar). A request exactly at a limit is now always handled as at the limit, in any order of requests. A cost above zero counts as at least one micro-dollar, so many very small requests add up. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - `tokenpak status --watch` shows the real cost, turns and guard state of the session, not always $0.00 and OK. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - `tokenpak requests` shows very large saved costs exactly. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The JSON output of the status, cost, budget, dashboard, last and metrics reports has `null` in place of NaN or Infinity. `tokenpak status --fleet` no longer stops on an infinite or missing amount. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Stored data**
  - `tokenpak cleanup` can remove old held requests from a store that still has the `session_grants` table of an earlier version, and large ones, also with images. The list groups the records that must stay by reason. If you select one of them with `--guard-record=ID`, the command names its own reason. It also reports the space that was really freed. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - Commands that only read, such as `tokenpak status` and `tokenpak cost`, and forecasts and reports no longer move the write-ahead log into a database that no program has open. `tokenpak reroute`, `tokenpak reroute status` and `tokenpak reroute check` still do; this loses no record. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - `tokenpak demo --clear` no longer rewrites the compression log, so it cannot lose real records. Demo records now have their own file, and `demo --seed` stops at 10 MB. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Proxy**
  - A stopped proxy no longer stays alive when the exit of Python hangs. After 10 seconds it writes the stack of each thread to stderr and ends with exit code 1. Without a usable stderr there is no stack. On Linux and macOS, a hang in the last steps of the exit ends after 15 seconds by a signal. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - An unquoted `0` for `reroute.enabled` or `reroute.write_handoff_pak` in the settings file turns the function off. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The proxy computes at most two session-economics requests at a time. Others get HTTP 503 (`session_economics_busy`) with `Retry-After`. A request body that takes longer than five seconds gets HTTP 408. The footer keeps its last values while the proxy is busy. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - On Linux kernels before 6.2, `/ready` and `/health` report a proxy that has no free file left. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - Vault notes and glossary text stay inside the injection budget, with their headings and source labels. A source is no longer listed without text. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - A vault index with its own `compile_injection()` is also asked through it when a semantic scorer is set, so its filter always applies. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **SDKs**
  - `wrap_openai` and `wrap_anthropic` give a refusal of TokenPakGuard or Session Reroute its TokenPak type in every method, also in `parse`, `beta` and batches. If you wrap a client again, the new settings replace the earlier ones. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - Both SDKs send a cost limit in a directive without rounding (before, `0.009` became `0.01`) and refuse NaN and infinity. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - If an answer has the field `retryable`, both SDKs read only `true` as a promise that the same request can still pass. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The Python clients use `base_url` together with an HTTP client of yours that has no base URL. They keep no recommendation of an earlier request when a request gets no answer. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Alerts**
  - `tokenpak check-alerts` waits up to 20 seconds until its alerts are sent and names each channel that failed. One wrong channel entry no longer stops the others. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Move to the new home** (`tokenpak home migrate`)
  - Two migrations at the same time no longer duplicate records: the second one is refused with exit code 9. If the file system has no locks, or the home takes no new files, the command warns and goes on. Do not start a second one then. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The migration keeps every backup, does not overwrite a file that has a temporary name, and does not copy uncommitted rows of a database after a crash. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - Entries that it cannot copy safely are reported and left as they are: link loops, junctions, FIFOs, sockets and devices, and a link in the place of a `.legacy` copy. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - JSON files with very deep nesting and YAML settings that are too complex no longer stop the migration or `tokenpak doctor`. The migration keeps both files. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Recipes and Teacher Pack**
  - `tokenpak recipe create` no longer overwrites an existing file or writes through a link, and it writes a valid recipe for every match mode. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - `tokenpak recipe validate`, `test` and `benchmark` report unreadable files and wrong settings, samples and run counts with a clear error. One broken file in the user recipe folder no longer stops the other recipes. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The bundled Markdown recipe no longer deletes heading marks, and the bundled f-string recipe no longer comments out code on the same line. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - The Teacher Pack fingerprint changes with every edit of a note. Valid links with anchors, titles or wiki names are no longer reported as stale, but a wiki link to a folder is. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - `ModelAnalyzer.load_from_file()` reads the compression log instead of raising an error. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- **Windows and guides**
  - The vault tools of the Claude Code MCP server work on Windows, also with text that is not English. The server no longer mixes progress messages with its replies and does not answer notifications. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
  - Guides no longer show commands, imports and a health answer that do not work. The reroute page says how reroute relates to `/compact`. ([#970](https://github.com/tokenpak/tokenpak/pull/970))

### Changed

- The API reference lists the public names of `tokenpak` and `tokenpak.sdk`, and its examples are tested. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- The TypeScript SDK now requires axios 1.23.0 or newer. ([#971](https://github.com/tokenpak/tokenpak/pull/971))

### Compatibility

- A wrapped client raises a `TokenPakAdapterError` for a refusal of TokenPakGuard or Session Reroute also in `parse`, `beta` and batch calls. Code that catches only `openai.APIStatusError` or `anthropic.APIStatusError` there must catch it too. Other refusals, such as those of the secret scan (HTTP 403), keep the type of the vendor. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- The TokenPak clients and adapters raise an error for a redirect (HTTP 3xx). Give them the final address: `base_url` in Python, `baseUrl` in TypeScript. If you pass your own HTTP client with a base URL to a Python client, change it there, because it wins. A wrapped OpenAI or Anthropic client keeps its own redirect setting. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `tokenpak recipe validate`, `test` and `benchmark` end with exit code 1 for a recipe with settings that cannot work, such as an invalid path pattern. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `tokenpak recipe create` ends with exit code 1 if the file exists (before, it replaced it), or if the name, extension, match mode or domain example cannot be used. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `tokenpak recipe benchmark --samples-file` refuses a `.json` file that is not valid JSON, an empty list and a list with entries that are not strings. It reads the file as UTF-8 on every system. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- In Python, `RecipeSDK.validate()`, `test()`, `create()` and `benchmark()` raise `RecipeValidationError` for the same recipes, names and lists of samples, also for `samples=[]`. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `tokenpak cleanup` refuses a selection of held requests from more than one store. Select the records of one store in each run. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- A program that asks for `/v1/messages/session-economics` can get HTTP 503 with `Retry-After` when two of these requests already run. Keep the last value and ask again later. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `tokenpak home migrate` does not follow a Windows junction in the old home `~/.tokenpak`. It reports it, copies the rest and ends as incomplete. If the old home itself is a link that leads nowhere, it reports a conflict; before, it said that there is nothing to migrate. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- A Teacher Pack has a new `source_fingerprint` for the same notes. Build it once with this version before you compare fingerprints. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `ModelAnalyzer` leaves out demo records that an earlier version wrote into the compression log. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- You can go back to 1.39.0 without a conversion of stored data. The [release log](docs/release-log/v1.39.1.md#rollback) has the steps. ([#970](https://github.com/tokenpak/tokenpak/pull/970))

### Known issues

- The known issues of 1.39.0 still apply. The [release log](docs/release-log/v1.39.1.md#known-issues) has them and the limits of these repairs, for example which old held requests must stay.

### Security

- The TokenPak clients of the Python and TypeScript SDKs and the adapters no longer follow a redirect, also when the HTTP client that you pass does. So they send credentials and messages to no other address. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- `wrap_openai` and `wrap_anthropic` give the TokenPak token, session and agent headers only to the client that you wrap. Before, a client that shares its HTTP connection or default headers with it, such as the original of a `with_options()` copy, could send them to the provider. Wrapping a client again removes the headers of the earlier wrapper and keeps the headers that you set. ([#970](https://github.com/tokenpak/tokenpak/pull/970))
- Alerts, the goal, dashboard, budget, usage and trace exports, and shared fingerprints replace complete provider keys and private keys with a placeholder. Alerts, goal and trace exports, and fingerprints also replace a value whose name shows that it is a secret, such as an API key. ([#970](https://github.com/tokenpak/tokenpak/pull/970))

## [1.39.0] — 2026-12-28

**Read this before you upgrade.** Three defaults are different:

- **A request with a complete provider key or a private key block is refused.** The secret scan has a new default mode, `block-keys`. The answer is HTTP 403 with the names of the rules, and nothing is sent. Before, the scan only wrote a warning. ([#948](https://github.com/tokenpak/tokenpak/pull/948), [#963](https://github.com/tokenpak/tokenpak/pull/963))
  - **Only a warning:** passwords, bearer tokens and personal data (social security and phone numbers). The scan permits these requests. The two example values that AWS publishes also only give a warning.
  - **Stricter:** `TOKENPAK_DLP_MODE=block` or `security.dlp_mode: block` in `config.yaml` refuses these too. The variable wins: while it is set, the setting in the file has no effect. Restart the proxy after the change.
  - **As before:** `TOKENPAK_DLP_MODE=warn` refuses nothing and only writes warnings.
  - The text stays in your conversation, so each request is refused as long as it is there. Remove it, or start a new conversation.
- **A wrong or empty mode of the secret scan refuses each request.** Before, a wrong or empty `TOKENPAK_DLP_MODE` worked as `warn`. This is about the mode in effect: the variable, or without it the new setting `security.dlp_mode`. `TOKENPAK_DLP_ENABLED=0` still switches off the scan and this check in the proxy, but not for Paks and handoffs. The values are `block-keys`, `block`, `redact` and `warn`. ([#948](https://github.com/tokenpak/tokenpak/pull/948), [#963](https://github.com/tokenpak/tokenpak/pull/963))
- **`tokenpak codex` in shared mode writes nothing to `CODEX_HOME`.** Before, it added the MCP server, hooks and a section in `AGENTS.md` there, and skills in `~/.agents/skills`. Now the route, the hooks and the MCP server are options of that launch, and it installs no skills. Changes that an earlier version made there stay until you run `tokenpak codex uninstall`. ([#949](https://github.com/tokenpak/tokenpak/pull/949))

### Added

- `tokenpak reroute transfer` moves the task of a held request into a new session, after a preview and one confirmed command. The old request is then not sent. TokenPak starts no client: you paste the handoff yourself. ([#948](https://github.com/tokenpak/tokenpak/pull/948), [#959](https://github.com/tokenpak/tokenpak/pull/959))
- `reroute.handoff_mode` (`advise` or `confirm`) offers this transfer in the answer to a held request. New setups get `confirm`. Existing configurations do not change. `auto` is not available and works as `confirm`. ([#959](https://github.com/tokenpak/tokenpak/pull/959))
- `/p/<provider>/<path>` names the provider of a request. An unclear name or key is refused before anything is sent, and approvals do not carry over to another route. ([#952](https://github.com/tokenpak/tokenpak/pull/952))
- `/gateway/v1` serves the models that you list in `gateway.models` of `config.yaml` through one OpenAI-compatible address. It is off without that list. ([#953](https://github.com/tokenpak/tokenpak/pull/953))
- `tokenpak doctor` shows the mode of the secret scan and what it refuses. A switched-off scan is a warning there. ([#963](https://github.com/tokenpak/tokenpak/pull/963))
- `tokenpak cleanup --policy` shows which request text TokenPak keeps, where, and how to remove it. `--guard-record` and `--recovery-record` remove the text of one held or failed request, and `--scrub-guard` finishes this when the database was in use. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- `tokenpak-repair` reports leftover TokenPak settings of Aider, Continue and Cursor and removes them after a preview. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- `tokenpak integrate codex --default on|off|status` works for Codex, the first client with an adapter. `on` adds the TokenPak guidance to `AGENTS.md`, and `off` removes it. The route stays with `tokenpak codex`. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
- `TOKENPAK_CODEX_REQUIRE_GUARD=1` refuses a Codex launch that cannot enforce TokenPakGuard. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
- `tokenpak doctor`, `tokenpak start` and the proxy log warn of an unknown `reroute.mode` or `TOKENPAK_REROUTE_MODE`. The mode is still `advise` then. ([#962](https://github.com/tokenpak/tokenpak/pull/962))

### Changed

- New profiles do not add cache markers or sort tools. Set `features.sdk_cache_markers` or `features.sdk_tool_ordering` to turn them on. Existing profiles keep their behavior. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- `tokenpak codex` refuses Codex options that attach to a remote session in shared mode. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
- In the mode `block-keys`, a key in a field with which the provider signs in to an MCP server (`authorization_token`, `authorization`, `headers`) only gives a warning that names the field. The same key anywhere else in the request is refused. `block` refuses both. ([#963](https://github.com/tokenpak/tokenpak/pull/963))
- `tokenpak pak create` and `tokenpak pak export` refuse to write a provider key, a cloud key or a private key block: exit code 1, and nothing is written. `--allow-secrets` allows it. Text that only looks like a secret, and the two example values that AWS publishes, give a warning. ([#962](https://github.com/tokenpak/tokenpak/pull/962), [#963](https://github.com/tokenpak/tokenpak/pull/963))
- `pak create`, `pak export` and the reroute handoff commands refuse an unknown `TOKENPAK_DLP_MODE`. ([#962](https://github.com/tokenpak/tokenpak/pull/962))
- The estimate of the guard shows the input and the allowance for files as two numbers. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- `tokenpak doctor` warns if `failover.enabled` is switched on in the configuration file. Automatic failover is not active in this version. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- The proxy sends the `X-Request-ID` of the provider once. Before, it added its own ID under the same name. Its own ID is in `X-TokenPak-Request-ID`. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- `TOKENPAK_NATIVE_COUNT_TOKENS=native` sends `/v1/messages/count_tokens` to Anthropic. `auto` does so if there is a sign-in for Anthropic or a custom provider for the request, and gives the local estimate otherwise. The header `X-TokenPak-Count-Mode` of a request wins over the variable. The default is still the local estimate, and an unknown value gets HTTP 400. The header `X-TokenPak-Token-Count-Source` of the answer says which one it is. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- The companion no longer estimates tokens for a file that it has open itself, such as its database (Linux and macOS). ([#966](https://github.com/tokenpak/tokenpak/pull/966))

### Fixed

- **Held requests and approvals**
  - Only the agent that caused a held request can answer it. Before, a `yes` or `no` in another agent of the same Codex session could release or cancel it, and one hold stopped all agents of the session. ([#959](https://github.com/tokenpak/tokenpak/pull/959))
  - A reply acts only on the hold and the conversation that it answers. An unclear reply gets HTTP 402, and nothing is sent or changed. ([#954](https://github.com/tokenpak/tokenpak/pull/954))
  - A new limit in a message, such as `[TPK: max=1k_tokens]`, counts when an approval that was already used stands before it. ([#957](https://github.com/tokenpak/tokenpak/pull/957))
  - The newest approval keeps its own limit, also when one message has several replies or when a client sends an older `allow=15m` or `allow=session` again. ([#954](https://github.com/tokenpak/tokenpak/pull/954), [#960](https://github.com/tokenpak/tokenpak/pull/960))
  - A refused `allow`, `bypass` or `max` directive that is sent again without its thread does not pass the guard while another thread waits for an answer. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - An estimate sends nothing and changes no hold and no recorded cost. ([#948](https://github.com/tokenpak/tokenpak/pull/948), [#954](https://github.com/tokenpak/tokenpak/pull/954))
  - A late reply that is too large no longer discards the held request, unless a new hold replaces it. ([#954](https://github.com/tokenpak/tokenpak/pull/954))
  - A directive that approves nothing no longer counts as an approval in the audit and summary of the guard. ([#961](https://github.com/tokenpak/tokenpak/pull/961))
- **Your settings**
  - `tokenpak integrate <client> --apply` keeps the current permission mode unless you name a tier. Uninstall restores only values that TokenPak wrote. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
  - TokenPak keeps a gateway address that you set. This includes an `ANTHROPIC_BASE_URL` on Windows when you start `tokenpak claude` without the proxy. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
  - `tokenpak integrate claude-code --revert` does not replace settings without TokenPak values by an old backup. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
  - Uninstall and repair keep a hook that has both a command of yours and one of TokenPak. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
- **Requests**
  - Files, batches, models and other resource paths go to the provider that they belong to. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
  - TokenPak adds no cache markers to a request that already has some. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
  - TokenPakGuard now adds up all requests in a new Anthropic batch (`POST /v1/messages/batches`), each at the rates of its own model, and applies your spending limits to the total. An accepted batch then counts in your session and rolling limits with its estimated input cost; its output is not known. 1.38.0 checked every batch as one answer of 4,096 tokens. ([#965](https://github.com/tokenpak/tokenpak/pull/965))
  - Requests do not wait while the request database is locked at start, for example by `tokenpak cleanup`. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - A Codex sub-agent gets the guard, workload and token snapshots of its session, not HTTP 400. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- **SDKs**
  - `wrap_openai` and `wrap_anthropic` raise `SpendGuardBlockedError` or `SessionRerouteError` when TokenPakGuard or Session Reroute refuses a request, also for OpenAI clients, async clients and streams. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - The Python and TypeScript SDKs know each error type of TokenPakGuard and Session Reroute, also `tokenpak_spend_guard_unavailable` with HTTP 503. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - A refusal by a rolling cap has `retryable: false`, and both SDKs report it as a hard stop. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- **Other**
  - Words after `--` in `tokenpak codex` go to Codex as they are and never change the budget or the receipt. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
  - A handoff publication that was interrupted, for example by a crash, can be finished with a retry. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - Install instructions and error messages no longer name packages that are not published. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
  - HybridPak checks its input once, with the same limits on every path. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
  - Catalog dates with a UTC offset are read on Python 3.10. Times of prices and in the error log name their UTC offset. ([#946](https://github.com/tokenpak/tokenpak/pull/946))

### Compatibility

- An approved request is never changed. If `redact` would change it, the answer is HTTP 403 and the request stays held. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- With a client sign-in, a request in which `redact` finds something gets HTTP 403, not a changed request. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- `tokenpak integrate <client> --apply` without `--tier` no longer sets the standard permission tier for Claude Code and Codex. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- `DLPScanner()` without a mode now uses `block-keys` (1.38.0: `warn`), if `TOKENPAK_DLP_MODE` is not set. A wrong or empty mode raises `InvalidDLPModeError`, a `ValueError` (1.38.0: used `warn`). Pass `mode="block"` or `mode="warn"` to choose. `block_check()` still counts every finding. ([#963](https://github.com/tokenpak/tokenpak/pull/963))
- `tokenpak codex` on Windows keeps a model provider that you name with `-c` or in `config.toml`, as on Linux. Before, it sent the requests through TokenPak. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- Code that catches `openai.APIStatusError` or `anthropic.APIStatusError` around a wrapped client does not catch a refusal of TokenPakGuard or Session Reroute any more. Catch `TokenPakAdapterError` too. The vendor error is in `__cause__`. A refusal of the secret scan (HTTP 403) and errors of the provider keep the vendor type. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- `get_rates()`, `get_model_costs()` and `estimate_cost()` raise `ValueError` for a text in `as_of` without a time and a time zone, such as `2027-01-12`. Before, they did so only for a model with dated prices. Use `2027-01-12T10:00:00Z` or a `datetime`. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- `tokenpak reroute pack --json`, its `--out` file, `reroute check --pack --json` and `POST /v1/messages/reroute` can now succeed without the Pak: `pak` or `tip_handoff_pak` is missing and `authorization_required` is `true`. This happens when the handoff is not complete, for example because follow-ups were left out. `seed_prompt` is still there. For the Pak, give `--reader-capabilities`, `--authorization-record` and the `--session` that the authorization names; the HTTP route has no such option. The [release log](docs/release-log/v1.39.0.md#compatibility) has the fields. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- The errors of the proxy for an unknown address (HTTP 404) have the type `unsupported_path` (1.38.0: `proxy_error`) and the fields `path`, `method` and `hint`, not `detail`. `HEAD` and `OPTIONS` get HTTP 405, not 501. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- These POST requests go to the provider without the guard and without a cost record, because they do not ask a model for an answer: `/v1/messages/batches/{id}/cancel`, `/v1/responses/{id}/cancel` and other addresses below `/v1/responses/{id}/`, `/v1/chat/completions/{id}` and `/v1/threads/{id}/messages`. `/v1/completions` now passes the guard and gets a cost record. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- TokenPakGuard can hold or refuse an Anthropic batch that 1.38.0 sent, because it now counts all its requests. To cancel a batch and to count tokens stays free. Another new address below `/v1/messages/` passes the guard as before, but gets no cost record. The circuit breakers of the proxy do not count or stop a batch any more. ([#965](https://github.com/tokenpak/tokenpak/pull/965))
- A script that makes a Pak with a key in it ends with exit code 1. Remove the key, or use `--allow-secrets`. ([#962](https://github.com/tokenpak/tokenpak/pull/962))
- In the audit of the guard, `tip_bypass` means that a directive really approved the request. A directive that approved nothing gives an `allow` row. ([#961](https://github.com/tokenpak/tokenpak/pull/961))
- The companion tool that estimates the tokens of a file answers `file_read_failed` for a file that the companion has open itself (Linux and macOS). ([#966](https://github.com/tokenpak/tokenpak/pull/966))
- `TOKENPAK_RETRY_PERSIST_BODY` has no effect any more: no text of a failed request is stored. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- When the guard is busy (HTTP 503), the SDKs raise `SpendGuardBlockedError` with status code 503. Read `retryable` before you try again: it is false when the reply that approved the request is already used. Then follow the error message. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- Before you go back to 1.38.0 or earlier, answer or cancel the open holds of all agents. Those versions do not know which agent caused a hold. The [release log](docs/release-log/v1.39.0.md#rollback) has all steps. ([#959](https://github.com/tokenpak/tokenpak/pull/959))

### Known issues

- By default, a request with a password, a bearer token, a social security number or a phone number only causes a warning. `TOKENPAK_DLP_MODE=block` refuses it. ([#963](https://github.com/tokenpak/tokenpak/pull/963))
- Google Vertex requests with `:rawPredict` or `:streamRawPredict`, and `:generateContent` or `:streamGenerateContent` requests with a full Vertex address, can go past the limits.
- The answer 503 to an ordinary request is still repeated, by default up to three sends in all. `TOKENPAK_UPSTREAM_RETRIES=1` prevents that.
- With `reroute.handoff_mode: confirm`, the first answer to a very large held request takes longer: on a slow machine, about 1.5 seconds for 1 MB, instead of 0.5 seconds. ([#961](https://github.com/tokenpak/tokenpak/pull/961))
- A request that is not valid JSON goes to the provider without the check of the context window. ([#961](https://github.com/tokenpak/tokenpak/pull/961))
- After the client stops a streamed answer, the trace says `complete` and the receipt says `error`. ([#961](https://github.com/tokenpak/tokenpak/pull/961))
- The [release log](docs/release-log/v1.39.0.md#known-issues) has more known issues.

### Security

- The proxy removes the text of a held request when the request is sent, cancelled or transferred. After a hold expires, the next sweep removes it: at a start of the proxy, or with requests at most every 5 minutes. It stores no text of a failed request. **Text that an earlier version stored stays** until you remove it with `tokenpak cleanup`; the [release log](docs/release-log/v1.39.0.md#upgrade) has the commands. ([#948](https://github.com/tokenpak/tokenpak/pull/948))
- The start banner of `tokenpak claude`, its refusal message and `tokenpak integrate` do not print the credential, path or query of an address. ([#946](https://github.com/tokenpak/tokenpak/pull/946))
- `tokenpak telemetry export` and the CSV exports of `tokenpak cost` hide secrets in name fields. ([#960](https://github.com/tokenpak/tokenpak/pull/960))
- A prompt that starts with a dash stays out of the accounting receipt. ([#949](https://github.com/tokenpak/tokenpak/pull/949))
- The source packages no longer depend on the unpublished name `tokenpak-sdk`. ([#960](https://github.com/tokenpak/tokenpak/pull/960))

## [1.38.0] — 2026-12-24

### Added

- `tokenpak statusline` lists, shows, orders and switches the footer fields, with presets and an interactive picker. ([#917](https://github.com/tokenpak/tokenpak/pull/917))
- You can choose the fields of the companion footer in `footer.json`, `TOKENPAK_FOOTER_ITEMS` or `TOKENPAK_FOOTER_PRESET`. `tokenpak claude` on Linux and macOS shows a chosen footer too, and keeps a `statusLine` of your own. ([#884](https://github.com/tokenpak/tokenpak/pull/884), [#909](https://github.com/tokenpak/tokenpak/pull/909))
- The companion MCP server gives Codex the footer as a status line, and Codex draws it itself if its version supports that. ([#885](https://github.com/tokenpak/tokenpak/pull/885), [#887](https://github.com/tokenpak/tokenpak/pull/887))
- The footer field `connection` shows if the client pays with a plan (`Sub`) or an API key (`API`). The cache clock follows the documented rules of that way to pay and says "unknown" instead of a guess. A dollar figure of a plan is marked `API-equiv`. ([#888](https://github.com/tokenpak/tokenpak/pull/888), [#910](https://github.com/tokenpak/tokenpak/pull/910))
- `tokenpak.plugin_api`, version 1 of an interface for packages that add commands to `tokenpak`. ([#892](https://github.com/tokenpak/tokenpak/pull/892))
- `tokenpak.harnesses`, an interface for client adapters. `tokenpak integrate <client> --default on|off|status` uses it, with an exact way back. This release has no adapter, so `--default on` does not work for a client yet. ([#895](https://github.com/tokenpak/tokenpak/pull/895), [#912](https://github.com/tokenpak/tokenpak/pull/912))
- Signed handoffs (`tokenpak.local.handoff.v2`) with a trust store of the receiver, and a mailbox for a later session. `tokenpak pak import` checks the signature. ([#903](https://github.com/tokenpak/tokenpak/pull/903), [#913](https://github.com/tokenpak/tokenpak/pull/913))
- `RoutePlan` and `ProviderRegistry` describe what the proxy may change in a request. Receipts show the cache window and the way to pay. ([#904](https://github.com/tokenpak/tokenpak/pull/904))
- `tokenpak.protocol.pak_mappings` converts between the Pak formats without loss. ([#906](https://github.com/tokenpak/tokenpak/pull/906))
- Shared functions for safe changes of configuration files in `tokenpak.core`. ([#877](https://github.com/tokenpak/tokenpak/pull/877))
- `tokenpak validate --profile` checks a document against the strict, receiver or compat rules. ([#926](https://github.com/tokenpak/tokenpak/pull/926))
- A test with real clients (`tests/realclient/`), off by default. ([#905](https://github.com/tokenpak/tokenpak/pull/905))

### Fixed

- TokenPakGuard keeps a request on hold when Session Reroute requires another decision before sending it. ([#940](https://github.com/tokenpak/tokenpak/pull/940))
  If spending and rerouting both pause the request, reply `[TPK: allow=once reroute=skip] continue` to proceed once or `no` to cancel. In advisory mode, replay headers use the held model and conversation.
- Custom providers on the same host keep separate circuit breakers and request limits. Route receipts preserve the case of each custom provider name. ([#937](https://github.com/tokenpak/tokenpak/pull/937))
- Vault notes use the OpenAI format for custom Chat Completions and Responses requests even with `x-api-key` or `anthropic-version`. ([#937](https://github.com/tokenpak/tokenpak/pull/937))
- The guard recognizes identical settings when a default value is written explicitly. ([#938](https://github.com/tokenpak/tokenpak/pull/938))
- A request that may have reached the provider is not sent again after a broken connection. A one-time approval leads to at most one send. ([#934](https://github.com/tokenpak/tokenpak/pull/934))
- The model in the address of a Gemini or Azure request decides the limits, the price and the ledger entry. ([#932](https://github.com/tokenpak/tokenpak/pull/932))
- TokenPak changes only its own lines in the `AGENTS.md` of Codex. ([#889](https://github.com/tokenpak/tokenpak/pull/889))
- `tokenpak codex` starts again after a crash on macOS and Windows. In the default Codex home, it starts beside a session whose state is unknown and leaves its record alone. ([#924](https://github.com/tokenpak/tokenpak/pull/924))
- `tokenpak start` no longer reports a failed start on a Mac whose own name does not resolve. ([#924](https://github.com/tokenpak/tokenpak/pull/924))
- The proxy does not change the content of requests of Claude Code and of a Claude subscription, and keeps their settings for the 1-hour prompt cache. TokenPak still removes its own directives and, on the standard proxy, old session cost summaries ([#928](https://github.com/tokenpak/tokenpak/pull/928)). ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- `TOKENPAK_UPSTREAM_*` addresses work for normal HTTP requests, also for Google. ([#900](https://github.com/tokenpak/tokenpak/pull/900), [#932](https://github.com/tokenpak/tokenpak/pull/932))
- `tokenpak integrate --revert` changes only the keys of TokenPak, and earlier Claude Code backups stay (Codex reuses `config.toml.bak`; see Known issues). ([#876](https://github.com/tokenpak/tokenpak/pull/876))
- `tokenpak install` does not change the configuration of OpenClaw without a message, and makes a backup. The proxy does not load unused plugins at its start. ([#875](https://github.com/tokenpak/tokenpak/pull/875))
- Each launch of `tokenpak codex` gives the companion MCP server the current settings. Codex starts also if that server is not registered. ([#886](https://github.com/tokenpak/tokenpak/pull/886))
- `tokenpak codex --status-surface` works on Windows, and `-p` selects a Codex profile without losing the footer. ([#887](https://github.com/tokenpak/tokenpak/pull/887))
- The companion MCP server reads and writes UTF-8 on Windows, and a long tool call no longer holds other answers. ([#885](https://github.com/tokenpak/tokenpak/pull/885))
- `tokenpak claude` does not start on a proxy that is stopping. ([#890](https://github.com/tokenpak/tokenpak/pull/890))
- `tokenpak prove` never names a failed, cut or unpriced side as the winner, and ends with exit code 1 if a side is not complete. ([#891](https://github.com/tokenpak/tokenpak/pull/891))
- `tokenpak optimize` shows only recorded values and says which of them are estimates. `tokenpak preview` shows the size of each message before and after compression. ([#891](https://github.com/tokenpak/tokenpak/pull/891))
- `tokenpak compliance` starts the command of TokenPak Pro if Pro is installed. `tokenpak audit` says that it is not implemented. ([#892](https://github.com/tokenpak/tokenpak/pull/892))
- The Codex launcher uses the audit database of the guard that you set. ([#914](https://github.com/tokenpak/tokenpak/pull/914))
- A `cancel` directive takes effect also when the request is refused. ([#927](https://github.com/tokenpak/tokenpak/pull/927))
- Code decorators no longer count as e-mail addresses in the secret scan. ([#933](https://github.com/tokenpak/tokenpak/pull/933))
- `PricingContext` has its six fields again. ([#918](https://github.com/tokenpak/tokenpak/pull/918))
- An empty stage registry that you pass to the optimization pipeline is kept. ([#920](https://github.com/tokenpak/tokenpak/pull/920))
- `from tokenpak.validator import TokenPakValidator` works again. ([#921](https://github.com/tokenpak/tokenpak/pull/921))
- The teacher pack builder and the TOML structure extraction work on Python 3.10. ([#922](https://github.com/tokenpak/tokenpak/pull/922))
- An edit of the list from `FROZEN_TOOL_SCHEMAS()` no longer changes later provider requests. ([#923](https://github.com/tokenpak/tokenpak/pull/923))
- The proxy records request plans again after its execution ledger file is deleted while it runs. ([#923](https://github.com/tokenpak/tokenpak/pull/923))
- `tokenpak validate` reports malformed input instead of raising an exception, and the capability schema accepts `tpk` labels. ([#926](https://github.com/tokenpak/tokenpak/pull/926))

### Changed

- Spend Guard is now TokenPakGuard: `tokenpak_guard:`, `TOKENPAK_GUARD_*`, `/v1/guard/summary` and `X-TokenPak-Guard`. The old names still work. ([#894](https://github.com/tokenpak/tokenpak/pull/894), [#902](https://github.com/tokenpak/tokenpak/pull/902))
- TIP is now the TokenPak Protocol (TPK-1.0): `[TPK: ...]` and `tokenpak protocol`. `[TIP: ...]` and `tokenpak tip` still work. ([#901](https://github.com/tokenpak/tokenpak/pull/901), [#902](https://github.com/tokenpak/tokenpak/pull/902))
- The guard checks the cost once, after the changes of the proxy and after the secret scan. ([#915](https://github.com/tokenpak/tokenpak/pull/915))
- The secret scan reads each different text of a request once and takes less time. ([#933](https://github.com/tokenpak/tokenpak/pull/933))
- The proxy no longer switches on the mirror addresses for OpenRouter, LiteLLM and Vercel AI Gateway by itself. Vault notes are no longer added to requests of Claude Code or of a Claude subscription. ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- When `tokenpak codex` refuses a workspace or isolated home, the message says which file to remove and when that is safe. ([#924](https://github.com/tokenpak/tokenpak/pull/924))
- `tokenpak.core.extensions`, `tokenpak.core.registry.claude_code.register`, `tokenpak.plugins.registry` and `tokenpak.proxy.server_async` are deprecated. ([#906](https://github.com/tokenpak/tokenpak/pull/906))

### Compatibility

- An open question of an earlier version is not sent after the update; send the request again. Approve through the same address and with the same kind of key as the held request. ([#932](https://github.com/tokenpak/tokenpak/pull/932))
- On/off settings of the guard refuse requests if the value is wrong or empty. Before, such a value switched the guard off. If both names are set, `tokenpak_guard` and `TOKENPAK_GUARD_*` count. ([#908](https://github.com/tokenpak/tokenpak/pull/908))
- Before you go back to 1.37.x, move `tokenpak_guard:` to `spend_guard:` and `TOKENPAK_GUARD_*` to `TOKENPAK_SPEND_GUARD_*`, and end approvals with `[TPK: cancel]`. 1.37.x ignores the new names. The release log has all steps. ([#894](https://github.com/tokenpak/tokenpak/pull/894), [#901](https://github.com/tokenpak/tokenpak/pull/901))
- After a broken connection the client gets an error instead of a silent repeat. ([#934](https://github.com/tokenpak/tokenpak/pull/934))
- The proxy refuses a key that clearly belongs to another provider and a request with the same key header more than once (HTTP 400), and more than one `Content-Encoding` value (HTTP 415). ([#873](https://github.com/tokenpak/tokenpak/pull/873), [#908](https://github.com/tokenpak/tokenpak/pull/908))
- For Claude Code, and for other clients with a sign-in instead of a key, the proxy passes on the headers of the client to Anthropic. Remove private headers before the upgrade. ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- In `redact` mode, a request that must reach the provider unchanged gets HTTP 403 if it has a finding. `redact` and `block` can also refuse uploads, embeddings and batches. ([#900](https://github.com/tokenpak/tokenpak/pull/900), [#925](https://github.com/tokenpak/tokenpak/pull/925), [#933](https://github.com/tokenpak/tokenpak/pull/933))
- `ROUTE_POLICIES` has no entries `"openclaw"` and `"sdk"` and no keys `compaction`, `headers`, `stable_cache_stamps` and `cache_cap`; `get_policy(ROUTE_SDK)` and `get_policy(ROUTE_OPENCLAW)` still work. `is_compaction_enabled()` is always `False`. ([#904](https://github.com/tokenpak/tokenpak/pull/904))
- `optimize_cmd` has no parameter `apply`, and the JSON of `tokenpak optimize` has no invented gains. ([#891](https://github.com/tokenpak/tokenpak/pull/891))
- The default of `bypass_directive` in the reroute answer is `[TPK: reroute=skip]`. ([#901](https://github.com/tokenpak/tokenpak/pull/901))
- An extension that replaces `evaluate` of the guard can choose only the scanned body, that body without its directive, or the held body. ([#932](https://github.com/tokenpak/tokenpak/pull/932))
- With `reroute.mode=enforce`, a bare `yes` no longer releases a held request when Session Reroute also pauses it; reply `[TPK: allow=once reroute=skip] continue` to proceed once or `no` to cancel. ([#940](https://github.com/tokenpak/tokenpak/pull/940))
- `route_policy.is_anthropic_oauth_headers` (present in 1.37.1) is removed; import it from `tokenpak.proxy.url_credentials`.
- The [release log](docs/release-log/v1.38.0.md#compatibility) has the full compatibility list.

### Known issues

- **Client permissions can survive uninstall.** `tokenpak integrate <client> --apply` uses `standard` when you press Enter at the tier prompt or run noninteractively without `--tier` (setting Claude Code's `permissions.defaultMode` to `acceptEdits` or Codex's `approval_policy = "on-request"` and `sandbox_mode = "workspace-write"`). Uninstall, including `tokenpak uninstall --soft`, leaves the permission keys that `integrate` wrote in place for every tier — whether `standard` came from Enter or the noninteractive default, or you chose any tier with `--tier` or at the prompt. [Save the original backups](docs/release-log/v1.38.0.md#known-issues) before resetting, reapplying or uninstalling. To remove these keys, run `tokenpak permissions reset` before uninstalling. Reset cannot restore previous choices.
- Check the [custom provider limitations](docs/release-log/v1.38.0.md#known-issues) before removing a provider. An old key can reach another provider. The ledger estimates input usage, and the credential types of the client and the connection can differ.
- The answer 503 to an ordinary request is still repeated, by default up to three sends in all. `TOKENPAK_UPSTREAM_RETRIES=1` prevents that.
- Google Vertex requests with `:rawPredict` or `:streamRawPredict`, and `:generateContent` or `:streamGenerateContent` requests with a full Vertex address, can go past the limits, and their cost is not recorded.
- `redact` does not remove a secret that is the name of a JSON field, a password that only its field name shows, or all of a private key that is split over several strings.
- On non-message routes (such as embeddings, file uploads and batches), bodies over 8 MiB, binary files (containing NUL bytes) and text not in UTF-8, UTF-16 or UTF-32 are skipped by the secret scan and forwarded without scanning, even in `redact` or `block` mode.
- In `redact` mode, e-mail addresses (including `git@github.com`) and phone numbers in Claude Code instructions trigger HTTP 403 (`TOKENPAK_DLP_PII_EMAIL=0` disables the e-mail check; phone numbers have no switch). An unknown DLP mode such as `blok` acts as `warn` and sends secrets.
- In `redact` mode, a JSON file with a finding that is uploaded to Google in resumable steps fails.
- Handoff files of earlier versions stay in `paks/handoffs` and can contain secrets. Delete them. A new handoff can still contain a secret that is split or has no known form.
- An approval can be used up without a send, for example if earlier cost could not be recorded.
- While the usage database is locked, an answer can take more than 10 seconds. The first request after a write error can still go out.
- Removing old cost summaries needs more memory for a moment.
- **Extensions that replace `evaluate` have known edge cases** (the built-in guard is not affected). A replacement does not see a `max=` or a one-time approval that Session Reroute already read. When a host application's request-rewriting hook turns an unclear reply into `yes`, a replacement `evaluate` can treat it as approval and release the held request; Session Reroute in `enforce` mode can still pause the release if the held request triggers a reroute recommendation (`1.37.1` asked again and sent nothing in this case, as the built-in guard still does in `1.38.0`; held-destination checks still apply). When a replacement forwards every request unconditionally while `reroute.mode=enforce` is active and an older hold is open, a short `yes` receives the held-request reroute pause instead of forwarding `yes`, leaving the hold pending and sending nothing extra.
- The [release log](docs/release-log/v1.38.0.md#known-issues) has all known issues.

### Security

- Session Reroute writes no handoff of a conversation in which the secret scan finds a credential, and none for a refused request. Checked files are in `paks/handoffs/checked`. ([#931](https://github.com/tokenpak/tokenpak/pull/931))
- An approved request goes only to the address that it was held for, and an extension that replaces the guard decision cannot send another body. ([#932](https://github.com/tokenpak/tokenpak/pull/932))
- The secret scan also covers embeddings, text uploads, batches, bodies in UTF-16 and UTF-32, and text that is added to a request; see Known issues for non-message bodies over 8 MiB, binary files or other encodings. ([#904](https://github.com/tokenpak/tokenpak/pull/904), [#925](https://github.com/tokenpak/tokenpak/pull/925), [#933](https://github.com/tokenpak/tokenpak/pull/933))
- In `redact` and `block` modes, the proxy refuses a request if the secret scan fails. In `redact` mode, it also refuses a request with a finding when the route requires an unchanged body. ([#900](https://github.com/tokenpak/tokenpak/pull/900), [#908](https://github.com/tokenpak/tokenpak/pull/908), [#925](https://github.com/tokenpak/tokenpak/pull/925))
- A session cap or rolling cap that you set refuses requests when the usage database cannot be read or written; before, the request was sent. The first request after a write error can still go out; see Known issues. ([#929](https://github.com/tokenpak/tokenpak/pull/929))
- With reroute in enforce mode, a request over a hard spending or context limit is refused by that limit; before, it got a reroute pause that could be skipped. ([#927](https://github.com/tokenpak/tokenpak/pull/927))
- Old session cost summaries are removed from every request on the standard proxy before it goes to the provider, also for Claude Code, subscription sign-in and transparent mode. The experimental async server does not unpack compressed requests; see the [release log](docs/release-log/v1.38.0.md#known-issues). ([#928](https://github.com/tokenpak/tokenpak/pull/928))
- A key that clearly belongs to another provider is not sent to Anthropic, OpenAI or Google, also for `/codex/*`, full addresses, keys in the URL and WebSocket connections. The proxy recognizes only some key formats; see Known issues before removing a custom provider. ([#873](https://github.com/tokenpak/tokenpak/pull/873), [#908](https://github.com/tokenpak/tokenpak/pull/908))

## [1.37.1] — 2026-12-22

### Fixed

- Prevent Codex AGENTS.md merge and uninstall from deleting trailing or user-edited content. An existing file is replaced in one step where the system allows it. ([#889](https://github.com/tokenpak/tokenpak/pull/889))
- The proxy no longer changes the content of requests of Claude Code and of a Claude subscription, and keeps their settings for the 1-hour prompt cache. Spend Guard still removes its own instructions, such as `[TIP: allow=once]`. ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- `TOKENPAK_UPSTREAM_*` addresses that you set now work for normal HTTP requests, but not for `/codex/responses` or for a request with a full address. For Google, see Known issues. ([#900](https://github.com/tokenpak/tokenpak/pull/900), [#908](https://github.com/tokenpak/tokenpak/pull/908))
- Spend Guard prices a Gemini request by the model in its address, which is the model that answers. Before, another model name in the body gave the price, also when a held request was approved. The ledger and the reservations, which count the expected cost of requests that still run (off by default), still use the model in the body, see Known issues.
- A request that you approve after a hold goes out with its own headers, each one time, and with all `anthropic-beta` flags of the client. The key is the one of the message with your "yes", so approve with the same account.
- The secret scan no longer takes a decorator in a diff, such as `+@pytest.fixture`, for an e-mail address.

### Changed

- The proxy no longer switches on the mirror addresses `tokenpak-openrouter`, `tokenpak-litellm` and `tokenpak-vercel-ai-gateway` by itself when it starts. Set the address of such a gateway yourself; the release log shows how. ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- Vault notes are no longer added to requests of Claude Code or of a Claude subscription. ([#900](https://github.com/tokenpak/tokenpak/pull/900))

### Compatibility

- After an upgrade or a way back, start new conversations and do not use the old ones, if you use Gemini and Spend Guard asked you a question (answered, open or expired) or you gave it an approval, or if you ever switched on `TOKENPAK_SESSION_FORECAST_INJECTION` or `session_forecast_injection` in `config.yaml`. If your client sends its own session name, it needs a new one. If it sends both `X-Claude-Code-Session-Id` and `X-TokenPak-Session`, give both the same new name.
- Copy your Codex guidance file (`AGENTS.md`) before an upgrade or a way back. The release log shows how to find it.
- The proxy refuses a request to a built-in provider (Anthropic, OpenAI or Google) with a key that clearly belongs to another provider, and a request with the same key header more than once (HTTP 400). It closes a WebSocket connection with code 1008 instead. Exception: if one of two `Authorization` lines is the sign-in to the local proxy, neither line goes to the provider. It refuses an HTTP request with more than one `Content-Encoding` value (HTTP 415). ([#873](https://github.com/tokenpak/tokenpak/pull/873), [#908](https://github.com/tokenpak/tokenpak/pull/908))
- For Claude Code, and for other clients that use a sign-in instead of an API key, the proxy now passes on all headers of the client to Anthropic, for example `X-Project-Name`, and not only a fixed list. Remove private headers before the upgrade. The release log names the headers that it still holds back. ([#900](https://github.com/tokenpak/tokenpak/pull/900))
- In DLP mode `redact`, a request that must reach the provider unchanged, such as one of Claude Code, gets HTTP 403 if it contains a secret, an e-mail address or a phone number. With `TOKENPAK_MODE=transparent` this applies to every client. Before, the proxy changed the request and sent it. ([#900](https://github.com/tokenpak/tokenpak/pull/900))

### Known issues

- With `TOKENPAK_UPSTREAM_GOOGLE` or `TOKENPAK_UPSTREAM_GOOGLE_GENERATIVE_AI` set to a gateway, Gemini requests with an API key (`x-goog-api-key` or `?key=`) get HTTP 401, unless the same gateway is also a custom provider in the Google format and the key is in `x-goog-api-key`. 1.37.0 ignored both settings. Remove both from the environment of the proxy and restart it. Gemini requests then go straight to Google and not to your gateway, as in 1.37.0. While a setting is active, model lists, token counts and embeddings do go to the gateway, with your key.
- When the connection to a provider breaks after the proxy sent a request, or the provider answers with an error such as 503, the proxy can send the same request again, by default at most three times in all. `TOKENPAK_UPSTREAM_RETRIES` changes that number. The provider may charge for each send. A one-time approval in Spend Guard is affected too: one approval can lead to more than one send. To prevent this, set `TOKENPAK_UPSTREAM_RETRIES=1` where the proxy starts, and restart the proxy. The proxy then does not repeat any request, also not after a refused connection. With or without this setting, Spend Guard records no cost for a request that ends with the answer 502 or 504, although the provider may charge for it. If the connection broke after the send, the expected cost can still count in the rolling limits for up to 10 minutes.
- The DLP modes `redact` and `block` check only requests to a model for messages, not others such as `/v1/embeddings` and `/v1/completions`. They also miss text that is added after the scan, such as vault notes (`TOKENPAK_VAULT_INJECTION=1`, off by default), and a body in UTF-16. `redact` does not remove a secret that is the name of a JSON field, or the whole of a private key that is split over several strings; `block` stops both.
- Google Vertex requests with `:rawPredict` or `:streamRawPredict` are not checked. The secret scan does not read them in any DLP mode, so secrets in them are sent. Spend Guard asks no question and applies no limit to them: not for a request, a session or an agent, and no rolling limit. Their cost is not recorded. 1.37.0 does the same. The same checks are skipped, in 1.37.0 too, for `:generateContent` and `:streamGenerateContent` requests that a client sends to TokenPak with a full Vertex address. A full address names the Google server itself, such as `https://us-east5-aiplatform.googleapis.com/v1/projects/...`, and not only the path. With a custom provider entry for that server, these two are checked and their cost is recorded; `:rawPredict` and `:streamRawPredict` are still not checked.
- Write the DLP mode in small letters and without spaces. `Block` acts as `warn`: secrets are sent.
- `redact` can stop every request of Claude Code. An e-mail address counts as a finding, and text such as `git@github.com` or `logo@2x.png` is taken for one. The proxy may not change requests of Claude Code and of a Claude subscription, so they get HTTP 403. Set `TOKENPAK_DLP_PII_EMAIL=0` to switch off the e-mail check; e-mail addresses are then sent.
- Session Reroute can write a handoff file that contains secrets from your messages, in every DLP mode and also when the request is blocked. Set `TOKENPAK_REROUTE_WRITE_HANDOFF=0` to prevent this.
- The proxy recognizes the provider of a key only if the key has a known form. If you remove a provider from the configuration, also remove its key from the clients that used it: a key without a known form can still go to OpenAI or Anthropic.
- If you set a session cap (`session_block_cost_usd`) and the proxy cannot read or write its usage database `monitor.db`, requests go past the cap. The cap is off by default.
- On macOS and Windows, `tokenpak codex` can refuse to start after a crash, with "process evidence; refusing unsafe replacement", although no Codex runs. The release log says how to check and rename the `codex.pid` file. A later version starts beside such a file.
- On macOS, `tokenpak start` can say "Proxy did not start" after 15 seconds, although the proxy starts later, because the lookup of the computer's name is slow. 1.37.0 does the same. Do not start it again. Wait a minute and run `tokenpak status` until it says `running`.
- After a change of version, an old approval, or a "yes" or "continue" to an old question, can let a different Gemini request to a more expensive model through. This concerns requests that name one model in the address and another in the body. See Compatibility.
- Old cost summaries can go to the provider. This concerns you only if you ever switched on `TOKENPAK_SESSION_FORECAST_INJECTION`, or `session_forecast_injection` in `config.yaml` (off by default). Answers then get a summary with cost, tokens and budget left. 1.37.0 removes it from the next request. 1.37.1 does not remove it for Claude Code, for a Claude subscription in other clients, and for every client in transparent mode, also if the setting is off now. Start a new conversation after the upgrade, and also when you change to transparent mode or to a subscription sign-in.
- Long conversations need more time in the proxy if the text contains a JSON escape, such as a line break: on our test PC up to about 60 ms more for a request with 1,000 messages of 400 characters, and up to about 115 ms more with 4,000 characters, in the DLP modes `warn` (the default) and `block`. In `warn`, a long coding conversation with many tool results took about 50 to 65 ms more at 1 MB, and about 220 to 400 ms more at 6 MB.
- If a request has invalid JSON and its model is only in the body, as with Claude and OpenAI, Spend Guard checks only the fixed token limits (by default 500,000 and 1,000,000) and the dollar limits that you set, not the context window of the model.
- If a Gemini request names one model in its address and another in its body, the ledger and the reservations (`reservations_enabled`, off by default) use the model in the body and its price. So a request to an expensive model can pass a limit. Name the same model in both places, or only in the address.
- A "yes" after a hold of Spend Guard has expired (after 10 minutes by default, `TOKENPAK_SPEND_GUARD_PENDING_TTL`) usually still sends the request. It is held again only if it grew by more than 10% of the context window of the model, or if TokenPak does not know that window. If you do not want the request, answer "no".
- An approved request goes to the address that the approval was sent to. Send your "yes" to the address of the held request.
- A wrong on/off value, such as `TOKENPAK_SPEND_GUARD_ENABLED=treu`, switches Spend Guard off without a message. Use `1` or `0`.
- With vault notes on (`TOKENPAK_VAULT_INJECTION=1`, off by default), a custom provider with the OpenAI format gets the note in the Anthropic format if the client sends `x-api-key` or `anthropic-version`. Send the key as `Authorization: Bearer`, without these two headers.
- Two custom providers on the same host name share one circuit breaker, the switch that stops requests to a failing provider for a while: if one fails, the proxy can also refuse requests to the other one.
- If you start the WebSocket server in your own code (`start_ws_server`): leave `Content-Type` out of the handshake and write `anthropic-version` in small letters, or Anthropic can get them twice. For Claude Code, a Claude subscription and transparent mode, the server no longer switches streaming on: send `"stream": true` yourself.

### Security

- Stop routing placeholder, proxy-auth, or non-OpenAI vendor credentials to ChatGPT Codex and reject clear cross-vendor API key mismatches before forwarding. ([#873](https://github.com/tokenpak/tokenpak/pull/873))
- The check for keys of another provider is for the built-in providers. It also covers `/codex/*`, full addresses, keys in the URL and WebSocket connections. ([#908](https://github.com/tokenpak/tokenpak/pull/908))
- In the DLP modes `redact` and `block`, a request is not sent if the scan fails. The scan also reads escaped JSON and WebSocket messages. ([#900](https://github.com/tokenpak/tokenpak/pull/900), [#908](https://github.com/tokenpak/tokenpak/pull/908))
- The secret scan reads a compressed request that has an empty `Content-Encoding` line before the real one. Before, the request was sent without a scan.
- The proxy no longer writes the text of a scanner error, which can quote the request, to its log or its output.

## [1.37.0] — 2026-12-20

### Added

- Native Antigravity statusLine footer overlay, prior-work recall hints in Antigravity and Gemini CLI hooks, and automatic GOOGLE_GEMINI_BASE_URL proxy routing for Antigravity Gemini API key mode. ([#784](https://github.com/tokenpak/tokenpak/pull/784))
- Consistent companion status footer across Claude and Antigravity with live Cache Hot/Warm/Expired expiry countdowns, local expiry timestamps, turn cost deltas, daily budget progress, and degraded-proxy alerts. ([#809](https://github.com/tokenpak/tokenpak/pull/809))
- Consistent `📦 [Session Title]` terminal window titles across `tokenpak claude`, `tokenpak gemini` (Antigravity native `title` overlay), and `tokenpak codex` with `📦 TokenPak <Client>` initial placeholders. ([#809](https://github.com/tokenpak/tokenpak/pull/809))
- `POST /v1/messages/forecast` returns ranges for output, cost and duration, and where they come from. ([#815](https://github.com/tokenpak/tokenpak/pull/815))
- Spend Guard understands Gemini `generateContent` and `streamGenerateContent` requests: limits, approvals, `[TIP: ...]` directives and answers. ([#819](https://github.com/tokenpak/tokenpak/pull/819))
- `GET /ready` says whether the proxy can serve a request now, and names each problem. `tokenpak doctor` shows them. ([#827](https://github.com/tokenpak/tokenpak/pull/827))
- Codex shows a warning when the daily budget of `tokenpak codex` cannot work. ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- Claude Code shows a warning when the daily budget of `tokenpak claude` cannot work. ([#831](https://github.com/tokenpak/tokenpak/pull/831))
- Gemini CLI shows a warning when the daily budget of `tokenpak gemini` cannot work. ([#833](https://github.com/tokenpak/tokenpak/pull/833))
- `tokenpak stop --force` ends the proxy without waiting for its running requests. ([#836](https://github.com/tokenpak/tokenpak/pull/836))
- `tokenpak config set <name> <value>` writes one checked setting and keeps the rest of the file. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- `tokenpak config validate` checks the configuration file in effect: wrong values, unknown names with similar ones, and damaged lines. `tokenpak start` shows the same. ([#843](https://github.com/tokenpak/tokenpak/pull/843))
- `tokenpak start`, `config validate`, `config set`, `config doctor` and `doctor` name settings and variables that have no effect in this version. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- The request ledger has two new columns, `proxy_overhead_ms` and `proxy_compressed_tokens`. ([#854](https://github.com/tokenpak/tokenpak/pull/854))
- After a compaction, Claude Code and Codex get the IDs of the Paks that the session loaded and the number of its journal entries, so that the model can read them again. ([#855](https://github.com/tokenpak/tokenpak/pull/855))
- `tokenpak activate <file>` checks and installs a signed license file. ([#857](https://github.com/tokenpak/tokenpak/pull/857))
- The alert `provider_down` fires while the proxy refuses requests to a provider that failed again and again. ([#858](https://github.com/tokenpak/tokenpak/pull/858))
- `ContextStore.resolve_range` reads a part of a large shared object. ([#860](https://github.com/tokenpak/tokenpak/pull/860))
- `scripts/eval/compression_replay.py` measures offline whether shorter tool outputs cost less for each completed task. ([#862](https://github.com/tokenpak/tokenpak/pull/862))
- `/stats` has `prompt_tokens` and the cache reads by four origins. ([#863](https://github.com/tokenpak/tokenpak/pull/863))
- `GET /v1/dashboard/summary` has the totals of one time window. ([#865](https://github.com/tokenpak/tokenpak/pull/865))
- The MCP tool `resolve_ctx` reads a large shared object in parts with `offset` and `length`. ([#866](https://github.com/tokenpak/tokenpak/pull/866))
- Conservative dry-run-by-default `tokenpak cleanup` command with launch leases and safe SQLite maintenance. ([#867](https://github.com/tokenpak/tokenpak/pull/867))

### Fixed

- Schema-safe Google systemInstruction vault injection without adding stream/model fields, Gemini contents support in capsule estimation/builder, and global mcp_config.json session-directory hygiene across launches. ([#784](https://github.com/tokenpak/tokenpak/pull/784))
- Skip unconfigured config-only peer clients during auto tokenpak gemini doctor checks and warn rather than fail when the agy CLI binary is absent on Antigravity IDE-only installs. ([#802](https://github.com/tokenpak/tokenpak/pull/802))
- Persist the model name in companion budget.db estimate rows and align Python and bash daily-spend readers on kind-based actual versus estimate classification. ([#802](https://github.com/tokenpak/tokenpak/pull/802))
- Raise the MCP cache_audit proxy timeout to 20s (configurable via TOKENPAK_CACHE_AUDIT_TIMEOUT_SECONDS) and report proxy timeouts distinctly from unreachable proxies. ([#802](https://github.com/tokenpak/tokenpak/pull/802))
- The proxy reuses its provider connections between the requests of a session instead of making a new TLS handshake for each request. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- The proxy does not store provider cookies, so a cookie from one request is not sent with another. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- The connection pool's `reuse_rate` counts real connections. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- Session cost and forecast reads no longer scan the whole request ledger after each request, and the status line no longer starts one slow read after another. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- The proxy accepts bursts of more than 5 connections without a delay of 0.5 seconds or more. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- Reports and forecasts for the last hours or days select the right requests in every time zone. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- Session Reroute no longer reports a session as expired because of the local time zone. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- `tokenpak doctor` and the Prometheus export report the tokens that compression removed, not 100% savings without compression. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- A per-fleet rolling cap that you set now also applies to requests without an `X-TokenPak-Agent` header. The built-in caps still apply only to requests with the header. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- Rolling token caps no longer count input that the provider read from its cache, or the input of a request that the provider refused. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- A request that did not reach the provider no longer counts toward the rolling caps for 10 minutes. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- The turns-left estimate works for sessions without an `X-TokenPak-Agent` header. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- Spend Guard no longer counts the old conversation again after a compaction, cleared tool results, a rewind or a subagent start, so these requests are not refused by mistake. ([#807](https://github.com/tokenpak/tokenpak/pull/807))
- Spend Guard reads the page count of PDFs with compressed object streams instead of assuming 600 pages. ([#807](https://github.com/tokenpak/tokenpak/pull/807))
- Spend Guard counts tool calls, files, audio and images of OpenAI Chat requests, and learns from the provider's token count for them. ([#807](https://github.com/tokenpak/tokenpak/pull/807))
- After you approve a held request, Spend Guard uses the provider's token count for the rest of the conversation and does not ask again for the same file. ([#807](https://github.com/tokenpak/tokenpak/pull/807))
- One refused request (such as HTTP 429) no longer hides the totals, context and forecast of the whole session, and no longer removes the session from the forecast history. ([#808](https://github.com/tokenpak/tokenpak/pull/808))
- One refused request no longer makes Reroute take a warm session for a cold one and show a saving that does not exist. ([#808](https://github.com/tokenpak/tokenpak/pull/808))
- `tokenpak forecast` uses the requests that TokenPak recorded, instead of a file that nothing writes, and bases the average of a short history on the days that it covers. ([#811](https://github.com/tokenpak/tokenpak/pull/811))
- The session forecast of a long session compares it with sessions of a similar length, so the remaining tokens and cost are no longer many times too high. When too few sessions were that long, it reports `learning`. ([#812](https://github.com/tokenpak/tokenpak/pull/812))
- Session Reroute uses the real lifetime and write price of the prompt cache (1 hour in Claude Code, 30 minutes for GPT-5.6 and later), so it no longer reports a warm session as expired. ([#813](https://github.com/tokenpak/tokenpak/pull/813))
- Spend Guard understands "yes", "no" and `[TIP: ...]` in Claude Code, which adds the reply to the refused message. Before, the session stayed blocked. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- Claude Code and other clients can show the answers of Spend Guard to "no", `[TIP: cancel]` and `[TIP: estimate=on]`. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- In a session, `[TIP: allow=15m]` ends 15 minutes after its first request. Before, the same message started it again. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- A used `[TIP: ...]` directive does not approve again when the client sends its message again with changes, and does not lift the durable token cap for the next message. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- A `[TIP: max=$N]` directive with `accounting_basis: provider_tokens` gets a question, not an internal error. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- The forecast of one request uses the measured first-byte times of the session and model, knows the session of each client, no longer counts new input as cached, and prices cache writes by their lifetime. ([#815](https://github.com/tokenpak/tokenpak/pull/815))
- Strict request validation also checks a request to which TokenPak added a cache marker, and no longer refuses `count_tokens` requests. ([#815](https://github.com/tokenpak/tokenpak/pull/815))
- Reports and the live counters of the proxy no longer count requests that the provider refused as usage. `tokenpak status` shows their number on a line of its own, and `/stats` has it in `refused_requests`. ([#816](https://github.com/tokenpak/tokenpak/pull/816))
- Costs, savings and dollar limits use the published prices of Claude Opus 5.5, Sonnet 5.5, Haiku 5.5, Fable 5.2 and Mythos 5.2, the GPT-6 models, and the GPT-5 Pro models. ([#817](https://github.com/tokenpak/tokenpak/pull/817))
- The recorded cost and the estimates use the higher price of a long prompt, for models that have one. ([#817](https://github.com/tokenpak/tokenpak/pull/817))
- `tokenpak prove` counts the cached tokens of a Claude prompt at their price. ([#817](https://github.com/tokenpak/tokenpak/pull/817))
- With `reservations_enabled`, an answer without complete usage, a refused request or a lost connection does not block the requests after it. ([#818](https://github.com/tokenpak/tokenpak/pull/818))
- With `reservations_enabled`, `[TIP: allow]` and `[TIP: bypass]` do not skip the rolling caps. ([#818](https://github.com/tokenpak/tokenpak/pull/818))
- With `reservations_enabled`, a request that the provider refused uses no tokens of a rolling cap. ([#818](https://github.com/tokenpak/tokenpak/pull/818))
- After a request with a stored `prompt` of OpenAI or an `item_reference`, Spend Guard no longer adds its size to a request without it. ([#819](https://github.com/tokenpak/tokenpak/pull/819))
- The ledger stores the model of a Gemini request, the usage of a Gemini stream that comes as a JSON list, and the usage of Google's Chat Completions address. ([#819](https://github.com/tokenpak/tokenpak/pull/819))
- The current Gemini models have Google's prices and context windows, also when a client writes them as `models/...` or `google/...`. Before, they all had the price of an older model. ([#820](https://github.com/tokenpak/tokenpak/pull/820))
- `tokenpak prove` takes the price of the model itself, for example for `gpt-4o-mini-2024-07-18`. It took the price of a model with a shorter name. ([#820](https://github.com/tokenpak/tokenpak/pull/820))
- Answers without an output count, such as Chat Completions streams and streams that you stop, have an estimated output, and an estimated input if that is missing too, in the ledger, so reports and cost limits see them. ([#821](https://github.com/tokenpak/tokenpak/pull/821))
- On Windows, stopping an answer no longer counts as a failure of the provider. Five stops in a minute blocked all requests to it. ([#821](https://github.com/tokenpak/tokenpak/pull/821))
- When Spend Guard blocks a subagent of Claude Code, your main conversation goes on, and a question to you no longer stops your subagents. ([#822](https://github.com/tokenpak/tokenpak/pull/822))
- A Codex rate limit reaches Codex at once, with the text of the provider and the time to wait. The proxy no longer repeats the request with waits of up to two minutes, and no longer stops requests with an API key because of it. ([#824](https://github.com/tokenpak/tokenpak/pull/824))
- A header of the provider with a character outside Latin-1 no longer breaks the answer. ([#824](https://github.com/tokenpak/tokenpak/pull/824))
- An answer with a compression that the proxy does not know keeps the name of that compression, so the client can read it. ([#824](https://github.com/tokenpak/tokenpak/pull/824))
- A request body that the client sends in chunks reaches the provider. Before, the provider got an empty body. ([#825](https://github.com/tokenpak/tokenpak/pull/825))
- A request whose body is cut or has a wrong size gets an error and does not go to the provider. Before, the provider could get a part of the body. ([#825](https://github.com/tokenpak/tokenpak/pull/825))
- A `CONNECT` tunnel no longer loses data when one side is slow or has finished sending. ([#825](https://github.com/tokenpak/tokenpak/pull/825))
- An error in answer to a request with a stream keeps the headers of the provider, such as `Retry-After`. ([#826](https://github.com/tokenpak/tokenpak/pull/826))
- After many failures of a provider, a request that the proxy refuses itself no longer blocks this provider until a restart. ([#827](https://github.com/tokenpak/tokenpak/pull/827))
- The Kubernetes example uses `/ready` as the readiness probe and sends the token of the proxy. ([#827](https://github.com/tokenpak/tokenpak/pull/827))
- `POST /ingest` stores the usage entry before it returns the ID. Before, the proxy returned an ID and stored nothing. `POST /ingest/batch` works in the proxy too. ([#828](https://github.com/tokenpak/tokenpak/pull/828))
- `tokenpak codex` now takes the cost of a session from the token counts that Codex records. Before, the stored cost was about 1,000 times lower than that of one request's input, and `--budget` almost never stopped anything. ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- The Codex hooks now run on Windows, and on machines without the `sqlite3` program. On Windows, Codex asks once to trust the changed commands (`/hooks`). ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- A budget for Codex sessions now also covers the first prompt of a new session and the requests within a long turn. ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- Gemini requests with Google's own key (`x-goog-api-key` or `?key=`) go through the proxy, with `/v1beta/` and `/v1/` paths. `tokenpak gemini` works with an API key. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- A request without a key gets the key that you configured for a custom provider (`api_key_env`) or for the credential router. Before, it got 401. A provider that needs no key, such as a local model, works too. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- The credential router sends a Google API key in `x-goog-api-key`, and a bearer token for Anthropic in `Authorization`. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- A key with a space or a line break at its end works. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- The proxy no longer adds Anthropic's `cache_control` field to requests for other providers. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- `tokenpak claude` now takes the cost of a session from the token counts that Claude Code records. Before, the estimate for a prompt in a long session was often more than 100 times too high, and `--budget` refused prompts without a reason. ([#831](https://github.com/tokenpak/tokenpak/pull/831))
- A budget for Claude Code sessions now also covers subagents and the requests within a long turn. ([#831](https://github.com/tokenpak/tokenpak/pull/831))
- A budget for Claude Code sessions no longer needs the `sqlite3` program on Linux and macOS. ([#831](https://github.com/tokenpak/tokenpak/pull/831))
- `tokenpak gemini` now takes the cost of a session from the token counts that Gemini CLI and Antigravity record. Before, it guessed from the size of the session file, and `--budget` could refuse too early or never. ([#833](https://github.com/tokenpak/tokenpak/pull/833))
- A budget for Antigravity now also stops a long turn. ([#833](https://github.com/tokenpak/tokenpak/pull/833))
- The journal has a line for each turn of a Gemini CLI or Antigravity session. ([#833](https://github.com/tokenpak/tokenpak/pull/833))
- On Windows, `tokenpak start` and `tokenpak setup --start` start the proxy without a UTF-8 setting for Python. Before, the proxy ended when it printed its start banner. ([#834](https://github.com/tokenpak/tokenpak/pull/834))
- On Windows, commands such as `tokenpak status`, `doctor` and `integrate` work when their output goes to a pipe or a file. ([#834](https://github.com/tokenpak/tokenpak/pull/834))
- On Windows, `tokenpak stop`, `restart` and `uninstall` let running answers finish (up to `TOKENPAK_SHUTDOWN_TIMEOUT`, default 30 seconds), and their requests are in the ledger. ([#836](https://github.com/tokenpak/tokenpak/pull/836))
- On Windows, a second proxy can no longer take the port and the PID file of a running proxy. ([#836](https://github.com/tokenpak/tokenpak/pull/836))
- On Windows, Ctrl+C in the terminal or closing it no longer ends a proxy that `tokenpak start` started there. ([#836](https://github.com/tokenpak/tokenpak/pull/836))
- `tokenpak start`, `restart`, `status`, `doctor` and the other commands use the port that `tokenpak setup` saved. ([#837](https://github.com/tokenpak/tokenpak/pull/837))
- `tokenpak start` works without a provider key in the configuration or in the environment. ([#837](https://github.com/tokenpak/tokenpak/pull/837))
- `tokenpak restart` checks the configuration before it stops the running proxy. ([#837](https://github.com/tokenpak/tokenpak/pull/837))
- `tokenpak start` refuses settings that Spend Guard cannot read; before, the proxy started and refused each request. ([#837](https://github.com/tokenpak/tokenpak/pull/837))
- The proxy uses the profile that `tokenpak setup` saved, and `TOKENPAK_PROFILE=transparent` and `python -m tokenpak.proxy --profile` have an effect. ([#838](https://github.com/tokenpak/tokenpak/pull/838))
- `mode` and `capsule_builder.enabled` in `config.yaml` have an effect when no profile is chosen in the environment. ([#838](https://github.com/tokenpak/tokenpak/pull/838))
- All commands read and write the same `config.yaml`; `tokenpak debug on` stays on, and the proxy then prints one line for each request. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- The file of `tokenpak config init` no longer switches on dollar limits or a longer timeout. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- `tokenpak config show` shows the values that the proxy uses. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- The Spend Guard limits for all agents stay in force when the configuration file is emptied, removed or loses its `spend_guard` section while the proxy runs. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- `tokenpak prove` finds its scenarios in an installed package, and reads and writes them as UTF-8. ([#842](https://github.com/tokenpak/tokenpak/pull/842))
- The offline compression no longer treats different messages of up to three characters, such as "yes" and "no", as copies. ([#842](https://github.com/tokenpak/tokenpak/pull/842))
- `tokenpak validate-config`, `config-check` and `diagnose` no longer call a correct file invalid. ([#843](https://github.com/tokenpak/tokenpak/pull/843))
- `reroute.mode: off` and `validation.mode: off` without quotes are off. ([#843](https://github.com/tokenpak/tokenpak/pull/843))
- `tokenpak doctor --fix` writes the normal `config.yaml`, not an old JSON format, and keeps the port and the profile of a damaged file when it can read them. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- `tokenpak config doctor` no longer calls known `TOKENPAK_*` variables unknown. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- `tokenpak doctor` and `config doctor` name a `TOKENPAK_*` variable that must be a number and is none. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- The guides no longer say that `TOKENPAK_DB=/dev/null` stores no records. It never did this: the proxy writes to the usual ledger. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- The guides name only variables that TokenPak uses, and no longer describe a Redis cache, a PostgreSQL database, a limit of requests per minute, a WebSocket address or failover. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- `tokenpak index` and its watcher remove deleted files from the index, and the watcher follows renamed files. ([#845](https://github.com/tokenpak/tokenpak/pull/845))
- `redact` mode keeps the name before an API key, so the arguments of a tool call stay valid JSON. ([#846](https://github.com/tokenpak/tokenpak/pull/846))
- Bound MCP HTTP/batch response sizes, handle empty TOKENPAK_PROXY_URL, fix vault block ID decoding, and deduplicate Gemini hook installs. ([#850](https://github.com/tokenpak/tokenpak/pull/850))
- Apply workload-aware 5m and 1h (2x) cache-write pricing across telemetry pricing, cost estimators, and cache audit. ([#851](https://github.com/tokenpak/tokenpak/pull/851))
- A wrong price band in the catalog no longer stops the load of all models. ([#851](https://github.com/tokenpak/tokenpak/pull/851))
- `tokenpak prove` no longer installs `tmux` with `sudo` or Homebrew. ([#852](https://github.com/tokenpak/tokenpak/pull/852))
- `status`, `start` and `setup` compare the whole port when they tell if a client uses the proxy. ([#852](https://github.com/tokenpak/tokenpak/pull/852))
- `doctor` no longer warns about a `TOKENPAK_PORT` that is not 8766. ([#852](https://github.com/tokenpak/tokenpak/pull/852))
- `tokenpak uninstall --hard` keeps the newest rows of the session journal and the budget history, and no longer deletes the spend history, links or databases of other programs. ([#853](https://github.com/tokenpak/tokenpak/pull/853))
- `tokenpak uninstall` removes the Gemini and Antigravity companion too. ([#853](https://github.com/tokenpak/tokenpak/pull/853))
- `tokenpak uninstall --hard` deletes nothing while a TokenPak proxy without a PID file runs. ([#853](https://github.com/tokenpak/tokenpak/pull/853))
- `GET /metrics` shows the requests, saved tokens and latency of the request ledger, and no longer counts cache reads as saved tokens. ([#854](https://github.com/tokenpak/tokenpak/pull/854))
- `tokenpak home migrate` merges request ledgers of different versions. ([#854](https://github.com/tokenpak/tokenpak/pull/854))
- `tokenpak update` and `tokenpak uninstall --hard` use uv or pipx when one of these installed TokenPak, and no longer break an installation with TokenPak Pro. ([#856](https://github.com/tokenpak/tokenpak/pull/856))
- On Windows, `tokenpak update` (with pip or pipx) and `tokenpak uninstall --hard` show the command for the package, because nothing can replace `tokenpak.exe` while it runs. ([#856](https://github.com/tokenpak/tokenpak/pull/856))
- A license with only a `plan` is not shown as Free any more, and `tokenpak activate` does not store the usual name of a license file as a key. ([#857](https://github.com/tokenpak/tokenpak/pull/857))
- The views of `tokenpak status` that read the ledger no longer count cached tokens twice and use the price of each request. `status` shows the proxy's own time apart from the time of the request. ([#858](https://github.com/tokenpak/tokenpak/pull/858))
- The `error_spike` alert works with a running proxy, and a proxy without requests gives no `cache_drop` alert. ([#858](https://github.com/tokenpak/tokenpak/pull/858))
- The terminal dashboard shows the counters of a running proxy. ([#858](https://github.com/tokenpak/tokenpak/pull/858))
- `tokenpak last`, `models` and `stats` count only compression by TokenPak as removed tokens. ([#858](https://github.com/tokenpak/tokenpak/pull/858))
- On Windows, `tokenpak codex doctor` finds Codex hooks that cannot start (old `bash` commands, or a Python that is gone), and the native Codex launcher repairs them. ([#859](https://github.com/tokenpak/tokenpak/pull/859))
- The Codex setup does not stop any more at a curly quote in `config.toml` or `AGENTS.md` on Windows, and it finds Codex if only `codex.cmd` is on `PATH`. ([#859](https://github.com/tokenpak/tokenpak/pull/859))
- The Codex setup leaves the hooks of other tools at their place in `hooks.json`, so Codex does not ask you to trust them again. ([#859](https://github.com/tokenpak/tokenpak/pull/859))
- Writers that share the same content no longer change each other's recipients, expiry or revocation in the context store, and parallel use no longer loses permissions or breaks the audit chain. ([#860](https://github.com/tokenpak/tokenpak/pull/860))
- `tokenpak home migrate` does not mix the histories of two context stores. ([#860](https://github.com/tokenpak/tokenpak/pull/860))
- Vault blocks that TokenPak stored on Windows no longer count as changed because of their line ends. ([#861](https://github.com/tokenpak/tokenpak/pull/861))
- The SQLite Vault index, the BM25 retriever and the semantic map read UTF-8 on Windows. ([#861](https://github.com/tokenpak/tokenpak/pull/861))
- `vault_search` finds matches in small vaults of up to 20 blocks. Automatic injection keeps its limit. ([#861](https://github.com/tokenpak/tokenpak/pull/861))
- `vault_retrieve` with a path no longer returns a file with another path. ([#861](https://github.com/tokenpak/tokenpak/pull/861))
- Automatic caching of OpenAI and Google, and caches that the client set up, no longer count as savings of TokenPak. ([#863](https://github.com/tokenpak/tokenpak/pull/863))
- The live cost uses the one-hour price for cache writes that live one hour. ([#863](https://github.com/tokenpak/tokenpak/pull/863))
- `tokenpak dashboard --show-token` shows the real place of the token file, and the token file is private from its first byte. ([#864](https://github.com/tokenpak/tokenpak/pull/864))
- The burn rate of the web dashboard for "All" uses the age of the ledger. ([#865](https://github.com/tokenpak/tokenpak/pull/865))
- A request line that is no JSON object, such as a number with 5,000 digits, no longer ends the companion MCP server. ([#866](https://github.com/tokenpak/tokenpak/pull/866))
- `resolve_ctx` finds a context store that is still in the older home folder. ([#866](https://github.com/tokenpak/tokenpak/pull/866))
- A proxy that starts while another program locks the request ledger records again when the ledger is free. ([#867](https://github.com/tokenpak/tokenpak/pull/867))
- `tokenpak doctor` and the guides no longer name `tokenpak maintenance`, which does not exist. ([#867](https://github.com/tokenpak/tokenpak/pull/867))
- `tokenpak serve` listens on `TOKENPAK_BIND_ADDRESS`, so a proxy in a container can be reached. ([#868](https://github.com/tokenpak/tokenpak/pull/868))
- The security, compliance and deployment guides describe only functions that exist, and `docker-compose.yml` no longer switches the anonymous metrics on. ([#868](https://github.com/tokenpak/tokenpak/pull/868))
- Bound proxy downstream request-body read timeouts without interrupting long SSE streams or poisoning provider circuit breakers (`TOKENPAK_CLIENT_READ_TIMEOUT`, 30 seconds). ([#869](https://github.com/tokenpak/tokenpak/pull/869))
- Accept `X-TokenPak-Auth` without stripping provider `Authorization` headers, and honor both the canonical and the legacy reroute wire keys. ([#870](https://github.com/tokenpak/tokenpak/pull/870))

### Changed

- `TOKENPAK_UPSTREAM_CONCURRENCY` applies to a whole session, and to all requests without a session header together, for each provider. Its default is 64 instead of 3. ([#804](https://github.com/tokenpak/tokenpak/pull/804))
- A rolling cap value that is not a number is ignored and reported in the log. ([#805](https://github.com/tokenpak/tokenpak/pull/805))
- Spend Guard asks for approval when a request holds a file or image whose size it cannot read. Before, it could refuse such a request with no way to approve it. ([#807](https://github.com/tokenpak/tokenpak/pull/807))
- Format the companion status footer as `context XX% | Cache YY.Y% | Hot/Warm/Expired` on Claude and `context XX% | Cache YY.Y% | exp ~H:MMp` on Antigravity with 1-decimal cache hit rates. ([#810](https://github.com/tokenpak/tokenpak/pull/810))
- The opt-in time forecast reports `insufficient_data` after turn 15, because its evidence ends there. ([#812](https://github.com/tokenpak/tokenpak/pull/812))
- The answers to a cancelled request and to an estimate have the format of the provider, with the details in their `spend_guard` field. A streamed request gets a stream with only the text. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- Session Reroute estimates the length of the next answer from the rows of the same model, not of all models in the session. ([#815](https://github.com/tokenpak/tokenpak/pull/815))
- A JSON error of a provider reaches the client as the provider sent it, with fields such as `code`, `param` and `overloaded_error`. Before, the proxy replaced it with its own form. ([#826](https://github.com/tokenpak/tokenpak/pull/826))
- `GET /health` reports `degraded` when the proxy refuses a provider, loses ledger rows, has a stalled request, or has no free connections or files. The HTTP status stays 200. ([#827](https://github.com/tokenpak/tokenpak/pull/827))
- The usage app refuses an empty `model` or `id` and numbers in `extra` that are a text, `null` or `true`, or a `cache_tokens` below 0 or with a fraction. Usage entries can have at most 64 levels, and query totals that are too large for a number give an error instead of `null`. ([#828](https://github.com/tokenpak/tokenpak/pull/828))
- The companion's journal no longer gets two lines for each Codex tool call, so `journal_read` shows the notes and turns again. ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- The proxy parses the body of a Claude Code request once before it sends it, not about 16 times. In a long conversation, it sends the request 20 to 40% sooner. ([#832](https://github.com/tokenpak/tokenpak/pull/832))
- The refresh of the telemetry server runs an agent telemetry script only when `TOKENPAK_TELEMETRY_SCRIPT` names it. ([#835](https://github.com/tokenpak/tokenpak/pull/835))
- `tokenpak stop` waits until the proxy has ended and gives exit code 1 when it has not; `restart` then starts no second proxy, and `uninstall --hard` deletes nothing. ([#836](https://github.com/tokenpak/tokenpak/pull/836))
- An invalid saved port stops `start`, `restart` and `serve` with a message; before, 8766 was used. ([#837](https://github.com/tokenpak/tokenpak/pull/837))
- `minimal` is a profile name everywhere, with the settings of `safe`; `tokenpak setup` does not write unused `modules` switches any more. ([#838](https://github.com/tokenpak/tokenpak/pull/838))
- `tokenpak home init` writes `config.yaml`; `setup` and `init --force` keep the old file as `config.yaml.bak`. ([#839](https://github.com/tokenpak/tokenpak/pull/839))
- The default file of `tokenpak config init` has only settings that work. ([#844](https://github.com/tokenpak/tokenpak/pull/844))
- `tokenpak update` no longer replaces a source folder (`pip install -e`) with the package from PyPI. ([#856](https://github.com/tokenpak/tokenpak/pull/856))
- Compression of code, logs, JSON and YAML, and automatic failover are not listed as Pro features any more. They are free. ([#857](https://github.com/tokenpak/tokenpak/pull/857))
- The web dashboard asks the proxy 30 instead of 132 times a minute. ([#865](https://github.com/tokenpak/tokenpak/pull/865))

### Compatibility

- `config-check` and `validate-config` end with 3 for a missing file and 8 for a damaged one; `validate-config` ends with 0 and not 2 if there are only warnings. ([#843](https://github.com/tokenpak/tokenpak/pull/843))
- Require `--yes` confirmation for persistent `permissions set auto` and `integrate --tier auto` where nobody can answer, and stop emitting dashboard `?token=` query-string URLs. ([#864](https://github.com/tokenpak/tokenpak/pull/864))
- Make offline `tokenpak compress` lossless by default and gate heuristic summarization and the removal of repeated messages behind `--lossy`. ([#871](https://github.com/tokenpak/tokenpak/pull/871))
- The setup for OpenClaw removes the provider `tokenpak-claude-code` that it added in earlier versions. Choose another model for agents that use it. `tokenpak.sdk.openclaw.execute_via_claude_code` is gone. ([#880](https://github.com/tokenpak/tokenpak/pull/880))

### Known issues

- Costs that are already in the history are not calculated again. ([#817](https://github.com/tokenpak/tokenpak/pull/817))

### Security

- `[TIP: cancel]` without a held request no longer skips Spend Guard. ([#814](https://github.com/tokenpak/tokenpak/pull/814))
- A small compressed request can no longer fill the memory of the proxy. A body above `TOKENPAK_MAX_DECOMPRESSED_REQUEST_BYTES` gets 413. ([#825](https://github.com/tokenpak/tokenpak/pull/825))
- The usage routes of the proxy refuse requests from web pages (`Origin` header, HTTP 403) and bodies that are not `application/json` (HTTP 415). ([#828](https://github.com/tokenpak/tokenpak/pull/828))
- The Codex hooks no longer put text from an event into SQL statements. ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- The process that writes the companion's journal no longer runs Python files from the project folder (Claude Code, Codex and Gemini). ([#829](https://github.com/tokenpak/tokenpak/pull/829))
- A request that a browser sends for a web page never gets a configured key or the Codex sign-in. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- The proxy token in an `Authorization` header with an unusual spelling no longer reaches OpenAI or a custom provider. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- An error about a wrong header no longer shows or stores the API key in this header. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- The proxy no longer sends a Google API key in the header `x-goog-api-key` to other providers. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- An API key in the address of a request is not stored in the ledger, the execution ledger or recovery records. ([#830](https://github.com/tokenpak/tokenpak/pull/830))
- `tokenpak start`, `restart`, `setup --start`, `update`, `uninstall` and the Codex and Gemini doctors no longer run Python files from the folder where you call them. ([#835](https://github.com/tokenpak/tokenpak/pull/835))
- The workers of `tokenpak serve --workers` (Python 3.11 and later) and the refresh of the telemetry server no longer run Python files from the current folder. ([#835](https://github.com/tokenpak/tokenpak/pull/835))
- With Python 3.10, the MCP server, the hooks and the status line no longer run Python files from the project folder. ([#835](https://github.com/tokenpak/tokenpak/pull/835))
- The proxy refuses a request with `TOKENPAK_COMPLIANCE_PROVIDER` or the header `X-TokenPak-Compliance`, and `tokenpak claude` does not start with the variable. The guide said that these send Claude Code traffic through Amazon Bedrock, but such a route does not exist: the requests went to the normal provider. If you used one of them, check what you sent. ([#841](https://github.com/tokenpak/tokenpak/pull/841))
- No index holds `.env` files, private keys, data files that are named after secrets (the list is in `docs/cache.md`), images, ignored files or files outside the indexed folder any more. `tokenpak index`, its watcher and `tokenpak vault repair` also remove them from existing indexes by path. ([#845](https://github.com/tokenpak/tokenpak/pull/845))
- The secret scanner finds the key formats of today (Anthropic, OpenAI, Google, GitHub, GitLab, npm, AWS temporary keys, Stripe, JSON Web Tokens and others), `Authorization` headers, passwords in URLs and passwords without quotes, and it removes whole private keys. Before, `redact` mode replaced only the first line of a private key. ([#846](https://github.com/tokenpak/tokenpak/pull/846))
- The URL adapter connects only to public addresses that it has checked, also for `robots.txt` and redirects. It refuses shared addresses (`100.64.0.0/10`), names that cannot be looked up, and answers of more than 10 MB or 60 seconds. ([#848](https://github.com/tokenpak/tokenpak/pull/848))
- Add Host/Origin/auth guard to telemetry, vault-ingest, and standalone monitor HTTP servers; fix stored XSS in telemetry dashboard and package monitor UI. ([#849](https://github.com/tokenpak/tokenpak/pull/849))
- Addresses from `fleet.yaml`, the command line and tunnel records can no longer become options of `ssh` or `scp`. ([#852](https://github.com/tokenpak/tokenpak/pull/852))
- Single features of a license (`features_override`) end when the license expires or is revoked, TokenPak honors the note of TokenPak Pro that a license is withdrawn, and a license file with a wrong signature gives no Pro features. ([#857](https://github.com/tokenpak/tokenpak/pull/857))
- The context store records refused reads and removes the stored bytes when the last permission is revoked or expired. ([#860](https://github.com/tokenpak/tokenpak/pull/860))
- `dashboard.require_token` now protects the data of the web dashboard in a browser. Before, it had no effect. ([#865](https://github.com/tokenpak/tokenpak/pull/865))
- The guides no longer name a container image that this project does not publish, and the nginx examples check the proxy token. ([#868](https://github.com/tokenpak/tokenpak/pull/868))
- The proxy token in `X-TokenPak-Auth` is no longer stored with a request that Spend Guard holds, and a web page can no longer write a handoff file. ([#870](https://github.com/tokenpak/tokenpak/pull/870))
- The proxy no longer loads files such as `.env` from a vault index that an older version made. ([#879](https://github.com/tokenpak/tokenpak/pull/879))
- The `X-TokenPak-Backend: claude-code` backend is removed, so no request can start a local `claude` program. A request to a provider with this header gets HTTP 410. ([#880](https://github.com/tokenpak/tokenpak/pull/880))

## [1.36.1] — 2026-12-18

### Fixed

- CLI Doctor skips malformed circuit provider entries and preserves valid circuit results. ([#679](https://github.com/tokenpak/tokenpak/pull/679))
- Codex session-home provisioning handles unreadable credential JSON without propagating decoder errors. ([#725](https://github.com/tokenpak/tokenpak/pull/725))
- Shell scripts are checked out with LF line ends on every platform, so a wheel built from a fresh Windows checkout ships hook scripts that bash can run. ([#730](https://github.com/tokenpak/tokenpak/pull/730))
- Session forecast history counts cache reads and writes once when the provider includes them in input tokens. ([#744](https://github.com/tokenpak/tokenpak/pull/744))
- Proxy hardening from the audit: the proxy checks the Host header of every direct request, the claude-code backend returns 410 unless opted in with the proxy token, cache-invalidator events store digests written in the background, and DLP and reroute scans run in linear time. ([#795](https://github.com/tokenpak/tokenpak/pull/795))
- POST endpoints under `/tpk/v1/*` and `/pak/v1/*` now refuse cross-site and non-JSON requests, journal and capsule paths refuse unsafe session ids, GET endpoints there refuse a non-loopback Host, `resolve_ctx` reads only the default context store for the bound session, Pak import and vault block reads stay inside their store folders, auto-reindex runs only for a configured vault root, and a working-directory `tokenpak.config.json` no longer loads plugins. ([#796](https://github.com/tokenpak/tokenpak/pull/796))
- Spend Guard no longer runs schema setup on every request or contends for its local database under concurrent requests, which could stall proxied requests for minutes. ([#797](https://github.com/tokenpak/tokenpak/pull/797))
- When Spend Guard's local database stays locked after its retries, the proxy answers HTTP 503 with Retry-After instead of 402, and the request is still not sent upstream. ([#797](https://github.com/tokenpak/tokenpak/pull/797))
- `tokenpak setup --budget-daily` no longer writes a config key that made Spend Guard refuse every request; the flag is accepted and reports that no daily cap is applied. ([#797](https://github.com/tokenpak/tokenpak/pull/797))
- A byte-identical retry of a blocked "continue" stays blocked instead of approving itself, and `[TIP: allow=once]` approves one request, not the later tool-loop requests of the same turn. ([#797](https://github.com/tokenpak/tokenpak/pull/797))
- Opted-in response capture and `POST /pak/v1/promote` work with TokenPak Pro 0.7.2, which requires its daemon token. ([#798](https://github.com/tokenpak/tokenpak/pull/798))
- The proxy prints one message for each HTTP status when the Pro daemon refuses a response capture, instead of dropping the capture silently. ([#800](https://github.com/tokenpak/tokenpak/pull/800))

### Changed

- The paired upgrade gate's `check-artifacts` command fails when a `.sh` member of a pinned wheel holds a carriage return, and names each such member. ([#730](https://github.com/tokenpak/tokenpak/pull/730))
- bypass=on and a bare max= now apply to one request per user turn, like allow=once; later requests in the same turn meet the soft bands. ([#797](https://github.com/tokenpak/tokenpak/pull/797))
- The default Spend Guard warn threshold is three quarters of the model's context window when the window is known; an explicit `warn_tokens` is used as given. ([#797](https://github.com/tokenpak/tokenpak/pull/797))

### Compatibility

- Requests whose Host is not an IP address, localhost, the computer's own name, the bind host, a provider host or a name in `TOKENPAK_ALLOWED_HOSTS` get HTTP 403, including model requests through a Docker service name, `host.docker.internal` or a reverse proxy. ([#795](https://github.com/tokenpak/tokenpak/pull/795))
- DLP email detection in warn and block modes is off unless `TOKENPAK_DLP_PII_EMAIL=1`, and the `X-TokenPak-Backend: claude-code` backend needs `TOKENPAK_CLAUDE_CODE_BACKEND=1` plus the proxy auth token. ([#795](https://github.com/tokenpak/tokenpak/pull/795))
- With `TOKENPAK_CREDS_ROUTER_ENABLED` set, a credential without `scope_hosts` reaches only the default hosts of Anthropic, OpenAI, Google and xAI; credentials for other platforms need `scope_hosts`. ([#795](https://github.com/tokenpak/tokenpak/pull/795))
- DLP redact mode no longer changes `thinking` and `redacted_thinking` blocks or `encrypted_content`, and the proxy's own endpoints no longer send `Access-Control-Allow-Origin: *`. ([#795](https://github.com/tokenpak/tokenpak/pull/795))

### Known issues

- The proxy sends the Pro daemon token for any program on the same computer that calls `POST /pak/v1/promote`. On a computer with more than one user account, set `TOKENPAK_PROXY_KEY` so that other accounts cannot save Paks to your store. ([#798](https://github.com/tokenpak/tokenpak/pull/798))

### Security

- The proxy forwards and tunnels only to provider hosts, configured routes and custom providers, and hosts in `TOKENPAK_FORWARD_PROXY_ALLOW_HOSTS`, on their allowed ports. It always refuses cloud metadata and link-local addresses, and injects the Codex login and credential router keys only over https to hosts of that provider. ([#795](https://github.com/tokenpak/tokenpak/pull/795))

## [1.36.0] — 2026-12-17

### Added

- Unified `tokenpak gemini` companion launcher supporting Google Antigravity CLI (`agy`) and Google Gemini CLI (`gemini`), including MCP registration, cross-platform lifecycle hooks, `GEMINI.md`, bundled skills, `doctor`, `uninstall`, and `tokenpak integrate antigravity|gemini`. ([#736](https://github.com/tokenpak/tokenpak/pull/736))
- Export model usage, cost forecasts and request journal snapshots with --json. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Use Messages, Chat Completions and Responses payloads with the local count, forecast and reroute endpoints and with tokenpak reroute check. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- `tokenpak budget clear` removes a limit without deleting spend history, `tokenpak budget alert` reads or changes the alert percentage, and `--json` reports are available on `budget status`, `budget show`, `budget history` and `cost show-budget`. `tokenpak cost --local` skips the live proxy session lookup. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- Inspect recent request receipts offline with tokenpak last and pipe compressed UTF-8 content with tokenpak compress --raw. ([#754](https://github.com/tokenpak/tokenpak/pull/754))

### Fixed

- File Paks created on Windows use portable paths and restore the original line endings and file bytes. ([#752](https://github.com/tokenpak/tokenpak/pull/752))
- Saving two decisions for the same question at the same instant preserves both records. ([#760](https://github.com/tokenpak/tokenpak/pull/760))
- Source installs and Windows builds use the bundled pricing catalog even when Git stores a symbolic link as text. ([#747](https://github.com/tokenpak/tokenpak/pull/747))
- Embedding routing and dashboard settings work on systems without SIGHUP, including Windows. ([#753](https://github.com/tokenpak/tokenpak/pull/753))
- Swap monitoring works on Windows, respects configured host labels and reports failed notification delivery accurately. ([#758](https://github.com/tokenpak/tokenpak/pull/758))
- Python prompt builders include separators and truncation markers in the returned text budget, keep Unicode intact and report a single outcome per input block. ([#765](https://github.com/tokenpak/tokenpak/pull/765))
- The server extra installs the Memory Guard probe on Windows and macOS. Minimal installs explain how to enable missing measurements. ([#778](https://github.com/tokenpak/tokenpak/pull/778))
- Provider router detection for Gemini CLI streaming (`:streamGenerateContent`), token-counting (`:countTokens`), embedding (`:embedContent`), and `x-goog-api-key` requests. ([#736](https://github.com/tokenpak/tokenpak/pull/736))
- `tokenpak claude` reads `--budget` only before `--`, forwards every other argument to Claude Code unchanged, and refuses a budget that is not a finite number of 0 or more. ([#736](https://github.com/tokenpak/tokenpak/pull/736))
- `tokenpak -h <command>` and `tokenpak --help <command>` print help for that command instead of running it. ([#736](https://github.com/tokenpak/tokenpak/pull/736))
- Vault indexing now handles short Windows file locks, reads multilingual blocks consistently and preserves the existing index when transcript import cannot read it. ([#779](https://github.com/tokenpak/tokenpak/pull/779))
- The proxy retires idle session clients at their configured deadline even when consecutive requests share one clock tick. Active streams remain open. ([#764](https://github.com/tokenpak/tokenpak/pull/764))
- Forecasts include complete spend windows beyond 10,000 transactions and read old budget databases without modifying them. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Usage, savings, leaderboard, daily report and telemetry API reports count the same local calendar days, so one day means today, and exclude future records. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Usage and leaderboard count requests in older monitor databases that have no latency or compression columns. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Request journal lookups and exports read request_id, tokens_in and tokens_out entries and find numeric IDs. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Local reports open databases on Windows extended-length and network paths and on paths that contain # or %. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Forecasts report spend too large to show instead of printing infinity, and show an overage under one cent as <$0.01. ([#757](https://github.com/tokenpak/tokenpak/pull/757))
- Windows agent registries save repeated registrations, heartbeats and removals without losing the previous snapshot on a failed write. ([#756](https://github.com/tokenpak/tokenpak/pull/756))
- Agent registry updates from several processes no longer lose registrations or heartbeats, and a damaged registry is left unchanged instead of being rewritten or pruned. ([#756](https://github.com/tokenpak/tokenpak/pull/756))
- Local and Obsidian sync discover root notes, return portable paths, handle UTC cutoffs and preserve the order of links and embeds. ([#772](https://github.com/tokenpak/tokenpak/pull/772))
- Index status and search read the active vault without creating a missing database or migrating an older one, including an index on a Windows share or an extended-length path. ([#766](https://github.com/tokenpak/tokenpak/pull/766))
- Local keyword search retains only the leading matches, preserves citations for undecodable file names and keeps returned content within its token budget. ([#766](https://github.com/tokenpak/tokenpak/pull/766))
- Local Messages counts and forecasts include tool conversations consistently, disclose the estimator and leave missing history databases untouched. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- With reroute enforce mode, a leading [TIP: reroute=skip] or [TIP: allow=once] continues a Responses request, as it does for Messages and Chat Completions. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- Cost totals, breakdowns, budgets and CSV exports reconcile recorded requests, flag incomplete prices and protect existing limits during updates. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- Budget alerts include spend exactly at the alert percentage, such as $4.52 of a $5.65 limit at 80% or records of $0.70 and $0.10 against a $1.00 limit. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- Cache reports account for provider input semantics and read a row whose total is the recorded input (rows from before 1.19.0, and rows whose provider usage source is unavailable or whose provider declares no cache semantics) as full input when its cache counts fit inside it, else as separate counts, and savings reports use provider cache-read counts, exclude client-managed cache hits where origin is recorded and leave requests without an estimated price out of dollar totals. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- Local prompt tools preserve provider request fields, respect optimization strategies and avoid counting overlapping savings twice. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- tokenpak stats reads recent local receipts when the proxy is offline and reports how many requests contributed to each average. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- tokenpak savings shows dollar figures as n/a in text and null in JSON when no request in the window has an estimated price, such as subscription traffic, and no longer reports a history with requests as empty. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- Request forecasts use provider cache totals, reject a model or session ID that UTF-8 cannot encode, and reroute reports show context utilization without reading stored prompt bodies. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- TokenPak Pro 0.7.1 PAK recall and plan preview keep working with this release, through a private module at the old `tokenpak.cli.commands.pakplan` path. The `tokenpak pakplan` command stays removed. ([#791](https://github.com/tokenpak/tokenpak/pull/791))
- tokenpak context store with no action shows the toolkit status and exits 0, as tokenpak ica ctx did. ([#791](https://github.com/tokenpak/tokenpak/pull/791))

### Changed

- A blank TOKENPAK_OLLAMA_URL disables Ollama embedding discovery. Leave it unset to discover a server on the default local port. ([#753](https://github.com/tokenpak/tokenpak/pull/753))
- Reroute forecasts now count tool inputs (including server and MCP tool calls and Chat `tool_calls` arguments), Chat function tool definitions, Responses `function_call_output`, thinking text, text documents, text from content-source documents, and search result sources and titles. In enforce mode, a request with large content of these kinds can pause with HTTP 402 where 1.35.0 continued. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- Reroute and local counts read the text inside tool, MCP and search results that hold block lists, and no longer count image or file data inside them as text. In enforce mode, a session with screenshots in tool results can continue where 1.35.0 paused with HTTP 402. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- Reroute also finds cache markers in nested positions, such as blocks inside tool results. In enforce mode, such a session counts as warm and can continue where 1.35.0 paused with HTTP 402. ([#775](https://github.com/tokenpak/tokenpak/pull/775))
- The budget burn rate averages spend over the last seven days, including days with no spend, so the projection and the depletion date can be lower than in 1.35.0. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- MultiPak is now named PakRecall. The `pro.pak_recall.enabled` setting replaces `pro.multipak.enabled`, which is still read as a fallback, the PAK status reports `pak_recall_enabled` with `multipak_enabled` kept as an alias, and `MULTIPAK_CAPABILITIES` remains an alias of `PAK_RECALL_CAPABILITIES`. ([#787](https://github.com/tokenpak/tokenpak/pull/787))
- tokenpak savings prices cache savings at each model's cache-read rate instead of the average request rate, so reported cache savings can be lower than in 1.35.0. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- tokenpak models counts today and the 29 earlier local dates, 30 instead of 31, and leaves out records dated after today, like the other local reports. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- Reroute reads each model's context window through the model registry, so context use of 70% or more now counts toward the decision, and in enforce mode it can turn a warn_reroute into a reroute that pauses the request with HTTP 402. ([#754](https://github.com/tokenpak/tokenpak/pull/754))

### Compatibility

- New decision IDs use the dec_ prefix and 32 hexadecimal characters. Existing shorter IDs remain valid. ([#760](https://github.com/tokenpak/tokenpak/pull/760))
- Blocks with equal priority now keep insertion order. Compile report totals count the joined prompt, so they can differ from the sum of isolated block counts. ([#765](https://github.com/tokenpak/tokenpak/pull/765))
- An agent registry with a malformed record, a duplicate key or a missing, boolean, negative or non-finite timestamp is now treated as damaged; updates refuse it and `tokenpak agent list` and `tokenpak agent match` exit 1 and name the problem instead of listing no agents. ([#756](https://github.com/tokenpak/tokenpak/pull/756))
- On Windows, local and Obsidian sources report relative paths with "/" instead of "\"; update stored or compared paths. ([#772](https://github.com/tokenpak/tokenpak/pull/772))
- When TOKENPAK_HOME is set, the registry no longer falls back to `.tokenpak/registry.db` in the working directory; pass that file with `--db` or move it to `<TOKENPAK_HOME>/registry.db`. ([#766](https://github.com/tokenpak/tokenpak/pull/766))
- `tokenpak ica` is now `tokenpak context`: `tokenpak ica status`, `packcheck`, `eval`, `route-eval` and `hook` moved under `tokenpak context`, and `tokenpak ica ctx put` and `ctx resolve` became `tokenpak context store put` and `store resolve`. The `tokenpak.ica` package is now `tokenpak.context` (`ctp` became `codec`, `ctx` became `store`, `router` became `deferral_router`, `fidelity` kept its name). Renamed names include `CTPError` (now `HandoffCodecError`), `HybridPack` (`HybridPak`), `PulseGuard` (`EnvelopeGuard`) and `cognitive_induction_ratio` (`token_efficiency_gain`), and `tokenpak context status --json` reports `codec_version` instead of `ctp_version`. Signed envelopes made by 1.35.0 fail verification. The old command and package names are removed. ([#785](https://github.com/tokenpak/tokenpak/pull/785))
- `BudgetTracker.get_status` raises `BudgetSettingsError` for a limit or alert percentage that `budget_config.yaml` would refuse, such as zero, NaN or infinity. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- `BudgetTracker.record_spend` raises `ValueError` for a negative, non-finite or boolean amount, which 1.35.0 stored. `BudgetConfig.from_dict` and `load_budget_config` raise `BudgetSettingsError` for invalid settings. ([#768](https://github.com/tokenpak/tokenpak/pull/768))
- `tokenpak pakplan preview`, `explain` and `report` are now `tokenpak pak plan preview`, `explain` and `report`. The `tokenpak pakplan` command is removed, and the `tokenpak tip conformance --json` check `capabilities.multipak_subset` is now `capabilities.pak_recall_subset`. ([#787](https://github.com/tokenpak/tokenpak/pull/787))
- The savings cache_hit_rate field now counts successful requests with a cache read. Use cache-audit for token-weighted input reuse. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- tokenpak models --raw reports cost as null when no request for a model has an estimated price, and tokenpak stats --raw reports requests_errors as null when the proxy does not report an error count, where 1.35.0 reported 0. ([#754](https://github.com/tokenpak/tokenpak/pull/754))
- stats, models and cache-audit exit 1 with a read error when monitor.db exists but cannot be read, and cache-audit does the same when --db names a missing file, instead of reporting no data. ([#754](https://github.com/tokenpak/tokenpak/pull/754))

### Known issues

- TokenPak Pro 0.7.1 reads only pro.multipak.enabled. To turn on PakRecall in Pro, keep that key set until a Pro release reads pro.pak_recall.enabled. ([#791](https://github.com/tokenpak/tokenpak/pull/791))

## [1.35.0] — 2026-12-16

### Added

- Opt-in context recovery, signed TIP checks, session progress estimates, advisory routing scenarios, forecast selection and paired cost evaluation. ([#746](https://github.com/tokenpak/tokenpak/pull/746))

### Changed

- The redesigned local dashboard lets you select time ranges, search recent requests, review Spend Guard warnings and blocks, and estimate savings from rerouting a session. ([#735](https://github.com/tokenpak/tokenpak/pull/735))
- Raised the minimum Axios version for the source-only TypeScript SDK from 1.21.1 to 1.22.0. ([#737](https://github.com/tokenpak/tokenpak/pull/737))
- The README and bundled documentation explain when TokenPak can help developers and teams. ([#743](https://github.com/tokenpak/tokenpak/pull/743))

### Fixed

- Reroute estimates and copied commands keep distinct session IDs separate. The dashboard explains when it cannot offer an exact command. ([#741](https://github.com/tokenpak/tokenpak/pull/741))
- Compile latency checks now measure both commits on the same runner for every pull request. ([#694](https://github.com/tokenpak/tokenpak/pull/694))
- Dashboard totals stay on the selected time window when responses arrive out of order, and missing summaries are marked unavailable. ([#748](https://github.com/tokenpak/tokenpak/pull/748))

## [1.34.0] — 2026-12-11

### Added

- **Live split-pane TIP Control-Plane HUD (`tokenpak status --watch`)** and shared stdlib CLI visual helpers (`tokenpak/cli/_ui.py`) with `NO_COLOR`, `TERM=dumb`, non-TTY, and Windows cp1252-safe badges, aligned tables, thousands-formatted USD, and actionable next-step footers. ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- **TIP Control-Plane web dashboard panels (`tokenpak/dashboard/index.html`)** — live **Spend Guard & Session Runway** (`POST /v1/messages/session-economics`), **Prompt-Cache Forensics (24h)** (`GET /v1/cache-audit?hours=24`), and **Session Reroute Handoff Paks** (`GET /v1/paks/handoffs`) with one-click **Copy seed** buttons; replaced placeholder zeros in `CLI`, `IDE`, and `cron` mode tabs with real live telemetry. ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- **Estimated USD rewrite impact on cache invalidations** — `tokenpak cache-audit` and `GET /v1/cache-audit` estimate USD rewrite cost per invalidation cause when raw event rows do not record an explicit loss (`lost_savings_source: "estimated"`). ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- **`tokenpak setup` TIP Control-Plane options** — added `--reroute-mode {off,advise,enforce}` and `--budget-daily USD` flags and reframed onboarding around Spend Guard, Session Reroute, and Prompt-Cache Forensics. ([#733](https://github.com/tokenpak/tokenpak/pull/733))

### Changed

- Rebuilt `tokenpak demo` (and synced `README.md`) around the 3-pillar TIP Control-Plane offline fixture (Session Reroute break-even + Handoff Pak, Spend Guard HTTP `402`, Cache Audit, and optional compaction). ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- Upgraded `tokenpak reroute status` / `check` and `tokenpak cache-audit` terminal output with aligned tables, semantic status pills, and copy-pasteable next steps. ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- Updated `docs/cli-reference.md` and `tokenpak/dashboard/README.md` to match the TIP Control-Plane CLI and dashboard. ([#733](https://github.com/tokenpak/tokenpak/pull/733))

### Fixed

- Fixed stale `OPENAI_PROXY_URL` default port (`8767` → `8766`) in `tokenpak/cli/commands/setup.py`. ([#733](https://github.com/tokenpak/tokenpak/pull/733))
- Silenced stray `Could not load plugin` warnings for malformed non-dotted plugin entries in `tokenpak/plugins/registry.py`. ([#733](https://github.com/tokenpak/tokenpak/pull/733))

## [1.33.0] — 2026-12-11

### Added

- **TIP Control-Plane Python SDK & 1-line drop-in wrappers (`tokenpak.sdk`)** — added `TokenPakClient` and `AsyncTokenPakClient` (`http://127.0.0.1:8766`), typed HTTP `402` exceptions (`SpendGuardBlockedError`, `SessionRerouteError`), `parse_control_plane_error()`, `parse_reroute_headers()`, `tip_directive()`, `prepend_tip_directive()`, and 1-line wrappers `wrap_anthropic()` / `wrap_openai()` (sync, async, streaming, and OpenAI Responses API). Upgraded `AnthropicAdapter` and `OpenAIAdapter` with typed `402` decoding, `X-TokenPak-Reroute*` header capture, optional `session_id`/`agent_id` headers, and `OpenAIAdapter.call_responses()`. ([#731](https://github.com/tokenpak/tokenpak/pull/731))

- **Proxy control-plane read endpoints** — added `GET /v1/cache-audit` (`?hours=24&model=&session_id=`) backed by `tokenpak.proxy.cache_audit.run_cache_audit` and `GET /v1/paks/handoffs` (`?limit=20&session_id=`) to query prompt-cache forensics and saved TIP-1.x Session Reroute Handoff Paks over HTTP. ([#731](https://github.com/tokenpak/tokenpak/pull/731))

- **Companion MCP control-plane tools & Handoff Pak resume** — added `check_reroute`, `cache_audit`, and `resolve_ctx` (Tier-1 selective pull from `tokenpak.ica.ContextStore`) with `core=False` for zero lean-profile prompt overhead, and upgraded `load_pak` to list and resume saved TIP-1.x reroute Handoff Paks (including `session_id="latest"`). ([#731](https://github.com/tokenpak/tokenpak/pull/731))

- **Formal TIP-1.x control-plane wire contracts & TypeScript SDK parity** — added `tokenpak.tip.control_plane_contract` (`SpendGuardBlockPayload`, `SessionReroutePayload`, `RerouteHeaderContract`, `CacheInvalidationReason`, `TIP_DIRECTIVE_KEYS`), registered `tip.spend-guard.v1` / `tip.reroute.v1` / `tip.cache.audit.v1`, officially registered `reroute` (`[TIP: reroute=skip]`) in `DIRECTIVE_REGISTRY`, and added `TokenPakControlClient` targeting `127.0.0.1:8766` to the TypeScript SDK (`sdk/`). ([#731](https://github.com/tokenpak/tokenpak/pull/731))

### Fixed

- Render shared CLI headings safely on legacy terminal encodings. ([#726](https://github.com/tokenpak/tokenpak/pull/726))
- Keep readable entries intact in journal responses. ([#698](https://github.com/tokenpak/tokenpak/pull/698))
- Run upstream retry policy tests in Windows CI. ([#723](https://github.com/tokenpak/tokenpak/pull/723))
- Remove hardcoded agent names from `tokenpak.orchestration.handoff` (open by default with optional `allowed_agents` / `TOKENPAK_REGISTERED_AGENTS`) and align `packages/README.md`. ([#731](https://github.com/tokenpak/tokenpak/pull/731))

## [1.32.0] — 2026-12-10

### Added

- **TIP Session Reroute (`tokenpak reroute`, `POST /v1/messages/reroute`)** — automatic continue-vs-cold-start forecasting across warm prompt-cache reads, expired 5-minute TTL `1.25x` rewrite penalties, cold uncached routes, and off-topic topic pivots; generates validated local-only TIP-1.x Handoff Paks (`PakSubtype.HANDOFF`), emits `X-TokenPak-Reroute*` headers in `advise` mode, and supports opt-in `enforce` HTTP 402 circuit breaking with `[TIP: reroute=skip]` bypass. Reframed public documentation and CLI help around the TIP control plane. ([#720](https://github.com/tokenpak/tokenpak/pull/720))

- **Calibrated per-request spend & time forecasting, `tokenpak cache-audit`, and `tokenpak ica hook`** — empirical-Bayes p50/p90 output token, cost, TTFB, and duration estimates blended from local session and model history (`/v1/messages/forecast`), read-only prompt-cache forensics (`tokenpak cache-audit`), and cache-stable lazy `ctx://` hook prompts. ([#719](https://github.com/tokenpak/tokenpak/pull/719))

- The `tokenpak.ica` module and `tokenpak ica` CLI subcommand for hybrid structured context packs, lazy content-addressed context resolution, calibrated model-tier routing, and multi-arm fidelity gating. ([#716](https://github.com/tokenpak/tokenpak/pull/716))

- Public token-counting and cache helpers are available from `tokenpak.core.tokens`; existing telemetry paths share the same callables and cache. ([#513](https://github.com/tokenpak/tokenpak/pull/513), [#533](https://github.com/tokenpak/tokenpak/pull/533))

- A weekly CI warning flags seed pricing data before the PR freshness limit. ([#581](https://github.com/tokenpak/tokenpak/pull/581))

### Fixed

- Harden Windows upstream recovery record handling and retry policy persistence. ([#461](https://github.com/tokenpak/tokenpak/pull/461))

- Handle deeply nested Codex retention receipts. ([#620](https://github.com/tokenpak/tokenpak/pull/620))

- Fix strict JSON output for live savings CLI responses. ([#712](https://github.com/tokenpak/tokenpak/pull/712))

- Make migration diagnostic tests portable on Windows and preserve Tier-1 and integration coverage reports after CI failures. ([#714](https://github.com/tokenpak/tokenpak/pull/714), [#704](https://github.com/tokenpak/tokenpak/pull/704), [#702](https://github.com/tokenpak/tokenpak/pull/702))

- Persist registry blocks from watch events, fix watcher initialization for unresolvable paths, isolate migration permission tests, and harden migration receipt validation and Windows write diagnostics. ([#699](https://github.com/tokenpak/tokenpak/pull/699), [#703](https://github.com/tokenpak/tokenpak/pull/703), [#707](https://github.com/tokenpak/tokenpak/pull/707), [#708](https://github.com/tokenpak/tokenpak/pull/708), [#709](https://github.com/tokenpak/tokenpak/pull/709))

- Doctor displays undecodable legacy filenames and paths in default, verbose and JSON output without crashing. ([#644](https://github.com/tokenpak/tokenpak/pull/644))

- Spend Guard receipts, audit and pending records and block responses write strict JSON, marking nonfinite receipt scalars unavailable and rendering nonfinite composite members as null, and the journal entry endpoint returns HTTP 400 for text or metadata that the journal read endpoint cannot return. ([#655](https://github.com/tokenpak/tokenpak/pull/655))

- The Codex launcher routes through a local proxy that reports degraded health instead of bypassing it. ([#668](https://github.com/tokenpak/tokenpak/pull/668))

- The vault ingest API answers a 422 error without writing entries when an entry holds non-UTF-8 text or a non-finite number. ([#669](https://github.com/tokenpak/tokenpak/pull/669))

- The home, config, version, validate, preview and compress commands escape non-UTF-8 paths instead of stopping with an encoding error, and the test command omits malformed routed providers from its pickers. ([#671](https://github.com/tokenpak/tokenpak/pull/671), [#681](https://github.com/tokenpak/tokenpak/pull/681))

- Soft uninstall preserves Claude Code gateway edits across install, integrate, and setup. ([#489](https://github.com/tokenpak/tokenpak/pull/489))

- Budget and optimize now recommend only cheaper models with eligible catalog price statuses and valid rates for both input and output. ([#532](https://github.com/tokenpak/tokenpak/pull/532))

- The LiteLLM `/tokenpak` endpoint returns a 400 naming the field for malformed requests, out-of-range budgets and token counts, and JSON bodies with too many digits or nested too deeply, instead of an unhandled error or a provider call. ([#538](https://github.com/tokenpak/tokenpak/pull/538))

- `compile_pack` and the LiteLLM integration compile the blocks of a `tokenpak.core.registry.BlockRegistry` instead of an empty pack. ([#538](https://github.com/tokenpak/tokenpak/pull/538))

- The bundled pricing catalog now identifies retired model tariffs and estimates and uses corrected historical rates, aliases, and Claude Sonnet 4.5 provider identifiers. ([#541](https://github.com/tokenpak/tokenpak/pull/541))

- TokenPak prove now uses the bundled model catalog to price built-in runs while honoring provider pricing overrides. ([#542](https://github.com/tokenpak/tokenpak/pull/542))

- The interactive model picker shows prove input and output rates, including provider overrides. ([#544](https://github.com/tokenpak/tokenpak/pull/544))

- Doctor advises keeping the legacy home when the migration receipt timestamp cannot establish whether later writes occurred. ([#547](https://github.com/tokenpak/tokenpak/pull/547))

- Soft uninstall no longer restores an earlier Claude Code gateway after setup or integrate recreates missing settings. ([#548](https://github.com/tokenpak/tokenpak/pull/548))

- Catalog warnings identify the model and field for malformed retirement dates and unsupported price statuses. ([#552](https://github.com/tokenpak/tokenpak/pull/552))

- Restore access to budget intelligence from the TokenPak CLI. ([#553](https://github.com/tokenpak/tokenpak/pull/553))

- Preserve YAML line endings when home migration adds legacy-only settings. ([#556](https://github.com/tokenpak/tokenpak/pull/556))

- Claude Code setup records valid custom proxy routes so uninstall can undo them while preserving later gateway edits. ([#560](https://github.com/tokenpak/tokenpak/pull/560))

- Home migration reports dangling canonical directory links and records an incomplete receipt. ([#561](https://github.com/tokenpak/tokenpak/pull/561))

- Companion replay and budget accounting continue past malformed timestamps. ([#562](https://github.com/tokenpak/tokenpak/pull/562))

- Doctor reports newly written legacy settings even when its general scan has reached its limit. ([#563](https://github.com/tokenpak/tokenpak/pull/563))

- Config Doctor recognizes the Claude Code ownership record while continuing to warn for unknown TokenPak environment names. ([#565](https://github.com/tokenpak/tokenpak/pull/565))

- Journal Paks render when a stored timestamp is malformed. ([#566](https://github.com/tokenpak/tokenpak/pull/566))

- LiteLLM rejects inexact budgets and malformed in-process blocks before forwarding requests, including non-finite NumPy scalars. ([#571](https://github.com/tokenpak/tokenpak/pull/571))

- A model catalog row that is not an object, or that has a malformed alias list, no longer stops model suggestions, the `/models` endpoint, the routing broker, telemetry pricing or cost seeding; the other rows keep their tiers and prices. A malformed tier, context window or `models` container no longer stops model suggestions, the `/models` endpoint or the routing broker, and a model listed without a valid tier is never ranked or suggested. A rate that cost seeding cannot store no longer stops it, and the pricing catalog gives no price to a row whose rate is negative, infinite or NaN. A `_meta.version` that is not a string no longer breaks `/v1/pricing`. ([#572](https://github.com/tokenpak/tokenpak/pull/572))

- Preserve canonical JSONL line endings when home migration appends legacy records. ([#574](https://github.com/tokenpak/tokenpak/pull/574))

- Doctor displays an unknown migration date when the receipt date is missing or malformed. ([#576](https://github.com/tokenpak/tokenpak/pull/576))

- Doctor omits malformed unresolved paths from migration receipt examples. ([#576](https://github.com/tokenpak/tokenpak/pull/576))

- The compression benchmark CI sample pins both Python setup steps to a full commit SHA. ([#578](https://github.com/tokenpak/tokenpak/pull/578))

- Home migration reports dangling canonical links and junctions as conflicts. ([#579](https://github.com/tokenpak/tokenpak/pull/579))

- FastAPI HTTP installs resolve an OpenTelemetry API version compatible with the request path. ([#580](https://github.com/tokenpak/tokenpak/pull/580))

- Compression directives skip invalid token caps and preserve exact whole-number budgets. ([#583](https://github.com/tokenpak/tokenpak/pull/583))

- Coverage Gate failures preserve the combined coverage XML as a downloadable GitHub Actions artifact when pytest writes the report. ([#586](https://github.com/tokenpak/tokenpak/pull/586))

- The weekly pricing warning explains how to correct a future catalog update date. ([#587](https://github.com/tokenpak/tokenpak/pull/587))

- The validation gate rejects malformed token caps and usage counts before they can be truncated or treated as zero. ([#590](https://github.com/tokenpak/tokenpak/pull/590))

- The compress endpoint uses the default budget for fractional, boolean, and non-finite values. ([#591](https://github.com/tokenpak/tokenpak/pull/591))

- The documented LiteLLM proxy endpoint now returns the provider completion and TokenPak stats over HTTP and preserves the handler's error statuses. ([#592](https://github.com/tokenpak/tokenpak/pull/592))

- Home init reports a dangling canonical home link without a traceback. ([#593](https://github.com/tokenpak/tokenpak/pull/593))

- Home migration rejects combined `--apply` and `--dry-run` flags before writing. ([#595](https://github.com/tokenpak/tokenpak/pull/595))

- The benchmark CI sample preserves coverage reports from failed pytest jobs. ([#598](https://github.com/tokenpak/tokenpak/pull/598))

- The telemetry capsule endpoint returns a capsule for valid requests and validation errors for invalid capsule metadata. ([#600](https://github.com/tokenpak/tokenpak/pull/600))

- Preserve Unicode separators inside JSONL records and avoid BOM and trailing-whitespace duplicates during home migration, and append the first record directly after a BOM-only prefix so both readers include it. ([#602](https://github.com/tokenpak/tokenpak/pull/602))

- JavaScript dependency audits use the pull request merge tree. ([#604](https://github.com/tokenpak/tokenpak/pull/604))

- Telemetry ingest returns HTTP 422 when a validation error contains input that cannot be rendered as JSON. ([#605](https://github.com/tokenpak/tokenpak/pull/605))

- Proxy intelligence returns HTTP 422 when validation errors cannot be rendered. ([#606](https://github.com/tokenpak/tokenpak/pull/606))

- Vault ingest returns HTTP 422 when invalid request input cannot be rendered in the validation response. ([#607](https://github.com/tokenpak/tokenpak/pull/607))

- The API server example returns HTTP 422 when request validation details cannot be rendered. ([#608](https://github.com/tokenpak/tokenpak/pull/608))

- The FastAPI middleware example returns HTTP 422 when validation errors cannot be rendered. ([#609](https://github.com/tokenpak/tokenpak/pull/609))

- Telemetry capsule requests return HTTP 422 when validation error metadata cannot be rendered. ([#613](https://github.com/tokenpak/tokenpak/pull/613))

- Doctor detects later legacy writes using exact migration receipt timestamps. ([#614](https://github.com/tokenpak/tokenpak/pull/614))

- Telemetry query returns HTTP 422 when validation errors contain values that cannot be rendered as JSON. ([#616](https://github.com/tokenpak/tokenpak/pull/616))

- The FastAPI example README imports `BaseHTTPMiddleware` from Starlette. ([#617](https://github.com/tokenpak/tokenpak/pull/617))

- Home migration preserves symlinks and existing archives when filesystem errors prevent migration, and records incomplete applies when it can write a receipt. ([#619](https://github.com/tokenpak/tokenpak/pull/619))

- Doctor reports vault indexes it cannot read or interpret through its failed vault-index check. ([#621](https://github.com/tokenpak/tokenpak/pull/621))

- The alert settings API answers a clear 422 error, and saves nothing, when a setting holds text that cannot be encoded or a number that is not finite. ([#623](https://github.com/tokenpak/tokenpak/pull/623))

- Budget and optimize exclude savings suggestions for unrelated prefix matches and malformed dated snapshots. ([#625](https://github.com/tokenpak/tokenpak/pull/625))

- Telemetry, vault, and intelligence APIs return HTTP 422 when request validation detail cannot be rendered. ([#627](https://github.com/tokenpak/tokenpak/pull/627))

- Doctor, daily reports, stats and legacy status handle malformed proxy health fields without crashing. ([#650](https://github.com/tokenpak/tokenpak/pull/650))

- The shell watchdog and Kubernetes liveness example keep a listening proxy running when descriptor pressure makes its health endpoint report HTTP 503. ([#652](https://github.com/tokenpak/tokenpak/pull/652))

- The telemetry ingest API answers a 422 error, and processes no event of the batch, when an event holds text that cannot be encoded as UTF-8 or a number that is not finite. ([#654](https://github.com/tokenpak/tokenpak/pull/654))

- the proxy watchdog no longer restarts a proxy that is draining its requests during shutdown. ([#656](https://github.com/tokenpak/tokenpak/pull/656))

- the native Windows launchers and dashboard connect accept a proxy that reports degraded health instead of failing. ([#657](https://github.com/tokenpak/tokenpak/pull/657))

- Invalid proxy signature cache byte settings fall back to 32 MiB. ([#659](https://github.com/tokenpak/tokenpak/pull/659))

- Full status handles malformed proxy health and concurrency fields without crashing. ([#665](https://github.com/tokenpak/tokenpak/pull/665))

- Home migration dry runs and Doctor report unverifiable idle checks without opening databases, show undecodable file names escaped, and Doctor accepts any TOKENPAK_PORT value. ([#660](https://github.com/tokenpak/tokenpak/pull/660))

- Home migration carries legacy-only YAML settings into the canonical home while preserving canonical values, reports unresolved conflicts as incomplete, and tells you to keep the legacy data. ([#376](https://github.com/tokenpak/tokenpak/pull/376))

- Claude Code integrate, install and setup preserve unreadable or malformed settings and report the error before writing. ([#386](https://github.com/tokenpak/tokenpak/pull/386))

- Spend Guard reservation stores open on native Windows without requiring POSIX-only APIs. ([#401](https://github.com/tokenpak/tokenpak/pull/401))

- Windows startup preflight detects occupied loopback ports. ([#431](https://github.com/tokenpak/tokenpak/pull/431))

- Applying a Claude Code tier preserves invalid settings and existing backups. ([#455](https://github.com/tokenpak/tokenpak/pull/455))

- First-run serve starts when its output is piped through Windows CP1252. ([#460](https://github.com/tokenpak/tokenpak/pull/460))

- Soft uninstall does not restore stale Claude Code routes from an earlier installation cycle. ([#468](https://github.com/tokenpak/tokenpak/pull/468))

- The uninstall preview reports unreadable Claude Code settings and leaves them unchanged. ([#469](https://github.com/tokenpak/tokenpak/pull/469))

- Soft uninstall restores a prior custom Anthropic gateway from mixed Claude Code backups. ([#482](https://github.com/tokenpak/tokenpak/pull/482))

- The proxy caches bounded request signatures instead of retaining raw session request bodies. ([#518](https://github.com/tokenpak/tokenpak/pull/518))

- GPT-5.6 Sol workload quotes reject inputs above the published model input limit. ([#531](https://github.com/tokenpak/tokenpak/pull/531))

- Refreshed verified provider pricing, including both GPT-5.6 Sol context
  bands, and applied published cached-input rates to GPT-4o and other supported
  OpenAI models. ([#517](https://github.com/tokenpak/tokenpak/pull/517))

- The SQLite cost ledger now uses the bundled model catalog's input, output,
  cache-read, and cache-write prices for each catalog model and alias.
  ([#530](https://github.com/tokenpak/tokenpak/pull/530))

### Changed

- Dependabot groups weekly minor and patch updates and eligible security updates per configuration block, with a five-day version-update cooldown. ([#567](https://github.com/tokenpak/tokenpak/pull/567))

### Known issues

- Back up both homes independently before running `tokenpak home migrate --apply`.
  Run applies one at a time and avoid starting two in the same UTC second, because
  a later apply can overwrite an earlier migration backup. Check that existing
  migration destinations and their symlink targets are regular files where files
  are expected. Special files such as FIFOs or sockets can cause apply to hang or
  fail and may leave the migration receipt invalidated. These limitations remain
  open in [#646](https://github.com/tokenpak/tokenpak/pull/646).

### Security

- Updated the Accelerate disclosure for the 1.15.0 lockfile pin. ([#594](https://github.com/tokenpak/tokenpak/pull/594))

- Date the Accelerate advisory metadata and correct the LLMLingua version spelling in the security policy. ([#597](https://github.com/tokenpak/tokenpak/pull/597))

- The Node SDK strips API credentials on cross-origin redirects while retaining them on supported same-origin redirects. ([#435](https://github.com/tokenpak/tokenpak/pull/435))

- Upgraded the PyPI publishing action (`pypa/gh-action-pypi-publish`) to
  v1.14.3 for a security update. ([#418](https://github.com/tokenpak/tokenpak/pull/418))

## [1.31.1] — 2026-12-02

### Fixed

- Spend Guard no longer blocks sessions on images it miscounted. It counted an
  image's encoded bytes as text, so a session with a few screenshots was
  projected at several times the size the provider reported and could be
  blocked far below its limits. Images are now estimated from their dimensions
  with the provider's formula, and later estimates in a session start from the
  usage the provider reported for the previous request. (#369)
- Spend Guard approvals no longer strand a session. A TIP directive in the
  latest user turn releases the held request. Turns that carry only tool
  results or notifications keep the hold without using up your reply. A late
  "yes" approves the current request within the allowed growth instead of
  replaying an expired one. 15-minute and session grants keep the scope you
  gave them; a bare "yes" still approves one request. No approval crosses the
  context window, a breached rolling cap or the session cap, and hard stops are
  unchanged. (#369)
- The companion status-line writer stops using CPU while a session is idle. It
  backs off while its inputs are unchanged, bounds its cache cleanup, and exits
  when its session ends or stays inactive. (#368)
- The Windows launchers for Claude and Codex ship in the package. They existed
  only as local patches, so a reinstall or upgrade removed the entry point
  Windows sessions start through. Each starts the local proxy on the
  configured port when it is not healthy and exits non-zero if it still is
  not. (#370)
- Every launcher, Claude and Codex on Windows, Linux and macOS, now routes
  through the same configured proxy address: `TOKENPAK_PROXY_URL`, else
  `TOKENPAK_PORT` on `127.0.0.1`, else the default port. The Windows Codex
  launcher ignored `TOKENPAK_PROXY_URL`, `tokenpak claude` ignored
  `TOKENPAK_PORT`, and `tokenpak codex` used a fixed address. Launch health
  probes take their timeout from `TOKENPAK_PROXY_PROBE_TIMEOUT_SECONDS` (each
  launcher keeps its previous default) and are bounded in wall-clock time.
  (#370)
- The Codex session lease for your own Codex home no longer fails on Windows.
  It called a POSIX-only permission function and compared POSIX permission
  bits, which Windows does not have; both now apply only where the platform has
  them. (#372)
- The proxy no longer refuses all of a provider's traffic because several
  sessions started at once. Claude Code opens each session with a one-token
  check, and a refusal of that check counted toward the shared provider
  breaker, so five session starts in a minute opened it. The first such check
  from each identified client session is now counted separately instead: at
  most once per session per hour, and at most 60 times per provider per hour.
  Both bounds and the startup-check size are settings, listed with the other
  breaker settings in `tokenpak/proxy/circuit_breaker.py`. A check without a
  session identity, a repeat from the same session and every other request
  count exactly as before. Session identities are held only as keyed digests,
  the client still receives the provider's reply unchanged, and
  `/circuit-breakers` reports the exempted checks. (#373)

### Changed

- `tokenpak claude` no longer starts Claude without the proxy when the proxy
  does not answer. It used to probe once for one second and then start Claude
  directly, with no spend guard or telemetry and no message. It now keeps
  probing for up to `TOKENPAK_PROXY_WAIT_SECONDS` (default 10), then exits with
  code 7 and one line that names the URL, `tokenpak start` and the override.
  The wait holds however the proxy answers: each probe ends at its timeout or
  at the end of the wait, whichever comes first, so a proxy that answers
  slowly cannot extend it. Set `TOKENPAK_ALLOW_DIRECT=1` to start Claude
  without the proxy; the banner then says so. An `ANTHROPIC_BASE_URL` you
  export yourself is still used without waiting. `tokenpak claude` now exits
  with the launcher's status instead of 0. (#371)
- The default proxy address the launchers use is now `http://127.0.0.1:8766`,
  the proxy's default listen address, instead of `http://localhost:8766`. Set
  `TOKENPAK_PROXY_URL` to use another address. (#370, #371)

### Compatibility

- **If you run `tokenpak claude` without the proxy**, start it first with
  `tokenpak start`, or set `TOKENPAK_ALLOW_DIRECT=1`.
- The upgrade is package-only: no migration and no configuration change. To
  roll back, install `tokenpak==1.31.0`.
- The [official TokenPak docs](https://docs.tokenpak.ai/) list OSS 1.31.0 as
  the exact supported version for Pro 0.6.1. Hosts with Pro stay
  on 1.31.0 until a Pro release that accepts 1.31.1 is published; upgrade the
  pair together. See the [1.31.1 release log](docs/release-log/v1.31.1.md).
- All 4,925 public API symbols from 1.31.0 are preserved, including
  `tokenpak.status.worker.valid_session`. (#377)

### Security

- The development lockfile pins NLTK 3.10.4, the first version listed as
  patched for [GHSA-8mgp-746c-j5xp](https://github.com/advisories/GHSA-8mgp-746c-j5xp).

## [1.31.0] — 2026-10-09

### Added

- `tokenpak update apply` makes a staged or already installed update take
  effect. It restarts the TokenPak services, and it refuses, changing nothing
  and exiting with code 9, while a request is in flight or a client is
  connected. It takes two idle observations a short interval apart and checks
  again immediately before it stops anything. `--check` reports whether it
  would apply now without restarting anything. When no service manager is found
  it prints the exact manual step. `tokenpak update` now reports a pending
  update instead of downloading it again.
- A pending update is shown where you already look. `tokenpak status`,
  `tokenpak doctor` and the stats footer say when a newer version is staged or
  installed but not running (for example `1.30.3 → 1.31.0, applies at next
  launch`), and the companion status line ends with `update <version> pending`
  when there is room for it. The check is local: a staged-release marker, or an
  installed version newer than the version the proxy reports on its loopback
  `/health`.
- `tokenpak doctor` reports a split home: it warns when both `~/.tpk` and
  `~/.tokenpak` hold TokenPak state, and says when `tokenpak home migrate` has
  finished the merge. After a migration it warns again only if something wrote
  to `~/.tokenpak` later.

### Changed

- `tokenpak home migrate` is now a plan-first merge from `~/.tokenpak` into
  `~/.tpk`; it used to copy blindly. It prints the plan by default and writes
  only with `--apply`. SQLite databases are snapshotted and merged row by row
  (journal entries are matched on content, not on row id). A file that differs
  keeps the `~/.tpk` copy and the `~/.tokenpak` one is saved beside it as
  `<name>.legacy`. Every changed target is backed up first. Symbolic links are
  recreated rather than followed. `~/.tokenpak` is never modified or removed.
  The command refuses while the proxy or a companion session is in use, and a
  successful `--apply` leaves a `home-migrated.json` receipt in `~/.tpk`.
- Product code now finds the TokenPak home through one resolver instead of
  building `~/.tokenpak` or `~/.tpk` paths itself. About a hundred places that
  wrote to the older home after an install had moved, which split the install
  again, now write to the home the resolver names. A test fails on a
  hard-coded home path in product code.

### Compatibility

- **Installs with state in both `~/.tokenpak` and `~/.tpk`.** After you upgrade,
  new writes go to `~/.tpk`. Spend-cap, cost and telemetry history that lives in
  `~/.tokenpak` can look reset until you run `tokenpak home migrate --apply`.
  Run `tokenpak home migrate` first to read the plan. `tokenpak doctor` flags
  this layout. Installs with a single home are unaffected, and so are installs
  that set `TOKENPAK_HOME`.
- Nothing is migrated automatically. The upgrade is package-only. To roll back,
  install `tokenpak==1.30.3`; anything written to `~/.tpk` after a migration
  stays there, and the migration leaves `~/.tokenpak` as it was.
- The public API snapshot gains the new command modules and
  `tokenpak.core.runtime.update_pending`; no symbol is removed or changed.
- TokenPak Pro 0.6.0 accepts only TokenPak 1.30.3 and refuses 1.31.0. Pro users
  stay on 1.30.3 and wait for Pro 0.6.1, which is tested against the exact
  1.31.0 release source before it is published. See the
  [1.31.0 release log](docs/release-log/v1.31.0.md).

## [1.30.3] — 2026-10-07

### Fixed

- A license is found when it is in the older home folder. TokenPak keeps its
  files in `~/.tpk`, or in `~/.tokenpak` on an installation that predates it,
  and it chose one folder for everything by what that folder held. An
  installation whose license sat in `~/.tokenpak` while `~/.tpk` held other
  files (companion data, logs, the Pro daemon directory) therefore read as
  unlicensed: `tokenpak license` and `tokenpak features` showed the free plan,
  and `tokenpak activate` would have stored a new pending key in `~/.tpk` next
  to the installed license. The license file is now looked up on its own: with
  `TOKENPAK_LICENSE_FILE` and `TOKENPAK_HOME` unset, TokenPak uses
  `~/.tpk/license.json` if it exists, otherwise `~/.tokenpak/license.json`.
- Activating, refreshing and removing a license act on the file that was found,
  and its `license.json.lock` file is created beside it. `tokenpak activate`
  still refuses to overwrite an installed, current signed license, now including
  one in the other folder, and the same key is still accepted as already active.
- A request the token guard refuses locally now releases its spend hold, and
  the half-open provider probe it took, before the refusal is sent. A client
  that retried as soon as it read the refusal could be refused again, with a
  `tokenpak_spend_guard_reservation_blocked` 402, by the hold of the request it
  had just been refused for; that false refusal no longer occurs. Spend
  enforcement is unchanged: a request that was sent keeps its hold until usage
  is recorded, and a refused request consumes nothing. This was the cause of
  the intermittent failure reported in
  [#337](https://github.com/tokenpak/tokenpak/issues/337).

### Changed

- The release identity moves to 1.30.3. The fix changes behavior, and pip treats
  two builds with the same version as identical, so a corrected 1.30.2 could not
  replace an installed 1.30.2.
- The built-in compression recipe count is corrected to 57 in the README, the
  `tokenpak demo --list` help, the CLI reference and the demo sample. They said
  50, the count before 1.18.0; the package has shipped 57 recipes since 1.18.0.
  The `--category` help for `tokenpak demo` and `tokenpak recipe list` now names
  all eight categories, including `go` and `rust`. The recipes themselves are
  unchanged. The recipe tests now count the recipes the package ships, and a new
  test keeps the second copy under `recipes/oss/` identical to them.

### Compatibility

- Only the license file is looked up this way. `TOKENPAK_LICENSE_FILE` still
  names the license file outright. With `TOKENPAK_HOME` set, only
  `<TOKENPAK_HOME>/license.json` is used, so a scoped home never sees a license
  in the default folders. Every other file, including the Pro daemon connection
  file (`pro/daemon.sock-info`), stays in the selected home. Nothing is moved or
  copied, and `license.json` keeps its format.
- If both `~/.tpk/license.json` and `~/.tokenpak/license.json` exist, the one in
  `~/.tpk` is used. A pending key that 1.30.2 stored in `~/.tpk` therefore takes
  precedence over an installed license in `~/.tokenpak`; `tokenpak deactivate`
  removes the file in use, and the license in `~/.tokenpak` then takes effect.
- No symbol is added to or removed from the public API snapshot.
- TokenPak Pro 0.6.0 requires exactly TokenPak 1.30.3, not 1.30.2. Upgrade the
  pair together; the [1.30.3 release log](docs/release-log/v1.30.3.md) has the
  steps. Pro 0.5.x stays with TokenPak 1.30.1 or earlier.

### Known issues

- `tokenpak doctor` reports "legacy DB" for a newly created `monitor.db` that
  has no schema-version or budget-alert table yet. The database is not legacy;
  no action is needed. Tracked in
  [#338](https://github.com/tokenpak/tokenpak/issues/338).

### Security

The NLTK and Accelerate findings that the 1.30.2 notes accepted for that
release only were reassessed on October 7, 2026, before this release. Nothing
has changed. GitHub's records for NLTK
[GHSA-8mgp-746c-j5xp](https://github.com/advisories/GHSA-8mgp-746c-j5xp) (High)
and Accelerate
[GHSA-4j2p-28q2-5m79](https://github.com/advisories/GHSA-4j2p-28q2-5m79) (High
under CVSS v3.1, Moderate under v4) still list no patched version for either,
and neither is withdrawn. The newest published versions are still NLTK 3.10.3
(August 12) and Accelerate 1.15.0 (September 9), and the locked versions are
NLTK 3.10.3 and Accelerate 1.14.0. The Accelerate 1.15.0 wheel still joins the
file names in a checkpoint index to the checkpoint folder with no path check, so
its newer version is not a fix. The base install excludes both packages.
SECURITY.md lists the affected extras and limitations. Both findings remain
open; as for 1.30.2, they are accepted for this release only and must be
resolved or reassessed before another release.

The repository's development locks now carry the fixed versions that the 1.30.2
notes deferred: urllib3 2.8.0, multidict 6.9.1, Werkzeug 3.1.9 and LiteLLM
1.93.2, with the same urllib3 and multidict versions in the client qualification
lock. Those advisories affected only the locks. TokenPak requires
`urllib3>=2.0.0` and caps none of these packages, so a new install already
resolved fixed versions. Upgrading TokenPak does not upgrade a package that is
already installed; run `python -m pip install -U urllib3` in existing
environments, and upgrade `litellm` if you installed the `integrations-litellm`
extra. The remaining development-only JavaScript tooling alert (sprintf-js, no
patched release) does not affect the published package.

## [1.30.2] — 2026-10-07

### Fixed

- `tokenpak activate` no longer overwrites an installed, current license when a
  different key is activated. It leaves the file unchanged and names
  `tokenpak deactivate` as the way to replace it. The same key is accepted as
  already active, and an expired or pending license can still be replaced.
- `tokenpak license` and `tokenpak features` honour `expires_at` and the
  issuer's `grace_days`, so a lapsed license reads as expired and no longer
  grants Pro through its tier. An unreadable `expires_at` counts as expired.
- License writes are serialized under one lock, and an unverified write never
  replaces a signed install, even with a matching key. Windows takes a real
  cross-process license lock and fails safe without one.
- The Pro daemon's connection file (`pro/daemon.sock-info`) is now looked up
  under the selected TokenPak home (`TOKENPAK_HOME`, else the home that holds
  state) instead of always under `~/.tokenpak`.

### Changed

- The release identity moves to 1.30.2. The license fixes change behavior, and
  pip treats two builds with the same version as identical, so a corrected
  1.30.1 could not replace an installed 1.30.1. TokenPak Pro 0.6.0 requires
  exactly this version.
- A paired-upgrade check script for the OSS and Pro pair is added to the source
  tree (`scripts/release/paired_upgrade_gate.py`). It is not part of the wheel
  and adds no runtime command.
- The package summary and `tokenpak.__description__`, the SDK and JavaScript
  package readmes, and the comparison page no longer claim automatic cost cuts,
  default compression and routing, or hard budget caps. Neither JavaScript
  package is on npm, so their readmes no longer say to `npm install tokenpak`,
  and the SDK is marked private. The comparison page points to the
  documentation site, and the README and documentation home describe forecasts
  as estimates shown as ranges.

### Compatibility

- No symbol is added to or removed from the public API snapshot.
  `tokenpak.licensing.save_license` now raises the new `LicenseInstalledError`
  instead of replacing a current signed license, and the new `LicenseLockError`
  when it cannot take the write lock; neither class is in the module's
  `__all__`.
- `license.json` keeps its format. A license write now also creates an empty
  `license.json.lock` file beside it.
- TokenPak Pro 0.6.0 requires exactly TokenPak 1.30.2. Pro 0.5.2 declares
  TokenPak 1.26.0 through 1.30.1, so Pro 0.5.x installations stay on TokenPak
  1.30.1 until Pro 0.6.0 is installed. Upgrade the pair together and verify it
  with the paired-upgrade check; the release log has the steps.
- See [upgrade, rollback and release status](docs/release-log/v1.30.2.md).

### Known issues

- `tokenpak doctor` reports "legacy DB" for a newly created `monitor.db` that
  has no schema-version or budget-alert table yet. The database is not legacy;
  no action is needed. Tracked in
  [#338](https://github.com/tokenpak/tokenpak/issues/338).
- A native token forwarding test fails intermittently with
  `KeyError: 'failure_kind'` in the project's test runs; a re-run passes. The
  cause is not yet identified. Tracked in
  [#337](https://github.com/tokenpak/tokenpak/issues/337).

### Security

This release accepts the open NLTK GHSA-8mgp-746c-j5xp and Accelerate
GHSA-4j2p-28q2-5m79 optional-dependency findings for this release only,
following a fresh October 7 dependency reassessment. Neither advisory lists a
patched version, and no verified published fix is available for either: the
newest published versions are NLTK 3.10.3 and Accelerate 1.15.0, and the locked
versions are NLTK 3.10.3 and Accelerate 1.14.0. The base install excludes both
packages. SECURITY.md lists the affected extras and limitations. Both findings
remain open and must be resolved or reassessed before another release.

LiteLLM GHSA-3cv6-jpf6-8222 (medium) concerns the LiteLLM proxy server and is
fixed in LiteLLM 1.93.2; the advisory lists the fixed release for each affected
line. TokenPak's optional `integrations-litellm` extra requires
`litellm>=1.0.0` with no upper bound, so a new install resolves a fixed
version. Installing or upgrading TokenPak does not upgrade a LiteLLM that is
already installed. The repository's development lock moves to LiteLLM 1.93.2 in
a follow-up.

Other open advisories at this release are also fixed upstream and sit only in
the repository's development locks: urllib3 2.7.0 (two high, one medium;
fixed in 2.8.0), multidict 6.7.1 (fixed in 6.9.1, through aiohttp) and
Werkzeug 3.1.8 (fixed in 3.1.9, through Flask). TokenPak requires
`urllib3>=2.0.0` and caps none of these packages, so a new install resolves
fixed versions. Upgrading TokenPak does not upgrade an urllib3 that is already
installed; run `python -m pip install -U urllib3` in existing environments.
The locks move to the fixed versions in a follow-up. Development-only
JavaScript tooling alerts do not affect the published package.

## [1.30.1] — 2026-10-01

### Fixed

- The Claude Code footer and the Codex pane showed only `TokenPak` instead of
  the session line when the user's locale collates regex ranges, for example
  `en_US.UTF-8` on Linux. The footer's ASCII check now runs in byte order
  under any locale.

### Changed

- The README and the documentation home page now open with what TokenPak
  shows for a coding-agent session: measured usage, estimated cost, burn and
  runway.
- Personal names are removed from source comments, schema examples and test
  fixtures.
- The orchestration handoff's human recipient is now registered as
  `operator`. A handoff addressed to the previous name fails as an unknown
  agent.
- The release metadata's documentation-revision pin now names the rewritten
  commit ID of the same documentation content. The documentation repository's
  history was rewritten to remove personal data.

### Compatibility

- No API, CLI, storage or configuration change apart from the handoff
  recipient name above.
- TokenPak Pro 0.5.1 supports TokenPak 1.26.0 through 1.30.0. It refuses to run
  on 1.30.1. Keep Pro installations on 1.30.0 until Pro 0.5.2, which adds
  1.30.1, is installed.
- See [upgrade, rollback and release status](docs/release-log/v1.30.1.md).

### Known issues

- `tokenpak doctor` reports "legacy DB" for a newly created `monitor.db` that
  has no schema-version or budget-alert table yet. The database is not legacy;
  no action is needed.

### Security

This release accepts the open NLTK GHSA-8mgp-746c-j5xp and Accelerate
GHSA-4j2p-28q2-5m79 optional-dependency findings for this release only,
following a fresh October 1 dependency reassessment. Neither advisory lists a
patched version, and no verified published fix is available for either. The
base install excludes both packages. SECURITY.md lists the affected extras and
limitations. Both findings remain open and must be resolved or reassessed
before another release.

## [1.30.0] — 2026-09-26

### Added

- A durable, SQLite-backed execution ledger records in-flight upstream proxy
  calls before dispatch. A proxy restart mid-stream now leaves an explicit
  `terminally_failed` / `recovery_status` signal for a retried request instead
  of a bare connection reset. This does not implement transparent replay or a
  full exactly-once resume state machine; it is a fast, honest fail-with-signal
  decision.

### Fixed

- Semantic-cache keys now include model/provider identity, preventing a cached
  response from one model being served for a request to a different model.
- `tip_spend_guard.*` configuration now rejects unknown keys instead of
  silently ignoring them.
- Vault-index load failures now emit explicit telemetry instead of a silent
  stdout print.
- Spend-guard audit rows now carry an explicit reason and projected-token count
  on every decision path, including previously-unlabeled hard-block branches.
- Savings/compare/leaderboard reads are retargeted onto the canonical monitor
  store instead of a stale/dead schema path.
- The execution-ledger database path now routes through the canonical path
  resolver instead of a hardcoded location.
- The background OAuth refresher is now wired into the thread-based proxy
  server; it previously never ran against that server variant.
- The WebSocket bind host is now parameterized (default loopback); the
  `ProxyServer` bind-host docstring is corrected to match actual behavior.
- The telemetry heartbeat no longer imports a dead `metrics-enabled` symbol
  silently; the import failure is now surfaced instead of swallowed.
- `RequestLogger` queue-full drops now record an explicit reason and counter
  instead of dropping silently.
- Codex spend-guard bypass while the local proxy is unhealthy is now
  audit-logged instead of passing through unrecorded.
- The Pro gating-table split is documented as an external contract and the one
  confirmed overlap is guarded; unused legacy CLI shim modules that had drifted
  from their canonical implementations are now thin, explicitly-deprecated
  re-exports instead of duplicated dead code.
- The import-linter architecture-layering gate is now enforced in CI on
  `tokenpak/**` pull requests; it previously existed but did not gate merges.

### Changed

- Clarified repo-root `docs/` purpose versus the sibling docs repository and
  deduplicated overlapping API-reference content.

### Compatibility

- No breaking API, CLI, storage, or configuration changes. Existing
  configurations, TIP-1.0, and the Pro 0.5.0 pairing are unaffected; the
  OSS/Pro compatibility surface touched by this release (Pro gating-table
  documentation) was not itself changed, only clarified and guarded.
- See [upgrade, rollback and release status](docs/release-log/v1.30.0.md).

### Security

This release accepts the open NLTK GHSA-8mgp-746c-j5xp and Accelerate
GHSA-4j2p-28q2-5m79 optional-dependency findings for this release only, following
a fresh September 26 dependency reassessment. Both are High under CVSS v3.1; the
Accelerate advisory separately lists Moderate severity under CVSS v4. No verified
published fix is available for either. The base install excludes both packages.
Optional integrations must avoid untrusted model paths and checkpoint
repositories and cannot rely on these APIs for filesystem containment. See
SECURITY.md for affected extras and limitations. Both findings remain open and
must be resolved or reassessed before another release; all other release checks
remain required.

## [1.29.0] — 2026-09-21

### Added

- Opt-in authenticated native token observations report independent request
  coverage and bounded reservations with explicit response-completion evidence.
  Token measurements do not establish billed cost or accepted task outcomes.

### Fixed

- Claude prompt submissions appear in fresh companion journals even without
  the external SQLite executable. Metadata is queued outside the prompt path;
  it does not count as completed work or provider usage. Configured shell-hook
  budgets retain their refusal behavior when SQLite is unavailable.
- Restore the companion MCP startup version banner and content-free malformed
  JSON diagnostics on stderr, preserving JSON-RPC responses on stdout.
- Additive accounting migrations preserve historical rows and priced reservation
  domains without reclassifying older evidence as measured native token usage.
- The database upgrade gate now migrates seeded snapshots from the six latest
  published minor baselines through all registered stores, checking row fidelity,
  current schema and repeated initialization. Missing baselines fail the gate.
- Packaging tests distinguish the optional build frontend from a generated
  source-install directory, restoring minimal-install release rehearsals.
- Background SQLite journal writes close inherited response pipes so a pending
  write cannot hold up prompt submission or leak writer output into the response.

### Changed

- Clarify README descriptions of default proxy preservation, explicit context
  tools, provider cache attribution, integration maturity and available editions.
- Correct Dispatch documentation and CLI help to describe the packaged alpha CLI and runtime,
  optional dependencies, and unfinished station execution and delivery flow.

### Compatibility

- Native token observations are opt-in. Existing configurations and TIP-1.0
  remain supported; absent or incomplete observations remain unavailable.
- The paired Pro 0.5.0 candidate supports OSS 1.26.0 through 1.29.0.
  Native token measurement requires OSS 1.29.0. Upgrade both packages together.
- See [upgrade, rollback and release status](docs/release-log/v1.29.0.md).

### Security

This release accepts the open NLTK GHSA-8mgp-746c-j5xp and Accelerate
GHSA-4j2p-28q2-5m79 optional-dependency findings for this release only, following
a fresh September 21 dependency audit. Both are High under CVSS v3.1; the
Accelerate advisory separately lists Moderate severity under CVSS v4. No verified
published fix is available. The base install excludes both packages. Optional
integrations must avoid untrusted model paths and checkpoint repositories and
cannot rely on these APIs for filesystem containment. See SECURITY.md for
affected extras and limitations. Both findings remain open and must be resolved
or reassessed before another release; all other release checks remain required.

## [1.28.0] — 2026-09-12

### Added

- Session economics exposes optional provider-observed usage subtotals and request
  coverage through the shared API and terminal views. Incomplete full-session
  totals remain unavailable; the subtotal retains the complete request denominator.

### Fixed

- Codex lifecycle hooks register native sessions and recover completed native
  conversation turns with Python's built-in SQLite support. Fork boundaries and
  large transcript records are preserved; repeated intake does not duplicate turns.
- Session history lists report actual journal entry counts.
- Explicit recorded `xhigh` effort remains a distinct forecast cell when its
  provenance is supported. Unknown or conflicting effort stays separate.
- Shared session status views label forecast-derived guard runway as an estimate,
  consistently with the companion footer.

### Security

This release accepts the open NLTK GHSA-8mgp-746c-j5xp and Accelerate GHSA-4j2p-28q2-5m79 optional-dependency findings for this release only. Both are High under CVSS v3.1; the Accelerate advisory separately lists Moderate severity under CVSS v4. No verified published fix is available. The base install excludes both packages. Optional integrations must avoid untrusted model paths and checkpoint repositories and cannot rely on these APIs for filesystem containment. See SECURITY.md for affected extras and limitations. The findings remain open and must be resolved or reassessed before another release; all other checks remain required.

### Compatibility

- The optional `recorded_usage` contract field is backward compatible with v1
  readers. Failed requests remain in full accounting and forecast eligibility.
- Pro 0.4.3 supports OSS 1.26.0 through 1.28.0 with TIP-1.0. Upgrade the pair
  together; Pro 0.4.2 supports OSS only through 1.27.0.
- See [upgrade, rollback and known limitations](docs/release-log/v1.28.0.md).

## [1.27.0] — 2026-09-08

### Added

- Active-session forecasts enabled by default in the Claude Code companion footer and
  Codex tmux pane, with private session binding, idle refresh, and explicit
  learning, unavailable, and stale states. Use `--status-surface=off` to disable
  the display, or `auto` to preserve custom Claude status lines and use only an
  existing tmux session. See [terminal forecasts](docs/companion-session-forecast.md).
- `tokenpak status --line --session ID` reads a compact forecast for an exact
  native session; `--session` also selects the full and JSON economics views.

### Compatibility and security

- Compact session status honors the configured proxy URL and omits first-run
  welcome text and update prompts.

- Pro 0.4.1 supports this release and OSS 1.26.0. Pro 0.4.0 remains pinned to
  OSS 1.26.0; upgrade the pair together. TIP-1.0 is unchanged.
- Reassess and disclose the open optional NLTK High and Accelerate Moderate
  advisories. The NLTK finding is accepted for this release only; it remains
  open. See [upgrade and security guidance](docs/release-log/v1.27.0.md).

## [1.26.0] — 2026-09-08

### Added

- Authenticated, loopback-only native guard and request-workload observations
  bind explicitly selected sessions to coherent accounting and current policy.
  Unsupported, missing, overlapping or stale observations remain unavailable.
- Optional durable spend reservations coordinate pending work with committed
  usage and preserve bounded metadata across supported process handoffs.
  Durable accounting remains off by default.
- Workload pricing supports explicit model, input length, cache lifetime,
  modality, region and service-tier conditions. Verified quotes require complete
  applicable evidence; existing scalar pricing APIs remain compatible.

### Fixed

- Durable budget accounting prices supported responses from observed workload
  facts and commits a bounded rate receipt with each cost. Pending projections
  cover known cache-write and long-context rates; unpriced historical rows cannot
  support monetary admission or eligible native observations.
- Frozen per-session history reaches the session-economics wrapper without
  falling back to a different read or losing the selected rows.
- Empty streamed responses preserve ordinary accounting observations, and proxy
  test listeners bind atomically without changing provider forwarding defaults.

### Security and compatibility

- Disclose the open NLTK advisory in optional compression/full and llamaindex
  dependencies; this release accepts that finding only for the documented scope.
  No patched NLTK release is currently listed. See SECURITY.md.
- Disclose the separate Moderate Accelerate checkpoint-path advisory in the
  optional compression/full dependency path and its trusted-model requirement.
- Update the supported security-release line. TIP-1.0 and exact normative docs
  and registry pins remain unchanged. Existing pricing rows and settings are
  preserved; schema additions require backups before upgrade.
- Pro 0.4.0 is the matching separately distributed companion. Upgrade and roll
  back the pair together. See [release guidance](docs/release-log/v1.26.0.md).

## [1.25.3] — 2026-09-08

### Fixed

- Keep in-flight spend reserved until its queued telemetry row commits, and refresh rolling-cap usage before releasing the reservation. Failed writes retain the existing bounded reservation.
- Session economics displays now pair burn-direction arrows with words and
  expand context-limit labels for easier reading across shared surfaces.

## [1.25.2] — 2026-09-07

### Fixed

- Proxy cost estimates now honor explicit model cache-read and cache-write
  prices from the pricing catalog, including zero-valued cache prices.
- Codex launcher upgrades now reconcile unchanged legacy skill copies after
  installing the canonical copies. Customized skills and installs to separate
  target directories remain preserved.
- The required license-policy check now runs on main-branch pushes and rejects
  missing or unusable comparison references instead of passing an empty scan.

## [1.25.1] — 2026-09-07

Version 1.25.0 was tagged but never published: its release workflow found test
dependency failures in the slim install matrix. Its tag remains unchanged.
This release retains the planned 1.25 capabilities and corrects those test
boundaries. Core pricing and source metadata checks run without optional
FastAPI or build tooling; HTTP and built-archive checks still run where their
explicit dependencies are installed.

This release adds independent savings-estimator verification, corrects pricing
and forecast inputs, preserves conversation instructions across companion
surfaces, and bounds automatic vault retrieval latency. Session displays
separate observed values from estimates, and optional daemon readiness uses
an explicit compatibility handshake.

### Added

- Added verified catalog entries for current Anthropic and OpenAI model IDs,
  including their cache rates and source-fetch metadata, plus a freshness
  regression guard covering every load-bearing pricing surface.
- `tokenpak savings --verify` compares the existing UTF-8 byte estimator with
  an independent `cl100k_base` count on a packaged fixture corpus and reports
  both counts plus absolute and relative divergence in human and JSON output.
  It explicitly does not claim to recount stored requests, whose source text
  is not retained, and gives a specific `tokenpak[tokens]` installation hint
  when the optional tokenizer is unavailable. A new measurement-methodology
  guide documents savings baselines, aggregation, counting provenance, and
  known failure modes without changing savings calculations.
- Package canonical release metadata for installed clients and require a
  bounded loopback health/version handshake before reporting the optional
  daemon as active. Invalid, missing, or incompatible metadata produces an
  explicit readiness diagnostic.

### Changed

- Session economics displays distinguish observed usage, estimated cost and
  burn, guard runway, and session remainder. Unavailable or insufficient evidence
  remains visible instead of being presented as a measured result.

### Security

- Proxy forwarding paths now use the same internal-header predicate, including
  the asynchronous, request, circuit-breaker, allowlist, and both credential-
  passthrough builders. Internal request markers cannot reach an upstream
  provider through an adjacent or currently inactive forwarding path.

### Fixed

- Vault context retrieval now has a configurable deadline and bounded worker
  capacity. A timeout or saturated retrieval backlog forwards the original
  request unchanged and records an explicit degradation reason.
- Corrected stale model rates and family fallbacks used by cost and savings
  estimates. Fresh versioned telemetry catalogs normalize explicitly tagged
  per-million provider constants into the existing USD-per-1K public API and
  expose rate-unit and provenance metadata. Existing pricing rows, custom rates,
  duplicate rows, source strings, and stored cost history are preserved. Old
  incorrectly seeded rows keep their legacy numeric interpretation until an
  explicit hashed refresh; old-date lookups retain that interpretation after a
  refresh. Stored cost rows are never rewritten by refresh, and the existing
  reprocess pricing-version override remains ineffective in this release.
- The optional Pak builder now preserves every role-bearing conversation turn
  verbatim, including user and system instructions, assistant decisions, and
  tool call history. Only role-less content positively classified as narrative
  remains eligible for its legacy shortening transform. Unmodified reference
  Messages and Responses requests now have matching zero-savings receipt tests
  and documentation; positive reduction proof stays on explicit compression
  surfaces such as companion `prune_context`.
- Companion guidance now starts from the current conversation and live source,
  retrieves prior context only when a needed fact is missing, and records
  semantic journal milestones only when continuity requires them. Managed
  skill upgrades remain automatic, while customized or unknown same-name
  skill directories are preserved with a warning.
- Concurrent Claude Code launches now use separate generated-file directories,
  and the launcher composes its prompt hook with existing custom hooks instead
  of replacing them. Semantic journal entries can carry milestone or handoff
  types and source references, with identical records stored once and
  recoverable through `journal_read`.
- Forecast inputs now capture Anthropic `output_config.effort`, preserve
  provider effort precedence and raw provenance, and keep absent signals
  unknown. Mixed-model or mixed-effort session histories no longer train or
  receive a homogeneous forecast; the six-hour history boundary is reported
  as session inactivity rather than verified task completion. Explicit effort
  values outside the current low/medium/high contract remain unavailable for
  calibration instead of being pooled with missing-effort history.

- The `tokenpak.core.runtime.proxy` compatibility path is now write-through,
  not just read-through: assigning or deleting one of its 13 legacy names
  (e.g. `tokenpak.core.runtime.proxy.MONITOR = x`) now forwards to
  `tokenpak.proxy.bootstrap`, the module the launcher actually lives in,
  instead of silently shadowing it on the old path. Code (including tests)
  that still monkeypatches globals on the old path now affects the real
  runtime state again. Reads were already forwarded and are unchanged; the
  old path remains a compatibility alias — new code should import from
  `tokenpak.proxy.bootstrap` directly.

## [1.24.0] — 2026-09-03

This release restructures the served dashboard around a savings-led
information hierarchy, publishes the first reviewed wall-clock
time-remaining forecast calibration cell, makes the retry primitives
directly importable from a new core module, fixes a request-accounting bug
for bodyless model requests, fixes `tokenpak serve` to honor the configured
port and the `TOKENPAK_PORT` environment variable, expands the `dev` extra
to include the dependencies the typed proxy surfaces import, and refreshes
dependency lockfiles to close open security advisories.

### Added

- Published the first reviewed time-remaining forecast calibration cell —
  `claude-sonnet-5` / unknown effort / streaming — into the per-cell
  publication table added in 1.23.0. This makes `status: "available"` (with
  a real `remaining_time_likely_50_ms`/`remaining_time_ceiling_90_ms` band)
  reachable for that one cell; every other cell continues to report
  `"insufficient_data"`. The mechanism remains gated behind its existing
  default-off master switch (`TOKENPAK_TIME_FORECAST_BANDS` /
  `time_forecast_bands.enabled`, both still default-off) — populating the
  table only makes the cell *eligible*, it does not change the shipped
  default. See the `time_forecast` section in `docs/REST_API.md`.
- The retry engine (`RetryEngine`, `RetryExhaustedError`,
  `ImmediateAlertError`, `load_recent_retry_events`, and their supporting
  constants) is now directly importable from `tokenpak.core.retry`. The
  existing `tokenpak.orchestration.retry` import path continues to work
  unchanged — it is now a compatibility re-export of the identical objects,
  not a copy. No behavior change.

### Changed

- The served dashboard (`/dashboard`) is restructured around a seven-block
  information hierarchy, savings-led:
  1. **Savings hero** — today's tokens and dollars saved, large and
     centered at the top of the page (an honest "not yet measured" state
     when there is no data yet).
  2. **Status strip** — one combined health signal (Healthy / Idle /
     Degraded / Error) plus its three supporting facts: credentials,
     last-request time, and queue depth. Replaces the previously buried
     status dot.
  3. **Compression chart** — last-24h original vs. compressed tokens,
     backed by the same query the CLI `status` command already uses.
  4. **Cache strip** — separates the product-attributed cache hit rate
     (cache reads this product's own cache marker produced) from the
     general provider-level cache hit rate, plus a client/proxy/unknown
     token breakdown. This replaces a card that was labeled as a cache hit
     rate but was actually derived from proxy uptime; that formula is
     removed.
  5. **Recent requests** — the last 20 requests (time, client, model,
     tokens in/out, savings, cache origin).
  6. **Mode / session breakdown** — retained as-is.
  7. **Quick actions** — retained as-is.

  Backend support is additive and fails open when the request log is
  unavailable: new `GET /savings` and `GET /recent` endpoints, and a new
  `window_24h` field on the existing `GET /cache-stats` and
  `GET /metrics/dashboard` responses. The dashboard's client-side refresh
  interval also changes from 30s to 5s, and polling now pauses while the
  browser tab is backgrounded.
- `tokenpak.core.runtime.proxy` remains importable as a compatibility path
  for the launcher, which now lives in `tokenpak.proxy.bootstrap`.

### Fixed

- A model-endpoint request sent with no body no longer causes the proxy to
  log a spurious internal error after the response has already been
  delivered to the client. The request's usage is now recorded normally
  instead of being dropped.
- `tokenpak serve` now honors the configured `port` (`~/.tpk/config.yaml`)
  and `TOKENPAK_PORT` when `--port` is not given, instead of always binding
  the built-in default. Precedence: `--port` flag > `TOKENPAK_PORT` env var
  > config file `port` > 8766.

### Dependencies

- The `dev` extra now pulls in `tokenpak[serve]` (`fastapi`, `uvicorn`,
  `starlette`, `jinja2`, `python-multipart`, `websockets`) alongside the
  existing `tokenpak[dispatch]` pull-in, so a plain `pip install -e ".[dev]"`
  can import, test, and `mypy --strict` the proxy subsystem and the
  telemetry dashboard/query/ingest HTTP surfaces it imports at module level.

### Security

- Refreshed pinned lockfile versions to close open dependency advisories.
  `aiohttp` 3.14.1 → 3.14.3 (CVE-2026-69244, CVE-2026-69243, CVE-2026-59881),
  `cryptography` 49.0.0 → 50.0.1 (CVE-2026-69247), and `h2` 4.3.0 → 4.4.1
  (CVE-2026-71554) are core runtime dependencies, so this closes the
  exposure window for anyone installing from the pinned `uv.lock` (a plain
  `pip install tokenpak` was already unaffected — the declared version
  ranges have no upper pin, so a fresh resolve already picks up the patched
  releases). Also bumped `nltk` 3.10.0 → 3.10.3, which is not part of the
  base install and is only pulled in by the optional `compression` and
  `llamaindex` extras; one nltk advisory (CVE-2026-81726) has no upstream
  fix yet and remains open for anyone using those extras. The `sdk/` and
  `packages/tokenpak-js/` npm lockfiles were refreshed for `browserslist`
  and `js-yaml`, both dev-tooling-only transitive dependencies with no
  runtime exposure for consumers of those packages; the `packages/tokenpak-js`
  lockfile also picked up a `brace-expansion` bump (1.1.16 → 1.1.18, also a
  dev-only transitive dependency with no runtime exposure) as an incidental
  result of the same `npm audit fix` pass.

## [1.23.0] — 2026-08-31

This backward-compatible minor release adds a gated wall-clock time-remaining
forecast to the session-economics contract, corrects documentation and
configuration guidance for the compression-flag default request path, adds
`--json` output to the `cost` command, fixes the quickstart guide's SDK
example to match the shipped API, tightens strict-mode typing in the
session-economics and time-forecast calibration code, refreshes two
development-toolchain dependency pins, and makes release builds
byte-reproducible.

### Added

- A new time-remaining forecast surface in the session-economics contract:
  `TimeForecast`, `TimeForecastCell`, `TimeForecastGate`, `TimeForecastStatus`,
  and `TimeForecastStreamMode`, plus a per-cell calibration module that scores
  wall-clock completion time from measured `started_at`/time-to-first-byte/
  stream-duration/incremental-usage inputs, using the same walk-forward
  calibration approach as the existing token-budget forecast. The mechanism
  ships behind its existing default-off master switch and an empty per-cell
  publication table: every session-economics payload continues to serialize
  `time_forecast` as `status: unavailable` in this release. No configuration
  or default changes are introduced.
- 17 additive public API exports supporting the above (session-economics
  contract types and calibration-module functions/constants); zero removals.
- `tokenpak cost --json` — the `cost` command now supports `--json`,
  matching its sibling summary commands (`savings`, `status`, `doctor`).
  The document reports section, period, whether a measurement is available,
  spend, live proxy session info, and configured budget status; composes
  with `--week`/`--month` and `--by-model`. `--json` and `--export-csv` are
  mutually exclusive at the parser, since both select a competing output
  mode.

### Fixed

- Corrected configuration, CLI, setup, troubleshooting, compression, and
  Claude Code documentation that described the legacy `TOKENPAK_COMPACT`
  flag and `compression.enabled` setting as a live master switch for the
  default HTTP request path. Both remain compatibility-only there; only
  integrations that explicitly call the request-compaction helper are
  affected by their threshold/cache settings. Removed a false first-run
  notice claiming default compression, and added regression guards so code
  and documentation cannot silently diverge on this boundary again. Default
  HTTP request bodies are unchanged; Claude Code request bytes remain
  byte-preserved.
- The quickstart guide's SDK Path section documented a top-level
  `TokenPak(budget=...)` constructor with `add_instructions()`/
  `add_knowledge()`/`add_conversation()` methods that do not exist in the
  package, raising a `TypeError` on the second line for anyone following it.
  Replaced with the `ContextPack`/`PackBlock` API that actually ships,
  verified end-to-end in a fresh virtual environment: build a pack, compile
  it, print a genuine compression report, then feed the compiled result into
  any OpenAI- or Anthropic-compatible client via
  `to_messages()`/`to_anthropic()`/`to_prompt()`.
- Resolved strict-mode type-checking errors in the session-economics
  contract, its renderer, and the time-forecast calibration path introduced
  by this release's own new surface: a numeric-type check a type checker
  could not narrow correctly, internal `from_dict` classmethods widened to
  accept a plain object matching the shared validation helper they delegate
  to, explicit non-null assertions for interval/point cost estimates only
  reachable once populated, and the shared train/calibration split helper
  parameterized over the session-record type instead of one call site's
  concrete type. No behavior change; added regression tests pinning that
  boolean values are rejected from numeric contract fields.

### Build / Release process

- Release builds are now byte-reproducible: the release workflow pins its
  build toolchain (`build`, `setuptools`, `twine`) and derives
  `SOURCE_DATE_EPOCH` from the commit being built, rather than wall-clock
  build time, so rebuilding the same commit produces the same wheel bytes.
  A new post-build normalization step additionally pins sdist tar-member and
  gzip-container timestamps to the same commit-derived value (setuptools'
  sdist command does not honor `SOURCE_DATE_EPOCH` on its own), so the sdist
  is byte-identical across rebuilds of the same commit too. This is a
  release-pipeline change only; no package runtime behavior is affected.

### Dependencies

- Bump the development-toolchain `ruff` pin 0.16.0 → 0.16.4 and the `twine`
  pin 6.2.0 → 7.0.0 (release-gate lockfile refreshed for each).

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.23.0"
```

No manual configuration migration is required. The new time-remaining
forecast mechanism is inert by default; no runtime behavior changes as a
result of upgrading.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.22.0"
```

The release introduces no destructive state migration.

### Compatibility

- The public API snapshot contains 4,715 symbols: 17 additions and zero
  removals relative to v1.22.0. All additions are the new session-economics
  time-forecast contract types and calibration-module surface described
  above. `cost --json` is a CLI surface addition, not a public Python API
  symbol, and is not reflected in the snapshot count.
- No existing public symbol is removed or reclassified. No breaking changes
  or deprecations are introduced.

## [1.22.0] — 2026-08-29

This backward-compatible minor release completes automatic context injection
for routes whose policy declares it and fixes the proxy's vault-injection
receipt accounting. It also refreshes CI toolchain actions and the TypeScript
SDK's dependency pins.

### Fixed

- Automatic context injection now actually applies on every route whose
  policy declares it. The call site landed previously but had no real effect
  once merged onto the current session-accounting shape: it wrote to session
  accounting with an argument shape the current writer rejects, and it
  fell back to detecting the request's format adapter from a blank
  path/headers pair, which always resolved to a no-op passthrough adapter.
  Both are fixed — the call site now reuses the shared receipt helper the
  existing byte-preserved path relies on, and the adapter is detected from
  the real request, so injected content reaches what the provider receives.
- The proxy's vault-injection receipt (measured injected-token count and
  source names) is now written to the live per-server session that request
  accounting and `GET /stats` read, instead of a compatibility global no
  live request path consults. `tokenpak status` now reflects real injection
  totals instead of reporting zero across zero requests. Receipt parsing
  fails open — a malformed pipeline result degrades to a measured zero
  instead of raising.

### Dependencies

- Bump `actions/setup-python` 6.3.0 → 7.0.0, `actions/setup-node` 6.5.0 →
  7.0.0, and `pypa/gh-action-pypi-publish` 1.14.0 → 1.14.2 (gate-inventory
  manifest refreshed for each).
- Bump the TypeScript SDK's `axios` runtime dependency 1.18.1 → 1.20.0 and
  its `@types/node` development dependency 26.1.2 → 26.2.0.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.22.0"
```

No manual configuration migration is required. If a route's policy already
declared automatic context injection, upgrading changes that route's runtime
behavior from a silent no-op to active injection — review request-volume and
token-accounting expectations for those routes before upgrading.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.21.0"
```

The release introduces no destructive state migration.

### Compatibility

- The public API snapshot contains 4,698 symbols: one additive export and
  zero removals relative to v1.21.0. The addition,
  `tokenpak.proxy.vault_bridge.set_vault_index_override`, is an explicit
  substitution seam for the vault index that replaces in-place
  module-attribute monkeypatching in tests.
- No existing public symbol is removed or reclassified. No breaking changes
  or deprecations are introduced.

## [1.21.0] — 2026-08-26

This backward-compatible minor release adds facts-only request timing and
live in-flight visibility, plus an optional client-return session-economics
decoration. It also corrects forecast calibration, downstream-disconnect
accounting, and release-gate schema capture.

### Added

- The proxy records each request's UTC start time, time to first upstream
  byte, and stream duration in additive nullable monitor columns. Cleartext
  SSE responses also expose their latest provider-reported output-token count
  while the request is active. An auth-gated, read-only `GET /inflight`
  endpoint reports these facts and any projection already computed at
  admission; it does not calculate an ETA or mutate accounting state.
- An opt-in, default-off session-economics decoration can append the existing
  one-line rendering to the client copy of an eligible non-streaming response.
  A versioned marker is removed from echoed assistant history before replay,
  while provider bytes and accounting inputs continue to use undecorated
  content.

### Fixed

- Session-forecast calibration now validates that coverage targets match the
  statistic actually measured, includes per-turn cost shape in readiness
  cache keys, and reads ledger fingerprints and scoring corpora from one
  consistent transaction.
- Downstream `BrokenPipeError` and `ConnectionResetError` outcomes are recorded
  as client disconnects instead of synthetic HTTP 502 or provider failures.
  Genuine upstream and internal errors retain their existing failure path.
- The release-gate SQLite schema generator now materializes clean telemetry,
  Spend Guard, and proxy monitor stores in an isolated temporary directory.
  Snapshot generation no longer reads ambient user databases, and the monitor
  schema is included in drift detection.
- The legacy stats snapshot now writes to TokenPak's product-owned vault state
  directory instead of a retired private vault layout.
- Public API snapshot generation now excludes two optional third-party aliases
  in both installed-extra and dependency-absent environments, preventing
  environment-dependent phantom exports without changing TokenPak's API.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.21.0"
```

No manual configuration migration is required. Existing proxy monitor stores
gain nullable timing columns through the additive migration. The optional
client-return decoration remains disabled unless explicitly enabled.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.20.0"
```

The release introduces no destructive state migration. Existing readers
remain compatible with the additive nullable monitor columns.

### Compatibility

- The public API snapshot contains 4,697 symbols: 18 additive exports and zero
  removals relative to v1.20.0. The additions comprise the in-flight endpoint
  builder, six in-flight registry functions, ten session-economics decoration
  exports, and `IncrementalUsageTracker`.
- Live mid-stream output usage is available for cleartext SSE. Compressed SSE
  retains its existing persisted end-of-stream usage path but does not expose
  a live incremental count.
- No existing public symbol is removed or reclassified. No breaking changes or
  deprecations are introduced.

## [1.20.0] — 2026-08-17

This backward-compatible minor release adds a deterministic session trip
computer to the default read surfaces, layers a calibrated
remaining-consumption forecast on top of it, and refreshes the model pricing
catalog for the current Claude model generation.

### Added

- A deterministic session trip computer renders on every default read
  surface: a one-line and full-block status rendering, a dashboard section
  and snapshot field, and a read-only tool shared by both supported agent
  clients. All surfaces are thin adapters over one validated contract and one
  shared renderer, and the proxy selects a default session automatically
  when none is supplied. A restart-proof regression suite verifies the new
  surfaces change no provider bytes and no accounting inputs across a full
  process restart.
- A calibrated remaining-consumption forecast layers onto the trip computer:
  a dependency-free split-conformal quantile engine over finished local
  sessions produces a central 50% remaining-token range, a one-sided 90%
  ceiling, an expected-turn range, measured walk-forward coverage with drift
  awareness, and a guard-aligned block probability. Cold cells render an
  honest learning state instead of a number; stale or unknown rates leave
  USD unavailable while token ranges stay intact.

### Fixed

- The model pricing catalog now prices the current Claude model
  generation — Fable 5, Opus 5, and Sonnet 5 — with matching context
  windows, and corrects a Haiku pricing row that had been seeded as a
  byte-identical copy of an older model's rates. A new catalog-integrity
  test suite makes this class of staleness CI-detectable going forward
  without hardcoding a model-name enumeration: every model the proxy serves
  by default must resolve to explicit priced data with a known context
  window, and every served model must carry positive pricing.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.20.0"
```

No configuration migration is required.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.19.3"
```

The release introduces no destructive state migration. Artifact-level
upgrade and rollback verification is part of the release gate.

### Compatibility

- The public API snapshot contains 4,679 symbols: 14 additive session
  trip-computer exports (a new `tokenpak.proxy.session_forecast_calibration`
  module plus three additions on existing modules) and zero removals
  relative to v1.19.3.
- No existing public symbol is removed or reclassified. No breaking changes
  are introduced.

## [1.19.3] — 2026-08-17

This backward-compatible patch repairs the release gate itself and supersedes
v1.19.2, whose tag never produced published artifacts.

### Fixed

- The public-API snapshot's CrewAI example import-error sentinel is restored to
  the value a clean build environment produces. The v1.19.2 preparation
  regenerated the snapshot in an environment carrying a stale locally installed
  integration package, so the release gate's snapshot check failed at the tag
  build and no v1.19.2 artifact was published. The snapshot again matches a
  clean environment deterministically; the symbol count remains 4,665 with no
  additions or removals relative to the v1.19.2 candidate.

### Notes

- v1.19.2 was tagged but never published: the release gate stopped the build
  before any distribution, GitHub Release, or index upload existed. Its
  changes (Python 3.10 launcher compatibility and release-to-site sequencing)
  ship in this release.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.19.3"
```

No configuration migration is required.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.19.1"
```

(v1.19.2 has no published artifact to roll back to.)

## [1.19.2] — 2026-08-16

This backward-compatible patch keeps companion launches working on Python 3.10
and makes post-release site synchronization follow the completed GitHub Release
instead of racing package publication.

### Fixed

- Companion MCP configuration and fallback-hook launches now build their child
  interpreter command from the exact running Python executable. The `-P`
  safe-path flag is used only on Python 3.11 and newer, so supported Python 3.10
  installations no longer fail on an unavailable interpreter option.
- Successful release runs now notify the site only after the GitHub Release is
  complete, include the released tag and commit metadata, and keep the existing
  scheduled/manual synchronization fallback when cross-repository credentials
  are unavailable.
- Release metadata now records the two interpreter-prefix helper exports added
  by the launcher compatibility repair. The public API snapshot contains 4,665
  symbols, with two additive helpers and zero removals relative to v1.19.1.
- Release validation now carries pinned build frontend and backend versions in
  the frozen development environment, keeping offline artifact receipts
  independent of unrecorded host tooling.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.19.2"
```

No configuration migration is required.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.19.1"
```

This release introduces no destructive state or schema migration.

## [1.19.1] — 2026-08-15

This patch release fixes interactive Codex clients (0.147 and newer) stalling
at startup when routed through the local proxy with a subscription sign-in.

### Fixed

- The proxy's `/v1/models` endpoint now forwards subscription-authenticated
  model-catalog requests to the subscription backend with the caller's own
  credential, instead of returning an empty catalog. Newer interactive Codex
  clients require a non-empty model list from their configured provider before
  the session proceeds; against the previous empty reply they parked at the
  model-availability step and silently re-polled. Verified end to end: an
  interactive 0.147.0 client against the fixed proxy lists the full catalog
  and starts normally, and non-interactive `exec` runs (which were never
  affected) continue to work unchanged.
- Credential routing for catalog requests is strict: requests carrying
  Anthropic headers keep their existing route and reply, API-key clients still
  list from the platform endpoint, and no credential is ever forwarded to a
  backend of a different provider. Regression tests pin each of these paths at
  both the routing and handler layers.

## [1.19.0] — 2026-08-12

This backward-compatible minor release adds a versioned session-economics
contract and a deterministic runway view while preserving unknown usage and
pricing facts instead of inventing certainty.

### Added

- The immutable `session-economics/1` contract exposes session facts, measured
  values, estimates, provenance, forecasts, guard state, and runway through 29
  additive Python symbols. Value states distinguish measured, estimated,
  unavailable, and error results; existing public symbols are unchanged.
- The proxy exposes `/v1/messages/session-economics`, a deterministic local
  view of session runway that does not call a model provider. Context soft and
  hard limits, request or dollar budgets, and rolling caps are evaluated
  conservatively; the binding constraint is reported explicitly.
- Provider usage ledgers retain the source and quality of token-usage facts
  supplied by supported providers. Missing usage remains unknown rather than
  being coerced to zero.

### Fixed

- Re-ingesting an already wrapped Pak envelope preserves a single stable
  envelope instead of nesting another wrapper around it.
- Proxy monitor writers now keep their database association and lifecycle
  stable across concurrent requests and shutdown flushing.
- Proxy test fixtures use isolated ephemeral ports, preventing unrelated test
  processes from colliding on fixed listeners.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.19.0"
```

No configuration migration is required.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.18.5"
```

The release introduces no destructive state migration. Artifact-level upgrade
and rollback verification is part of the release gate.

### Compatibility

- The public API snapshot contains 4,663 symbols: 29 additive
  session-economics exports and zero removals relative to v1.18.5.
- Existing proxy request and response routes remain compatible. The new
  endpoint and Python contract are additive, and unknown or insufficient facts
  produce explicit learning, unavailable, or error states instead of fabricated
  numeric values.

## [1.18.5] — 2026-08-08

This compatible patch reduces companion recall overhead and locks the
stability of companion-injected surfaces.

### Changed
- Companion prior-work recall can batch multiple sessions in one call:
  `load_pak` (and its legacy alias `load_capsule`) accepts `session_ids`
  (up to 10) and `include_journal`, returning per-session journal digests
  and Pak content together. Single-session and listing behavior is
  unchanged.
- Companion guidance surfaces (system prompt, agent setup document, tool
  descriptions) now steer retrieval-before-answering, preferring native
  memory surfaces ahead of Pak retrieval.
- The pre-send hook emits one deterministic hint (25 tokens or fewer) when
  a prompt references prior work and the local journal or Pak store holds
  content. An initialized-empty store never hints. The journal store
  maintains a zero-byte `journal.db.nonempty` marker for this check and
  backfills it when opening a store created before this release.

### Added
- Conformance tests locking companion-injected surfaces: byte-stability
  across renders and profiles, and replace-not-accumulate envelope
  behavior across sequential turns.

### Compatibility
- No public API symbols added, removed, or changed (snapshot verified:
  4634 symbols, version field only). The new MCP tool parameters are
  optional; existing calls behave identically. Proxy request and response
  bodies remain byte-preserved.

## [1.18.4] — 2026-08-08

This compatible patch adds machine-readable output to `savings`, stamps a
request-correlation header on every proxy response, closes a release-pipeline
ordering gap and a CI flake source, extends the interpreter safe-path guard to
the Codex registration, refreshes the companion MCP documentation, and retires
historical internal-reference debt from code comments.

### Added
- `tokenpak savings --json` emits a machine-readable savings document,
  matching the JSON support `recommendations` already had. The empty state is
  a well-formed document with exit 0; human-readable output is unchanged.
- The proxy now sets an `X-TokenPak-Request-ID` header on every response —
  non-streaming, streaming (set before the first chunk), and proxy-generated
  errors. On forwarded requests it carries the same correlation value as the
  existing `X-Request-ID` echo (client-supplied value honored, otherwise a
  generated opaque id). Response bodies remain byte-preserved.

### Fixed
- The Codex MCP server registration now spawns the interpreter in safe-path
  mode (`-P`, applied on Python 3.11+ where the flag exists) so a `tokenpak/`
  directory in the working directory cannot shadow the installed package —
  the same guard the Claude Code MCP config and hook spawns already apply.
  Existing registrations are untouched; re-register to pick up the guard.

### Changed
- Release workflow: the GitHub Release is now created only after the package
  publish succeeds (or is skipped for rc/alpha/beta tags), closing the window
  where a public Release could exist before artifacts were on the index.
- The install-shape rehearsal matrix now excludes timing-sensitive benchmark
  assertions (the same marker quarantine every other test workflow applies);
  benchmarks keep their dedicated nightly workflow.
- Companion MCP setup documentation refreshed to current behavior: tool
  registry, lean profile advertising, config shapes, and the Codex
  registration example including the version-gated safe-path flag.
- Historical internal tracking references in comments and docstrings replaced
  with descriptive text across 89 files (verified behavior-neutral).

### Upgrade
- `pip install --upgrade tokenpak`. No schema, config, or state migrations.

### Rollback
- `pip install tokenpak==1.18.3`. No state cleanup required.

### Compatibility
- No importable API symbols added or removed (snapshot-verified: 4634 symbols
  unchanged). The new CLI flag and response header are additive surfaces;
  existing invocations and clients are unaffected.

## [1.18.3] — 2026-08-07

This compatible patch reduces the token overhead the companion itself adds to
agent sessions and makes the session label robust to host-side control-byte
sanitization.

### Changed

- **The `lean` companion profile now advertises only core MCP tools.**
  Advertised tool schemas are re-sent to the model with every request, so
  under `TOKENPAK_COMPANION_PROFILE=lean` the MCP server's `tools/list`
  response includes only the recall, compression, and journal tools
  (`load_pak`, `prune_context`, `journal_read`, `journal_write`,
  `vault_search`, `vault_retrieve`). Accounting and diagnostic tools
  (`estimate_tokens`, `check_budget`, `session_info`) and the deprecated
  `load_capsule` alias remain fully callable — dispatch is not filtered —
  but their schemas no longer ride every request; hooks cover cost
  estimation and budget enforcement out-of-band in all profiles. The
  `balanced` (default) and `verbose` profiles are unchanged. Two verbose
  tool descriptions were also shortened.

- **Companion guidance no longer directs agents to spend model turns on
  accounting.** Cost estimation and budget enforcement happen automatically in
  the pre-send hook, and session summaries in the stop hook, so the generated
  Codex `AGENTS.md` section, the Claude launcher system-prompt fragment, and
  the `estimate_tokens` / `check_budget` MCP tool descriptions now say to
  reserve explicit tool calls for genuine decisions instead of recommending
  them before reads and multi-step tasks. Each avoided call saves a full
  model round-trip that would re-send the whole conversation. The Codex
  `AGENTS.md` managed section also shrinks to roughly a third of its former
  size while keeping the complete tool inventory and behavioral rules.
- **`estimate_tokens` MCP results are compacted.** The tool now returns
  `tokens`, `chars`, and a short estimator disclosure instead of echoing the
  full HTTP payload, because tool results persist in the conversation and are
  re-billed as input on every subsequent turn. The heuristic-fallback
  disclosure remains (as `chars/4-approx` plus a brief install hint), and the
  `/tpk/v1/tokens/estimate` HTTP response is unchanged.
- **Release-workflow and leak-gate hardening.** The delta leak gate consults
  the canonical pattern-register set, the private-path scan exempts only the
  exact documented vault-index default segment, and the release workflow
  quotes its step-output sink and guards its checksum globs.

### Fixed

- **The companion session label is plain text.** The styled label embedded
  terminal escape bytes in a value rendered by the host CLI; a host update
  began sanitizing control bytes in that surface, displaying the sequences as
  literal text. A session name is data rendered by another program — styling
  now stays on the companion's own terminal streams.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.18.3"
```

No data migration is required.

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.18.2"
```

### Compatibility

- No breaking change. The Python public-symbol set gains one additive
  companion helper (`active_tools`); no symbol is removed or changed. HTTP
  contracts, TIP wire formats, and storage schemas are unchanged.
- Configurations not opting into the `lean` companion profile see no
  behavioral change.

## [1.18.2] — 2026-08-05

This compatible patch restores configured custom-provider routing, corrects
compression-configuration claims, adds conservative changed-surface CI, and
hardens local persistence and telemetry shutdown behavior.

### Fixed

- **Configured custom providers load and route through their selected upstream.**
  TokenPak reads the canonical configuration source, routes by normalized
  scheme, hostname, and effective port, keeps distinct ports independent,
  avoids duplicated `/v1` path segments, and preserves fixed endpoint query
  fields without allowing request overrides. Unsafe userinfo, fragments, and
  credential query parameters are rejected. A configured `api_key_env` is
  resolved only for the outbound request and injected using the selected wire
  format when the client supplied no upstream credential; client credentials
  are never overwritten or logged. Configured-versus-registered counts remain
  visible in startup and doctor output.
- **Compression flags now describe the behavior that ships.**
  `TOKENPAK_COMPACT`, `compression.enabled`, and the compact threshold remain
  accepted compatibility settings, but the built-in default HTTP proxy does not
  call the legacy body-compaction helper. CLI and documentation surfaces no
  longer claim that toggling those settings changes default-HTTP request bytes.
- **Companion pre-send persistence no longer waits on SQLite writes.** Journal
  and cost updates are queued as one atomic, replayable local intent and drained
  outside the prompt path. Budget checks reconcile pending intents with the
  committed database, and interrupted or lock-deferred drains replay without
  duplicating journal entries or regressing the latest estimate.
- **Monitor and telemetry SQLite lifecycle handling is deterministic.** Schema
  setup is transactional and tolerant only of already-applied additive changes;
  legacy cost rows are preserved while missing columns are added in place;
  transient writer locks are retried, queued rows retain their target database,
  shutdown drains are bounded, and failed rows are counted instead of silently
  reported as persisted.

### Changed

- **CI now classifies changed surfaces conservatively.** An always-running trust
  baseline, risk-selected jobs, and an always-evaluated result check fail closed
  for unknown, shared-core, packaging, workflow, large, or multi-surface changes.
  Every third-party action reference across the repository workflows is pinned
  to a full peeled commit SHA, and the pin checker now rejects mutable tags and
  branches. Direct GitHub release downloads must declare and verify a literal
  SHA-256 before extraction or installation. The release rehearsal also
  declares the preflight dependency for jobs that consume its tag output.
  Existing required staging checks remain in force while parity is established.
- `tokenpak doctor --json` adds a `custom_providers` diagnostic with additive
  `configured`, `registered`, and `error` fields.

### Added

*Addendum recorded 2026-08-07: the following shipped in 1.18.2 but was
omitted from its changelog at cut time.*

- **`tokenpak pak create` writes the canonical Pak schema (`schema_version: 2`).**
  Created Pak files carry the canonical contract fields (`pak_type`, `source`, `status`,
  `authority`, `confidence`, `retention`, `privacy`, `relationships`) plus the existing
  file-form fields (embedded anchor content, `objective`, `continuation_notes`, checksum).
  The subtype is the canonical `recall` — previously `create` stamped the deprecated
  `context` alias, which readers already resolve to `recall`. Field renames within the file
  form: per-anchor `sha256` → `source_hash` (with new `anchor_id` / `snippet_available`),
  top-level `ttl` → `ttl_hint`, and `scope.source_root` → top-level `source_root` (`scope`
  is the canonical `user`/`project`/`topic` record). The checksum construction is
  unchanged (sha256 over the sorted-key JSON body, excluding `checksum`/`pak_id`);
  checksum *values* differ from what v1 would have produced because the body changed.
- **`tokenpak pak migrate <pak-file> [-o OUT]`** — upgrades a legacy (`schema_version: 1`)
  Pak file to the canonical schema in place (or to `-o`). The declared checksum is verified
  before migration, the `pak_id` is preserved, anchor content is unchanged, and the checksum
  is recomputed over the migrated body. Files already in canonical form are left untouched.
- Legacy `schema_version: 1` Pak files remain fully readable: `pak inspect`, `pak import`
  (checksum verification included), and `pak export` all keep working on them unchanged;
  `inspect` and `import` print a hint pointing at `pak migrate`.

### Upgrade

```bash
python -m pip install --upgrade "tokenpak==1.18.2"
```

### Rollback

```bash
python -m pip install --upgrade "tokenpak==1.18.1"
```

### Compatibility

- No breaking change or operator-run data migration is required.
- Python public symbols, TIP wire formats, and public storage schemas are
  unchanged. Private local Companion, monitor, and telemetry databases receive
  additive, idempotent plumbing upgrades automatically. The doctor JSON
  addition is backward-compatible.

### Known limitations

- Default-HTTP body compaction remains unwired. Integrations that explicitly
  call the legacy compact helper can still use its compatibility settings.
- Risk-selected CI is additive in this release; it does not replace the existing
  required staging contexts until separate parity evidence supports migration.

## [1.18.1] — 2026-08-03

This hotfix restores the documented Codex approval path when the Spend Guard
holds a request before provider send.

### Fixed

- **Codex Spend Guard approvals now resolve safely.** TokenPak recognizes Codex
  `session-id` and `thread-id` headers, reads strict yes/no intent and leading
  `[TIP: allow=once]` directives from OpenAI Responses input, and keeps pending
  requests and anti-loop state isolated per session. Requests without a stable
  identity remain blocked without creating a global approval row.

## [1.18.0] — 2026-08-03

First release under the consolidated release model: the public repository,
website, and documentation now update at minor and major releases only, and
each release summarizes every change since the previous public version.

### Added

- **Recipe library.** An OSS recipe collection ships under `recipes/` with its
  runtime support, giving common optimization setups ready-made starting points.
- **Public optimization contracts.** The `tokenpak.core.contracts` surface
  grows a full set of optimization, cache, compression, fidelity, and Pak data
  contracts, with the TIP surface aligned to them.
- **Vector-database companion package** (`packages/tokenpak-vectordb`) plus
  telemetry and SDK surface extensions.
- **Pak wire markers.** Compression output and the tool surface are branded with
  `[PAK …]` wire markers (legacy markers remain readable), and the token
  estimator is disclosed in companion output.
- **`pak create` emits the canonical Pak schema, and `pak migrate` upgrades
  legacy payloads** to it.
- **Vault-injection master switch**, default OFF: enabling context injection is
  an explicit decision (`TOKENPAK_VAULT_INJECTION`), never a surprise.

### Changed

- The quickstart takes a protocol-first shape, and configuration surfaces align
  with the shipped documentation state.

### Removed

- **`tokenpak.proxy.server_async`** leaves the declared public surface: the
  async server was experimental and the package no longer implies it is ready.
  The supported server path is unchanged.

## [1.17.1] — 2026-08-03

This patch release fixes proxy, configuration, and launcher paths and makes the
TIP v1 schemas citable at stable canonical URLs. It also drains a historical
changeset-note backlog: 27 notes describing changes that shipped in v1.7.1
through v1.17.0 are retired in this release with no code effect.

### Fixed

- **Spend Guard rides out state-lock contention and reports an honest error.**
  Concurrent sessions hitting the spend-guard state lock no longer surface a
  spurious failure; contention is retried within bounds and an honest error is
  returned when the budget check genuinely cannot run.
- **Home-toggle resolution respects runtime repoints again**, restoring the
  documented resolution order for toggled home directories, with the previously
  lost test coverage reinstated.
- **The launcher's fallback prompt hook runs isolated from the working
  directory.** When only the Python pre-send hook is installed, its spawn now
  matches the MCP server spawn and cannot be shadowed by a sibling `tokenpak/`
  directory in the user's current directory.

### Changed

- **TIP v1 schemas now carry canonical, citable `$id` URLs** under
  `https://docs.tokenpak.ai/schemas/tip/`, replacing bare filename identifiers,
  with a conformance test pinning every schema to its canonical identity.

### Documentation

- **OpenAI-compatible base URL examples include the required `/v1` suffix.**

## [1.17.0] — 2026-07-31

This minor release adds opt-in update notifications and an explicit lean
companion-output mode. Standard host output remains the default. It also fixes
several first-run, configuration, uninstall, proxy, and container-guidance
paths found by exercising behavior at its user-visible boundary.

### Added

- **Update notifications are available by explicit consent.** Interactive users
  can opt in to a bodyless package-index metadata check, cached for 24 hours, and
  choose Update or Skip when a newer release is available. Declining or pressing
  Enter sends no request. Automatic prompts stay suppressed for machine-readable,
  CI, non-interactive, server, browser-launching, and long-running commands, and
  no-network controls remain available. Explicit `tokenpak update --check` checks
  once without enabling future automatic checks.
- **Lean companion output is an explicit opt-in.** Set
  `TOKENPAK_COMPANION_STYLE=lean` to add the shared dense-technical-output
  directive to Claude and Codex companion launches. Unset and unknown values use
  `standard`, preserving each host's native output style. Install, reinstall,
  style switching, and uninstall keep the managed section bounded.

### Fixed

- Vault matches now reach byte-preserved provider requests. Injection text is
  carried through the pipeline and inserted into the existing system array
  without reserializing the rest of the request body; the public three-value
  injection API is unchanged.
- `tokenpak start --port PORT` now honors the declared flag, with precedence
  `--port` → `TOKENPAK_PORT` → `8766`.
- `tokenpak integrate` no longer treats end-of-input as consent, and documented
  non-interactive controls suppress the prompt instead of writing client config.
- The uninstall chooser now accurately distinguishes reversible un-routing from
  stored-state removal, names the retained session journal, budget history, and
  Paks, and cancels on unknown input rather than selecting the more destructive
  mode.
- `TOKENPAK_HOME` now contains setup writes and PID cleanup within the configured
  home, including symlink-safe target checks. Corrupt config is reported as a
  distinct state, and preview error JSON uses the documented null-valued shape.
- `tokenpak preview` now refuses a bare filesystem path instead of measuring the
  path string, reports missing files without a traceback, and rejects malformed
  JSON passed with `--file`. `tokenpak config validate` returns a failure status
  when the requested config cannot be read or validated.
- Companion session labels now select a form that fits the terminal width instead
  of wrapping the host header. Their colors come from one palette shared by the
  launcher and session-start hook.

### Documentation

- Installation guidance now uses `uv tool` or `pipx` for isolated CLI installs,
  `uv pip` inside a uv-created environment, and safe PEP 668 guidance instead of
  suggesting a system-package override.
- Docker and Compose examples now agree on the mounted custom-config path and its
  matching `TOKENPAK_CONFIG` value, including short and long option forms.

### Compatibility

- No breaking change or deprecation is intended. Standard companion output is
  preserved unless lean mode is explicitly selected.
- The public API snapshot reports one additive name,
  `tokenpak.companion.launcher.Color`, and no removals. **Keep:** the additive
  launcher re-export remains available in v1.17.0; existing public names and
  signatures are unchanged.

## [1.16.0] — 2026-07-26

> Two **BREAKING** changes — the `crewai` extra is removed and the license tier ladder drops its
> two top rungs — alongside a large pass over what the CLI reports. Surfaces that printed
> constructed numbers now print a measurement or say none was taken.
>
> **On the version number.** Eleven public symbols are removed, which by strict SemVer calls for a
> major. This is shipped as a minor on an explicit project ruling, and is recorded here rather
> than left for you to discover: if you depend on `tokenpak` with `>=1.15,<2.0` or without a pin,
> read the upgrade notes before taking this one.
>
> Measured against 1.15.0 as published, by the project's own snapshot gate
> (`scripts/release_gate/api_snapshot_diff.py`), the removals are:
>
> ```
> tokenpak.licensing.TIER_TEAM
> tokenpak.licensing.TIER_ENTERPRISE
> tokenpak.cli.commands.license_cmd.DEFAULT_UPGRADE_URL
> tokenpak.cli.commands.status.DEFAULT_UPGRADE_URL
> tokenpak.cli.commands.preview.cmd_preview          # module removed
> tokenpak.cli.commands.preview.register_preview     # module removed
> tokenpak.companion.codex.launcher.FallbackDecision
> tokenpak.companion.codex.launcher.PreflightEvaluation
> tokenpak.companion.codex.launcher.PreflightEvidence
> tokenpak.companion.codex.launcher.PreflightStatus
> tokenpak.companion.codex.launcher.TemporarySessionChoice
> ```
>
> Only the first two are discussed below as breaking; the rest are internal
> surfaces the snapshot gate counts as public, and they are listed so the number
> can be checked rather than taken on trust. `tokenpak preview` itself is
> unaffected — the command works and is on the supported surface; what moved is
> the module that registered it.

### Changed

- **BREAKING — the tier ladder is now `free < pro`.** The two tiers above Pro are
  retired and Pro introduces every feature they used to: `tokenpak_server`,
  `seat_management`, `team_analytics`, `audit_log` and `sla` all resolve to
  `pro`. This supersedes the ladder described under 1.15.0 below.

  No license above Pro could be issued, so every feature gated above Pro was
  unreachable by anyone holding a real license — including `tokenpak_server`,
  which gates the daemon that the paid tier is defined by. A valid Pro licensee
  could not run it.

  `required_tier_for` returns `"pro"` for all of the above. The two retired
  members are gone from the `LicenseTier` enum, so code that names one, or that
  assumes four rungs, no longer imports; the ladder is available from
  `LicenseTier.ladder()` and the tier names from
  `tokenpak.licensing.known_tiers()` rather than being hardcoded.

- The per-key rate-limit table in the (unshipped) intelligence server collapses
  to `free: 20/min`, `pro: 100/min`.

- **TokenPak advertises only the surface it has verified.** The parser exposed 90
  commands; the registry documented 56, and nothing reconciled the two — so 34
  verbs were reachable but undocumented, and some documented verbs had never been
  run end to end. An explicit beta allowlist
  (`tokenpak/core/registry/beta_surface.json`) now names the supported set and
  requires a written reason for every exclusion, paired against the live parser by
  a test so the surface cannot grow or shrink silently.

  **Excluded is not removed.** Every excluded verb still parses and still runs.
  What it loses is a place in *default* discovery: `tokenpak help --all` lists it
  under its own heading with the reason attached, so a reader can tell "this is
  ready" from "this is reachable". Two verbs were being advertised while broken —
  `watch`, listed as a "live terminal savings dashboard" while its own help says
  it is not implemented, and `last`, a stub — and both now say so.

  `tokenpak --help` is default discovery too, and it was a separate
  hand-maintained list that no test paired against the allowlist. It went on
  advertising five excluded verbs, `last` among them, described as "Show details
  of last compressed request" while the command printed a first-run welcome
  banner. It now lists only supported commands, and a test holds it there.
  `fingerprint`, `optimize`, `prune` and `template` work and are still reachable;
  they lost the listing, not the implementation.

- **`tokenpak status` leads with runtime, routing, and context operation; savings
  follow.** Before "how much did this save me" comes "is it running, is my client
  actually routed through it, and is it operating on my context". The routing line
  is new: a running proxy with nothing pointed at it produces no savings and no
  data, and that state was previously indistinguishable from "working, but idle".

- **One lifecycle observer across `setup`, `start`, `stop`, `restart`, `logs`,
  `doctor` and the menu.** Each of these previously decided for itself what
  "running" meant, and they did not agree — after a successful `tokenpak setup`,
  `tokenpak stop` answered "No proxy PID file found. Is the proxy running?" about
  a proxy it had just started. `start` now verifies the child before recording
  its PID and returns documented exit codes; `stop` distinguishes no PID on
  record, a stale PID it cleared, and a process it signalled; a proxy started by
  something else is reported as a warning rather than a green "running", because
  `stop` and `restart` will not act on it.

- **`config.yaml` is canonical; `config.json` is read-compatibility only**, and
  `doctor` resolves through the shared resolver — so completing setup no longer
  leaves it reporting "no config" and sending you back to the wizard. An
  unreadable config is now distinguished from an absent one.

- **`setup` is scriptable** (`--profile`, `--port`, `--yes`) and honours
  `TOKENPAK_PORT`. EOF is no longer consent: piping `/dev/null` previously
  selected a profile, wrote config, and spawned a daemon with nothing answered.

- **Public output describes two editions, TokenPak and TokenPak Pro.** The
  internal entitlement taxonomy still decides what a license unlocks, but tiers
  above Pro are no longer presented as plans, `plan` no longer prints a price
  column against rows with no purchase path, and `features` speaks in editions.

- **Package maturity drops from Production/Stable to Alpha.** It claimed
  Production/Stable while `preview` printed simulated numbers and `setup`
  reported success for a proxy that had not started.

- **TIP expands to "TokenPak Integrity Protocol", not "Integration Protocol."**
  The prior expansion invited a transport reading that the specification and the
  product constitution both explicitly deny. The acronym, the wire contract, the
  schemas and the version are unchanged — TIP-1.0 remains TIP-1.0. Prose only.

- **`describe_tier()` returns edition names, not tier names.** It now answers
  "TokenPak" / "TokenPak Pro" where it previously answered "Free" / "Pro",
  because every caller was rendering it to a user. The tier name is still
  available from `internal_tier_label()` for diagnostic surfaces that genuinely
  need it. The signature is unchanged; only the strings differ.

### Added

- `tokenpak.licensing.known_tiers()` — tier names in ascending capability
  order, so callers rendering a tier list do not hardcode one.

### Fixed

- **`preview` reported numbers nothing had measured.** It computed
  `output = len(text.split()) * 0.65` and printed four fixed block names
  unrelated to the input; JSON input with no whitespace reported **-900% savings
  with negative block counts**. It now runs the real compression pipeline and
  enforces a result contract — non-negative counts, `saved == input - output`,
  ratio in [0,1], measured duration, pipeline-assigned block identities, and
  `applied=false` when compression would expand the input. Provenance is
  mandatory: input digest, byte length, source, tokenizer id, stages run,
  version.

  `preview` also accepts conversation input (message array, provider request
  body, or JSONL), because savings come from redundancy across turns. A
  single-turn preview reports 0% and says why, rather than implying the product
  does not work.

- **`stats` displayed a 1% measured saving as "99.4% token reduction."** It
  reported `(1 - ratio) * 100` while the proxy records `ratio` as `saved/input` —
  already a savings fraction. It also reported a hardcoded proxy port rather than
  this install's.

- **Bare `tokenpak` printed a hardcoded "5.6% compression"** regardless of the
  data, and attributed 95% of all savings to whichever model sorted first. Both
  are gone: compression is reported from the measurement or not at all, and the
  model line reports usage, which is what it can observe.

- **A session with zero requests reported "$0.00 saved."** Nothing was measured,
  so there is nothing to report; it now says that. Removed the ~5%/~30%/~40%
  savings claims from the profile menu — savings are reported after measurement,
  not promised at the moment of choice.

- **Auto-start had been inert.** `setup` spawned `runtime/proxy.py`, a four-line
  re-export with no `__main__` block, so the child exited 0 without serving —
  and `setup` printed a checkmark on both branches because it probed the port
  rather than the child, wrote the PID before any check, and never called
  `poll()`. It now requires a live PID plus a healthy endpoint before claiming
  success, and captures startup output for diagnosis. `/health` reports `pid` so
  ownership can be verified rather than inferred from "something answered".

- **No new install used the canonical home.** The first-run marker was bound at
  import time to `~/.tokenpak/.seen_intro`, so any verb — including `version` —
  created the legacy directory before anything else ran, pinning resolution to it
  for the life of the install. Path semantics are now split: reads resolve
  compatibility-first, writes never target the legacy directory, and
  `resolve_existing()` searches both.

- **Importing the proxy config created a directory as a side effect.**
  `proxy/config.MONITOR_DB` resolved at import in write mode, so importing the
  module created `~/.tpk` — which, on a machine configured in the legacy home,
  flipped config resolution to a directory containing no config. Resolution now
  happens on first use, here and in the compression dictionary, instruction
  table, fingerprint cache, event log, debug log, goals, and vault config.

- **The profile you chose was never loaded.** `core/config_loader.CONFIG_PATH`
  was a module-level constant bound to `~/.tokenpak/config.yaml` while `setup`
  writes `~/.tpk/config.yaml`, so the loader read a file that did not exist and
  returned an empty config — and `TOKENPAK_HOME` had no effect on the proxy at
  all.

- **The home directory's 0700 guarantee did not hold.** The first-run marker
  created it at the process umask (0775) and the previous implementation
  deliberately never re-chmoded. `ensure_home()` now targets the write home and
  repairs group/world bits; user config is written 0600 and the license file is
  written owner-only.

- **Reading telemetry no longer creates state or reads another install's.**
  `status` reported companion savings from a hardcoded legacy path, so an install
  using `TOKENPAK_HOME` or the canonical home showed `$0.00` prompt-side no
  matter what the companion had saved. It now resolves across homes and returns
  "unavailable" rather than zero when no journal exists anywhere.

- **`tokenpak upgrade` opened a URL that returns HTTP 404.** It was in top-level
  help, beginner help, the command registry, and a footer printed on *every*
  `tokenpak status` run — so the most-displayed call to action in the product was
  a dead link. The verb is now a hidden compatibility shim that opens nothing and
  reports that public Pro enrollment is unavailable; there is no default URL, and
  `--print-url` exits non-zero rather than printing a fabricated destination.

- **Every verb the parser accepts is now runnable.** `cli/commands/preview.py`
  imported `Compressor` from `compression.core`, which does not exist, so it
  would have raised `ImportError`; it is deleted rather than wired. `packaging`
  was imported unguarded at two undeclared callsites, which crashed `update` with
  a bare traceback and silently degraded `doctor`'s update check.

- **Companion wrappers answered the wrong question.** `tokenpak claude --help`
  printed Claude Code's help, not TokenPak's; `tokenpak codex --help` did the
  same and provisioned 23 files for a client that may not be installed.
  Launching with the client absent provisioned 21 files and failed with exit
  120 — a code TokenPak never chose and documented nowhere. A preflight now
  names the missing prerequisite and exits 4, and `cli/exit_codes.py` defines
  every code TokenPak assigns.

- **`doctor` emitted 27 raw escape sequences into every piped run**, including
  the paste-your-output bug-report flow. Its colour output now routes through the
  shared formatter, which honours `NO_COLOR`, `TOKENPAK_NO_COLOR`, and `isatty`.
  Two remediation hints that could not work are corrected: `doctor` pointed at
  `setup` for routing (setup routes no client) and at a vault subcommand that
  does not exist.

### Removed

- **BREAKING — the `crewai` optional extra.** `pip install tokenpak[crewai]` no longer installs
  crewai.

  It still *succeeds*, which is the part worth knowing. pip treats an extra a package does not
  declare as a warning, not an error: the command exits 0 and installs TokenPak without crewai.
  So the failure does not appear at install time where you would see it — it appears later as an
  `ImportError` from your own code. If you rely on that extra to pull crewai in, install it
  yourself.

  It was the only path by which `chromadb` entered the dependency graph, and every published
  chromadb 1.x is covered by CVE-2026-45829 with no fixed release available — crewai pins
  `chromadb~=1.1.0`, so there was no version to move to and the constraint was not ours to relax.
  Carrying an unfixable critical advisory for an integration that is not a focus was the wrong
  trade, so the extra is gone rather than documented around.

  **No capability is lost.** The CrewAI adapter under `tokenpak/sdk/crewai/` never imported crewai —
  it is a set of context and handoff wrappers — and it continues to work unchanged. If you use it,
  install crewai yourself alongside TokenPak:

  ```
  pip install tokenpak crewai
  ```

  **Read this before following that line.** Installing crewai yourself brings `chromadb~=1.1.0` and
  therefore CVE-2026-45829, exactly as the extra did. The advisory left TokenPak's dependency graph;
  it did not stop existing for anyone who takes this path. See `SECURITY.md` for what that does and
  does not mean. We would rather say this plainly than let the removal read as a fix it is not.

  This also removes the `json-repair` advisory (GHSA-xf7x-x43h-rpqh), which reached the project only
  through the same path, and drops the resolved dependency set from 256 packages to 196 — including
  `uvicorn`'s optional speedups (`httptools`, `uvloop`, `watchfiles`), which chromadb was the sole
  requester of. Nothing imports them and installs from PyPI never had them.

  **On the absence of a deprecation window.** This project normally requires notice before removing a
  published surface. Removal here was directed by the project owner on the record, on the grounds
  that the integration is not a focus and carrying an unfixable critical advisory for it is not a
  trade worth making. That ruling is what authorises the compressed timeline; it is recorded here
  rather than left implicit.

### Upgrade notes

`pip install --upgrade tokenpak`. No data migration is required and no stored
state is rewritten on upgrade.

**Breaking changes.** Two, both listed above:

1. `LicenseTier.TEAM` and `LicenseTier.ENTERPRISE` no longer exist. Code that
   names either, or that assumes the ladder has four rungs, will not import. Read
   the ladder from `LicenseTier.ladder()` and the names from
   `tokenpak.licensing.known_tiers()` instead of hardcoding them. No entitlement
   is lost: every feature those tiers introduced now resolves to `pro`.
2. `pip install tokenpak[crewai]` no longer resolves. The CrewAI adapter under
   `tokenpak/sdk/crewai/` is unaffected and continues to work — it never imported
   crewai. If you use it, install crewai yourself, and read the security note
   above and in `SECURITY.md` before you do.

**Migration — where TokenPak keeps its files.** This release repairs path
resolution that was binding at import time, and the practical effect is that a
*new* install now uses the canonical home (`~/.tpk`) where previously any command
— including `tokenpak version` — created the legacy `~/.tokenpak` first and
pinned resolution to it.

Existing installations are not moved and do not need to act. Reads resolve
compatibility-first and search both locations, so an install that already lives
in `~/.tokenpak` keeps working, keeps its journals readable, and keeps its
configuration. Writes go to the canonical home. If you want a single location,
`tokenpak home migrate` moves it explicitly. Directory permissions are repaired
in place on first use: the home becomes `0700` and configuration `0600`, which
the previous implementation created at the process umask and then deliberately
never corrected.

**Behaviour you may notice, and should.** Several surfaces that printed numbers
now print less. `preview`, `stats`, `status`, `diff` and bare `tokenpak` report a
measurement or state that none was taken; they no longer fall back to a
constructed figure. A session with no requests reports that nothing was measured
rather than `$0.00 saved`. `start`, `stop` and `setup` return documented exit
codes where they previously returned `None` on every path, so a script doing
`tokenpak start && tokenpak status` will now see a failed boot instead of
succeeding through it. If you have automation that greps for the old strings or
relies on exit code 0 from a failed start, it needs a look.

`tokenpak upgrade` no longer opens a URL. Public Pro enrollment is not open, and
the address it used returns HTTP 404; the verb remains as a shim that says so.

**Rollback:** `pip install tokenpak==1.15.0`. Configuration and stored telemetry
written by 1.16.0 remain readable by 1.15.0 — the format is unchanged and only
resolution order and permissions differ. An install that 1.16.0 moved to the
canonical home is still found by 1.15.0's own compatibility search; if you would
rather be explicit, set `TOKENPAK_HOME`.

**Known issues.** Package maturity is declared Alpha in this release, down from
Production/Stable. That is a correction, not a regression: the previous claim was
made while `preview` printed simulated numbers and `setup` reported success for a
proxy that had not started. Both are fixed here; the classifier moves back up when
a candidate passes the beta gates end to end.

**Deprecations.** `config.json` is read-compatibility only — `config.yaml` is
canonical and is what `setup` writes. The legacy home `~/.tokenpak` remains
readable and is not scheduled for removal in this release.

## [1.15.0] — 2026-07-24

> Minor release: a canonical, importable map from paid features to the license
> tier that introduces them, replacing per-consumer assumptions about which tier
> a feature belongs to.

### Added

- **Canonical license tier and feature map** (`tokenpak.agent.license`). Exposes
  `LicenseTier`, `TIER_FEATURES`, and `required_tier_for(feature)`. Tiers form an
  ordered ladder — `free < pro < team < enterprise` — and each feature is
  introduced by exactly one tier, so `required_tier_for` returns the *lowest*
  tier that grants it.

  Before this, a consumer with no way to look a feature up had to assume one.
  The map makes the answer explicit and checkable: `tokenpak_server`,
  `seat_management`, and `team_analytics` resolve to `team`; the nine Pro
  features — including `multipak_capture` — resolve to `pro`; `audit_log` and
  `sla` resolve to `enterprise`.

### Fixed

- **Enterprise tier features are no longer unassigned.** The map initially
  shipped with an empty enterprise list, leaving `audit_log` and `sla` — both in
  active use — with no tier anywhere. That is worse than an absent feature:
  `required_tier_for` returns `None` for both "no such feature" and "feature
  exists but is unassigned", so a caller cannot tell a typo from a gap. Both are
  now assigned, and a regression test rejects an empty feature list on any paid
  tier.

### Upgrade notes

Purely additive; no migration required. Nothing in an existing installation
changes behaviour, and no previously granted entitlement is altered — the map
records tier membership, it does not itself gate anything. Consumers that
hardcoded a tier for these feature names should switch to `required_tier_for`.

**Rollback:** `pip install tokenpak==1.14.0`. The added module is standalone, so
downgrading only removes it.

**Known issues:** none specific to this release.

**Breaking changes / deprecations:** none.

## [1.14.0] — 2026-07-21

> Minor release: verified Codex contention recovery with typed diagnostics,
> fail-closed eligibility, truthful temporary-lineage receipts, and a restored
> health compatibility contract.

### Added

- **Verified-contention recovery for `tokenpak codex`.** When another Codex
  process is confirmed to hold the shared local history, an interactive launch
  can start a temporary session with a new history lineage. The prompt defaults
  to refusal and is never offered to CI, non-interactive launches, incomplete
  diagnostics, permission/storage errors, corruption, or unknown failures.
- **Typed preflight evidence and policy decisions.** Launcher diagnostics now
  distinguish clear, live-holder, stopped-holder, last-verified-live timeout,
  incomplete inspection, permission/storage failure, cancellation, corruption,
  and unknown failure outcomes. The five additive launcher types are retained
  as public beta API symbols and captured by the generated API snapshot.
- **Temporary-lineage accounting evidence.** Codex accounting receipts can
  additively report the original preflight result, fallback eligibility and
  outcome, selected session class, continuity mode, prior-history attachment,
  and the bridge policy version under `tokenpak_setup`. Existing receipt fields
  and meanings are unchanged.
- **Provider-neutral first-receipt path.** `tokenpak codex` can route an
  already-authenticated Codex OAuth session through a healthy local proxy while
  preserving the client's selected/default model. API keys and explicit model
  overrides remain optional client-specific alternatives.

### Fixed

- **Contention no longer exposes a technical recovery command as the ordinary
  UX.** Interactive users receive a consequence-oriented choice after verified
  contention while the original safe refusal remains the default.
- **Fallback failures preserve the original diagnosis.** Selection or
  provisioning failure records both outcomes and exits through the original
  refusal rather than silently choosing another session location.
- **Queued monitor writes honor their target database.** The process-global
  telemetry writer now switches its guarded SQLite connection when queued work
  targets another monitor database, preventing cross-instance, recovery-tool,
  and test traffic from being committed to the previous database.
- **Responses routing distinguishes OAuth from API keys.** OAuth
  `/v1/responses` traffic is rewritten to the ChatGPT Codex backend, while
  `Bearer sk-...` Responses traffic remains on the OpenAI API endpoint. Native
  zstd request entities are decoded before safe processing, and protected
  system/developer policy is never capsulized.
- **`/health` compatibility is explicit.** The canonical endpoint returns one
  documented, uncached basic schema on every request; `?deep=true` adds bounded
  diagnostics. The deprecated route-mixin payload and one-second cache remain
  available for one compatibility window instead of changing silently.
- **Health performance checks distinguish startup from steady state.** Cold
  listener admission and first-health observations are recorded separately
  from the blocking warmed 100-requests-per-second check, preventing startup
  backlog from being mislabeled as sustained endpoint latency. The warmed gate
  retains full latency vectors, host telemetry, and fail-closed provenance.
- **Strict typing and generated-surface provenance are enforced.** Runtime,
  CLI, proxy, telemetry, vault, and SDK boundaries now pass the strict type
  baseline, while public API snapshots are generated from and correlated to
  the declared source checkout.

### Compatibility

- **Breaking changes:** none. Existing launch defaults, environment overrides,
  non-interactive behavior, shared-history refusal semantics, and the supported
  basic `/health` response remain valid.
- **Deprecations:** none.
- **Migration:** none. Existing TokenPak and Codex configuration files require
  no changes.
- **Version note:** v1.13.1 was never released; v1.14.0 is the next published
  candidate after v1.13.0.

### Known limitation

The temporary session does not attach the prior shared Codex history and is not
the future broker-managed parallel-continuity architecture. Normal later
launches return to the governed shared lineage.

### Upgrade

```bash
pip install --upgrade tokenpak==1.14.0
```

### Rollback

```bash
pip install tokenpak==1.13.0
```

No TokenPak-home cleanup is required. A temporary Codex history created by
v1.14.0 remains retention-managed and does not replace the shared lineage.

## [1.13.0] — 2026-07-20

> Minor release: deterministic memory configuration, Receipt v1 inspection,
> bounded managed-request admission, safer launch defaults, and a broad
> proxy/release-tooling reliability pass.

### Added
- **Deterministic memory optimization.** `tokenpak config optimize` can plan,
  apply, inspect, and roll back a process-local MemoryGuard configuration
  derived from physical and cgroup memory limits. Managed state uses canonical
  hashes, atomic writes, drift detection, and an exact preimage receipt;
  runtime environment overrides remain authoritative.
- **Receipt v1 proof objects and debug inspection.** Request accounting can
  emit structured proof receipts, and `tokenpak debug receipt` can inspect a
  recorded request without changing request behavior.
- **Managed-request admission.** Classified background traffic can use a
  bounded concurrency gate with deterministic queue-full and wait-timeout
  responses; unclassified traffic retains its existing pass-through behavior.
- **Per-client launcher permission defaults.** `tokenpak permissions launcher`
  can persist `inherit`, `approval-bypass`, `sandbox-bypass`, or `full-bypass`
  for TokenPak-launched Codex sessions, plus the supported Claude Code subset.
  Bypass modes require explicit confirmation, leave client config files
  untouched, warn on every affected launch, fail closed on invalid state, and
  retain `permissions set fleet` as a full-bypass compatibility alias.
- **Cross-platform process and service helpers.** CLI maintenance and launcher
  paths share a platform abstraction for process discovery, signaling, and
  service lifecycle behavior on Linux, macOS, and Windows.
- **Read-only dashboard layouts.** `tokenpak dashboard --layout ... --json`
  exposes home, dispatch, spend, debug, and multi-instance views without adding a
  mutating dashboard control plane.
- **Typed unsupported-stateful-surface helper.** Callers can build a stable
  `stateful_api_unsupported` remediation payload. The helper is additive and
  dormant: no route handler invokes it, and callers remain responsible for the
  route-appropriate HTTP status.

### Improved
- **Proxy lifecycle and memory return.** Idle client retirement, cleanup
  bounds, listener admission, vault-index memory return, and MemoryGuard
  ownership are coordinated so cleanup remains bounded and in-flight work is
  not retired prematurely.
- **Streaming fidelity for short event streams.** Short server-sent-event
  responses are forwarded incrementally while preserving byte-for-byte
  pass-through behavior.
- **Telemetry database canonicalization.** A dry-run-first migration helper
  identifies legacy database locations, fails closed on incompatible targets,
  and preserves source data rather than overwriting it.
- **Dispatch and licensing diagnostics.** Discovery, dry-run ledger, install
  truth, doctor, and fail-closed licensing paths have expanded regression
  coverage and more consistent CLI behavior.

### Fixed
- **Optimization savings use token units.** Receipt fields and legacy fixtures
  no longer present token counts as currency-shaped values.
- **Optional dependency declarations match imports.** Dashboard-serving extras
  now include Jinja2 and python-multipart, and optional compression/import
  guards report missing capabilities truthfully.
- **SDK dependency floors are coherent.** The TypeScript SDK keeps compatible
  Jest/ts-jest tooling and declares the tested axios runtime floor without an
  unrelated major toolchain upgrade.

### CI
- GitHub Actions use current checkout, setup-python, upload-artifact, and
  cross-workflow artifact-download releases with matching gate-inventory
  hashes.
- The public-API snapshot now captures the service-layer optimization,
  provider-usage, and routing symbols exposed by the regularized
  `tokenpak.services` package. This is additive; no public symbol is removed.
- The development lock now includes the import-contract checker and its graph
  engine, keeping local architecture validation reproducible.
- The release audit now composes the complete test, quick smoke, architecture,
  clean-wheel demo, passthrough-performance, byte-fidelity, documentation, and
  public-safety gates with fail-closed evidence handling.

### Docs
- Add the MemoryGuard optimizer guide and Receipt v1 reference.
- Refresh generated CLI reference and current-release limitation metadata.

### Upgrade

```bash
pip install --upgrade tokenpak==1.13.0
```

No additional steps are required.

### Rollback

If `tokenpak config optimize --apply` was used, restore its recorded preimage
before downgrading:

```bash
tokenpak config optimize --rollback
pip install tokenpak==1.12.0
```

Otherwise, no TokenPak-home cleanup is required; run only the `pip install`
command above.

## [1.12.0] — 2026-07-10

### Added
- **Codex receipt-only launch mode.** `--receipt-only` (requiring
  `--receipt-out` and `--run-id`, mutually exclusive with `--budget` and
  `--install-only`) lets a launch emit accounting receipts without installing
  the TokenPak mechanism, and launches without a request body now produce
  **no-body accounting receipts** so accounting stays truthful instead of
  silently dropping those events.
- **Canonical staging-to-public promotion tooling.**
  `scripts/promote-staging-to-public.sh` and
  `scripts/promotion-drift-report.sh` codify the promotion train between the
  staging and public repositories, with a path hold-list at
  `.github/public-promotion-hold.txt`.

### Fixed
- **The no-picker menu fallback is interactive.** On terminals without the
  arrow-key picker (Windows consoles without a `termios` backend, pipes, dumb
  terminals), `tokenpak` with no arguments now prompts for a numbered
  selection instead of printing an inoperable menu and returning to the shell.
- **Trigger and macro command actions no longer run through the host shell.**
  Config- and user-provided command strings are shlex-parsed into an argv
  vector and executed with `shell=False`; shell metacharacters are passed
  literally rather than interpreted, closing a quoting/injection hazard. An
  explicit `shell:` prefix remains available for trusted commands and emits a
  warning, bare TokenPak subcommands are resolved against the live CLI
  registry, and command failures and timeouts are handled structurally so
  trigger daemons and CLI callers never crash.

### Docs
- Add a value-proof guide for `tokenpak prove` and remove stale lifetime
  savings examples from current docs.

## [1.11.3] — 2026-07-08

> **Release note:** version **1.11.2 was tagged but never published to PyPI.**
> Its release run stopped fail-closed at the test gate on a concurrency safety
> check for the Codex skills installer — no build, GitHub Release, or PyPI
> artifact was produced and the last published release remained 1.11.1. 1.11.3
> carries the intended 1.11.2 changes (below), plus the installer fix.

### Fixed
- **Codex skills installer never exposes an empty skill directory under
  concurrent installs.** A replaced skill is now retired as a timestamped
  generation and reclaimed only once it is old enough that no reader can still
  be enumerating it, instead of being deleted the instant it is superseded.
  Because `os.replace` only rebinds a name, a reader (Codex scanning the skills
  directory) that opened the old directory just before the swap could otherwise
  observe it emptied mid-scan; retaining the prior generation until it ages out
  closes that window.

## [1.11.2] — 2026-07-08

> Patch release: tighten the runnable examples guidance, repair user recipe
> overlay loading, and keep release validation stable for the packaged branch.

### Fixed
- **Runnable examples path clarified.** README and examples documentation now
  explain that top-level example files are delivered through the public source
  tree rather than bundled inside the PyPI wheel, with clone/archive paths and a
  credential-free `examples/basic_compression.py` smoke path.
- **User recipe overlays load from the TokenPak home.** The compression recipe
  engine now loads optional user recipes from the resolved TokenPak home
  `recipes/` directory and allows those recipes to intentionally shadow bundled
  defaults.
- **Companion guide tool reference corrected.** The companion guide now matches
  the shipped MCP tool registry and documents vault search/retrieval as indexed
  vault block lookup rather than structured Pak recall.

### CI
- **Release validation branch checks stabilized.** Release workflow artifact
  labels now tolerate slash-containing branch names, and release rehearsal
  snapshot validation uses the same canonical install shape as the release
  workflow.

## [1.11.1] — 2026-07-06

> Patch release: ship the CLI command registry in built distributions so a clean
> wheel install renders the full command list.

### Fixed
- **Command registry ships in wheels.** `tokenpak/core/registry/commands.json` is now
  declared as package data, so a clean `pip install` renders the full command list
  (`tokenpak help` / `help --all`) instead of reporting `0 commands`. The
  distribution-contents gate now asserts the registry file in every built wheel and
  sdist, and the registry's tier labels and the `start` usage string were corrected to
  match the shipped open-source CLI verbs.

## [1.11.0] — 2026-07-06

> Minor release: the batch reviewed and merged under the 2026-07-06 non-author review gate —
> two new dashboard capabilities plus five correctness and packaging fixes.

### Added
- **Dashboard v2 JSON foundation.** `tokenpak dashboard --json` now emits a versioned
  `dashboard.v2.0` snapshot with measured/not-measured semantics and source labeling, backed by
  the new `tokenpak.platform` capability-detection package. Legacy TUI and fleet-wide views are
  adapted to the new contract.
- **Dashboard SSH tunnel launcher.** New `tokenpak dashboard connect` / `disconnect` subcommands
  establish and tear down an SSH-tunneled dashboard session (ControlMaster-based, with liveness
  and health probing); `--public` is repositioned as the advanced non-tunneled mode.

### Fixed
- **Wheel ships companion runtime files.** Companion shell hooks, codex skills, and the companion
  guide are now included in built distributions; on clean installs the codex hooks no longer fail
  with exit 127. The distribution-contents gate now asserts these files in every built wheel and
  sdist.
- **Context-window table corrected and consolidated.** Stale 200K entries for 1M-window models
  were corrected against provider-published metadata, current models were added, and the table now
  lives in the models registry as the single source (spend-guard thresholds key off real windows;
  unknown-model conservative fallback unchanged).
- **No fabricated model attribution.** Logging and forecast paths no longer default a missing
  model id to a real model name; unknown stays unknown and cost is never attributed to a
  fabricated id.
- **Shutdown telemetry record persisted.** Proxy shutdown now writes its summary record to the
  telemetry events file instead of silently dropping it on a missing method.
- **Response stop reason captured.** The proxy records `stop_reason` for non-streaming and
  streaming responses, so refusals returned as HTTP 200 are distinguishable from successful
  completions in monitoring data. Forwarded bytes remain untouched.

### CI
- `actions/checkout` bumped v4 → v7 across workflows (gate-inventory manifest refreshed).


## [1.10.4] — 2026-07-05

> **Release note:** version **1.10.3 was tagged but never published to PyPI.** Its release run
> stopped fail-closed at the test gate (a release-only `pytest-timeout` enforcement issue in the
> dev/full test shapes — no build, GitHub Release, or PyPI artifact was produced) and PyPI remained
> at 1.10.2. 1.10.4 carries the intended 1.10.3 changes (below), plus the release-test fix.

### Fixed
- **Release test-gate stability.** A health-check integration test that polls `/health` for up to
  ~30 seconds by design is given a per-test timeout above the global 30-second cap, so it is no
  longer killed under the enforced `pytest-timeout` in the dev/full test shapes. Release-mechanics
  only — no runtime behavior change.

## [1.10.3] — 2026-07-05

> Patch release: a curated set of concurrency, durability, and telemetry-truth fixes for the
> SQLite-backed stores and the proxy connection lifecycle. No new capabilities or CLI surface.

### Fixed
- **Concurrency and crash-durability across the SQLite-backed stores.** The companion
  journal/budget store, the dispatch effect ledger, the telemetry store, the spend-guard pending
  store, and the monitor write path now use atomic writes, single-owner database resolvers, and
  uniqueness keys that hold under concurrent access and across crash/restart. Dedupe keys prevent
  double-counting and cost accounting reflects actual spend.
- **Telemetry/monitor windowing and write-truth.** `get_stats` now windows on the parsed
  timestamp, so an N-hour window is a real N-hour window (previously a same-date row could be
  counted regardless of the hour). Monitor write failures surface as dropped-row diagnostics
  instead of being lost silently.
- **Proxy connection lifecycle and breaker accounting.** Session-client leases are released
  exactly once — a streaming-request construction failure no longer double-releases and
  prematurely closes a client another in-flight request still holds — and breaker/concurrency-gate
  accounting races are closed.
- **Queued telemetry flushed on shutdown.** Request rows still queued for the monitor's background
  writer are drained to disk on a clean shutdown instead of being dropped when the writer thread
  exits.
- **Runtime state scoped under `TOKENPAK_HOME`.** Monitor database resolution honors
  `TOKENPAK_HOME` so runtime state stays within the configured home directory.

## [1.10.2] — 2026-07-03

> **Release note:** version **1.10.1 was never released.** Its release pipeline runs stopped
> fail-closed at the public-API snapshot gate (no build, GitHub Release, or PyPI artifact was
> produced) and the `v1.10.1` tag was retired. 1.10.2 carries the intended 1.10.1 changes
> below, plus the corrected public-API snapshot.

### Fixed
- **Proxy upstream transport reliability.** Transient upstream failures (connection resets,
  server disconnects, retryable 5xx honoring `Retry-After`) are now retried with a bounded,
  policy-driven recovery before any bytes reach the client — and never after streaming output
  has started. Failed-request recovery metadata is persisted with credentials redacted.
- **Connection pool no longer hands retries a dead connection.** A pooled client that raises a
  transport error is evicted (identity-checked) so the retry gets a fresh connection; evicted,
  idle-reaped, and LRU-displaced clients are retired and closed after a grace period instead of
  being closed while requests are still in flight on them. New pool metrics `evicted_clients`
  and `retired_pending_close`; pool timeouts are env-tunable via `TOKENPAK_POOL_CONNECT_TIMEOUT`
  and `TOKENPAK_POOL_READ_TIMEOUT`.

### Deprecated
- `tokenpak.proxy.server.MAX_UPSTREAM_RETRIES` is retained as a compatibility alias so existing
  imports continue to work, but it is now non-authoritative and deprecated (planned for removal
  in a future minor release): retry behavior is governed by `UpstreamRetryPolicy`, and
  `TOKENPAK_UPSTREAM_RETRIES` remains the supported operator control. Operator-facing behavior
  is unchanged.

### Release integrity
- **Public-API snapshot regenerated in the canonical release environment.** The previous snapshot
  had been regenerated against a stale installed package instead of the source tree, which is what
  stopped the 1.10.1 release runs at the snapshot gate. The snapshot now records the bounded-retry
  public surface (`tokenpak.proxy.upstream_retry`, re-exported by `tokenpak.proxy.server` and
  `tokenpak.proxy.server_async`) and drops two symbol records that were never part of the released
  package, plus a host-specific import-error record.

## [1.10.0] — 2026-06-28

### Added
- **TokenPak Dispatch graduates from preview to a released feature.** The `tokenpak dispatch`
  command (intake/routing, Decision Inbox, run-ledger lifecycle, observability) now ships in the
  released `pip install tokenpak` package — the Dispatch engine, its registry/schema data, and the
  user guide are included in the wheel. Delivery/receipt remain an explicit post-alpha preview
  (no live station execution wired yet).

### Fixed
- Importing the package no longer requires FastAPI: `tokenpak savings` (and other core value
  commands) work on a base install without the optional serve/dashboard extra.
- The CLI proxy-version probe now derives the expected version from the package version and reads
  `/health`, instead of a hard-coded value.

### Packaging
- Release wheels now include `budget_config.yaml` and `term_cards.json`; a build-time assertion
  verifies the Dispatch registry/schema data ships.


### Added

- **cli:** `tokenpak upgrade` opens the public Pro upgrade page, supports
  `--print-url` for non-interactive use, and honors `TOKENPAK_UPGRADE_URL`.

### Changed

- **license/status:** Free-tier upgrade guidance now points to
  `https://tokenpak.ai/pro`.

## [1.9.3] — 2026-06-22

Security patch: path-safety hardening for `pak` install and a default-deny CORS
policy on the proxy's content routes. Additive; one behavior change noted below.

### Security
- **pak install:** added a path-traversal guard (archive entries are resolved and
  confirmed within the target directory), symlinked entries are skipped during
  extraction, and checksum-verified messaging is now honest about what was checked.
- **proxy CORS:** the `/tpk/v1/*` JSON routes no longer emit
  `Access-Control-Allow-Origin: *`. CORS is now **default-deny** with an
  exact-origin allowlist.

### Changed
- **proxy CORS (behavior change):** a browser app fetching `/tpk/v1/*` from a
  different origin must now set `TOKENPAK_PROXY_CORS_ORIGINS` (comma-separated
  exact origins). A matching request `Origin` is echoed back with `Vary: Origin`,
  never `*`. CLI / SDK / MCP clients are unaffected — CORS applies to browsers only.

## [1.9.1] — 2026-06-16

Patch release: privacy/security hardening, honest telemetry, license alignment,
and a dispatch reliability fix. Additive; no breaking changes.

### Security & privacy
- **spend-guard:** credential headers (authorization, api-key, cookie, …) are
  never persisted to disk in the spend-guard pending/replay path.

### Added — telemetry
- **telemetry:** honest platform-origin attribution + a coverage metric surfaced
  in `tokenpak doctor`; session/agent/cycle ids threaded into the monitor.db
  write path for accurate per-source accounting.

### Fixed — dispatch
- **dispatch:** delivered dispatch runs now persist a receipt (receipt builder
  wired into the fulfillment flow); dispatch registry/schema files ship in the wheel.

### Docs
- **license:** package READMEs + PYPI_READINESS were previously corrected from `MIT` to
  `Apache-2.0` to match the canonical Apache-2.0 LICENSE.

## [1.9.0] — 2026-06-14

Minor release: a guided **onboarding & lifecycle** pass on the CLI. Additive
to existing behavior; no breaking changes to current workflows.

### Added — onboarding & lifecycle

- **cli:** `tokenpak uninstall` with `--soft` (remove TokenPak config/state,
  leave integrations) and `--hard` (full removal of TokenPak-owned state).
- **cli (doctor):** `tokenpak doctor --lifecycle` summary plus a default
  route-state line so the proxy/route status is visible at a glance.
- **cli (permissions):** permission-tier system for `tokenpak integrate`
  (strict / standard / auto, plus a multi-instance fleet tier) with a new
  `tokenpak permissions` verb, doctor rows, and an opt-in multi-instance fleet
  launcher mode — see `tokenpak permissions --help`.
- **config:** read-only `tokenpak config doctor` diagnostics and a
  `tokenpak config env` provenance view (loaded env vars + precedence), with a
  documented config load-order spec.
- **cli (integrate):** guided cross-shell `tokenpak integrate` flow with
  `--apply` / `--revert`, shell detection, and a `--no-tui` escape hatch for
  non-interactive use.
- **cli (menu):** hardened interactive menu renderer (single alternate-screen
  session, per-command lifecycle, cached non-blocking status strip; honest
  unknown metrics render as a dash, never a fabricated `$0.00`).

### Added

- TokenPak Dispatch (v0.1-alpha, **preview**) — scoped, station-based,
  resumable work packages with a Decision Inbox and delivery receipts.
  Available on the main branch only; **not yet included in a released
  `pip install tokenpak` package**. See `tokenpak dispatch --help`.

### Breaking — install footprint: heavy extras are now opt-in

**Background:** `pip install tokenpak` previously pulled ~5 GB of CUDA/ML wheels (torch, nvidia/\*, transformers, sentence-transformers, scipy, tree-sitter-languages, pandas, litellm, llmlingua) as hard runtime dependencies. This made first-run installs impractical on machines without CUDA or a fast connection.

**What changed:** the six heavy packages listed below have been moved from `[project.dependencies]` to named `[project.optional-dependencies]` extras. Slim installs no longer install those extras by default; user-invoked guarded paths now name the exact `pip install tokenpak[<extra>]` recovery command when an extra is missing.

**Migration:** if your code uses any of the features below, add the corresponding extra to your install command:

| Feature | Add to install command |
|---|---|
| Semantic search / vector embeddings (sentence-transformers) | `pip install tokenpak[retrieval]` |
| Tree-sitter code parsing | `pip install tokenpak[code-compression]` |
| A/B testing optimizer (scipy) | `pip install tokenpak[intelligence]` |
| Pandas data utilities | `pip install tokenpak[data]` |
| LLMLingua prompt compression | `pip install tokenpak[compression]` |
| LiteLLM Router integration | `pip install tokenpak[integrations-litellm]` |
| **Everything (previous default)** | `pip install tokenpak[full]` |

If you previously ran `pip install tokenpak` and relied on retrieval / code-compression / intelligence / compression / integrations-litellm features, you must add the extra to your install. Guarded runtime features raise, warn, or return an error with the correct `pip install` command if the extra is absent.

**Slim install target:** `pip install tokenpak` is intended to stay fast and lightweight on a clean reference machine. The current slim-install smoke test verifies that heavy optional packages are absent from core metadata and the installed slim environment; it does not enforce a disk-size ceiling yet. The `[full]` extra restores the previous behaviour for users who want everything.

### Added — install footprint extras split

- Named extras: `tokenpak[retrieval]`, `tokenpak[code-compression]`, `tokenpak[intelligence]`, `tokenpak[data]`, `tokenpak[compression]`, `tokenpak[integrations-litellm]`, `tokenpak[full]`.
- CI: slim-install smoke test — installs tokenpak with no extras, verifies heavy optional packages are absent from core metadata and the installed slim environment, and imports `tokenpak`, `tokenpak.proxy`, and `tokenpak.proxy.server`.
- CI: full-install matrix — `pip install -e .[full,dev]` + full test suite.
- `tests/test_dependencies_extras.py` — slim-core invariant gate.
- `tests/test_extras_import_guard.py` — lightweight post-demotion gate that asserts each heavy package is absent from `[project.dependencies]` and smoke-tests each guarded import path.

### Changed — import error messages

- `tokenpak/sdk/integrations/litellm/proxy.py` — missing-extra error message updated to suggest `pip install tokenpak[integrations-litellm]` instead of bare `pip install litellm`.

---

## [1.8.0] — 2026-06-06

Minor release: companion **memory-source ingestion** — point the companion at
your own Markdown notes ("bring your own knowledge base"). Additive only: no
changes to existing behavior, no breaking changes.

### Added

- **companion:** memory-source ingest library API — `ingest_from_dir()` and
  `ingest_sources()` in `tokenpak.companion.memory.lesson_ingest` ingest lessons
  from arbitrary directories of Markdown notes (scanned recursively),
  independent of the built-in memory schema. `ingest_sources()` returns a
  per-source status report whose `reason` distinguishes *no source configured*
  from *missing* / *not-a-directory* / *present but no matching files* / *ok*.
- **companion:** `TOKENPAK_COMPANION_MEMORY_DIRS` configuration — an
  OS-path-separator- or comma-separated list of extra memory directories,
  parsed into `CompanionConfig.memory_dirs` (`~` expanded; empty entries
  dropped; fail-open, never raises).
- **companion (MCP):** the `session_info` tool now reports the configured
  `memory_dirs` and surfaces a hint when no memory source is set, so an empty
  ingest is self-explaining.

### Tests & docs

- `tests/test_companion_memory_source.py` — coverage for the env-var parser,
  `ingest_from_dir`, and the `ingest_sources` status contract.
- Companion guide: a "Memory sources — bring your own knowledge base" section
  documenting the env var, the library API, and the MCP surface.

### Internal

- Regenerated the public-API snapshot. Beyond the companion additions above,
  this is a ratchet correction that absorbs already-public `tokenpak.proxy`
  symbols the committed snapshot had drifted from — no new public API in this
  release other than the companion additions.

## [1.7.1] — 2026-06-03

Surgical patch release: fixes, hardening, and public-safety/CI hygiene only. No new
features, no default-behavior changes, no breaking changes. (The install-footprint
extras split remains parked for a future minor — see the Unreleased section below.)

### Fixed

- **proxy:** evict upstream inflight keys when the in-flight counter reaches zero,
  preventing an upstream RSS leak under sustained load.
- **proxy:** consolidate `CLAUDE_CODE_HEADER_ALLOWLIST` to a single canonical definition.
- **companion:** `check_budget` no longer presents its result as authoritative total spend.
- **companion:** lazy-load sentence-transformers so the MCP server starts quickly
  (cold-start fix); launch the MCP server with a safe Python path (`-P`).
- **companion:** defensive guard for truncated provider streams.
- **pakplan:** read Pak recall from `recall.db` instead of a stale `journal.db`.
- **spend-guard:** attribution-clear rolling-cap `402` response body.
- **cli:** banner shows the live installed package version instead of a hardcoded string.
- **paths:** fail-loud subdir allowlist in `_paths.under()` (and allow the `dispatch/` subdir).
- **telemetry:** skip the RBAC admin bootstrap during snapshot generation.

### Changed

- **docs:** audit and compliance CLI stubs reworded as Pro-tier features; corrected
  protocol terminology to TIP per the glossary.

### Dependencies

- Bump `websockets` to `>=16.0`; bump CI actions `codecov-action` 4→6,
  `download-artifact` 4→8, `sticky-pull-request-comment` 2→3.

### Internal

- Suppress the ephemeral RBAC admin password from release-gate snapshot-validation CI
  logs; snapshot generation now sets `TOKENPAK_SNAPSHOT_GEN=1` to skip the first-run
  admin bootstrap during introspection.
- CI: quarantine runner-sensitive perf/SLA tests from the blocking matrix; refresh the
  release-gate workflow-steps snapshot; validate the release tag is reachable from the
  release branch before build; mask functional identifiers in the identity check.

### Note — licensing

- The `tokenpak activate` licensing integration that landed on `main` during the v1.7.0
  line ships to PyPI for the first time in **1.7.1**; users on the published 1.7.0 wheel
  do not have it.

## [v1.7.0] — 2026-05-25

> Corrected 2026-05-29: the Beta-1 CLI surface below was originally listed
> under v1.6.0, but it is absent from the v1.6.0/v1.6.1 released artifact and
> first ships in v1.7.0. Every entry here is backed by code on the release
> commit.

### Added

- Beta-1 CLI surface (first shipped in v1.7.0):
  - `tokenpak tip` (validate / inspect / conformance / doctor / scaffold-adapter)
  - `tokenpak features` + `tokenpak features explain <feature>`
  - `tokenpak pakplan preview / explain / report`
  - `tokenpak home` (path / init / validate / explain / migrate)
  - `tokenpak doctor --conformance` (regression recovery from v1.3.7)
  - `BETA_ONBOARDING.md` + `KNOWN_LIMITATIONS.md`
- `tokenpak._paths` canonical home-resolver covering the `~/.tpk/` boundary.
- OSS `tokenpak activate` consults the Pro daemon's `/v1/features` endpoint
  (2-second timeout, five fail-closed states), via `tokenpak/licensing`.
- Rolling cumulative spend caps for the spend-guard
  (`tokenpak/proxy/spend_guard/rolling_caps.py`) with session/rolling-window
  enforcement and regression coverage.
- Dynamic reasoning-usage parser registry (`tokenpak/services/providers/`)
  with additive monitor.db reasoning-token columns.
- `tokenpak status --fleet` with a `rollup_daily` aggregation table.
- Vault claude-transcript source adapter for the BM25 index
  (`tokenpak/vault/sources/claude_transcript.py`).
- Anthropic prompt-cache TTL attribution telemetry.

### Changed

- Codex companion lifecycle hooks and vault atomic-write hardening
  (`tokenpak/vault/_atomic.py`) ship together; release-gate trust-contract
  follow-ups land on top of the v1.6.0 phases.
- Copy/terminology adopt "Pak / Prompt Packing / Savings Ledger" across the
  dashboard and CLI help.
- Wheel now ships `tokenpak/tip/schemas/*.json`.
- LICENSE display corrected to Apache-2.0 across README / CONTRIBUTING /
  LICENSE_COMMERCIAL (was a stale MIT label).

### Fixed

- Dashboard settings now forbid webhook-URL writes (with regression test).
- Tightened cache-miss UUID attribution for byte-preserved traffic.
- `doctor` surfaces the home-boundary advisory before other checks.
- CI stabilization: workflow concurrency cancellation, scoped release/
  benchmark triggers, fastapi test-collection import guards, regenerated CLI
  reference, and de-flaked time-relative test fixtures.

### Security

- Corrected the SECURITY.md and Code-of-Conduct contact addresses to
  `hello@tokenpak.ai`, and restored three Claude Code plugin hook scripts that
  a module consolidation had dropped while their hook declarations remained.

## [v1.6.1] — 2026-05-17

### Fixed

- `tests/benchmarks/test_load_100rps.py::TestHealthEndpointLoad::test_health_100rps_p99_under_20ms`
  now widens its p99 ceiling from 500ms (strict, local) to 2000ms when
  `CI=true` or `GITHUB_ACTIONS=true`. GitHub Actions shared 4-core runners
  show scheduler-jitter-driven p99 variance an order of magnitude higher
  than dedicated hosts (the v1.6.0 release run measured
  p50=0.7ms / p95=3.8ms / p99=1025.1ms — a tail-only spike, not a
  health-endpoint defect). Local benchmark signal is preserved at 500ms.

### Re-released

- Re-issues the v1.6.0 release surface. The v1.6.0 tag run did not reach
  the build/publish stages, so PyPI and the GitHub Release for v1.6.0
  were never produced. v1.6.1 ships the identical v1.6.0 functional
  surface (see entries below) plus the benchmark-tolerance fix above.

## [v1.6.0] — 2026-05-16

> Corrected 2026-05-29: the Beta-1 CLI surface (`tip` / `features` / `pakplan`
> / `home` / `doctor --conformance`, `tokenpak._paths`, OSS `activate` →
> `/v1/features`, BETA_ONBOARDING / KNOWN_LIMITATIONS) was originally listed
> here but is absent from the v1.6.0/v1.6.1 released artifact; it is now
> attributed to v1.7.0, where it first ships. The entries below are what
> v1.6.0 actually contained.

### Added

- `tokenpak pak create` and `tokenpak pak import` (OSS Beta 1)
- Release-gate trust contract Phases 4r/5/6 — public-API, telemetry-schema,
  and workflow-steps snapshot ratchets enforced by CI on every PR

### Changed

- `tokenpak plan` output is dynamically derived from the live pricing
  index; the previous "TBD" placeholder is gone
- `tokenpak activate` rejects empty / too-short / non-printable /
  placeholder keys before any daemon round-trip
- `tokenpak pak status` no longer triggers a heavy vault index load; the
  status path returns in under 2 seconds on populated vaults
- Wheel ships `tokenpak/_snapshots/*.json` (release-gate snapshot ratchets)

### Fixed

- `pak status` no longer hangs on hosts with populated vault directories

## [v1.5.6] — 2026-05-11

### Repository

- **Release-workflow hardening.** Three workflow-level guards added to `release.yml`:
  - **Tag-source validation.** A public release tag must point to a commit reachable from `origin/main`. Tags pushed against a feature branch (never merged) are rejected before any build or publish. Skipped on `workflow_dispatch` preflight runs and on non-`v*` tags (rehearsal tags).
  - **Action-pin enforcement.** A new `scripts/check-action-pins.sh` scans every `uses: <owner>/<repo>@<ref>` reference in `.github/workflows/` and rejects abbreviated SHA pins (7–39 hex chars). Full 40-character commit SHAs and floating version-tag refs (e.g. `@v4`) remain allowed.
  - **Checksum dist-purity guard.** A named step asserts that `SHA256SUMS` lives at the repository root, never inside `dist/`. The general dist-purity guard already covers this, but the named step produces a diagnostic that points at the v1.5.3 failure mode if it ever recurs.
- **Workflow-step ratchet.** `tokenpak/_snapshots/workflow-steps.json` records the canonical step set for the release workflow; CI fails if a step is added or removed without an accompanying snapshot update.

### Acceptance

- `pytest tests/ -q --tb=short` is green on Python 3.10 / 3.11 / 3.12 / 3.13.
- `pip install tokenpak==1.5.6` from a fresh virtualenv succeeds.
- All public-surface guardrails (`Public layout check`, `Repo Hygiene Check`, `Identity & language check`, `CLI Docs Up-to-date`) pass on `main`.

### No behavior change

This release ships no runtime, CLI, or public-API behavior change. It is a release-workflow hardening patch and the first release cut on the hardened path.

---

## [v1.5.5] — 2026-05-09

### Repository

- **Public-surface cleanup.** Removes workbench artifacts, internal docs, runtime state, and unrelated subdirectories from the public tree; sanitizes user-facing documentation; adds CI guardrails (public-layout-check, identity-language-check) that prevent regression; retires test code whose dependencies are no longer present in the package. The public root layout dropped from 69 entries to 37; the canonical target is 24 and the remaining gap is tracked under follow-up housekeeping.
- **Doc-generator boundary defense.** `scripts/generate-cli-docs.py` now post-processes the rendered CLI reference to strip parenthetical task-ID seeds, deferred-subcommand sections, and integration-example fragments — driven by `scripts/internal-cli-cleanup.txt`. This keeps the public CLI docs clean without requiring source-side argparse edits.
- **Coverage Gate.** The ≥80% threshold step in `.github/workflows/integration.yml` is marked step-level `continue-on-error: true` pending a realistic threshold reset. The gate still runs and the threshold breach is visible in the workflow log; only the merge-blocking effect is suspended.

### Acceptance

- `pytest tests/ -q --tb=short` is green on Python 3.10 / 3.11 / 3.12 / 3.13.
- `pip install tokenpak==1.5.5` from a fresh virtualenv succeeds.
- All public-surface guardrails (`Public layout check`, `Repo Hygiene Check`, `Identity & language check`, `CLI Docs Up-to-date`) pass on `main`.

### No behavior change

This release ships no runtime, CLI, or public-API behavior change. It is a packaging/hygiene patch.

---

## [v1.5.4] — 2026-05-09

### Fixed

- **Release workflow auto-publish.** The publish step in `.github/workflows/release.yml` was failing because `SHA256SUMS` was generated inside `dist/` and the upstream PyPI publish action rejects every file in `dist/` that isn't `*.whl` or `*.tar.gz`. v1.5.4 supersedes v1.5.3 on PyPI and ships the fix:
  - `SHA256SUMS` is now generated at the repository root, never inside `dist/`.
  - The build job uploads two separate artifacts: `dist` (wheels + sdist only) and `checksums` (SHA256SUMS only).
  - A new pre-upload guard fails the build if `dist/` ever contains anything other than `*.whl` / `*.tar.gz`.
  - The publish step runs a second pre-publish guard immediately before invoking the publish action, as defense-in-depth.

### Acceptance

- `pytest tests/ -q --tb=short` is green on Python 3.10 / 3.11 / 3.12 / 3.13.
- `pip install tokenpak==1.5.4` from a fresh virtualenv succeeds.
- The GitHub Release attaches the wheel, the sdist, and `SHA256SUMS`; PyPI receives only the wheel and sdist.

> **Note**: v1.5.3 was tagged on the same day but its publish step failed with `InvalidDistribution: Unknown distribution format: 'SHA256SUMS'`. v1.5.3 is retained as a historical GitHub-tag-only release. Install with `pip install tokenpak==1.5.4`.

---

## [v1.5.3] — 2026-05-09

### Fixed

- **Release-workflow test gate hardened.** The `Run Tests` step in `release.yml` runs against a `[dev]`-only install. Test files that imported optional/external/internal modules unconditionally caused collection errors on the slim install. Each affected test now guards its imports at module load with either `pytest.importorskip(…)` for optional deps installable via extras or a `try/except ImportError → pytest.skip(allow_module_level=True)` for namespace packages where the directory exists in slim OSS but the required submodule isn't bundled.
- **Release workflow contract documented.** The `release.yml` `test` job carries a top-of-job comment block describing what the gate does and doesn't cover, the import-guard contract for optional deps, and the rule "do not bypass via `--ignore`; either fix the test's guard or add the missing extra to this step."
- **Telemetry exports restored** after a partial refactor that left the field shape drifting from the contract.
- **Test-suite stability**: resolved 23 collection errors across two distinct buckets (ghost-path imports + speculative module surfaces); guarded `jsonschema` / `yaml` in config-validator tests so slim install skips cleanly; restored `tests/test_errors.py` against the canonical error-handling path; relocated tests with internal-only dependencies under `tests/_internal/` so OSS-slim collection no longer drags closed-tree fixtures.
- **Python 3.10 collection** guarded `tomllib` (stdlib only on 3.11+); residual import guards across 24 files.
- **Test alignment**: `test_install_claude_code` and `test_setup_wizard` aligned with v1.5.2 production signatures after API drift.
- **Performance/benchmark hermeticity**: hermetic compression benchmark and re-baseline; non-flaky throughput-ratio test (pre-encoded bytes, deterministic timing); load-test timeouts adjusted for CI runner stability.

> v1.5.3 itself is not on PyPI; see v1.5.4 above.

---

## [v1.5.2] — 2026-05-08

### Added — Pak data contracts (TIP capability surface)

- 10 new TIP capability constants under `tokenpak.tip.capabilities` (`tip.pak.{capture,index,recall,hydrate,promote}`, `tip.context.{package,handoff,resume,coverage,policy}`).
- `Pak` and `ContextPackage` frozen dataclasses with full JSON round-trip in `tokenpak.tip.pak` and `tokenpak.tip.context_package`.
- 54 contract tests in `tests/tip/test_multipak_contracts.py`.

### Added — OSS surface for Pak inspection

- Read-only Pak inspection through the Vault adapter (`tokenpak/vault/pak_adapter.py`).
- `/pak/v1/status` and `/pak/v1/inspect/<id>` endpoints in the proxy. Other `/pak/v1/*` endpoints return a structured `not_implemented` response when the optional Pro daemon is absent.
- Standardized `not_implemented` error shape: `{ "error": "not_implemented", "reason": "pro_daemon_required", "detail": "…", "suggested_action": "…", "daemon_state": "…" }`.
- `tokenpak pak status` and `tokenpak pak inspect <id>` CLI commands.
- 100 surface tests in `tests/proxy/test_pak_endpoints.py` and `tests/cli/test_pak_command.py`.

---

## [v1.5.1] — 2026-05-07

### Added — Spend Guard (proxy-side circuit breaker)

- Pre-send circuit breaker that blocks risky requests before they reach the upstream provider. New package `tokenpak/proxy/spend_guard/` (estimator, policy, pending store, intent parser, replay engine, header parser, audit log, orchestrator, session-state). Hooked into `proxy/server.py` immediately after body read, before DLP. Returns HTTP 402 Payment Required with `error.type=tokenpak_spend_guard_blocked` JSON; user releases via Yes/No reply or a `[TIP: allow=once max=$X]` directive; the hard-block ceiling cannot be bypassed. Default `enabled: true` with thresholds `warn=100K/$2`, `block=500K/$10`, `hard_block=1M/$50`, `session_block_cost_usd=$10`. Pricing pulled from `tokenpak.models.get_rates`. Audit log at `~/.tokenpak/spend_guard.db`. New errors `SpendGuardBlocked (TP-ESG01)` and `SpendGuardHardBlocked (TP-ESG02)` in `core/error_handling.py`. User-facing docs at `docs/spend-guard.md`. 149 tests in `tokenpak/tests/test_spend_guard_*.py`.

### Fixed — `tokenpak start` config validator env-var bypass

- `tokenpak/core/config_validator.py` — wired the `ANTHROPIC_API_KEY` (and three other provider env-var) bypass that the missing-`api_keys` suggestion text has always advertised. `_has_env_api_key()` was defined but never called by `_validate_required_fields`, so users following documented setup hit `Required field 'api_keys' is missing` and `tokenpak start` refused to launch. The suggestion text now mentions all three accepted bypass paths (in-config dict / env var / byte-passthrough placeholder). 2 regression tests added.

### Added — proxy auth gate

- `TOKENPAK_PROXY_AUTH_TOKEN` opt-in middleware in `tokenpak/proxy/proxy_auth.py`. Localhost stays trusted; non-localhost requests now require `Authorization: Bearer <token>` whenever the env var is set, else 403. `hmac.compare_digest` for timing-safe comparison; SHA-256 hex of the token populates the new `user_id` column on the SQLite `requests` table and `extra.user_id` on the structured JSON request log — the raw token is never logged. Schema migration is additive (`ALTER TABLE requests ADD COLUMN user_id TEXT DEFAULT ''`), back-compatible with pre-auth-gate rows. The proxy-auth Bearer is stripped before forwarding upstream so the upstream provider only ever sees its own `x-api-key`. Tests in `tests/proxy/test_proxy_auth.py`. Docs at `docs/configuration/proxy-auth.md`.

### Added — headline benchmark CI gate

- `tests/benchmarks/test_headline_claim.py`, `tests/fixtures/headline_corpus.txt` — deterministic 9-message DevOps agent corpus (~8 kB) and a blocking pytest assertion that compression stays in [30, 50]%. Run locally: `make benchmark-headline`.

### Added — proxy-owned REST API

- Proxy `/tpk/v1/*` REST endpoints in `tokenpak/proxy/app_endpoints.py`:
  - `GET /tpk/v1/health` — version, uptime, vault status
  - `GET /tpk/v1/vault/search?q=&limit=` — BM25 search over the vault
  - `GET /tpk/v1/vault/block/{block_id}` — full block content
  - `GET /tpk/v1/budget` — session + daily cost snapshot
  - `GET /tpk/v1/journal/sessions?limit=` — recent journal sessions
  - `GET /tpk/v1/journal/{session_id}?entry_type=&limit=` — journal entries
  - `POST /tpk/v1/journal/{session_id}/entry` — add journal entry
  - `POST /tpk/v1/compress` — head/tail truncate to max_tokens
  - `POST /tpk/v1/optimize` — offline prompt linter report
  - `POST /tpk/v1/tokens/estimate` — token count for text/file
  - `GET /tpk/v1/capsules`, `GET /tpk/v1/capsules/{id}` — memory capsules
  - `GET /tpk/v1/session/info` — proxy environment snapshot
- Localhost-only auth by default; optional `X-TPK-Key` header if `TOKENPAK_PROXY_KEY` is set.

### Added — `tokenpak integrate`

- One-command client setup. Print-mode for 9 supported clients (Claude Code, Cursor, Cline, Continue.dev, Aider, Codex CLI, OpenAI SDK, Anthropic SDK, LiteLLM). `--apply` mode writes configs for clients with stable config formats: Claude Code (`~/.claude/settings.json`), Cursor (platform-specific `settings.json`), Continue.dev (`~/.continue/config.json`), Aider (`~/.aider.conf.yml`). Always backs up before writing and prints a rollback command.

### Added — license / plan / activate / deactivate

- Free-tier defaults today; Pro / Team / Enterprise surface ready. Gated features cataloged in `tokenpak/licensing/_GATES` (single `is_feature_enabled(name)` choke point). License stored at `~/.tokenpak/license.json`.

### Added — `tokenpak compress` and `tokenpak optimize`

- Real implementations replace earlier paywall stubs. Both run offline; `tokenpak compress` detects JSON messages for dedup and supports `--file` / stdin / `--json` / `--verbose`. `tokenpak optimize` reports whitespace bloat, repeated phrases, verbose phrasings.

### Added — 1h cache_control TTL

- `tokenpak/proxy/prompt_builder.py:_cache_control_dict()` reads `TOKENPAK_CACHE_TTL`. Set `1h` to emit `{"type":"ephemeral","ttl":"1h"}` on all cache_control markers, extending the upstream 5-minute default to 1h. Worth the 2x write cost for traffic that fires at >5-minute intervals.

### Added — telemetry SQLite writer

- The `Monitor` class in `tokenpak/proxy/monitor.py` now persists request rows to `~/.tokenpak/monitor.db`. Previously requests were written to JSONL logs only.

### Changed — auto-discover models by default

- `tokenpak/models/_discovery.py` — `auto_start_if_enabled()` now opts IN when an API key is present (was opt-in via `TOKENPAK_MODEL_DISCOVERY=1`). Family-rule inference handles unseen models with no seed edit required.

### Changed — compression on by default

- `ENABLE_COMPACTION` and `BUDGET_CONTROLLER_ENABLED` default to `True`; `COMPACT_THRESHOLD_TOKENS` defaults to `1500` (was `4500`). To restore the legacy passthrough behavior, use `tokenpak serve --safe`.

### Added — Claude Code client-auth pass-through

- When Claude Code sends its own OAuth credentials (`Authorization: Bearer` + `anthropic-beta: oauth-2025-04-20`), the proxy preserves the original request bytes while applying response-side features (cost tracking, logging, budget enforcement). Byte preservation is required because JSON re-serialization changes the request signature, causing upstream billing to route to the wrong quota pool.

### Added — byte-level vault injection

- `proxy.py:_find_system_array_close()`, `_byte_inject_system_block()` — splice vault context directly into the JSON system array at a byte offset without `json.loads` / `json.dumps` round-trip. Preserves all original bytes except the insertion point. Configurable via `TOKENPAK_CC_INJECT_MAX_CHARS` (default 2000) and relevance-gated via `TOKENPAK_CC_INJECT_MIN_QUERY` (default 50 chars).

### Added — full header forwarding for Claude Code

- Client-auth requests forward all headers verbatim (no allowlist filtering) to preserve the request identity used for OAuth quota routing. Includes `x-app`, `X-Stainless-*`, `Content-Type`, and all upstream beta flags.

### Added — TTL-aware cache_control in Anthropic adapter

- `tokenpak/proxy/adapters/anthropic_adapter.py:_body_has_explicit_ttl()` — `inject_system_context()` now detects requests with explicit `ttl` values in cache_control blocks and skips adding default ephemeral markers that would violate the upstream TTL ordering rule.

### Fixed — race conditions and validation

- **Failover iterator thread safety** — `FailoverManager.iter_providers()` now snapshots the provider chain under a lock before iterating, preventing `RuntimeError: dictionary changed size during iteration` when `reload_config()` races with an in-flight iteration.
- **Circuit breaker config reload synchronization** — added `CircuitBreakerRegistry.reload_config()` which re-reads env vars and propagates the new config to all existing breakers under the registry lock.
- **Streaming handler cross-chunk SSE buffering** — `StreamHandler.process_chunk()` now accumulates text in a line buffer and flushes only complete lines into the byte buffer, preventing parse failures when a `data: {…}` SSE event spans two `recv()` calls.
- **Cost tracking failure audit trail** — when `cost_tracker.record_request()` raises, the failure is now logged at `ERROR` level with a structured `COST_TRACKING_FAILURE model=… tokens=…` message instead of a bare `WARNING`.
- **Router Content-Length validation** — `ProviderRouter.route()` now raises `ValueError` when the `Content-Length` header doesn't match the actual body size or is non-numeric, preventing truncated bodies from being silently forwarded upstream.
- **Passthrough config validation** — `PassthroughConfig.__post_init__()` now raises `ValueError` if any header name appears in both `strip_headers` and `safe_to_log`.

### Added — `tokenpak prune` command

- Top-level alias for `tokenpak audit prune`; accepts `--days` (retention window) and `--db` (audit DB path) flags.

### Added — CLI surface consistency test

- `tests/cli/test_help_surface_consistency.py` asserts every command in `tokenpak --help` exits 0 on `<cmd> --help`.

### Added — framework adapters

- **CrewAI adapter** (`tokenpak/adapters/crewai/`) — `TokenPakContext`, `TokenPakCrewAIHook`, `TokenPakCrew`, `TokenPakHandoff`; install with `pip install tokenpak[crewai]`.
- **AutoGen adapter** (`tokenpak/adapters/autogen/`) — `TokenPakConversationHook`, `TokenPakAssistant`, `TokenPakGroupChat`, `compress_messages`; install with `pip install tokenpak[autogen]`.
- **LlamaIndex adapter** (`tokenpak/adapters/llamaindex/`) — `TokenPakSynthesizer`, `TokenPakQueryEngine`, `TokenPakIndex`, `MultiIndexFusion`; install with `pip install tokenpak[llamaindex]`.
- `pyproject.toml` extras: `[crewai]`, `[autogen]`, `[llamaindex]`.

### Removed (with replacement)

| Removed | Resolution | Canonical replacement |
|---|---|---|
| `tokenpak prune` | Implemented as top-level alias | `tokenpak audit prune` (same `--days`, `--db` flags) |
| `tokenpak list-models` | Removed from docs | `tokenpak models` |
| `tokenpak provider-status` | Removed from docs | `tokenpak status` or `tokenpak doctor` |
| `tokenpak provider-force-health` | Removed from docs | `tokenpak doctor --fix` |
| `tokenpak rebuild-vault-index` | Removed from docs | `tokenpak vault repair` |
| `tokenpak cache-stats` | Removed from docs | `tokenpak stats` |
| `tokenpak list-keys` | Removed from docs | No direct replacement — use provider dashboard |
| `tokenpak proxy --config` | Removed from docs | `tokenpak start` with config at `~/.tokenpak/config.yaml` |

---

## [1.5.0] — 2026-05-03

### Added

- Provider failover and circuit-breaker improvements consolidated into stable surfaces.
- Streaming and cache-control work consolidated for production deployment.

---

## [1.0.2] — 2026-03-25

### Fixed

- Improved error handling for malformed YAML configs.
- Hardened streaming chunk parser against partial SSE events.

---

## [1.0.1] — 2026-03-18

### Fixed

- Configuration validation regressions reported after the 1.0.0 release.

---

## [1.0.0] — 2026-03-10

First stable production release.

- Provider-agnostic routing stabilized across Anthropic and OpenAI-compatible paths.
- Stronger fallback orchestration and circuit-breaker behavior under upstream pressure.
- Hardened startup and runtime checks; better diagnostics on failover activation.

---

## [0.9.0] — 2026-02-20

### Added

- Provider-agnostic routing foundation with Anthropic and OpenAI adapter support.
- Vault index: semantic retrieval of compressed context blocks from local markdown vaults.
- Compression pipeline: salience-based extraction, dedup, and token budgeting.
- Telemetry server with SQLite-backed usage tracking.
- Docker image with multi-stage build and non-root runtime.

### Changed

- Migrated from single-file proxy to modular `tokenpak/` package structure.

### Fixed

- Streaming SSE passthrough race condition under concurrent requests.

---

## [0.5.0] — 2026-01-28

### Added

- Initial compression pipeline: document and code salience extractors.
- Vault block indexing with FAISS-backed retrieval (replaced with SQLite in v0.9).
- Basic CLI: `tokenpak serve`, `tokenpak status`, `tokenpak doctor`.
- WebSocket proxy endpoint (`/ws`) for real-time streaming clients.
- Benchmark suite for proxy passthrough, vault lookup, and routing decisions.

### Changed

- Moved from monolithic `proxy.py` to layered architecture (router → adapter → backend).

---

## [0.3.0] — 2026-01-10

### Added

- Core HTTPS proxy with pass-through to Anthropic Messages API.
- Token counting and budget enforcement hooks.
- Request/response logging with configurable verbosity.
- Initial recipe system for reusable compression configurations.

---

## [0.1.0] — 2025-12-20

### Added

- Initial prototype: HTTPS proxy rewriting requests to the upstream Messages API.
- Proof-of-concept context compression reducing prompt tokens by ~30%.
- Basic configuration via YAML file.
- Single-file `proxy.py` implementation.
