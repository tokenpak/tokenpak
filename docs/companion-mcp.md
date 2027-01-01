# Companion & MCP Setup (First Run)

The **tokenpak companion** runs Claude Code or Codex with tokenpak wired in: a
small set of MCP tools, a per-prompt cost line, an optional daily budget gate,
and direct search over your indexed vault. This page explains what the
companion is, the **exact supported MCP config shape**, how to verify a clean
first run, and what to do if the MCP server ever times out on connect.

The companion is **local-first**: every tool reads and writes on your own
machine. No companion data is transmitted anywhere.

---

## What the companion is

The companion is a launcher. You run:

```bash
pip install tokenpak
tokenpak claude          # launches Claude Code with the companion active
tokenpak codex           # launches Codex with the companion active
```

`tokenpak claude` prints a short startup banner, then execs into your real
`claude` binary with three things already wired in:

- an **MCP server** exposing tokenpak tools (see below),
- a **settings overlay** (permissions + hooks) layered on top of your existing
  `~/.claude/settings.json`, and
- a **system-prompt fragment** describing the tools.

`tokenpak codex` does the equivalent for Codex, registering the same MCP server
through `codex mcp add` so it shows up in `codex mcp list`, and installing its
hook pipeline and an AGENTS.md fragment into the selected Codex home.

### Running more than one Codex session at once

Run as many as you like. `tokenpak codex` uses your existing local Codex
history and does not require exclusive access to it, exactly like running
`codex` directly: Codex keeps its session state in write-ahead-logging SQLite
databases, which coordinate concurrent readers and a serialized writer across
processes. TokenPak does not open Codex's state databases and does not serialize
your sessions. Its journal reads the explicit native JSONL transcript supplied
by lifecycle hooks to retain completed-turn metadata.

Sessions started this way share one history lineage, so each will see work the
others have committed.

Advanced operators can still select an explicit compatibility mode for
diagnostics, recovery, or automation:

```bash
# Stable internal history per project.
TOKENPAK_CODEX_SESSION_MODE=workspace tokenpak codex

# New internal history for one invocation.
TOKENPAK_CODEX_SESSION_MODE=isolated tokenpak codex
```

Unlike the default, `workspace` allows only one session per project at a time —
TokenPak generates and provisions that home, so a second concurrent session in
the same project is refused rather than racing the first one's setup. Use the
default or `isolated` to run several at once.

On native Windows only the default mode works. TokenPak refuses `workspace` and
`isolated` there before it sets up a Codex home. Remove
`TOKENPAK_CODEX_SESSION_MODE` to start Codex.

The MCP server is the same stdio JSON-RPC program in both cases:
`python3 -m tokenpak.companion.mcp.server`. Only the discovery mechanism
differs between clients.

### Codex journal history

SessionStart registers the native session; Stop records native turn IDs, models,
and timestamps using Python's built-in SQLite support. The external `sqlite3`
command is not required for this intake. Repeated hook delivery and transcript
recovery do not duplicate completed turns. Stop is a turn boundary, so it does
not mark the whole session ended.

Full conversation text stays in Codex's native transcript. Journal history does
not supply missing usage totals, completion outcomes, or calibrated forecasts.

To recover an explicitly selected native transcript, save a JSON object with
`session_id` and `transcript_path` in `recovery.json`, then use the interpreter
from the TokenPak installation:

```bash
python -m tokenpak.companion.codex.journal_hook --recover < recovery.json
```

Recovery reports how many completed turns it added. It refuses mismatched
session identities and malformed complete metadata records; an unfinished final record
is left for the next invocation. Verify the result with `journal_read` using
that same native session ID. Recovery preserves existing journal entries and
accounting; it does not mark an unfinished turn complete.

### Cost and daily budget of a session

Claude Code, Codex, Gemini CLI and Antigravity write the provider's token counts
of each request into their session files. The hooks read these counts, price each
request like the proxy does, and store the totals for each session, day and model
in the companion's `budget.db`. They count input, cached input, cache writes and
output.

`tokenpak claude --budget 5`, `tokenpak codex --budget 5` and
`tokenpak gemini --budget 5` set a limit in USD for one day. All sessions of the
day count, of all programs:

- A prompt is refused when the cost of today and the estimate for its first
  request are over the limit. The estimate uses the size of the conversation
  after the last answer, and its cached part has the cache price. For Claude
  Code it also uses the lifetime of the cache: after a long break, the
  conversation is written to the cache again, and this costs more.
- In Claude Code and Codex, a tool call is refused when the cost of today has
  reached the limit. Antigravity stops before its next request to the model. So
  a long turn also stops. Gemini CLI checks the limit only at a prompt.
