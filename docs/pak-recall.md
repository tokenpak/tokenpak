# PakRecall — Phase 1 OSS surface

> **Phase 1 status**: OSS contracts, Vault Pak inspection, local Pak file packaging, and read-only recall inspection (`tokenpak pak plan`) work without Pro. Encrypted Pak archives, the capture pipeline, and ranked recall automation require `tokenpak-paid` (Pro).

## What PakRecall is

PakRecall is the local-first cross-platform AI context-continuity layer for TokenPak. It captures useful AI work into local **Paks** (Portable AI Knowledge bundles), recalls the right Paks across time and tools, packages them for the current AI session, hydrates exact details when needed, and lets you continue work across platforms without rebuilding context manually.

> Start anywhere. Continue anywhere. PakRecall brings the right Paks into the current AI session without dumping the full history.

The ranked recall and capture engine is **Pro** (closed-source local daemon, license-gated). Phase 1 is what TokenPak ships **today** in OSS — the schemas, the Vault Pak adapter, plain JSON Pak packaging (`create`/`import`/`export`/`migrate`), read-only recall inspection (`tokenpak pak plan`), and the daemon hooks.

## Pak taxonomy

5 canonical subtypes:

| Subtype | Authority | Phase 1 OSS support |
|---|---|---|
| **Vault Pak** | `file_source` | ✅ full (read-only via `tokenpak.vault.pak_adapter`) |
| **Interaction Pak** | `tool_result` / `llm_generated` | ⚠️ stub-only (promotion needs Pro daemon) |
| **Decision Pak** | `user_approved` | ❌ Pro-only |
| **Recall Pak** | derived | ❌ Pro-only (recall ranking is the daemon's job) |
| **Handoff Pak** | composite | ❌ Pro-only (target-platform packaging) |

## CLI — `tokenpak pak`

```bash
$ tokenpak pak status
PakRecall status
────────────────
❌ Daemon state           : unavailable
⚠️ pak_recall.enabled     : False
⚠️ Pak store present      : False
📦 Vault Paks indexed     : 15922
📦 Promotion candidates   : 0

ℹ️  Pro daemon not installed — Vault Pak inspection still works via the OSS
   adapter. Install TokenPak Pro (not on PyPI) for the full surface.
```

`tokenpak pak status --json` emits the same JSON shape as `GET /pak/v1/status` (including the deprecated `multipak_enabled` alias alongside `pak_recall_enabled` for backwards compatibility):

```json
{
  "daemon_state": "unavailable",
  "pak_recall_enabled": false,
  "multipak_enabled": false,
  "pak_store_present": false,
  "vault_paks_indexed": 15922,
  "promotion_candidates": 0
}
```

### Subcommands

| Command | OSS support | Notes |
|---|---|---|
| `tokenpak pak create <dir> -o <pak>` | ✅ always | Package a directory into a plain JSON Pak; refuses keys unless `--allow-secrets`; encrypted archives + capture pipeline are Pro |
| `tokenpak pak inspect <pak-id-or-file>` | Vault & file: ✅, others: ❌ | `--json` for machine output |
| `tokenpak pak export <pak-id> -o <dir>` | Vault & file: ✅, others: ❌ | Vault Paks export to `pak.json`; refuses keys unless `--allow-secrets`, and a Pak [that has ended](#the-end-of-a-pak) |
| `tokenpak pak import <pak-file>` | ✅ always | Copies a Pak file into the local store with checksum verification |
| `tokenpak pak migrate <pak-file>` | ✅ always | Upgrades a legacy Pak file to the canonical schema (checksum re-stamped, `pak_id` preserved) |
| `tokenpak pak plan [preview\|explain\|report]` | ✅ always (read-only) | Dry-run preview, single-Pak metadata explanation, and recall-store summary over `recall.db` |
| `tokenpak pak status` | ✅ always | Diagnostic; never errors |

**Create and round-trip a Pak (OSS):**

```bash
# Package a project directory into a JSON Pak
$ tokenpak pak create ./my-project -o my-project.pak --title "My Project"

# Install it into the local store so `pak inspect <id>` can find it
$ tokenpak pak import my-project.pak

# Inspect the local recall foundation
$ tokenpak pak plan preview
$ tokenpak pak plan report
```

Exit codes: `0` success, `1` user-facing error (missing Pak, Pro required, key found, unknown scanner mode), `2` argparse usage error.

### Secrets in a Pak

`pak create` and `pak export` look for secrets in all that they would write, also in file names and field names. `pak import` and `pak migrate` do not do this check.

A key with a fixed format stops the command: a provider key (such as Anthropic, OpenAI, GitHub, Google, Slack or Stripe), an AWS key or a private key block. Nothing is written, each file and rule is named, and the exit code is 1:

```
✗ tokenpak pak create — keys found. Nothing was written.
   deploy/app.env: aws-access-key
   Remove them, or use --allow-secrets to write the Pak with them.
```

A name or a text that only starts like a key, such as `en-SG.validation-messages.json`, gives only a warning with the file and the rule. The same is true for what looks like a secret without a fixed format: `password=…`, a token, a sign-in header or a US social security number. The Pak is written. [Why a shared Pak only warns of a password](pak-secret-check.md) has the measurement behind this.

- The value is never shown. An example key in a document or a test counts too, except the two example values that AWS publishes: they give only a warning.
- `--allow-secrets` writes the Pak without this check. `--no-include-content` leaves all file contents out.
- The check knows fixed key formats. It can miss an unusual key: an AWS secret key without a digit, for example, gives only a warning. It can also refuse a file name that looks exactly like a key; `--allow-secrets` is the way out.
- Telephone numbers and mail addresses do not count. Compressed and encrypted files are not opened.
- `TOKENPAK_DLP_MODE` and `TOKENPAK_DLP_ENABLED` do not switch this check off. With an unknown scanner mode, both commands and those that make a handoff (`reroute pack`, `reroute check --pack` and `reroute transfer`, except `--cancel`, `--decline` and the list) are refused.

### The end of a Pak

`pak create --ttl 7d` sets an end: a number with `s`, `h`, `d` or `w` (seconds, hours, days or weeks). The Pak keeps it in the field `export_ends_at`. After that time, `pak export` writes nothing and says when the Pak ended:

```
✗ tokenpak pak export — this Pak ended on 2026-12-08 10:00 UTC. Nothing was written.
```

- With another text, such as `6m` or `until the release`, `pak create` makes no Pak. A Pak without `--ttl` has no end.
- A Pak from version 1.41 or earlier has no end. Its `ttl_hint` stays a note, also after `pak migrate` and `pak import`.
- The end is no protection: the Pak file stays, and each program can read it. `pak inspect` and `pak import` still accept it. `--allow-secrets` does not lift the end.
- Each Pak has the class `local_only` in `privacy.class`. TokenPak does not send a Pak anywhere, but the class does not stop `pak export` or a copy of the file. `pak export` refuses a class that it does not know.

### Pak ID format

Vault Paks: `vault:<source-path>#<sha256-prefix>` — for example, `vault:/path/to/proj/README.md#abc12345`. The `#` is significant — when used in URLs (e.g., `/pak/v1/inspect/<pak-id>`), percent-encode it as `%23`.

Other subtypes (Pro): `interaction:<session>:<entry>`, `decision:<id>`, `recall:<query-hash>`, `handoff:<target>:<id>`.

## HTTP — `/pak/v1/*`

The proxy exposes a separate `/pak/v1/*` namespace from the existing `/tpk/v1/*` OSS app API. Auth is the same: localhost-only, optional `X-TPK-Key` header.

### `GET /pak/v1/status`

Always works. Same JSON payload as `tokenpak pak status --json`.

### `GET /pak/v1/inspect/<pak-id>`

- `vault:` IDs → 200 with the Pak's serialized form (via the OSS adapter)
- Other subtypes → 501 `not_implemented` with `reason: "pro_daemon_required"`
- Unknown vault block → 404 `pak_not_found`

### `POST /pak/v1/recall`

Always 501 in Phase 1 — recall ranking is Pro-only.

### Standardized 501 envelope

Every Pro-gated endpoint returns this shape, so clients can treat `error == "not_implemented"` + `reason` as the canonical "daemon absent" signal:

```json
{
  "error": "not_implemented",
  "reason": "pro_daemon_required",
  "detail": "<human message>",
  "suggested_action": "Install TokenPak Pro (tokenpak-paid, not on PyPI) to enable this surface.",
  "daemon_state": "unavailable"
}
```

## Configuration — `pro.pak_recall.enabled`

Default `false` while PakRecall remains opt-in. Legacy `pro.multipak.enabled` and `multipak.enabled` config keys remain honored as fallbacks.

```yaml
# ~/.tpk/config.yaml
pro:
  pak_recall:
    enabled: false  # set true once Pro is installed
```

The OSS read-only path (Vault Pak inspection, `tokenpak pak plan`, `/pak/v1/status`) **works regardless** of this flag. The flag mainly governs whether the Pro daemon is consulted.

## Companion journal coexistence

The OSS companion journal continues to auto-capture every prompt — local-only, no upload. This is the existing entry point per the [companion guide](https://github.com/tokenpak/tokenpak/blob/main/tokenpak/companion/GUIDE.md). Promotion of a journal entry to a PakRecall Interaction Pak is the **opt-in step**:

```python
from tokenpak.companion.journal.pak_aware import (
    mark_promotion_candidate,
    list_promotion_candidates,
)
from pathlib import Path

db = Path.home() / ".tpk/companion/journal.db"

# Mark an entry as ready for daemon-side promotion
mark_promotion_candidate(db, entry_id=42)

# List candidates the daemon should consider
for entry in list_promotion_candidates(db, session_id="my-session"):
    print(entry.entry_id, entry.entry_type, entry.content[:80])
```

Phase 1 OSS code never auto-promotes. The Pro daemon consumes this surface to enumerate entries it should consider for Interaction Pak promotion.

## Privacy contract

**No memory content ever crosses the license-validation boundary.** The Pak schema is structurally disjoint from license-payload field prefixes (`license_token`, `tenant_id`, `fingerprint`, `issuer`, `signature`) — enforced by the contract tests and conformance checks.

Pak content stays local. The license refresh request carries only the license token, the per-install ed25519 public key, and the hardware-bound machine fingerprint — never Paks, anchors, prompts, completions, or telemetry.
