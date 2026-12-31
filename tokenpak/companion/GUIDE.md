# tokenpak companion — Integration Guide

## Quick Start

```bash
pip install tokenpak         # or: pip install -e .
tokenpak claude              # launches Claude Code with companion active
tokenpak codex               # launches Codex CLI with companion active
tokenpak gemini              # launches Antigravity (agy) or Gemini CLI (gemini)
tokenpak claude --print "Fix the auth bug in server.py"   # non-interactive
```

### Antigravity & Gemini CLI (`tokenpak gemini`)

`tokenpak gemini` integrates both **Google Antigravity CLI (`agy`)** and
**Google Gemini CLI (`gemini`)** into the TokenPak companion:

```bash
tokenpak gemini                              # auto-detect: prefers agy, falls back to gemini
tokenpak gemini --client antigravity         # explicitly launch Antigravity CLI (agy)
tokenpak gemini --client gemini              # explicitly launch Gemini CLI (gemini)
tokenpak gemini --install-only               # provision MCP, hooks, GEMINI.md, and skills
tokenpak gemini doctor                       # verify installation for detected client(s)
tokenpak gemini uninstall                    # cleanly remove TokenPak config (keeps user data)
tokenpak gemini --budget 5.00 -p "Review PR" # daily budget cap + passthrough flags
```

What `tokenpak gemini` configures per client:

| Surface | Antigravity (`agy` / Desktop / IDE) | Gemini CLI (`gemini`) |
|---|---|---|
| MCP server | `~/.gemini/config/mcp_config.json` (`tokenpak-companion`) | `~/.gemini/settings.json` (`mcpServers.tokenpak-companion`) |
| Lifecycle hooks | `~/.gemini/config/hooks.json` (`SessionStart`, `PreInvocation` budget gate + prior-work recall hints, `Stop`) | `~/.gemini/settings.json` (`SessionStart`, `BeforeAgent` budget gate + prior-work recall hints, `AfterAgent`) |
| Status footer | An interactive launch adds the shared TokenPak row above the built-in line with `statusLine` and `stack_with_default: true`. Disable it with `TOKENPAK_COMPANION_STATUSLINE=0` or `TOKENPAK_STATUS_SURFACE=off`. | Gemini CLI controls its own native footer. The TokenPak formatter supports previews. |
| Window title | Per-session `--settings` overlay (`title`) formatting `📦 [Session Title]` (or `📦 TokenPak Gemini` before a title exists); disable via `TOKENPAK_COMPANION_TITLE=0` | Initial OSC-0 `📦 TokenPak Gemini` on interactive TTY launches |
| Global rules | `~/.gemini/GEMINI.md` (TokenPak block between `tokenpak-companion:begin`/`end` markers) | `~/.gemini/GEMINI.md` (same shared block) |
| Bundled skills | `~/.gemini/config/skills/` | `~/.gemini/skills/` |
| Proxy routing | `TOKENPAK_PROXY_URL` for MCP tools; also routes `GOOGLE_GEMINI_BASE_URL` when `modelProvider: "gemini"` + `GEMINI_API_KEY` are configured | `GOOGLE_GEMINI_BASE_URL` routed to healthy local proxy (preserves inherited overrides) |

Set `TOKENPAK_GEMINI_CLIENT=antigravity|gemini|auto` to pin a default client, or
`TOKENPAK_ANTIGRAVITY_BINARY` / `TOKENPAK_GEMINI_BINARY` for non-PATH executables.

TokenPak changes only what it can prove it wrote:

- In `GEMINI.md` it owns only the block between its
  `<!-- tokenpak-companion:begin sha256=... -->` and `<!-- tokenpak-companion:end -->`
  marker lines, and only while the block's text still matches the digest in the
  begin marker. Text around the block, line endings, examples in code fences,
  and a block you edited are left as they are. When the file ends inside an
  unclosed code fence or HTML comment, TokenPak adds no block (it would not be
  read as rules) and `tokenpak gemini doctor` says why. Uninstall gives your
  file back as it was and deletes `GEMINI.md` only when TokenPak created it.
- In `settings.json`, `mcp_config.json` and `hooks.json` it records the digest of
  each value it writes in `.tpk-companion/<file>.owned.json` beside the file.
  A same-name MCP server or hook that TokenPak did not write, or one you edited
  after install, is never replaced or removed; `tokenpak gemini doctor` reports
  it as a warning. Uninstall removes an emptied `mcpServers`, `hooks` or event
  list, or the whole file, only when TokenPak created it and it is still exactly
  as TokenPak last wrote it; anything you wrote again, restored from a backup or
  left after a failed write is kept.
- Each update holds a lock (`.tpk-companion/<file>.lock`) across read,
  merge and write, so two TokenPak processes never undo each other's change.
  Lock files stay after `tokenpak gemini uninstall`, because removing a lock
  file that another process waits on would break the lock.

