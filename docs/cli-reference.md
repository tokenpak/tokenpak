# CLI Reference

_Auto-generated from `tokenpak/cli.py` — do not edit by hand._
_To update: edit `tokenpak/cli.py` then run `python scripts/generate-cli-docs.py`._

---

## Group: Getting Started

### `tokenpak setup`

Guided first-run configuration. Prompts interactively when stdin is a terminal. For CI, containers, or any scripted run, state the choices explicitly: `tokenpak setup --profile balanced --yes`. Setup will not assume an answer from a closed stdin.

**Flags:**

- `--profile` — TPK Control-Plane profile to use, instead of prompting — choices: `minimal`, `balanced`, `aggressive`
- `--port` — Proxy port to configure (default 8766)
- `--reroute-mode` — Session Reroute mode to write into config.yaml (off, advise, enforce) — choices: `off`, `advise`, `enforce`
- `--budget-daily` — Accepted for compatibility and not applied: the local proxy has no daily budget cap
- `--yes` — Overwrite an existing config without confirming
- `--start` — Also start the proxy after writing config (default: config only)

### `tokenpak start`

Start the TokenPak local TPK Control-Plane proxy on localhost:PORT.
Provides pre-send Spend Guard, automatic Session Reroute, prompt-cache
forensics, calibrated forecasting, and optional context compaction.

Example:
  tokenpak start --port 8766

(See also `tokenpak serve` for foreground execution.)

**Flags:**

- `--port` — Override TOKENPAK_PORT, the saved proxy port or the default 8766
- `--workers` — Number of worker processes (default: 2) (default: 2)
- `--log-level` — Logging level (default: info) (default: info) — choices: `debug`, `info`, `warning`, `error`

### `tokenpak stop`

Stop the proxy that `tokenpak start` or `tokenpak setup` started. It finishes its running requests first (TOKENPAK_SHUTDOWN_TIMEOUT, default 30 seconds), and the command waits for it. Exit code 1: the proxy has not ended yet.

**Flags:**

- `--force` — End the proxy at once: cut its running requests and lose its last ledger rows

### `tokenpak restart`

Restart the proxy

### `tokenpak demo`

See compression in action

**Flags:**

- `--list` — List the 10 baked-in recipes, plus any custom recipes you have added
- `--category` — Filter by category (common_patterns, config, general, python)
- `--recipe` — Show details for a specific recipe by name
- `--file` — Show which recipes match a given file path
- `--seed` — Populate dashboard with 500 realistic demo events (24h window)
- `--seed-count` — Number of demo events to generate (default: 500) (default: 500)
- `--seed-hours` — Time window in hours (default: 24) (default: 24)
- `--clear` — Remove all demo data from telemetry storage

### `tokenpak cost`

View API spend

**Flags:**

- `--week` — Show the last seven calendar days
- `--month` — Show this month through today
- `--local` — Skip the live proxy session lookup
- `--by-model` — Break down by model
- `--export-csv` — Export as CSV
- `--json` — Emit machine-readable JSON output

**Subcommands:**

- `show-budget`
  - `--config` — Inspect legacy cost_budget limits in a JSON file
  - `--json` — Emit one JSON report

### `tokenpak status`

Check proxy health

**Flags:**

- `--line` — Compact session forecast
- `--session` — Exact native session ID (default: )
- `--limit` — Max retry events to show (default: 20)
- `--full` — Expanded view with all details
- `--by-source` — Breakdown by request source (Claude Code, Codex, API, etc.)
- `--by-provider` — Breakdown by provider (Anthropic, OpenAI, Google, etc.)
- `--tpk-cache` — Show compact TPK cache attribution only
- `--watch` — Live split-pane TPK Control-Plane HUD (refreshes every 2s)
- `--interval` — Refresh interval in seconds for --watch (default: 2.0) (default: 2.0)
- `--once` — ==SUPPRESS==
- `--minimal` — One-line savings summary
- `--json` — Full JSON data dump
- `--no-meme` — ==SUPPRESS==
- `--days` — Filter to last N days (combinable with --hours)
- `--hours` — Filter to last N hours (combinable with --days)
- `--fleet` — Fleet rollup view — reads rollup_daily
- `--since` — With --fleet: window in days, e.g. '7d' (default: 7d)

### `tokenpak logs`

Show recent logs

**Flags:**

- `--lines`, `-n` — Number of log lines to show (default: 50) (default: 50)

---

## Group: Indexing

### `tokenpak index`

Index a directory

**Flags:**

- `DIRECTORY` — Directory to index
- `--status` — Show indexed file count by type
- `--budget` — default: 8000
- `--workers`, `-w` — Parallel workers (default: 4) (default: 4)
- `--auto-workers` — Use hybrid calibration (static baseline + dynamic adjustment)
- `--recalibrate` — Run static calibration before indexing
- `--calibration-rounds` — Calibration rounds per candidate worker count (default: 2)
- `--max-workers` — Upper worker cap for auto/recalibration (default: 8)
- `--watch` — Watch directory and auto-reindex on file changes
- `--debounce` — Debounce delay in ms for watch mode (default: 500) (default: 500)
- `--no-treesitter` — Force regex-based code processing (skip tree-sitter)
- `--reindex-all` — Reindex every directory registered in ~/.tokenpak/vault.yaml
- `--reindex-path` — Reindex a single directory registered in ~/.tokenpak/vault.yaml