- If the cost cannot be read, or the limit is not an amount, you see a warning
  and the prompt goes on, as long as the stored cost and the text of the prompt
  alone are below the limit. Codex also shows one when it keeps no file of the
  session.

The cost is an estimate from public prices per token. A plan for Claude, ChatGPT
or Google is not billed in this way.

Subagents:

- Claude Code and Gemini CLI: the cost of subagents is part of the cost of their
  session.
- Codex: a subagent has its own session file. With a budget, its requests count
  at its next tool call; without one, only at a prompt that it gets. So the last
  requests of a subagent can be missing.

Not in the session file, and so not in the cost:

- Claude Code: the request that compacts a conversation, small requests such as
  the one for a title, and all of a session without a file
  (`--no-session-persistence`).
- Gemini CLI: the requests that compress a conversation, also when Gemini CLI does
  it by itself, and requests that failed in the middle.

Codex writes down the requests that compact a conversation, so they count.

The last turn of a session whose program was killed counts only when the session
goes on. For Gemini CLI, this is also true for a last turn that you stopped
during a tool call.

A hook reads at most 256 MiB of the session files. The next hook goes on from
there, so the cost of a longer file is complete after some prompts.

For Codex on Linux and macOS, the commands in `hooks.json` did not change,
except for an installation path with a space or another character that a shell
needs quoted. On Windows the commands now start Python directly. Codex asks you
once to trust a changed command (`/hooks`).

Older versions wrote `bash …` into `hooks.json` on Windows too. There,
`bash` is often the starter of WSL, so each hook failed. `tokenpak codex doctor` finds such
hooks, and also those of a Python environment that does not exist any more.
`tokenpak doctor --fix` repairs them. The hooks of other tools stay at their
place in the file, so you do not have to trust them again.

### Tools the companion exposes

| Tool | What it does |
|---|---|
| `estimate_tokens` | Estimate token count for text or a file. Returns a compact result: token and character counts plus a short estimator disclosure. |
| `session_economics` | Deterministic session trip-computer read: spent tokens/cost, burn, binding runway, guard state, forecast availability. Facts and explicit unknowns only. |
| `check_budget` | Remaining cost budget for this session and today, with an explicit scope note (only TokenPak-routed traffic is counted). |
| `session_info` | Companion status, session stats, and configuration. |
| `journal_write` | Add a note to the session journal (decisions, milestones). |
| `journal_read` | Read journal entries for this or a past session. |
| `load_pak` | Load a Pak (compressed context bundle) from a prior session, or the handoff of a confirmed `tokenpak reroute transfer` by its hold ID (`tpg_...`); omit the session id to list what is available. |
| `load_capsule` | Deprecated legacy alias of `load_pak` (capsule is the pre-rebrand name for a Pak). |
| `prune_context` | Compress verbose tool output / logs to cut token usage. |
| `vault_search` | BM25 search over your indexed vault, top-K with scores. |
| `vault_retrieve` | Fetch the full content of one vault block by id or path. |

**What `verified` means in an answer of `load_pak`.** For a signed handoff, `"verified": true`
says that TokenPak checked the signed manifest: its signature, its end, its scope, and that this
session may claim it. It says nothing about the bytes of the artifacts. `claimed_artifacts` is a
list of references that this session may read now. `resolve_ctx` compares the bytes of a reference
with its SHA-256 when it reads them, and refuses them if they differ. Do not use `verified` as a
proof that an artifact is complete or unchanged.

Cost estimation, budget enforcement, and per-prompt journaling all happen
automatically in the hook pipeline, and every tool call re-sends the
conversation — so the injected guidance tells the model **not** to call tools
for routine accounting. `estimate_tokens` is for a go/no-go decision on very
large content; `check_budget` is for when you actually ask about budget.

On Claude Code, the settings overlay allowlists `mcp__tokenpak-companion__*`,
so companion tools run without permission prompts. On Codex, the launcher
writes no per-tool approval policy; Codex's own approval and sandbox settings
govern tool calls.

### Lean tool profile

Tool schemas are re-sent to the model with every request, so advertising all
ten tools has a recurring token cost. With `TOKENPAK_COMPANION_PROFILE=lean`,
`tools/list` advertises only the core tools — `load_pak`, `prune_context`,
`journal_read`, `journal_write`, `vault_search`, `vault_retrieve` — whose
value justifies that cost; hooks and the CLI cover the rest out-of-band.
Dispatch is never filtered: a call to an unadvertised tool still works.

---

## Supported MCP config shape

You normally do **not** hand-write this: the launcher generates it. The shapes
below are the canonical reference so you can confirm what is being registered
(and reproduce it if you wire a client manually).

