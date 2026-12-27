# MOD-15 / PR-2.3 (`#919`) Offline Real-Codex Comparison & Qualification Evidence

This record captures executed, non-skipped offline comparison evidence for the
Codex opt-in adapter (`CodexHarnessAdapter`, `windows_launcher`, `launcher`,
`hook_runner`, and harness rollback hardening) against a real locally installed
Codex CLI binary and ephemeral loopback HTTP providers.

## Environment & Isolation

| Field | Observed value |
| --- | --- |
| Codex CLI | `codex-cli 0.180.0` |
| Python | `3.12.11` |
| Platform | `Windows 11 (10.0.26300)` (`win32`) |
| Rebase parent | `98f76fccd99e82d16dcfe146cae9fc1dfcaca5a8` |
| Network mode | Offline loopback only (`127.0.0.1:<ephemeral>`, never port `8766`); egress `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` pointed at a closed loopback port with `NO_PROXY=127.0.0.1,localhost` |
| Credentials | Synthetic offline dummy key only (`cli_auth_credentials_store="file"`); no real credentials read or used |
| Homes | Strictly disposable temporary `CODEX_HOME`, `TOKENPAK_HOME`, `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, deleted immediately after each run |

## Closed MOD-15 / PR-2.3 / CPV-05 Gaps

1. **Downgrade marker-erasure & rollback hardening (`227deda0` compatibility):**
   - When a client target already has an unresolved preservation entry in
     `companion/harnesses/preserved.json`, a subsequent `apply_edit_plan()` now
     persists `"exact_restore_allowed": false` alongside
     `"restore_latest_while_preserved": true` in the target's manifest entry
     (while untouched sibling targets continue to record
     `"exact_restore_allowed": true`).
   - Current readers restore the latest cycle's backup safely while reporting
     `status="preserved"`, emitting recovery warnings, exiting with code `1`
     (`ok: false`), and retaining the `preserved.json` marker.
   - Verified directly against an extracted archive of historical reader
     `227deda0`: when `227deda0` reverts a later opt-in on an
     already-preserved target, `227deda0` restores the untouched sibling
     (`clean.json`) byte-for-byte, leaves the edited file (`first.json`)
     untouched with `status="preserved"` and warning, and **retains**
     `first.json` in `preserved.json` so re-upgrading to current code still
     reports incomplete rollback (`exit 1`, `ok: false`). Only `227deda0` was
     tested as a downgrade reader; other historical revisions remain untested.
   - `tokenpak doctor` (`harness_preserved_rollback` warn / `harness_preserved_state`
     fail on corrupt state + `preserved_harness_targets` in `--json`) and
     `tokenpak integrate <client> --default status` now distinguish full revert
     from partial preserved rollback cleanly.
2. **Packaged CLI usage parity (`tokenpak/core/registry/commands.json`):**
   - `integrate` usage updated to
     `/tokenpak integrate [client] [--default on|off|status] [--allow-shared-writes] [--json] [--apply|--revert] [--proxy-url URL]`.
   - `doctor` usage updated to
     `/tokenpak doctor [--fix] [--json] [--verbose] [--lifecycle]`.
3. **Windows `TOKENPAK_SESSION_DIR` alias parity:**
   - `tokenpak/companion/codex/windows_launcher.py` now sets both
     `TOKENPAK_COMPANION_SESSION_DIR` and `TOKENPAK_SESSION_DIR` in the child
     environment to the same existing launch session directory.
   - `tokenpak/companion/codex/_mcp_env.py` now passes both
     `mcp_servers.tokenpak-companion.env.TOKENPAK_COMPANION_SESSION_DIR` and
     `mcp_servers.tokenpak-companion.env.TOKENPAK_SESSION_DIR` across both
     shared and native Windows launchers (matching `CodexHarnessAdapter`).
4. **`SessionStart` `additionalContext`, revocation, disablement, and denial:**
   - Verified `hook_runner.handle("SessionStart", ...)` preserves pre-existing
     `additionalContext` alongside TokenPak companion rules when
     `TOKENPAK_CODEX_RULES_VIA_HOOK=1`, omits rules while preserving existing
     `additionalContext` on revocation, emits nothing when
     `TOKENPAK_COMPANION_ENABLED=0` or `source="clear"`, and exits `2` with
     `decision="block"` (`UserPromptSubmit`) / `permissionDecision="deny"`
     (`PreToolUse`) when over daily budget.
5. **CPV-05 guidance preservation:**
   - Verified user level-two headings (`## My Team Rules`) directly following
     TokenPak's managed companion block survive install, refresh, upgrade,
     `--default on` / refresh / `--default off`, and uninstall byte-for-byte,
     including live delivery of both sections through real `codex-cli 0.180.0`.