### `tokenpak search`

Search indexed content

**Flags:**

- `QUERY` — Search query
- `--budget` — default: 8000
- `--top-k` — default: 10
- `--gaps` — Path to gaps.json for miss-based retrieval expansion (default: .tokenpak/gaps.json)
- `--inject-refs` — Enable compile-time reference injection (GitHub, URLs)

---

## Group: Configuration

### `tokenpak route`

Manage routing rules

**Subcommands:**

- `list`
  - `--routes` — Path to routes.yaml
- `add`
  - `--model` — Model glob pattern (e.g. 'gpt-4*', 'openai/*')
  - `--prefix` — Prompt prefix match (case-insensitive)
  - `--min-tokens` — Minimum token count (inclusive)
  - `--max-tokens` — Maximum token count (inclusive)
  - `--target` — Target model/provider (e.g. 'anthropic/claude-3-haiku-20240307')
  - `--priority` — Rule priority (lower = higher priority, default 100) (default: 100)
  - `--description` — Optional description (default: )
  - `--routes` — Path to routes.yaml
- `remove`
  - `ID` — Rule ID to remove
  - `--routes` — Path to routes.yaml
- `test`
  - `PROMPT` — Prompt text to test (default: )
  - `--model` — Model name to test against (default: )
  - `--tokens` — Token count override (default: auto-estimated)
  - `--verbose`, `-v` — Show all rules and their match status
  - `--routes` — Path to routes.yaml
- `enable`
  - `ID` — Rule ID
  - `--routes` — Path to routes.yaml
- `disable`
  - `ID` — Rule ID
  - `--routes` — Path to routes.yaml

### `tokenpak goals`

Track savings goals

**Subcommands:**

- `list`
- `detail`
  - `GOAL_ID` — Goal ID
- `add`
  - `--name` — Goal name
  - `--type` — Goal type — choices: `savings`, `compression`, `cache`, `metric`
  - `--target` — Target value
  - `--start` — Start date (YYYY-MM-DD, default: today)
  - `--end` — End date (YYYY-MM-DD, default: 30 days from start)
  - `--description` — Goal description
  - `--metric` — Custom metric name (for metric type)
  - `--rolling-window` — Enable weekly pace tracking
- `edit`
  - `GOAL_ID` — Goal ID to edit
  - `--name` — New goal name
  - `--target` — New target value
  - `--description` — New description
  - `--end` — New end date (YYYY-MM-DD)
- `delete`
  - `GOAL_ID` — Goal ID to delete
- `update`
  - `GOAL_ID` — Goal ID
  - `VALUE` — New current value
- `export`
  - `--output`, `-o` — Output file (default: stdout)
- `history`
- `compare`

### `tokenpak config`

View and edit config

**Subcommands:**

- `sync`
  - `--source` — Config source: git (vault) or url (default: git) — choices: `git`, `url`
  - `--url` — URL for source=url
  - `--dry-run`
- `pull`
  - `--source` — default: git — choices: `git`, `url`
  - `--url` — URL for source=url
  - `--dry-run`
  - `--merge` — Merge strategy (default: merge) — choices: `replace`, `merge`, `diff`
- `validate`
  - `--config` — Check this file and not the one in effect (YAML or JSON)
- `show`
  - `--json` — Output as JSON
- `init`
  - `--force` — Overwrite existing config
  - `--with-env-stub` — Also drop a placeholders-only .env.example under the TokenPak home
- `set`
  - `KEY` — Name of the setting, as `tokenpak config show` prints it
  - `VALUE` — New value
- `doctor`
  - `--json` — Output as JSON
  - `--quiet` — Print only the worst finding
  - `--verbose`, `-v` — Include per-check detail
- `env`
  - `--json` — Output as JSON
  - `--no-mask` — Show low-class values unmasked (secret-class values are still masked)
- `path`
- `migrate`
  - `--config-json` — Path to legacy config.json (default: resolved across the canonical and legacy homes)
  - `--dry-run` — Print what would change without writing
- `optimize`
  - `--plan` — Show the deterministic plan without writing (default)
  - `--apply` — Atomically apply the recomputed process-local plan
  - `--status` — Read managed artifacts and drift state without writing
  - `--rollback` — Restore the exact recorded preimage
  - `--profile` — Memory budget policy (default: balanced) — choices: `balanced`, `conservative`, `throughput`
  - `--mode` — Runtime behavior (default: auto) — choices: `auto`, `observe`, `off`
  - `--expect-hash` — With --apply, refuse unless the recomputed plan has this SHA-256
  - `--force` — With --rollback, restore the preimage despite external drift
  - `--json` — Emit machine-readable JSON

---

## Group: Versioning

### `tokenpak version`

Show current version