### Claude Code

`tokenpak claude` writes an MCP config to
`~/.tpk/companion/run/mcp.json` (the legacy `~/.tokenpak/` home is still
honored when an older install holds state there; `TOKENPAK_HOME` overrides the
location) and passes it to Claude Code via `--mcp-config`:

```json
{
  "mcpServers": {
    "tokenpak-companion": {
      "type": "stdio",
      "command": "/path/to/python",
      "args": ["-P", "-m", "tokenpak.companion.mcp.server"]
    }
  }
}
```

- `command` is the **current interpreter** (`sys.executable`), so the server
  always runs under the same Python that has tokenpak installed.
- `-P` (PYTHONSAFEPATH) keeps the launch directory off `sys.path`. Without it, a
  `tokenpak` directory or symlink in your working directory can shadow the
  installed package as a namespace package and break the server on import.

### Codex

In the default `shared` mode, `tokenpak codex` passes the server to Codex as
`-c` options of that launch and does not change `~/.codex/config.toml`. In the
`isolated` and `workspace` modes it registers the server with `codex mcp add`,
which stores it in the `config.toml` of that Codex home:

```toml
[mcp_servers.tokenpak-companion]
command = "/path/to/python"
args = ["-P", "-m", "tokenpak.companion.mcp.server"]
```

The server arguments include `-P` (safe-path mode — the same cwd-shadowing
guard the Claude Code config uses, described above).

Non-default companion settings — a daily budget, a non-default profile, or an
overridden journal directory — are forwarded as `env` entries on that same
table so the server subprocess sees them.

Registration in a Codex home is idempotent: when
`codex mcp get tokenpak-companion` already succeeds, the launcher leaves the existing entry untouched. To regenerate it
(for example after moving your Python environment), run
`codex mcp remove tokenpak-companion` and launch `tokenpak codex` again.

The launcher writes no tool policy keys: there is no generated
`enabled_tools` list and no per-tool approval table. The advertised tool set
comes from the server's own `tools/list` response at runtime, so it always
matches the registry — including the lean profile's thinner list.

---

## First-run cold start

The MCP server itself starts fast: importing
`tokenpak.companion.mcp.server` is a sub-second operation. Retrieval does not
happen in the server process at all — `vault_search`, `vault_retrieve`,
`prune_context`, and the other proxy-backed tools are thin HTTP calls to the
local TokenPak proxy, which owns the vault index and any heavy, optional ML
backends (`sentence_transformers` / `transformers` / `torch`).

Earlier builds imported `sentence_transformers` at module load, which
transitively pulled in `torch`: a cold import of roughly 13-18 seconds. That
delay could exceed Claude Code's MCP-connect window, so the client reported the
server as a failed setup even though nothing was actually broken.

### The durable fix

Retrieval moved out of the server process entirely: the proxy owns the index,
and the MCP server carries no heavy imports of its own. A fresh
`tokenpak claude` or `tokenpak codex` should connect without tripping the
timeout. No configuration is required to get this behavior; it is the default.

### Safe workaround

If you are on a constrained machine, a cold filesystem cache, or a very tight
client timeout and you still see an MCP connect timeout on the first launch,
raise Claude Code's MCP startup timeout for that session:

```bash
# Claude Code client-side env var; value is in milliseconds.
MCP_TIMEOUT=30000 tokenpak claude
```

This is a **workaround, not a fix**: it only widens the connect window. On
Codex, the equivalent knob is Codex's own `startup_timeout_sec` setting on the
server's `config.toml` entry — the launcher does not set it, and the server's
light startup should not need it.

If you want to skip the MCP server entirely (no tools injected), set:

```bash
TOKENPAK_COMPANION_MCP=0 tokenpak claude
```

---

## Verify the setup

```bash
# Companion + environment health (read-only).
tokenpak doctor

# Codex: end-to-end install verification (registration, hooks, AGENTS.md).
tokenpak codex doctor

# Codex: confirm the server is registered.
codex mcp list        # tokenpak-companion should appear

# Claude Code: in the TUI, run
/mcp                  # tokenpak-companion should be "connected"
```

A connected server plus a clean `tokenpak doctor` means first run succeeded. If
`/mcp` shows the server as failed, re-run with the `MCP_TIMEOUT` workaround
above and, if it then connects, file the slow first-launch so it can be tuned.
The durable path should not need the cushion.

---

## See also

- [Getting Started](getting-started.md) — Day 1 proxy + client setup.
- [Onboarding Guide](onboarding.md) — Day 1 to Day 30 journey.
- [CLI Reference](cli-reference.md) — full command reference.