Arguments after `--` always go to the client: `tokenpak gemini -- doctor` runs
the client with `doctor`, and `tokenpak gemini -- --install-only` launches it
with `--install-only`. Startup output and `tokenpak gemini doctor` show proxy
and gateway URLs with user info, path, query and fragment redacted; the client
still receives the configured value.

On Windows, TokenPak uses the same home folder as Gemini CLI (`USERPROFILE`).
npm installs Gemini CLI as `gemini.cmd`, which runs through `cmd.exe`; `cmd.exe`
would change or run arguments that hold `"`, `%`, `!`, `^`, `&`, `|`, `<`, `>`,
`(`, `)` or a line break, so `tokenpak gemini` refuses to launch such a client
with them (exit code 2) and sets nothing up.

Checked on Windows 11 with Python 3.13.9 and stand-in `agy` and `gemini`
executables; CI runs the tests on Ubuntu with Python 3.11 to 3.13. It was also
verified against live Antigravity CLI 1.6.0 (`agy.exe` MCP discovery,
`PreInvocation` journaling/budget hooks, and `tokenpak gemini doctor`). It has
not been run against a real Gemini CLI.

The companion starts, prints a startup banner to stderr, then execs into the
`claude` binary with MCP tools, a settings overlay, and a system prompt
fragment already wired in.

The first prompt that you write names the session, for example `📦 Fix the login page`.
Until then the title is `📦 TokenPak Claude` (`Codex`, `Gemini`). A slash command, a short
reply such as `ok` and text that the client writes by itself, such as the notification of
a background task, name no session. A name from `--name` stays. With
`TOKENPAK_COMPANION_TITLE=0`, no prompt names a session.

Interactive Claude and Codex launches include a session footer by
default. Claude and newer versions of Codex show it in their own footer. If Codex cannot
do that, or if you chose another status line in Codex, TokenPak opens a tmux pane on Linux
and macOS, in a private tmux session when needed. Use `--status-surface=off` to disable it. See the
[session forecast guide](../../docs/companion-session-forecast.md) for estimates,
session selection, existing status lines, and disabling the display.

---

## Config Reference

All env vars use the `TOKENPAK_COMPANION_` prefix.  Set them in your shell
profile, `.env`, or CI environment.  Values are read once at launch via
`CompanionConfig.from_env()`.