### `tokenpak update`

Update tokenpak

**Flags:**

- `--check` — Check for updates once without installing
- `--enable-checks` — Enable automatic daily update checks (no request now)
- `--disable-checks` — Disable automatic update checks (no request)
- `--check-status` — Show saved automatic-check state without a request
- `--force` — Force update even if already up to date
- `--core-only` — Update core only, skip config merge
- `--dry-run` — Show what would change without applying

**Subcommands:**

- `apply` — Restart TokenPak so a staged or installed update takes effect. Refuses, and changes nothing, while a request is in flight or a client is connected.
  - `--check` — Report whether it would apply now, without restarting anything

### `tokenpak uninstall`

Un-route (--soft) or purge state + remove package (--hard)

**Flags:**

- `--soft` — Un-route only (reversible via `tokenpak setup`); keep config/state/package
- `--hard` — Soft + purge state (keeps journal/budget/capsules) + offer package removal
- `--dry-run` — Show the exact operations that would run, change nothing
- `--yes` — Skip confirmation (required for --hard in non-interactive use). Never removes an Aider or Continue route without a record
- `--keep-data` — Under --hard, also retain all ~/.tpk user data (config + dbs)
- `--json` — Emit a machine-readable receipt

---

## Group: Operations

### `tokenpak doctor`

Run diagnostics

**Flags:**

- `--fix` — Auto-fix issues where possible
- `--json` — Output results as machine-readable JSON
- `--fleet` — Check all agents in ~/.tokenpak/fleet.yaml
- `--deploy` — Push latest doctor to all agents (use with --fleet)
- `--verbose`, `-v` — Show extra detail for each check
- `--claude-code` — Run Claude Code integration checks (ENABLE_TOOL_SEARCH, mode, IDE detection)
- `--conformance` — Run TokenPak Protocol self-conformance checks (alias for `tokenpak protocol conformance`)
- `--lifecycle` — Show only the compact lifecycle summary (installed/setup/routed/proxy/update)

### `tokenpak cleanup`

Shows what can go from the TokenPak home. Nothing changes without --apply. What a running program uses, or what TokenPak cannot check, stays.

**Flags:**

- `--apply` — Do it, after a question
- `--yes` — Answer the question of --apply with yes
- `--older-than` — Also delete requests from the ledger that are older, for example 90d, with the notes about them. What a budget or a spend limit still counts stays
- `--json` — Emit a machine-readable receipt
- `--recovery-record` — Limit cleanup to this listed failed request record. Repeat to select more.
- `--guard-record` — Limit cleanup to this listed legacy TokenPakGuard held request record (optionally qualified with @STORE_PATH or --guard-store). Repeat to select more.
- `--guard-store` — Limit Guard inventory, --guard-record, --scrub-guard, or --unfinished-spending to this specific TokenPakGuard database path.
- `--unfinished-spending` — Limit cleanup to the spending records of TokenPakGuard that never got a result and are older than 30 days. TokenPak deletes them only here, with --apply and a yes
- `--scrub-guard` — Retry physical WAL truncation and freelist compaction on TokenPakGuard store(s) after open readers close.
- `--policy` — Show the validated retention and redaction policy, storage locations (including legacy homes), removal options, and external copy disclosures.

### `tokenpak dashboard`

Live dashboard

**Flags:**

- `--fleet` — Show fleet-wide summary (TUI)
- `--json` — Export dashboard as JSON (non-interactive)
- `--layout` — Select read-only cockpit layout for terminal or JSON output (default: home) — choices: `home`, `dispatch`, `spend`, `debug`, `fleet`
- `--public` — Advanced: show the URL for other computers, and the token
- `--show-token` — Display current dashboard token
- `--new-token` — Regenerate dashboard token

**Subcommands:**

- `connect` — Open a remote dashboard through an SSH local tunnel.
  - `HOST` — SSH host or user@host to connect to
  - `--remote-port` — Remote dashboard port (default: 8766)
  - `--local-port` — Local listener port, or 'auto' to start at 8766 and choose the next free port (default: auto)
  - `--ssh-user` — SSH username when HOST does not include user@
  - `--open` — Open the dashboard URL in the default browser
  - `--no-open` — Print the dashboard URL without opening a browser
  - `--health-timeout` — Seconds to wait for /health to report OK (default: 20.0)
  - `--json` — Output connection result as JSON
- `disconnect` — Close a dashboard SSH local tunnel.
  - `HOST` — SSH host or user@host to disconnect
  - `--ssh-user` — SSH username when HOST does not include user@
  - `--json` — Output disconnect result as JSON

### `tokenpak reroute`

Session Reroute: compare continuing a warm/expired/cold cached session against cold-starting a fresh session seeded with a compact Handoff Pak.

**Flags:**

- `--hours` — ==SUPPRESS== (default: 24)
- `--all` — ==SUPPRESS==
- `--db` — ==SUPPRESS==
- `--json` — Emit JSON output

**Subcommands:**

- `status`
  - `--hours` — Lookback window in hours (default 24) (default: 24)
  - `--all` — Scan the newest 100,000 answered requests with a session name
  - `--db` — Path to monitor.db
  - `--json` — Emit JSON output
