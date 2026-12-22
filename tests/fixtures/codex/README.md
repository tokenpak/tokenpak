# Codex Companion Test Fixtures

This directory holds deterministic fixtures for Codex companion tests.

## Hook and skill fixtures

- `hook_*.json` — Synthetic Codex lifecycle hook stdin payloads (`SessionStart`,
  `PreToolUse`, `PostToolUse`, `Stop`) replayed by
  `tests/companion/test_codex_hooks.py`.
- `tokenpak-large-refactor-mode-v1.5.1.md` — Pinned skill text snapshot used by
  Codex skill-preservation tests.

## Opt-in session-only local preview fixtures

- `preview_pilot_cases.json` — Repeatable test cases for the opt-in,
  session-only `tokenpak codex` local website preview instruction documented in
  `docs/cli-reference.md`:
  - Core delivery: fresh loopback start with isolated sample data vs reusing a
    verified matching server.
  - Follow-up verification: fresh live verification on later link requests (for
    example after 52 minutes) and stopped-server restore vs precise blocker.
  - Wrong targets and constraints: unrelated HTTP 200 listener, stale build
    returning HTTP 200 with an identical `<title>`, remote browser loopback
    ineligibility, denied setup/approval refusal, exhausted budget gate,
    no-hooks disclosure, file-only / no-server requests, and unrelated work.
  - Lifecycle and rollback: pilot-owned process tracking (`pid`, `started_at`,
    `owner`, `port`), cleanup of pilot-owned resources only, and rollback by
    omitting the instruction in a fresh session.
- `preview_site/` — Disposable two-revision static site (`revisions/rev-a`,
  `revisions/rev-b`), offline static export template (`offline_export.html`),
  and loopback-only server (`server.py`). Both revisions and the offline export
  intentionally share the same `<title>` (`Local Studio Preview Fixture`) while
  displaying distinct `#revision-marker` values and working DOM controls so
  HTTP 200 + title alone cannot pass verification.

### Scope and rollback

These fixtures exercise a strictly **opt-in, session-only** prompt instruction.
They do not modify global `AGENTS.md`, `hooks.json`, the Codex launcher, proxy,
permissions, defaults, or background daemons. Rollback consists of omitting the
instruction in a fresh session and stopping only pilot-owned preview resources.

### Running verification

```bash
python -m pytest tests/companion/test_codex_preview_fixtures.py
```