| Env Var | Default | Description |
|---|---|---|
| `TOKENPAK_COMPANION_ENABLED` | `1` | Master switch. Set `0` to disable companion without removing the launcher. |
| `TOKENPAK_COMPANION_BUDGET` | `0` (unlimited) | Daily budget in USD. Set to e.g. `5.00` to cap daily spend. `0` = no cap. |
| `TOKENPAK_COMPANION_PROFILE` | `balanced` | Preset profile: `lean`, `balanced`, or `verbose`. Controls prune threshold and cost display. |
| `TOKENPAK_COMPANION_STYLE` | `standard` | Response style: `lean` or `standard`. `standard` preserves the host's native style; set `lean` to explicitly opt into dense technical markdown that can cut output tokens. Independent of `PROFILE`. |
| `TOKENPAK_COMPANION_JOURNAL_DIR` | `~/.tokenpak/companion` | Directory for journal database, budget database, and capsule storage. |
| `TOKENPAK_COMPANION_HOOKS` | `1` | Enable/disable the `UserPromptSubmit` hook pipeline (token estimation, cost journaling, budget gate). |
| `TOKENPAK_COMPANION_MCP` | `1` | Enable/disable the MCP server. When disabled, no MCP tools are injected. |
| `TOKENPAK_COMPANION_SHOW_COST` | `1` | Print per-prompt token and cost estimates to stderr (visible in Claude Code TUI). In Codex, also say [when a conversation is nearly full](#when-a-codex-conversation-is-nearly-full). |
| `TOKENPAK_COMPANION_PRUNE_THRESHOLD` | `50000` | Token count above which the hook suggests calling `prune_context`. |

### Profile presets

| Profile | Prune Threshold | Show Cost |
|---|---|---|
| `lean` | 20,000 | yes |
| `balanced` (default) | 50,000 | yes |
| `verbose` | 100,000 | yes |

### Examples

```bash
# $5/day budget, lean profile
export TOKENPAK_COMPANION_BUDGET=5.00
export TOKENPAK_COMPANION_PROFILE=lean
tokenpak claude

# Explicitly opt into dense technical markdown
TOKENPAK_COMPANION_STYLE=lean tokenpak claude

# Custom journal directory (e.g. project-scoped storage)
export TOKENPAK_COMPANION_JOURNAL_DIR=/my/project/.tokenpak
tokenpak claude

# Disable hooks (no cost tracking, no budget gate)
TOKENPAK_COMPANION_HOOKS=0 tokenpak claude
```

---

### Fields of the footer

Use `tokenpak statusline` to customize footer widgets interactively (or script changes
with `tokenpak statusline list|show|enable|disable|mode|order|preset|reset`). Every
subcommand accepts `--client claude|codex|antigravity|gemini-cli` (where `gemini` and
`agy` map to `antigravity`) and writes `footer.json` atomically without mutating live
session state. `tokenpak statusline show` previews per-client Subscription (`Sub`) and
API (`API`) samples following each client's cache and money rules before saving.

Claude Code, the native Codex footer and Antigravity use the same default order.
Two spaces separate the fields. Codex wraps whole fields. Text clients shorten
the cache expiry before dropping lower priority fields when space runs out.
Missing data stays hidden.

```text
TokenPak  a71b0000  context 82%  Cache 99.3%  Hot 51m59s (til 8:20a)  last-sent 7:20a  Sub Session $1498.84
```

`last-sent` shows the local time when TokenPak last allowed a prompt through
its send hook. Antigravity reports each model invocation, including follow-ups
after tools. Replies and redraws leave this time unchanged. A send does not
guarantee a cache hit. The field stays hidden until a send is observed.

The default row combines `connection` and `session-cost` into one field.
`Sub Session $1498.84` estimates what the same usage would cost at API rates.
Your subscription bill can differ. `API Session $1498.84` shows the total the
client reports for API use. Only the display rounds to cents. Accounting
retains the original precision.

When a client supplies only the connection, the label is `Sub Session` or
`API Session`. A narrow terminal first drops the total, then shortens the label
to `Sub` or `API`. If a client does not say how it pays, the row shows `?` and
`session $1.18`. That is so for Claude Code before its first answer and with an
API key, until you set `TOKENPAK_CONNECTION=api`.
To place the connection and total separately, choose different rows or
put another field between them.

Choose fields in `footer.json` in your TokenPak home (`~/.tpk` or the folder in
`TOKENPAK_HOME`). The next redraw uses the change. On Linux and macOS, new
Claude Code launches run the shared Python renderer on each redraw and fall
back to the cached forecast if that command fails. Earlier launches keep
their existing display until you restart them.

`tokenpak gemini` uses the custom status command in Antigravity (`agy`).
The standalone Gemini CLI controls its own native footer. Use
`tokenpak statusline show --client gemini-cli` to preview the TokenPak layout
for that client.

```json
{
  "preset": "balanced",
  "modes": {"rate-limits": "always"},
  "clients": {
    "claude": {
      "items": ["model", "git-branch", "context", "cache-ttl", "session-cost", "guard"],
      "rows": [["model", "git-branch"], ["@default"]]
    }
  }
}
```

- `preset` is `minimal`, `balanced` (the default), `economics` or `all`.
- `items` is your own list, in the order of the line. It counts before `preset`.
- `modes` says for a field that can warn if it shows `always` or only as an `alert`.
- `rows` makes several lines. `@default` stands for the fields that no row names.
- `clients` has the same keys for one client: `claude`, `antigravity` or `codex`.

For one session, set `TOKENPAK_FOOTER_ITEMS` (names with commas, or `none`) or
`TOKENPAK_FOOTER_PRESET`. They count before the file. A field without a value
shows nothing. If a line of your choice is too long for the terminal, TokenPak
leaves out whole fields. It ignores what it cannot read in `footer.json` and does not
change the file.

| Field | What it shows |
|---|---|
| `brand` | the name TokenPak |
| `session-id` | the start of the session ID |
| `model` | the model of the session |
| `cwd` | the working folder |
| `git-branch` | the Git branch of the working folder |
| `context` | how full the context window is |
| `long-context` | the tokens of a long context window (only as a warning) |
| `cache-hit` | the share of the last prompt from the cache |
| `cache-ttl` | when the prompt cache expires |
| `connection` | Sub / API identifies a plan or an API key |
| `last-sent` | local time of the last send observed by TokenPak |
| `cache-saved` | what the cache saved on the last request, at list prices |
| `session-cost` | session total rounded to cents (Sub Session estimates equivalent API cost) |
| `proxy-cost` | the session cost that the proxy recorded |
| `burn-rate` | cost or tokens per turn |
| `runway` | turns until a limit stops the session |
| `forecast` | the likely remaining cost or tokens |
| `guard` | the state of the guard (only as a warning) |
| `daily-budget` | today's cost and the daily budget |
| `advisory` | advice to start a new session (only as a warning) |
| `rate-5h` | the 5-hour limit of the plan (only as a warning) |
| `rate-7d` | the weekly limit of the plan (only as a warning) |
| `rate-other` | other limits of the plan (only as a warning) |
| `request-health` | requests that failed in this session (only as a warning) |
| `proxy-status` | if the client goes through the proxy (only as a warning) |
| `recall` | if the journal has entries |
| `update-pending` | an update that is ready for the next start (only as a warning) |

`rate-limits` stands for the three fields that start with `rate-`.

`connection` shows how the client pays: `Sub` for a plan, `API` for an API key, and
`?` if the client does not say it. `Sub·credits` is a Claude plan above its limit,
where usage credits pay. `API·Bedrock`, `API·Vertex` and `API·Foundry` are Claude Code
on the account of that cloud. `TOKENPAK_CONNECTION=subscription` or `api` sets it.
All presets include `connection`.

The payment method also determines how the footer displays cost and cache time.

- Other subscription estimates such as the daily budget and cache savings
  use `API-equiv` to identify values calculated at API rates.
- `cache-ttl` follows the cache rules of that way to pay. `≥` marks a time that the
  provider keeps the cache at least, and `~` a guess from the settings:
  - Claude Code 2.1.251 and later gives the end of its cache, and that counts. Before
    its first answer, the footer uses its settings: one hour on a plan, five minutes
    with an API key or usage credits, or what `FORCE_PROMPT_CACHING_5M`,
    `CLAUDE_CODE_PROMPT_CACHE_TTL` or `ENABLE_PROMPT_CACHING_1H` choose. If it does
    not know how Claude Code pays and no setting names a time, it shows `unknown`.
  - Codex with an API key keeps a cache at least 30 minutes on newer models, and each
    read moves that end. A cache of 12 hours counts from its write, and a read keeps it
    at least 30 minutes more. For a ChatGPT
    sign-in, OpenAI gives no time, so the footer shows no clock. The launchers ask
    `codex login status` once at the start, and keep only the kind of sign-in.
  - Antigravity gives no time either.
  - A change of the model or of the reasoning effort in Codex makes the cache cold.

When the client reports an expiry, TokenPak uses it. Otherwise, TokenPak can
use proxy timings or `TOKENPAK_CACHE_TTL` on supported connections. A Codex
ChatGPT sign-in and Antigravity never get a countdown from an override.

`proxy-cost`, `burn-rate`, `runway`, `forecast`, `guard`, `advisory` and
`request-health` read the status that TokenPak records for a session. No part of
TokenPak records it yet for Claude Code on Windows and for Antigravity, so these
fields stay empty there. On Linux and macOS, `tokenpak claude` records it. For now
`proxy-status` names only a client that does not use the proxy. `cache-saved` needs a
model with a price for cache writes in the price list, and no Gemini model has one.

### The footer of Codex

The MCP server of the companion offers the same fields as a status line of Codex.
`tokenpak codex` selects it for the session if your Codex has this function (tested with
0.179.0). It does not change your Codex settings.

- If you chose a status line in Codex (`tui.status_line` or `tui.status_line_provider` in
  your settings, in a profile, in the project or with `-c`), Codex shows that one. For one
  launch, `--status-surface=native` selects the TokenPak footer instead. It does not
  replace a status line that you name with `-c` in the same command.
- In a session, `/statusline` and **Choose a status line provider** change it. Codex
  stores that choice for later sessions.
- `--status-surface=off` or `TOKENPAK_CODEX_STATUSLINE=0` switches it off. The variable
  can also be in the `env` table of the MCP server in your Codex settings.
- Codex asks for the footer again each second, so a change of `footer.json` shows at
  once. `tokenpak codex` gives `TOKENPAK_HOME`, `TOKENPAK_FOOTER_ITEMS` and
  `TOKENPAK_FOOTER_PRESET` to the MCP server for the session. Codex alone does not.
- A row that is too long for the terminal goes on in the next line. No field is left out.
- If a thread worked while another one was on the screen, the footer shows no cache time
  for it when you come back. The time is there again after the next answer.
- With a ChatGPT sign-in, Codex shows `Cache no documented expiry`. An API
  connection can show a minimum cache lifetime marked with `≥`.
- `session-cost` shows dollars or credits if Codex reports them. `cache-saved` stays
  empty, because Codex reports no figures for a single request.
- With `--no-alt-screen`, Codex shows only one line of the footer.

### When a Codex conversation is nearly full

In a session that `tokenpak codex` started, TokenPak tells you when the conversation holds
80% of the tokens that Codex can use for it, and again at 90%. You see each text once, with
your next prompt. After Codex shortened the conversation, both can come again.

The numbers are the ones that Codex wrote for the last answer (tested with the records of
Codex 0.180.0). TokenPak does not use the limits of a provider for this text. A Codex
version that does not write a usage record for each answer never shows it.

- It stops nothing, sends nothing and sets no limit. Codex still decides when it shortens
  the conversation.
- Nothing moves to a new session without your yes.
- There is no text if TokenPak is not certain. Examples are a missing number, another model
  than in the last answer, a fork, a resumed session, a turn that you stopped, or a
  conversation that Codex just shortened. It can come again after the next answer.
- `TOKENPAK_COMPANION_SHOW_COST=0` switches it off, together with the cost lines.

## Permission tiers and launcher defaults

TokenPak manages client permissions through one tier abstraction that fans
out per client. Two deliberately separate concepts — do not conflate them:

- **Persistent trust level** — the tier written into the client's own
  config. It changes how the client behaves on *every* launch, however it
  is started.
- **Launcher permission default** — a per-client TokenPak-owned mode in
  `~/.config/tokenpak/permissions.toml`, consumed only by `tokenpak claude`
  / `tokenpak codex`. Non-inherit modes inject session arguments at launch.
  They never modify client config, and launching a client directly is
  unaffected.

| Tier | Claude Code (`settings.json`) | Codex (`config.toml`) | Use case |
|---|---|---|---|
| `strict` | `permissions.defaultMode = "default"` | `approval_policy = "on-request"`, `sandbox_mode = "read-only"` | Exploring, untrusted code |
| `standard` *(default)* | `permissions.defaultMode = "acceptEdits"` | `approval_policy = "on-request"`, `sandbox_mode = "workspace-write"` | Day-to-day interactive |
| `auto` | `permissions.defaultMode = "bypassPermissions"` | `approval_policy = "never"`, `sandbox_mode = "workspace-write"` | Isolated Claude environment; trusted Codex workspace |

Launcher defaults form a separate matrix:

| Launcher mode | Claude Code launch argument | Codex launch argument | Effect |
|---|---|---|---|
| `inherit` *(default)* | none | none | Use client config and managed policy |
| `approval-bypass` | unsupported (Claude's bypass mode is a full bypass) | `--ask-for-approval never` | Disable Codex prompts; keep configured sandbox limits |
| `sandbox-bypass` | unsupported (fails without changing state) | `--sandbox danger-full-access` | Disable Codex sandbox; keep approval policy |
| `full-bypass` | `--dangerously-skip-permissions` | `--dangerously-bypass-approvals-and-sandbox` | Disable local approvals and sandbox/permission checks |

### Commands

```bash
tokenpak permissions show                       # tiers + launcher defaults
tokenpak permissions show --json                # one machine-readable object
tokenpak permissions set auto --yes             # both clients
tokenpak permissions set strict --client codex  # one client
tokenpak permissions launcher approval-bypass --client codex
tokenpak permissions launcher sandbox-bypass --client codex
tokenpak permissions launcher full-bypass --client both --yes
tokenpak permissions launcher inherit --client codex
tokenpak permissions set fleet                  # legacy: full-bypass for both
tokenpak permissions reset                      # reset tiers + all launcher defaults
tokenpak integrate claude-code --apply --tier auto --yes   # tier at integrate time
```

Notes:

- Every **client-config tier write** is additive with a backup first
  (`settings.json.bak.<timestamp>` for Claude Code, `config.toml.bak` for Codex).
  `permissions.allow` / `deny` /
  `ask` arrays, env blocks, profiles, MCP config and comments are preserved.
  Launcher defaults use a separate atomic TokenPak state file and do not edit
  either client config.
- `permissions reset` is **scoped**: it removes only TokenPak-managed tier
  keys and resets launcher defaults to `inherit`. It never restores from a
  `.bak` (which could clobber later user edits). `permissions launcher inherit`
  changes only the selected launcher default and leaves persistent tiers alone.
- The tier `auto` and every non-inherit launcher mode require a default-no
  confirmation; non-interactive callers must pass `--yes`. `--yes` never suppresses the warning. Every
  affected launch prints the resolved mode, exact arguments, risk boundary,
  managed-policy caveat, and reset command to stderr.
- Explicit permission arguments supplied for one invocation, including Codex
  `--yolo` and relevant `-c/--config` overrides, take precedence over the
  stored launcher default, avoiding conflicting duplicate options.
- Launcher modes compose with persistent client configuration. For example,
  Codex `auto` (`approval_policy=never`) plus `sandbox-bypass` is effectively
  full bypass. Configuration and launch warnings call out this cross-product.
- Claude Code partial launcher modes are intentionally unsupported. Upstream
  documents `--permission-mode bypassPermissions` as equivalent to
  `--dangerously-skip-permissions`, so TokenPak exposes it only as
  `full-bypass`: <https://code.claude.com/docs/en/permission-modes>.
- Invalid or unsupported stored values fail closed to `inherit` and appear as
  warnings in `permissions show` and `doctor`.
- A managed administrator policy, wrapper, container, or host security layer
  can still constrain or reject a launch. TokenPak launcher defaults cannot
  override those outer controls.
- The state file includes warning comments beside `[launcher.modes]` so the
  risk remains visible during direct configuration review.
- `permissions set fleet` is a compatibility alias, not a persistent tier.
  It and `integrate --tier fleet` set `full-bypass` for both launchers.
  The alias rejects a narrower `--client`; per-client setup should use
  `permissions launcher <mode>`.
- The env var `TOKENPAK_CODEX_BYPASS_APPROVALS_AND_SANDBOX` remains the
  Codex-side full-bypass compatibility override for older automation.

---

## Memory sources — bring your own knowledge base

### Choose one recall store

| Situation | Preferred store |
|---|---|
| The host already retains session or project memory | Native memory |
| Cross-tool handoff or a host without native memory | Journal / Pak |

Start from the current conversation and source. When a needed prior fact is
missing, retrieve it from suitable native memory, an identified Pak, or the
journal. Batch related Pak IDs with `include_journal` when journal context is
needed. Persist each fact in one store only; do not duplicate the same briefing
across native memory and a Pak.

The companion can surface lessons from your own Markdown notes, not just its
built-in memory schema. Any folder of `.md` / `.markdown` files works (scanned
recursively) — no special directory layout is required.

**Tell the companion where your notes live** with the
`TOKENPAK_COMPANION_MEMORY_DIRS` environment variable. It accepts an
OS-path-separator- or comma-separated list; `~` is expanded; missing or empty
entries are dropped (never fatal):

```bash
export TOKENPAK_COMPANION_MEMORY_DIRS=~/notes:~/work/journal
```

The configured directories are parsed into `CompanionConfig.memory_dirs` and
reported by the `session_info` MCP tool, which also surfaces a hint when no
memory source is set — so an empty result is self-explaining.

**Ingest with the library API.** `ingest_from_dir` ingests a single directory;
`ingest_sources` orchestrates every configured source and returns a per-source
status report:

```python
from tokenpak.companion.config import CompanionConfig
from tokenpak.companion.memory.decision_memory import DecisionMemoryDB
from tokenpak.companion.memory.lesson_ingest import ingest_from_dir, ingest_sources

db = DecisionMemoryDB()

# Ingest a single directory of notes
n = ingest_from_dir("~/notes", db)

# Or ingest every directory from TOKENPAK_COMPANION_MEMORY_DIRS, with status
cfg = CompanionConfig.from_env()
report = ingest_sources(db, memory_dirs=cfg.memory_dirs)
# -> {"total": int, "sources": [{"path", "kind", "ingested", "reason"}, ...]}
```

Lessons are extracted from the `## Lessons Learned` / `## Notes` /
task-summary sections of each file. Missing or unreadable files are skipped,
never fatal.

---

## MCP Tools Reference

When the companion is active, Claude Code gains the MCP tools below, served by
`tokenpak.companion.mcp.server`.  The server runs as a stdio MCP process.

Tool schemas are re-sent to the model with every request. Under
`TOKENPAK_COMPANION_PROFILE=lean` the server advertises only the core tools
(`load_pak`, `prune_context`, `journal_read`, `journal_write`, `vault_search`,
`vault_retrieve`); accounting and diagnostic tools stay callable if a client
invokes them, but their schemas no longer ride every request. Hooks cover
cost estimation and budget enforcement out-of-band in all profiles.

| Tool | Description |
|---|---|
| `estimate_tokens` | Estimate token count for inline text or a file path. Cost tracking is automatic via hooks — reserved for go/no-go decisions on very large content, not routine bookkeeping. |
| `session_economics` | Read the deterministic session trip-computer: spent tokens/cost, burn, binding runway, guard state, and forecast availability. Read-only facts and explicit unknowns — no recommendations. |
| `check_budget` | Return remaining cost budget for this session and today. The pre-send hook enforces the budget automatically; agents call this only on explicit user request. |
| `load_pak` | Load one or more Paks from prior sessions. Use `session_ids` with `include_journal` to retrieve related context together; omit IDs to list available Paks. |
| `load_capsule` | Deprecated legacy alias of `load_pak` — same behavior and parameters. Kept so existing configs and hooks continue to work. |
| `prune_context` | Compress verbose text (large tool outputs, error logs) by keeping the beginning and end and eliding the middle. Default target: 2,000 tokens. |
| `journal_read` | Read a named session journal. An omitted or empty `session_id` reads the current session, or lists recent sessions with stats when unbound. |
| `journal_write` | Save a note, decision, or milestone to the current session journal for recall in future sessions. |
| `session_info` | Return companion version, session ID, call count, config summary, and session cost/request counts. |
| `vault_search` | Search indexed vault blocks with BM25 and return block IDs, relevance scores, paths, and token metadata. |
| `vault_retrieve` | Fetch full vault block content and metadata by exact `block_id` or by path substring. |
| `check_reroute` | Evaluate continue-vs-cold-start session economics (cache warmth, TTL cliff, topic drift) via `/v1/messages/reroute` and optionally emit a Handoff Pak. |
| `cache_audit` | Run read-only prompt-cache forensics over recent proxy traffic (`/v1/cache-audit`): hit rate, net savings, and top invalidation causes. |
| `resolve_ctx` | Tier-1 selective pull for a content-addressed `ctx://<sha256>` artifact from the local TokenPak `ContextStore` with recipient ACL and SHA-256 verification. `offset` and `length` read a large one in parts. |

`vault_search` and `vault_retrieve` are relevance-ranked BM25 search/retrieval
over indexed vault blocks. They are not structured Pak or PakRecall recall.

### Tool parameters

**`estimate_tokens`**
```json
{ "text": "...", "file_path": "..." }   // one of text or file_path
```

**`load_pak`** (legacy alias: `load_capsule`)
```json
{ "session_id": "abc123" }   // omit to list available Paks
```

```json
{ "session_ids": ["abc123", "def456"], "include_journal": true }
```
For a signed handoff, `"verified": true` in the answer covers the signed manifest, its scope and
the authorization of this session. It does not cover the bytes behind `claimed_artifacts`.
`resolve_ctx` compares those with their SHA-256 when it reads them, and refuses them if they
differ.

**`prune_context`**
```json
{ "text": "...", "max_tokens": 2000 }   // max_tokens is optional
```

**`journal_read`**
```json
{ "session_id": "abc123", "entry_type": "user", "limit": 20 }   // all optional
```
Valid `entry_type` values include `auto`, `user`, `milestone`, `handoff`, and
`cost`.

**`journal_write`**
```json
{
  "content": "Decision: retain the current schema. Reason: existing storage supports the required record. Next: verify recovery.",
  "entry_type": "milestone",
  "references": ["docs/decision.md", "test:semantic-journal-round-trip"]
}
```

`entry_type` defaults to `user`; use `milestone` for a durable decision,
changed constraint, verified outcome, or blocker, and `handoff` at a recovery
boundary. `references` is optional and is returned by `journal_read`.
Identical records are stored once.

**`vault_search`**
```json
{ "query": "cache policy", "limit": 5 }
```
Returns matching block IDs with relevance scores, source paths, token counts,
and short snippets. `limit` defaults to 5 and is capped at 20.

**`vault_retrieve`**
```json
{ "block_id": "docs/cache-policy" }
```
```json
{ "path": "cache-policy.md" }
```
Returns one block's `content` plus metadata such as `block_id`, `path`,
`source_path`, `tokens`, and `resolution`.

**`check_reroute`**
```json
{ "prompt": "Switch to Kubernetes ingress debugging", "horizon_turns": 5 }
```

**`cache_audit`**
```json
{ "hours": 24, "model": "claude-sonnet-4-6" }
```

**`resolve_ctx`**
```json
{ "sha256": "ctx://<64-hex-sha256>", "max_bytes": 16384 }
{ "sha256": "ctx://<64-hex-sha256>", "offset": 16384 }
```

---

## Budget Setup

The companion tracks spend in two windows: **session** (since `tokenpak claude`
launched) and **daily** (across all sessions today, persisted to SQLite).

### Setting a daily cap

```bash
export TOKENPAK_COMPANION_BUDGET=5.00   # $5.00/day
tokenpak claude
```

When the daily total reaches the cap, the `UserPromptSubmit` hook **blocks** the
next send and prints:

```
tokenpak: budget exceeded ($5.00 / $5.00 daily)
```

Claude Code surfaces this as a blocked prompt with the reason string.

### Checking budget interactively

Ask Claude to call the `check_budget` tool, or use `session_info`:

```
> check_budget
> session_info
```

### Model cost estimates

The companion uses a simplified cost table (per 1M tokens):

| Model tier | Input | Output | Cached input |
|---|---|---|---|
| `opus` | $15.00 | $75.00 | $1.50 |
| `sonnet` | $3.00 | $15.00 | $0.30 |
| `haiku` | $0.80 | $4.00 | $0.08 |

These are estimates.  The proxy's telemetry database is the source of truth for
actual billing.

---

## Capsule Management

Capsules are compressed session summaries (~500–2,000 tokens) built from
transcript content.  They let you inject past-session context without loading
the full transcript.

### Storage location

Capsules are stored as Markdown files in:
```
~/.tokenpak/companion/<session_id>.md    # default journal dir
```

Override with `TOKENPAK_COMPANION_JOURNAL_DIR`.

### Listing Paks

```
> load_pak    # omit session_id → lists 10 most recent
```

### Loading a capsule

```
> load_pak with session_id "2026-04-14-abc123"
```

The capsule is returned as a Markdown block with sections:
- **Context:** — what the session was about
- **Decisions:** — decisions made and why
- **Artifacts:** — files written or modified
- **Action items:** — outstanding work
- **Insights:** — surprising findings, gotchas

### After a compaction

Claude Code and Codex replace the older part of a long conversation with a summary. The
text of a loaded Pak is gone then. If you started the client with `tokenpak claude` or
`tokenpak codex`, TokenPak tells the model after each compaction:

- the IDs of up to 8 Paks that this session loaded
- how many milestones and handoffs it wrote to the journal, and when the last one was

The model can then read them again with `load_pak` and `journal_read`. TokenPak sends only
IDs, counts and a time, and no stored text. Without such entries, or with
`TOKENPAK_COMPANION_ENABLED=0`, it sends nothing. Gemini CLI has no event for this.

### Capsule anatomy

A capsule is built automatically when the session ends (via the transcript
parser in `tokenpak.companion.capsules.builder`).  It extracts structure from
the `.jsonl` transcript without an LLM call — deterministic and free.

---

## Disk footprint and retention

Everything the companion writes outside its package directory lives under the
journal directory (`~/.tokenpak/companion/` by default, overridable with
`TOKENPAK_COMPANION_JOURNAL_DIR`).

| Path | Holds | Growth | Auto-pruned |
|---|---|---|---|
| `codex/sessions/<id>/` | Per-session Codex home — the isolation boundary for `tokenpak codex` | Tens of MB per session | **Yes** — see caps below |
| `codex/workspaces/` | Per-workspace Codex state | Moderate | Yes, with its session |
| `journal.db` | Session and entry history | A few MB | **No** — see below |
| `journal.db.nonempty` | First-entry marker read by the pre-send hook's recall hint (an initialized-empty journal never hints) | Zero bytes | No |
| `recall.db` | Recall index | Small | No |
| `budget.db` | Spend and budget history | Small | No |
| `capsules/` | Session Paks (Markdown; legacy dir name) | ~2–10 KB each | No |
| `run/` | Shared markers plus per-launch `launch-*` config — MCP, settings, prompt fragment | Small per launch | No |

### Codex session-home retention

Session homes are the largest consumer, so they are the only tree with an
automatic sweep. Three caps apply, and homes are evicted when **any** is
exceeded:

| Cap | Value |
|---|---|
| Maximum homes retained | 5 |
| Maximum age | 7 days |
| Maximum total size | 500 MB |

`tokenpak doctor` reports current usage against all three. The sweep is
conservative by design: it takes a lock, quarantines before deleting, and
writes a receipt, so an interrupted sweep never half-deletes a home.

### What is deliberately not auto-pruned

`journal.db` and `capsules/` are the substrate for `journal_read`,
`load_pak`, and cross-session recall — they are memory, not cache. Deleting
them reclaims very little space and permanently removes the history those
features read. They are left under your control rather than swept.

### Reclaiming space manually

```bash
tokenpak doctor                      # current usage against every cap
du -sh ~/.tokenpak/companion/*       # what is actually large

rm -rf ~/.tokenpak/companion/codex/sessions/<id>    # one session home
rm ~/.tokenpak/companion/budget.db                  # resets spend history
```

Removing a session home only costs the ability to resume that Codex session.
Removing `journal.db` or `capsules/` costs recall of past sessions.

---

## Troubleshooting

### MCP tools not available in Claude Code

The MCP server only loads if `--mcp-config` is passed at launch.  Always start
via `tokenpak claude`, not directly with `claude`.

Check: `TOKENPAK_COMPANION_MCP` must not be `0`.

### `claude: command not found`

`tokenpak claude` execs the `claude` binary.  Ensure Claude Code CLI is
installed and on `PATH`:
```bash
which claude    # should return a path
claude --version
```

### MCP server not showing in session

Run with verbose output to see the startup banner and MCP config path:
```bash
tokenpak claude 2>&1 | head
```
The banner prints: `tokenpak: companion ready (balanced, no budget cap)`.

If the banner appears but tools are missing, check that `claude` recognizes the
`--mcp-config` flag (requires Claude Code ≥ the version that added MCP stdio
support).

### Budget gate blocking sends unexpectedly

Check the current daily total:
```
> check_budget
```
To clear the daily counter, delete the budget database:
```bash
rm ~/.tokenpak/companion/budget.db
```

### `load_pak` returns no Paks

Capsules are built from the session transcript.  If the transcript file was
not written (e.g. non-interactive `--print` mode), no capsule is created.

Check: `ls ~/.tokenpak/companion/*.md`

### Module override not taking effect

`TOKENPAK_COMPANION_PROFILE` is read once at launch.  Changing it mid-session
has no effect.  Restart `tokenpak claude` after changing env vars.