- `check`
  - `--request-json` — Path to /v1/messages JSON file (or '-' for stdin)
  - `--session` — Session ID to read cache state from monitor.db (default: )
  - `--model` — Model ID override (e.g. claude-sonnet-4-6)
  - `--prompt` — Candidate next user message for topic-drift check
  - `--history-tokens` — Override accumulated history tokens
  - `--system-tokens` — Override system/tool prefix tokens
  - `--cache` — Cache warmth state (default: auto from monitor.db / cache_control) (default: auto) — choices: `auto`, `warm`, `expired`, `cold`
  - `--drift` — Explicit topic drift override (0.0-1.0)
  - `--horizon` — Forecast horizon in turns
  - `--db` — Path to monitor.db
  - `--pack` — Print generated Handoff Pak seed prompt
  - `--reader-capabilities` — Optional JSON file with host-authenticated target reader capabilities for gated export
  - `--authorization-record` — Optional JSON file with host-authenticated authorization scope and history
  - `--json` — Emit JSON output
- `simulate`
  - `--history-tokens` — Accumulated conversation history tokens (default: 60000) (default: 60000)
  - `--system-tokens` — Static system prompt + tool schema tokens (default: 8000) (default: 8000)
  - `--current-tokens` — Current turn prompt tokens (default: 400) (default: 400)
  - `--model` — Model ID for provider pricing (default: claude-sonnet-4-6) (default: claude-sonnet-4-6)
  - `--cache` — Simulated cache state (default: warm) (default: warm) — choices: `warm`, `expired`, `cold`
  - `--drift` — Simulated topic drift score 0.0 (on-topic) to 1.0 (full pivot)
  - `--horizon` — Number of upcoming turns to simulate (default: 8) (default: 8)
  - `--json` — Emit JSON output
- `pack`
  - `--request-json` — Path to /v1/messages JSON file (or '-' for stdin)
  - `--session` — Source session ID (default: )
  - `--model` — Optional model ID override
  - `--out` — Optional output file path (.pak.json)
  - `--prompt-only` — Print only the paste-ready seed prompt
  - `--reader-capabilities` — Optional JSON file with host-authenticated target reader capabilities for gated export
  - `--authorization-record` — Optional JSON file with host-authenticated authorization scope and history
  - `--json` — Emit JSON output
- `transfer`
  - `--hold-id` — Pending hold ID (tpg_...). Without it, list the open holds (default: )
  - `--destination` — Name of the new session, not the held session (default: )
  - `--preview` — Build an ephemeral local preview (default)
  - `--confirm` — Commit the previewed transfer: needs --destination and --confirmation-digest
  - `--decline` — Decline transfer and leave the hold pending
  - `--cancel` — Cancel the held request and end both replay and transfer
  - `--retrieve` — Retrieve the committed seed for an already-transferred hold (plain output prints human-readable seed_prompt; --json/--out enforce export gating)
  - `--generation` — Bound hold generation
  - `--seed-digest` — Bound SHA-256 seed digest (default: )
  - `--expires-at` — Bound hold expiry epoch
  - `--confirmation-digest` — Authoritative SHA-256 binding hold ID, generation, seed digest, destination, and expiry (default: )
  - `--db` — Path to spend_guard.db
  - `--transfer-dir` — Directory for committed transfer seeds
  - `--out` — Optional file destination for seed delivery
  - `--reader-capabilities` — Optional JSON file with host-authenticated target reader capabilities for gated export
  - `--authorization-record` — Optional JSON file with host-authenticated authorization scope and history
  - `--json` — Emit JSON output

### `tokenpak cache-audit`

Prompt-cache forensics & invalidation root causes

**Flags:**

- `--hours` — Lookback window in hours (default: 24) (default: 24)
- `--all` — Inspect full monitor.db history
- `--model` — Filter by exact model ID (default: )
- `--session` — Filter by session ID (default: )
- `--db` — Explicit monitor.db path
- `--json` — Emit JSON output

### `tokenpak models`

Per-model breakdown

**Flags:**

- `MODEL` — Show details for a specific model (partial match, e.g. 'sonnet', 'gpt-4')
- `--raw` — Output a JSON list, empty if no models match

---

## Group: Companion

### `tokenpak claude`

Launch Claude Code with tokenpak companion active.

All arguments are forwarded verbatim to the claude binary.

Examples:
  tokenpak claude
  tokenpak claude --budget 5.00
  tokenpak claude --print "Fix the bug"
  tokenpak claude --model claude-sonnet-4-6 --print "Review this PR"

**Flags:**

- `--budget` — Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var
- `ARGS` — Arguments forwarded verbatim to claude

### `tokenpak codex`

Launch OpenAI Codex CLI with tokenpak companion active.

The MCP server and the hooks belong to this one launch:
in shared mode, TokenPak changes no file in CODEX_HOME. The isolated and
workspace modes also write their own home. All other arguments go to Codex.