## Real Codex (`codex-cli 0.180.0`) Offline Comparison Results

### Plain vs Wrapped vs Disabled vs Post-Revocation Matrix

| Phase | Launch path | Observed HTTP target | `X-TokenPak-Session` header | Seeded disposable `CODEX_HOME` files (`config.toml`, `AGENTS.md`, `hooks.json`, `auth.json`) | `hooks.state` / `codex.pid` written |
| --- | --- | --- | --- | --- | --- |
| Before opt-in | Plain `codex exec` | Plain loopback provider `/v1/responses` only | Absent | Byte-identical | Neither |
| Per-launch opt-in (adapter) | `CodexHarnessAdapter.launch_plan()` + `materialize_launch_plan()` -> real `codex` | Wrapped loopback provider `/v1/responses` only | `mod15-real-codex-01` | Byte-identical | Neither |
| Per-launch opt-in (Windows launcher) | `windows_launcher.main()` -> real `codex` | Wrapped loopback `/health` + `/v1/responses` only | N/A (`tokenpak_local` route) | Byte-identical | Neither |
| Opt-out / disabled | `CodexHarnessAdapter.launch_plan()` with `TOKENPAK_COMPANION_ENABLED=0` and stale `TOKENPAK_CODEX_RULES_VIA_HOOK=1` | Zero hook/MCP overrides; stale flag in `env_removals` | N/A | Byte-identical | Neither |
| After revocation | Plain `codex exec` following wrapped runs | Plain loopback provider `/v1/responses` only (zero cross-bleed) | Absent | Byte-identical | Neither |
| Global `--default on` / `--default off` | `apply_edit_plan()` -> real `codex exec` -> `revert_adapter_state()` -> real `codex exec` | Plain loopback `/v1/responses` receives both user H2 rules + managed block while on; user H2 rules only after `--default off` | Absent | Restored byte-identical after `--default off` | Neither |

### Live `codex-cli 0.180.0` `app-server` `hooks/list` Parity

All 5 session-flag hook declarations emitted by `CodexHarnessAdapter.launch_plan()`
were verified against live `codex app-server` `hooks/list`:

| Hook event | Live `codex-cli 0.180.0` key | `source` | `trustStatus` | Exact SHA-256 match with `CodexHarnessAdapter` |
| --- | --- | --- | --- | --- |
| `SessionStart` | `C:\<session-flags>\config.toml:session_start:0:0` | `sessionFlags` | `untrusted` | Yes |
| `UserPromptSubmit` | `C:\<session-flags>\config.toml:user_prompt_submit:0:0` | `sessionFlags` | `untrusted` | Yes |
| `PreToolUse` | `C:\<session-flags>\config.toml:pre_tool_use:0:0` | `sessionFlags` | `untrusted` | Yes |
| `PostToolUse` | `C:\<session-flags>\config.toml:post_tool_use:0:0` | `sessionFlags` | `untrusted` | Yes |
| `Stop` | `C:\<session-flags>\config.toml:stop:0:0` | `sessionFlags` | `untrusted` | Yes |

When a pre-existing user `SessionStart` hook was placed in disposable
`CODEX_HOME/hooks.json`, live `codex app-server` `hooks/list` reported both the
user `hooks.json` `SessionStart` hook and TokenPak's `sessionFlags`
`SessionStart` hook as distinct entries without creating `hooks.state`.

### Executed Real-Client Test IDs

These tests start a real Codex, so they are skipped unless the test run has `TOKENPAK_REALCLIENT=1`.
Only the test suite (`tests/realclient/conftest.py`) reads this variable. TokenPak itself does not.

All 11 real-Codex tests below were re-executed on the current branch HEAD after the Round 16 fixes with **0 skips**:

| Test ID | Outcome |
| --- | --- |
| `tests/realclient/test_codex_session_flags.py::test_codex_session_flag_hooks_list_and_zero_hooks_state_write` | PASSED |
| `tests/realclient/test_codex_session_flags.py::test_codex_exec_routes_through_per_launch_provider_override` | PASSED |
| `tests/realclient/test_codex_session_flags.py::test_codex_profile_app_server_rejected` | PASSED |
| `tests/realclient/test_codex_daemon.py::test_codex_two_wrapped_and_one_plain_session_isolated` | PASSED |
| `tests/realclient/test_codex_context_skills.py::test_codex_preserves_user_agents_md_on_wrapped_launch` | PASSED |
| `tests/realclient/test_codex_context_skills.py::test_codex_skills_extra_roots_rpc_isolated_to_wrapped_server` | PASSED |
| `tests/realclient/test_codex_mod15_offline_comparison.py::test_real_codex_plain_vs_wrapped_adapter_and_revocation_isolation` | PASSED |
| `tests/realclient/test_codex_mod15_offline_comparison.py::test_real_codex_windows_launcher_routes_offline_and_preserves_codex_home` | PASSED |
| `tests/realclient/test_codex_mod15_offline_comparison.py::test_real_codex_adapter_hook_hashes_match_live_app_server_and_coexist_with_user_session_start` | PASSED |
| `tests/realclient/test_codex_mod15_offline_comparison.py::test_real_codex_default_on_cpv05_guidance_delivery_and_exact_rollback` | PASSED |
| `tests/realclient/test_codex_mod15_offline_comparison.py::test_real_codex_profile_hooks_precedence_bom_rejection_and_guard_refusal` | PASSED |

### Empirical `codex-cli 0.180.0` Profile, Feature-Flag, Shell, and Schema Findings

Verified directly against live `codex-cli 0.180.0` in disposable offline homes:

1. **Canonical `[features].hooks` vs legacy `[features].codex_hooks`:**
   - `codex-cli 0.180.0` deprecates `[features].codex_hooks` in favor of `[features].hooks`.
   - When `CODEX_HOME/config.toml` or a profile file (`<profile>.config.toml` via `-p <profile>`) sets `[features] hooks = false`, passing only `-c features.codex_hooks=true` does **not** re-enable hooks (approved `SessionStart` hook did not execute).
   - Passing `-c features.hooks=true` (alongside `-c features.codex_hooks=true` for older Codex compatibility) re-enables hooks even with `tp.config.toml` `[features] hooks = false` and causes the explicitly approved synthetic `SessionStart` probe hook to execute during `codex exec`.
   - Under `TOKENPAK_CODEX_REQUIRE_GUARD`, both `CodexHarnessAdapter` and `windows_launcher` refuse profile-scoped feature overrides (`-c profiles.<p>.features.*`), conflicting or unverified profile flags across all `-p`/`--profile` and `-c profile=` occurrences regardless of argv order, `<profile>.config.toml` or legacy `config.toml` `[profiles.<p>.features]` disabling hooks, post-subcommand `-c`/`--disable`, quoted dotted segments, uppercase `TRUE`, and any `hooks.*` key at any depth.