Examples:
  tokenpak codex
  tokenpak codex --install-only    # set up without launching Codex
  tokenpak codex doctor            # verify installation
  tokenpak codex uninstall         # clean selected home; preserve shared skills in use
  tokenpak codex --budget 5.00
  tokenpak codex "Fix the login bug"
  tokenpak codex --model o3 -s workspace-write

**Flags:**

- `--budget` — Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var
- `--install-only` — Run setup and exit without launching codex; in shared mode this changes no file of Codex
- `--receipt-only` — Launch vanilla Codex and write a no-body receipt without installing or activating companion setup
- `--receipt-out` — Write a no-body accounting receipt for this Codex process
- `--run-id` — Stable run identifier to include in the accounting receipt
- `ARGS` — Arguments forwarded verbatim to codex (or `doctor` / `uninstall`)

#### Opt-in session-only local website preview instruction (pilot example)

This example is **opt-in and session-only**. It is not enabled by default and requires no
changes to global `AGENTS.md`, lifecycle hooks (`hooks.json`), the Codex launcher, proxy,
permissions, defaults, or background daemons. Include it in the opening task prompt of a
single `tokenpak codex` session so a later short follow-up (such as `give me the link to
preview`) inherits it even when Codex was started outside the project directory.

We have not yet tested how reliably a real Codex model follows this text. The tests in this
repository check only the text, the example pages and their server. So check a preview
yourself before you rely on it.

> When I ask to preview a local website, including a follow-up asking for its link, identify the intended project and current changes. Reuse a verified matching server or run the project's approved preview command on loopback with only the necessary isolated resources. Check the exact URL, an expected change and the main interaction before sharing it. Repeat those checks on later link requests. Give me a clickable URL, say how long it should work and how to stop it safely. Respect requests for a file only or no server. If you cannot verify the requested preview, explain the specific blocker and the smallest safe next step. Label any optional export clearly.
>
> Apply these limits:
>
> - A build or test alone does not authorize a persistent service. Keep a requested preview available for the agreed review window. Check that it survives the end of the command. Do not create a scheduled task, an automation or anything else in the user's account to check it later. Say that you did not check it after your answer. Do not promise a lifetime the environment cannot provide.
> - Identify the actual worktree and build. Confirm a visible edit or marker and an interaction such as opening the editable draft. A matching title, HTTP 200 or open port alone is insufficient.
> - Use only necessary local dependencies and sample data. Never publish, expose a parent directory, repurpose another process, kill a port owner or modify production. For a static site, serve only its intended public output if local serving is authorized.
> - If browser navigation, data setup, a budget gate or approval prevents verification, report exactly what was checked and what remains unavailable. Do not bypass the restriction or silently substitute an export. If the user requests no hooks, distinguish automatic hooks from manual tool use and disclose any inability to honor that constraint.
> - Record only the resource identifiers needed for safe cleanup, including process start time, ownership and assigned port. Stop only pilot-owned resources at the agreed end. Reused servers remain under their original owner.

Example session launch (opt-in for one session only):

```bash
tokenpak codex "<paste the whole quoted block above, limits included> Build and preview the local site for a 60-minute review window."
```

Rollback: stop only the preview resources that the pilot session started, then omit the instruction in a fresh session. Normal sessions remain unchanged.

### `tokenpak gemini`

Launch Google Antigravity CLI (`agy`) or Google Gemini CLI (`gemini`)
with the TokenPak companion active.

Auto-detects installed clients (preferring Antigravity `agy` over
Gemini CLI `gemini` when both are installed), registers the companion
MCP server, installs lifecycle hooks, updates GEMINI.md, installs
companion skills, routes Gemini CLI traffic through the local proxy
when healthy, and forwards all other arguments verbatim. Arguments
after `--` always go to the client, never to TokenPak.

Examples:
  tokenpak gemini                              # auto-detect (agy -> gemini)
  tokenpak gemini --client antigravity         # launch Antigravity CLI
  tokenpak gemini --client gemini              # launch Gemini CLI
  tokenpak gemini --install-only               # provision without launching
  tokenpak gemini doctor                       # verify installation
  tokenpak gemini uninstall                    # remove TokenPak config
  tokenpak gemini --budget 5.00 -p "Review PR"
  tokenpak gemini -- doctor                    # pass `doctor` to the client

**Flags:**

- `--client` — Target client: auto (default: antigravity then gemini), antigravity|agy, gemini|gemini-cli, or all (for --install-only/doctor/uninstall)
- `--budget` — Daily spend cap in USD; sets TOKENPAK_COMPANION_BUDGET env var
- `--install-only` — Provision MCP, hooks, GEMINI.md, and skills without launching a client
- `ARGS` — Arguments forwarded verbatim to `agy` or `gemini` (or `doctor` / `uninstall` as the first argument before `--`)

### `tokenpak statusline`

Customize companion footer widgets and presets

**Flags:**

- `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `--width` — Preview width in columns for interactive or show output (default: 120)

**Subcommands:**

- `list`
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
  - `--json` — Output JSON
- `show`
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
  - `--width` — Preview width in columns
- `enable`
  - `WIDGETS` — Widget ID(s) or group name
  - `--mode` — choices: `always`, `alert`
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `disable`
  - `WIDGETS` — Widget ID(s) or group name
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `mode`
  - `WIDGET` — Widget ID or group name
  - `MODE` — Display mode — choices: `always`, `alert`
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `order`
  - `WIDGETS` — Comma-separated widget IDs (e.g. context,cache-ttl)
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `preset`
  - `NAME` — Preset name (minimal, balanced, economics, all)
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)
- `reset`
  - `--client` — Target client override (claude, codex, antigravity, gemini, gemini-cli)

---

## Group: Advanced

### `tokenpak validate`

Check a TokenPak block document: a JSON file with header, metadata and blocks. The TOKENPAK/1.0 text form, Pak files, signed handoffs and configuration files are other formats, and this command does not check them. Exit codes: 0 valid (warnings are allowed), 1 not valid or not readable, 2 wrong usage.

**Flags:**

- `FILE` — Path to the block document (.json)
- `--profile` — Check against the full v1.0 schema for one role: strict (a pack you write), receiver (a 1.x pack you read) or compat (receiver, for a pack with a root _comment). Without it, the basic checks run — choices: `strict`, `receiver`, `compat`
- `--verbose`, `-v` — Show quality hints in addition to errors/warnings
- `--json` — Output validation result as JSON

### `tokenpak diff`

Show context changes

**Flags:**

- `--verbose`, `-v` — Show token counts per block
- `--json` — Output as JSON
- `--since` — Diff from specific time

### `tokenpak stats`

Show live proxy statistics. If the proxy is offline, read up to 100 local receipts.

**Flags:**

- `--local` — Read saved receipts without contacting the proxy
- `--db` — Read a specific monitor database (implies --local)
- `--raw`, `--json` — Output as JSON

### `tokenpak serve`

Start proxy server

**Flags:**

- `--port` — Override TOKENPAK_PORT, the saved proxy port or the default 8766
- `--telemetry` — Start telemetry ingest server
- `--ingest` — Start Phase 5A ingest API server
- `--workers` — Number of uvicorn workers
- `--profile` — Workflow profile for this proxy process (default: TOKENPAK_PROFILE, the saved profile or balanced) — choices: `safe`, `balanced`, `aggressive`, `agentic`, `transparent`, `minimal`
- `--stats-footer` — Print a per-request token-savings receipt (estimated dollars) in the proxy terminal (default: off)
- `--shutdown-timeout` — Seconds to wait for in-flight requests to complete before forcing shutdown (default: 30, or TOKENPAK_SHUTDOWN_TIMEOUT env var)
- `--safe` — Apply legacy safety compatibility settings for this process; does not toggle default HTTP body compaction.

---

## Additional Commands

### `tokenpak activate`

**Flags:**

- `KEY` — Your license key (default: )
- `--email` — Optional email for the license (default: )

### `tokenpak compress`

Make JSON smaller without loss. Text, code and all other content stay as they are.
Shows estimated token savings. Use --raw to pipe just the UTF-8 result.
--lossy shortens other content: it removes lines and says how many. Of exact copies
in a plain array of messages, only the last one stays. Other JSON, and text that
starts like JSON (with [ or {), never loses anything.

The default HTTP proxy does not invoke this body-compaction path.
Use this command explicitly to compress arbitrary content.

Example:
  tokenpak compress < myfile.json
  echo '{"data": "...large JSON..."}' | tokenpak compress --verbose

**Flags:**

- `--file`, `-f` — Input file path (reads from stdin if omitted)
- `--verbose`, `-v` — Preview compressed content
- `--lossy` — Shorten content that is not JSON. Lines get lost
- `--target-tokens` — With --lossy: also cut the result at about N tokens
- `--json` — Output as machine-readable JSON
- `--raw` — Write only compressed UTF-8 content to stdout

### `tokenpak context`

TokenPak Context Toolkit: validate handoff codebooks/schemas, manage content-addressed ctx:// chunks, evaluate multi-arm fidelity gates, test calibrated deferral routing, and verify local context views and advisory projections.

**Subcommands:**

- `pilot`
  - `--csv` — One comparison, anonymized numeric receipts
  - `--header` — Print a blank CSV header
  - `--example` — Print a complete synthetic CSV example
  - `--read-weight` — Model a cached input price relative to fresh input
  - `--output-weight` — Model an output price relative to fresh input
  - `--billed` — Include measured charges in the header or require them when scoring
- `view`
  - `SOURCE`
  - `--sha256` — Require this source digest before selecting
  - `--mode` — default: auto — choices: `auto`, `select`, `errors`, `build`, `changes`
  - `--contract` — JSON file with id, field and keys for select
  - `--patterns` — Consider byte-verified templates for recurring text in auto mode
  - `--cache` — Cache cost assumptions for auto mode with --cl100k
  - `--store` — Opt in to keeping the full source locally for bounded lookup
  - `--scope` — Recipient and workspace scope file
  - `--ttl` — Snapshot lifetime in seconds (default 3600)
  - `--cl100k` — Use optional tiktoken (may fetch vocabulary)
  - `--body-only` — Write only the verified UTF-8 payload to stdout
- `recall`
  - `--store`
  - `--scope`
  - `--ref`
  - `--lines` — Inclusive one-based range, e.g. 5:9
  - `--match` — Literal present in the requested lines
  - `--pointer` — Single JSON value, e.g. /3/version
  - `--contract` — JSON or CSV selector file
  - `--limit` — Maximum returned UTF-8 bytes (default: 16384)
  - `--body-only` — Write only the verified UTF-8 payload to stdout
- `recover`
  - `SOURCE`
  - `--sha256`
  - `--body-only` — Write only the verified UTF-8 payload to stdout
- `forecast`
  - `INPUT` — JSON file containing current and history
- `history`
  - `--log`
  - `--role`
- `evaluate`
  - `--history` — Numeric history file. Repeat for additional files
  - `--at-call` — Score once per ongoing task at this call number
  - `--minimum-calls` — Future calls needed to justify a handoff
  - `--since-ms` — Freeze training before this Unix millisecond and evaluate tasks started since
  - `--adaptive` — Compare forecast methods on earlier sessions
- `progress`
  - `--log` — Native Codex session JSONL
  - `--history` — Earlier task activity from context history. Repeat for additional files
  - `--role`
  - `--plan` — Request-bound output criteria
  - `--adaptive` — Compare forecast methods on earlier sessions
- `verify`
  - `--pak`
  - `--manifest`
  - `--workspace`
  - `--revision`
  - `--session`
  - `--records` — Optional scoped recovery file
  - `--fact-store` — Resolve missing signed facts from this local ctx store
  - `--signature` — Base64 detached Ed25519 signature file
  - `--trust` — Receiver-controlled issuer registry file
  - `--recipient` — Expected receiving client
  - `--receipt-only` — Return a local verification summary without fact text or labels
- `advise`
  - `INPUT` — JSON assumptions file
  - `--log` — Native Codex session JSONL
  - `--history` — Earlier task activity from context history. Repeat for additional files
  - `--role`
  - `--plan` — Request-bound output criteria
  - `--adaptive` — Include an adaptive token estimate without changing routing
  - `--pak`
  - `--manifest`
  - `--workspace`
  - `--revision`
  - `--session`
  - `--records` — Optional scoped recovery file
  - `--fact-store` — Resolve missing signed facts from this local ctx store
  - `--signature` — Base64 detached Ed25519 signature file
  - `--trust` — Receiver-controlled issuer registry file
  - `--recipient` — Expected receiving client
- `status`
  - `--json` — Emit JSON output
- `packcheck`
  - `--json` — Emit JSON output
- `store`
  - `put` — Store a file in the content-addressed ctx:// store
    - `--store` — Path to SQLite ctx store file
    - `--file` — File whose bytes to store
    - `--writer` — Writer agent identifier
    - `--recipient` — Authorized recipient (repeatable)
    - `--kind` — Chunk kind label (default: artifact)
    - `--summary` — One-line Tier-0 manifest summary (default: )
    - `--ttl` — TTL in seconds (default: 86400)
    - `--json` — Emit JSON output
  - `resolve` — Tier-1 selective pull of one chunk by SHA-256
    - `--store` — Path to SQLite ctx store file
    - `--sha256` — Object SHA-256 digest
    - `--recipient` — Requesting recipient agent identifier
    - `--max-bytes` — Maximum allowed chunk size in bytes (default: 16384)
  - `withdraw` — Withdraw an object: revoke the grant of its writer and remove its text
    - `--store` — Path to SQLite ctx store file
    - `--sha256` — Object SHA-256 digest, or ctx:// link
    - `--writer` — Writer that stored the object with `put` or `hook`
    - `--scope` — Scope file of an object stored with `context view --store`
    - `--json` — Emit JSON output
- `eval`
  - `--input` — JSON file with reference, repeat, and candidates arms
  - `--draws` — Bootstrap draws (default 2000) (default: 2000)
  - `--seed` — Bootstrap RNG seed (default: 57001)
  - `--delta` — Non-inferiority margin in percentage points (default: 10.0)
  - `--max-cost-ratio` — Optional G-b max candidate/reference token ratio
  - `--json` — Emit JSON output
- `route-eval`
  - `--input` — JSON file with dev/test features and local/peer correctness
  - `--max-ratio` — Causal per-session escalation cap (default: 0.25)
  - `--json` — Emit JSON output
- `hook`
  - `--store` — SQLite ContextStore DB path
  - `--recipient` — Recipient agent/session ID for ACL
  - `--prompt-json` — JSON file (or '-' for stdin) with static_prefix, task, and chunks[]
  - `--writer` — Writer ID recorded in ctx store (default: hook)
  - `--ttl` — Chunk TTL in seconds (default: 3600.0)
  - `--json` — Emit JSON output

### `tokenpak deactivate`

### `tokenpak features`

Show every feature TokenPak knows about and whether the current license entitles you to use it. Use `tokenpak features explain <feature>` for a single-feature breakdown.

**Flags:**

- `--json` — Emit JSON instead of text
- `--tier` — Filter to a specific tier: free|pro

**Subcommands:**

- `explain`
  - `FEATURE` — Feature key (e.g. T9_replay_system)
  - `--json` — Emit JSON

### `tokenpak help`

Show tier-aware help. Pass a command name for details, or --minimal for compact list.

**Flags:**

- `CMD_NAME` — Command name for detailed help
- `--more` — Show essential + intermediate commands
- `--all` — Show all commands
- `--minimal` — Show compact one-line command list

### `tokenpak home`

Inspect, validate, and migrate the TokenPak home directory. All paths resolve through tokenpak._paths so subcommands honor TOKENPAK_HOME and the canonical ~/.tpk/ boundary.

**Subcommands:**

- `path`
  - `--json`
- `init`
  - `--force` — Overwrite an existing config.yaml; the old file stays as config.yaml.bak
- `validate`
  - `--json`
- `explain`
  - `--json`
- `migrate` — Merge TokenPak state from the legacy ~/.tokenpak/ home into the canonical ~/.tpk/ home. Prints a plan by default; --apply writes it. Databases are merged row by row, files that differ keep the canonical copy with the legacy one saved beside it as <name>.legacy, and every changed target is backed up first. The legacy home is never modified or removed. Refuses while the proxy or a companion session is in use.
  - `--apply` — Write the changes (default: print the plan only)
  - `--dry-run` — Print the plan without writing (this is the default)
  - `--json` — Machine-readable output

### `tokenpak init`

Guided first-run setup wizard: API key, port, vault path.

### `tokenpak integrate`

Show one-step setup instructions for pointing your LLM client at tokenpak.

Examples:
  tokenpak integrate                # list detected clients + SDKs
  tokenpak integrate cursor         # show Cursor setup
  tokenpak integrate claude-code    # show Claude Code setup
  tokenpak integrate --all          # dump instructions for every client

**Flags:**

- `CLIENT` — Client key: claude-code | cursor | cline | continue | aider | codex | antigravity | gemini | openai-sdk | anthropic-sdk | litellm
- `--all` — Show instructions for every supported client
- `--proxy-url` — Override the configured proxy URL in client instructions
- `--apply` — Auto-write config files for the given client (headless / scripted path)
- `--revert` — Restore the most recent backup for the given client (undoes --apply)
- `--tier` — Permission tier to apply with --apply (claude-code / codex only; default: keep current permissions). 'fleet' is the legacy full-bypass alias for both TokenPak launchers and never persists into client config. — choices: `strict`, `standard`, `auto`, `fleet`
- `--yes` — Confirm `--tier auto`, or the legacy `--tier fleet`, without a question
- `--default` — Manage global client default routing via registered HarnessAdapter plugins (on | off | status; built-in legacy clients support status fallback until per-client adapters register); cannot be combined with --apply, --revert, --tier, or --all — choices: `on`, `off`, `status`
- `--allow-shared-writes` — Explicitly consent to writing shared cross-client files (such as ~/.agents/skills or ~/.gemini/GEMINI.md) with --default on
- `--json` — Emit machine-readable JSON output for --default status|on|off

### `tokenpak last`

Read request metadata from monitor.db, newest first. Works offline. Provider cache reuse and explicit compression are reported separately.

**Flags:**

- `--limit` — Show 1 to 100 requests (default: 1)
- `--db` — Read a specific monitor.db file
- `--session` — Filter by exact session ID
- `--model` — Filter by exact model ID
- `--json` — Output as JSON
- `--line`, `--oneline` — One line per request
- `--verbose`, `-v` — Include session ID, provider and cost basis

### `tokenpak license`

**Flags:**

- `--json` — Machine-readable JSON output

### `tokenpak menu`

### `tokenpak plan`

**Flags:**

- `--json` — Machine-readable JSON output

### `tokenpak preview`

Preview compression of input text without sending it (token counts are estimates).

**Flags:**

- `INPUT` — Input text to preview (or reads from stdin)
- `--file` — Read input from file instead of command line
- `--raw` — Show raw compression output (no formatting)
- `--verbose` — Show detailed block breakdown
- `--json` — Output as JSON (machine-readable)

### `tokenpak report`

Generate and display daily savings report.

**Flags:**

- `--markdown` — Output markdown format (for messaging)
- `--json` — Output JSON format

### `tokenpak savings`

Show compression savings summary.

**Flags:**

- `--days` — Rolling window in days (default: 30)
- `--json` — Emit machine-readable JSON output
- `--verify` — Cross-check token counting on the packaged fixture corpus

### `tokenpak vault`

Check the health of your vault index and repair stale or corrupted entries.
The vault index stores compressed context blocks and metadata about requests.

Subcommands:
  repair     Check and rebuild stale vault index entries

Example:
  tokenpak vault repair    # Auto-fix corrupted entries
  tokenpak vault-health repair  # Same via alias

**Subcommands:**

- `repair`

---