2. **Bidirectional `hooks.json` & `config.toml` schema, `[hooks.state]`, matcher hashing, and strict global reuse parity:**
   - Live `codex-cli 0.180.0` `app-server` `hooks/list` rejects UTF-8 BOM (`expected value at line 1 column 1`), duplicate JSON keys (`duplicate field Stop`), unknown top-level keys (`unknown field version`), malformed event containers (`invalid type: string "oops", expected a sequence`), missing handler `type` (`missing field type`), missing required `command` even when `commandWindows` is present (in BOTH JSON `hooks.json` and TOML `config.toml` across all 14 supported Codex 0.180.0 events: `SessionStart`, `SessionEnd`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `SubagentStart`, `SubagentStop`, `PermissionRequest`, `PreCompact`, `PostCompact`, `PreModelRequest`, `PostModelRequest`, `Interrupt`), duplicate `commandWindows`+`command_windows` aliases, non-string `matcher`, `async: null` / `includeWorkspaceRoots: null`, invalid `onFailure` enum values (`expected continue or block`), `mcp_tool.input` containing `null`/nested `null`/non-object/i64-overflow values, malformed `[hooks.state]` entries (`enabled = "false"`, `enabled = 0`, non-string `trusted_hash`/`trusted_content_hash`, non-table siblings), and out-of-range/non-u64 `timeout` or `additionalContextLimit`, loading zero hooks.
   - Live `codex-cli 0.180.0` accepts valid `mcp_tool` (requiring string `server`/`tool` and TOML-representable object `input`), bare `prompt`/`agent` handlers (skipped with warning without discarding sibling hooks), omitted `hooks` key in `MatcherGroup` (defaults to `[]`), unknown group/handler keys, ignores non-PascalCase event keys (`pre_tool_use`, `stop`), skips empty/whitespace-only `commandWindows`/`command_windows` without falling back to `command` (shared across discovery, companion `doctor`, and surgical repair), retains exact supplied `matcher` strings (`omitted` vs `""` vs `"*"` vs `" "` vs `"Bash"`) in declaration hashes on matcher-capable events (`PreToolUse`, `SessionStart`, `PostToolUse`) while ignoring `matcher` on `UserPromptSubmit`/`Stop`, discards `additionalContextLimit` in `Stop` declaration normalization while retaining non-default values on non-`Stop` events, and only applies blocking/control effects on synchronous (`async != true`) hooks.
   - `_read_hooks_json_strict_for_codex()`, `_validate_codex_hooks_document_schema(..., is_toml=True)`, `_validate_hook_state_table()`, `_read_session_hook_trust()` (making native `[hooks.state]` authoritative over legacy JSON `hooks.state`), `_codex_hook_declaration_hash()`, and `_existing_valid_global_tokenpak_hooks()` mirror these observed Codex 0.180.0 rules identically across JSON and TOML sources.
   - Because Codex 0.180.0 requires `command: String` on every `type == "command"` handler, merge and uninstall leave mixed-ownership handlers (`command` + `commandWindows` split between TokenPak and user) untouched, preserve existing working pure TokenPak siblings and unrelated user handler indices in place during merge, avoid appending duplicate handlers for events with mixed ownership, and surface manual-cleanup instructions in `install`, `uninstall`, and `doctor`; live `hooks/list` confirms post-merge and post-uninstall files load cleanly with unrelated sibling hooks intact.
3. **Windows PowerShell hook execution & executable quoting (`pwsh.exe`):**
   - Live `codex-cli 0.180.0` on this Windows host executes hooks via PowerShell Core (`$PSVersionTable.PSEdition == "Core"`), NOT `cmd.exe`:
     - Bare quoted executables without `&` — BOTH `"C:\...\python.exe" ...` AND `'C:\...\python.exe' ...` — failed with a PowerShell parser error (`fired=False`).
     - Unquoted `O'Neil` executables failed in PowerShell (`fired=False`), unescaped Unicode curly single quotes (`& '...\O’Neil\...'`, U+2019) failed in PowerShell (`fired=False`), and `& "C:\dir $foo\...\python.exe"` failed because PowerShell expands `$foo` inside double quotes (`fired=False`).
     - PowerShell call-operator single-quoted executables (`& '...'` doubling all PowerShell single-quote delimiters `'`, `U+2018`–`U+201B`), emitted by `format_windows_hook_executable()` whenever an executable path contains spaces, ASCII/Unicode quotes, `$`, `` ` ``, `&`, or other shell-special characters, executed cleanly across ALL four live venv probes (`dir with space`, `O'Neil`, `O’Neil`, and `dir $foo`; `fired=True`), while plain paths remain unquoted (`fired=True`).
     - Unquoted executables with single-quoted arguments (`'SessionStart'`) and embedded quoted path components (including empty embedded pairs such as `Pyth''on310`, `Pyth""on310`, `Pyth‘’on310`, `Pyth’’on310`, and `& C:\...\$env:...\Pyth''on310\...`) executed cleanly in PowerShell 7.6 (`fired=True` / `rc=0`, while leading empty `''C:\...` failed with `ParserError`).
   - Accordingly, on Windows both `hook_command_fault()` and `assess_hook_startability()` carry authoritative per-segment `$`/backtick/`%` expansion flags through path classification (so embedded `''` never masks unquoted `$env:...`, and literal `$` inside embedded `'literal$'` segments never misroutes to PATH lookup), and classify bare leading quoted executables without `&` (single- or double-quoted, including leading `''`) and unescaped Unicode/ASCII single quotes inside `'...'` as `fault`. Companion `doctor` (`check_hooks_json()`), `_needs_windows_hook_refresh()`, `_merge_hooks()`, and surgical repair use `assess_hook_startability()` to classify fatal Python startup options (matching CPython 3.10/3.12 first-occurrence-wins and empty `-X int_max_str_digits=` semantics, even with single-quoted trailing arguments) as `fault`, `& '...'` and expansion-free `& "..."` as `verified`, and shell-dependent single-quoted arguments, embedded quoted path segments (including empty pairs), unquoted apostrophes, and double-quoted/unquoted `$`/backtick expansion conservatively as `indeterminate` (never overwriting working hooks during `doctor --fix`, never falsely verifying them for global reuse).

## Honest Limits & Open Gates (DR-6)

- **Interactive `/hooks` TUI approval & real `hook_runner` post-approval execution:**
  On a clean disposable home without `/hooks` approval, `codex-cli 0.180.0` lists
  all 5 session-flag hooks as `untrusted` and does **not** execute untrusted hooks
  during headless `codex exec` (and `CodexHarnessAdapter` refuses `headless=True,
  require_guard=True` launches before the first request). The 5th offline test
  proves post-approval execution of a *synthetic* disposable `SessionStart` probe
  hook when `trusted_hash` is explicitly seeded into the disposable test
  `config.toml` (TokenPak production code never writes `hooks.state` or
  `[hooks.state]`). Interactive TUI `/hooks` approval and post-approval execution
  of TokenPak's real `hook_runner` inside live Codex remain open qualification gates.
- **Explicit hook repair (`tokenpak doctor --fix`) concurrency & BOM boundaries:**
  `repair_stale_codex_hooks()` acquires TokenPak's cooperative interprocess lock
  (`locked()`), refuses user symlinks and Windows junctions with manual recovery
  instructions, performs surgical byte-preserving JSON span replacement, writes
  an exclusive `0o600` timestamped backup (`create_owner_backup()`) of the
  pre-repair snapshot, and verifies an exact pre-replace byte snapshot via
  `before_replace` inside `atomic_write_bytes()`. Because standard POSIX/Windows
  `os.replace()` is atomic for readers but is not a compare-and-swap against
  independent uncooperative editors without mandatory OS file locks, a tiny
  TOCTOU window remains between `before_replace` and `os.replace()`. Repair is
  therefore best-effort against uncooperative external writers: the pre-write
  backup preserves the pre-repair snapshot, but cannot capture an independent
  external edit written in the race window after the backup was taken. Whenever
  `hooks.json` starts with a UTF-8 BOM, `tokenpak doctor` and `tokenpak doctor --fix`
  emit an explicit warning that Codex rejects BOM'd `hooks.json` (under
  `codex_hooks_repair` when a repair also ran and retained the BOM, or under
  `codex_hooks_bom` otherwise).
- **Managed/system config layers out of scope:** The argv and user-config guard
  inspects user argv, `CODEX_HOME/config.toml`, and `CODEX_HOME/<profile>.config.toml`;
  it does not read enterprise/system-managed Codex configuration layers
  (`managed_config.toml`, MDM policies, or `/etc/codex`).
- **Real-home isolation note:** Qualification runs on an idle workstation pass
  `verify_real_homes_unchanged` with zero real-home diffs; runs executed
  concurrently with unrelated interactive `claude`/`codex` workstation sessions
  can observe expected background updates to `~/.claude.json`, `~/.claude/sessions`,
  and `~/.codex/models_cache.json`.
- **Scope boundaries:** Evidence covers Windows 11 + `codex-cli 0.180.0` +
  offline loopback providers only. Seeded-file byte identity proves those user
  files were untouched rather than a full-tree zero-write audit of Codex runtime
  caches; returning to plain Codex establishes launch isolation rather than
  withdrawal of previously approved native hooks. Linux/macOS real-Codex
  comparisons, installed wheel qualification, and live external providers
  remain separate MOD-24 gates.
