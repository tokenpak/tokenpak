# TokenPak Beta — Onboarding Guide

Welcome to the TokenPak Beta. This guide walks you from a fresh
machine to a working install with the canonical roundtrip exercised
end-to-end. It assumes only:

- Python 3.11+ (`python --version`)
- `pip` available
- A terminal you're comfortable in

If anything in this guide doesn't work for you, please capture the
output and file a report. Beta means the rough edges are still
visible by design.

## Status

This guide targets the **internal smoke beta** of TokenPak Beta 1.
External / public beta is gated by release-governance items called out
in `KNOWN_LIMITATIONS.md` and the project blocker ledger. If you
received a link to this file from outside the internal tester pool,
the public beta announcement hasn't shipped yet and some features
described below are still being hardened.

---

## 1. Install

```bash
pip install tokenpak
```

This installs the OSS package. No license, no daemon, no network
calls beyond the LLM requests you'd already be making.

Verify the install:

```bash
tokenpak --version
```

Expected: a version like `1.5.6` (or newer).

---

## 2. Initialize your TokenPak home

TokenPak stores its config, license, templates, and Pak store under
a single home directory. The canonical location is
`~/.tpk/`. Older installs may have used `~/.tokenpak/` — we'll cover
the migration path in step 3.

Inspect where TokenPak thinks home is:

```bash
tokenpak home path
```

Expected output (fresh install):

```
TokenPak home : ~/.tpk
Resolved by   : canonical   (or "default" if directory doesn't exist yet)
Canonical     : ~/.tpk          (present: False)
Legacy        : ~/.tokenpak     (present: False)
```

If you see `⚠️  Legacy ~/.tokenpak/ is in use`, jump to step 3
before continuing. Otherwise, create the home directory:

```bash
tokenpak home init
```

Expected output:

```
✅ Wrote starter config → ~/.tpk/config.yaml

Next steps:
  • tokenpak home explain  — see the main settings
  • tokenpak doctor        — verify the install
```

Inspect what got written:

```bash
tokenpak home explain
```

You'll see the main settings, their current values, and where each value
came from (file, default or environment). `tokenpak config show` shows all
settings.

---

## 3. Migrate from `~/.tokenpak/` (if applicable)

Run this step if `tokenpak home path` told you the legacy directory is
in use, or `tokenpak doctor` reports a split home or legacy-only
settings. Migration can update files in `~/.tpk/` and leaves the
original `~/.tokenpak/` directory untouched.

Print the plan first (this is the default and changes nothing):

```bash
tokenpak home migrate
```

Expected: one line per entry, marked COPY, MERGE, SKIP-identical,
CONFLICT, or KEEP-legacy-only (files that are not TokenPak state stay
where they are). Review it. If it looks right, apply it:

```bash
tokenpak home migrate --apply
```

Databases are merged row by row. Apply backs up existing target files
before changing them, using their paths relative to `~/.tpk/` under
`~/.tpk/backups/home-migrate-<time>/`. A new copy has no previous
version to back up. Apply refuses while the proxy or a companion
session is in use.

If `~/.tpk/config.yaml` is absent, apply can copy the legacy file into
place. When both files can be read as YAML settings, apply can add keys
that exist only in the legacy file, including keys inside an existing
mapping. Existing canonical values win. An append of whole top-level
entries preserves existing canonical comments. A nested merge rewrites
the file as plain YAML and drops comments. Some YAML layouts also
require a rewrite for top-level additions. Before either kind of update,
apply saves the original at
`~/.tpk/backups/home-migrate-<time>/config.yaml`.

Some items need review before the migration can finish:

- A text or JSON file that differs keeps the `~/.tpk/` copy, and the legacy
  one is saved beside it as `<name>.legacy`.
- If YAML values differ on the same key, apply keeps the canonical value
  and saves the legacy file as `~/.tpk/config.yaml.legacy`, even when it
  successfully adds other keys. If either YAML file cannot be read as
  settings, the canonical file is linked, or no merge can preserve the
  existing settings, apply can leave canonical YAML intact and save the
  legacy file beside it for review.
- A database whose tables or columns differ from the `~/.tpk/` one is not
  merged and nothing is copied. Rows unique to that database remain only in
  `~/.tokenpak/`.

If any item is left like this, `--apply` lists them, says the migration is not
finished and exits with code 1. Keep `~/.tokenpak/` until you have resolved
each item and run `tokenpak home migrate --apply` again; it is safe to repeat.

A clean `--apply` leaves a small receipt, `~/.tpk/home-migrated.json`.
`tokenpak doctor` then reports the migration instead of a split home, and
warns again only if something writes to `~/.tokenpak/` afterwards. An `--apply`
that left items unresolved also writes the receipt, marked incomplete, and
`tokenpak doctor` keeps warning until a later run finishes cleanly.

Doctor shows the warning
`Ignored settings    <count> only in <legacy-home>/config.yaml` when
both YAML files can be read as settings and the legacy file has keys
missing from the canonical one. The row is suppressed when the legacy
home is active, `TOKENPAK_HOME` is set, or a completed migration is
recorded and doctor detects no newer write to the legacy YAML. The
detail lists up to five setting names, with a count for any remaining
names. The row reflects a comparison of the two files. Check the dry-run
plan for merge eligibility, and use `tokenpak home explain` to check
where effective values come from.

The original `~/.tokenpak/` directory is never modified or removed.
Remove it yourself once you've run from `~/.tpk/` for a while and are
satisfied.

---

## 4. Run the doctor

```bash
tokenpak doctor
```

This runs ~20 diagnostic checks across config, vault, cache, and
proxy. On a clean install you should see mostly `✅` with maybe a
couple of `⚠️` (e.g. "no API key configured yet" — expected).

For the protocol-level self-check (TokenPak Protocol conformance):

```bash
tokenpak doctor --conformance
```

Expected: 13 checks pass, verdict `pass`.

You can also run TokenPak Protocol conformance directly with more detail:

```bash
tokenpak protocol conformance
```

---

## 5. Protocol capability inspection

TokenPak Protocol (`TPK-1.0`) is the open contract layer that
adapter providers and platform integrations declare against. List
every capability label this install knows about:

```bash
tokenpak protocol inspect
```

Expected: ~20+ capability labels grouped by family (`tip.cache.*`,
`tip.compression.*`, `tip.pak.*`, etc.).

Validate a single capability label:

```bash
tokenpak protocol validate tip.compression.v1
```

Expected: `✅ tip.compression.v1 — valid TokenPak Protocol capability label`.

Validate a JSON file against a TPK schema:

```bash
echo '["tip.compression.v1"]' > /tmp/caps.json
tokenpak protocol validate /tmp/caps.json --schema tip-capabilities.v1
```

Expected: `✅ caps.json conforms to tip-capabilities.v1.json`.

---

## 6. PAK roundtrip

A PAK (Portable AI Knowledge) is a portable, JSON-on-disk knowledge
bundle. In Beta 1 OSS, the full `create → inspect → export → import`
roundtrip works without any Pro features.

Create a sample directory and package it as a Pak:

```bash
mkdir -p /tmp/my-context
echo "Project notes" > /tmp/my-context/notes.md
echo "Decisions log" > /tmp/my-context/decisions.md

tokenpak pak create /tmp/my-context \
    --output /tmp/my.pak.json \
    --title "My context" \
    --objective "Onboarding demo"
```

Expected output:

```
✅ Created Pak pak:abc123… → /tmp/my.pak.json
   anchors: 2  skipped: 0  checksum: sha256:abc123…
```

Inspect what you created:

```bash
tokenpak pak inspect /tmp/my.pak.json
```

You should see the title, objective, anchor count, token estimate,
and checksum.

Install the Pak into your local store:

```bash
tokenpak pak import /tmp/my.pak.json
```

Expected: `✅ Imported Pak pak:abc123… → ~/.tpk/paks/...`

After import you can inspect by Pak id (no file path needed):

```bash
tokenpak pak inspect pak:abc123…
```

Export back to a fresh directory to verify the roundtrip:

```bash
tokenpak pak export /tmp/my.pak.json --output /tmp/restored
ls /tmp/restored/
# notes.md  decisions.md  pak.json
diff /tmp/my-context/notes.md /tmp/restored/notes.md
# (no output — files are byte-identical)
```

---

## 7. License & features

TokenPak ships as a single binary; the Free tier covers the full
OSS feature set. The Pro tier unlocks additional
capabilities via license activation. List what you have today:

```bash
tokenpak plan
tokenpak features
```

The `features` table shows every gated feature with its required
tier and current state (active / locked / etc.).

Compression is free. It needs no license. The semantic cache and automatic failover to
another provider are not active in this version.

To activate a paid license, give the license file that you received:

```bash
tokenpak activate tokenpak-license.json
```

TokenPak checks the signature, the end date and the status of the file, and then installs
it. If something is not right, it says what, and the installed license stays as it is.
`tokenpak license` shows the plan and the state.

**License keys:** `tokenpak activate <your-license-key>` also accepts a key and stores it
with the status `pending_validation`. A key alone does not unlock Pro features, because
TokenPak cannot check it without the Pro package.

A license that is expired or withdrawn gives no Pro features, also not the single features
that it names.

To remove a stored license:

```bash
tokenpak deactivate
```

---

## 8. Routing test

If you've configured routing rules, verify them with:

```bash
tokenpak route test
```

This is useful when you have a mixed-provider setup and want to
confirm requests are landing where you expect.

---

## 9. PakRecall plan preview

Once the recall foundation is populated (Pro daemon adds the
capture pipeline; OSS Beta 1 ships the foundation tables), preview
what PakRecall would surface:

```bash
tokenpak pak plan preview
tokenpak pak plan report
```

On a fresh install with no captured Paks, expect a friendly "no
recall db on disk yet" message. The foundation is OSS; the scorer
and ranking pipeline are Pro.

---

## 10. Status & report

```bash
tokenpak pak status      # PakRecall readiness summary
tokenpak report          # Savings + usage summary (today)
tokenpak status          # Proxy health
```

`pak status` is designed to be fast (<2 seconds) on a fresh
install even when no daemon is running. If it ever hangs more than
a couple of seconds without a daemon, that's a bug — please report
it.

---

## 11. Troubleshooting

**`pak status` hangs.** It shouldn't — the command is engineered
to fast-fail when no daemon is reachable. If you see >5s of wait,
hit `Ctrl+C` and file a report with your environment details.

**`pak import` says "checksum mismatch".** The Pak file was
modified after creation (or partially downloaded). Re-create or
re-download. The mismatch is deliberate tamper detection.

**`doctor --conformance` reports a FAIL.** That's a real
regression — please file a report with the full output. Beta 1
ships with 13 passing checks; any FAIL is a bug.

**`activate` rejects my key.** The Beta 1 OSS activate validates
input shape. Common rejections:
- Empty / whitespace-only key
- Key shorter than 16 characters
- Key contains non-printable or unusual characters (allowed:
  `A-Z a-z 0-9 . _ / + = -`)
- Placeholder string like `test`, `demo`, `tbd`

**`home migrate --apply` refuses to run.** TokenPak is in use: a
request is in flight, a client is connected to the proxy, or a companion
session has a database open. Nothing was changed. Close the session,
let the proxy go idle, and run it again. It also refuses when
`TOKENPAK_HOME` is set, because it moves state between the two default
homes only.

**Protocol conformance fails on a fresh install.** Run `tokenpak protocol
doctor` for the verbose envelope. If schemas are missing, your
install is incomplete — `pip install --force-reinstall tokenpak`
typically resolves it.

---

## 12. What's not in Beta 1

The following features exist in the codebase but are deliberately
not part of the Beta 1 tester surface:

- The Pro daemon (`tokenpak-paid`) with capture pipeline, ranked
  recall, encryption-at-rest, and PakRecall automation. The OSS-side
  preview / explain / report commands work without it; the Pro
  daemon ships separately.
- Hard-stop TokenPakGuard enforcement (Beta 1 ships warning-level
  only; hard stops are Pro Local).
- Continuum continuation-PAK automation (roadmap; not shipped).
- Multi-language SDK expansion beyond Python.
- A marketplace / plugin ecosystem.

Don't worry if you don't see these — they're Beta 2+ surface.

---

## 13. Reporting bugs

### Where to send it

- **Public issues** — <https://github.com/tokenpak/tokenpak/issues>. The primary route, and
  the best one: other people can find the answer afterwards.
- **`hello@tokenpak.ai`** — if you were invited directly and would rather not post in public,
  or the report contains anything from your own workload you would not publish. Same
  attention as a public issue; the only difference is that it is not indexed.
- **Security** — `security@tokenpak.ai` only, never a public issue. Anything touching
  credentials, tokens, or data exposure goes here first.

**What to expect.** Best-effort, as maintainer capacity allows. There is **no guaranteed
response time at this tier**, and we would rather tell you that than imply otherwise. Reports
are read; what happens next depends on severity and what else is in flight.

### What to include

1. `tokenpak --version` output.
2. Your platform (`uname -srm` on Linux/macOS).
3. The exact command you ran + the full output, without keys, names and private text.
4. `tokenpak home path` output (so we know which home is active), without your user name.
5. `tokenpak doctor --conformance --json` output (if relevant).

Piped or redirected output is plain text automatically, so pasting a redirected log will not
arrive full of colour codes.

### Known rough edges — not worth reporting

These are already recorded, so you can skip them and we will not waste your time
re-triaging:

- `tokenpak version` prints a config path and a lock path from an older layout. Both
  are stale strings; the state it reports is
  correct, and the path it names is not where your config lives. `tokenpak doctor` and
  `tokenpak status` both report the real location.
- Some commands still create a `~/.tokenpak/` directory alongside the current `~/.tpk/` one,
  and `TOKENPAK_HOME` does not yet redirect every one of them.
- `tokenpak status` and `tokenpak doctor` can disagree about how many problems exist. Trust
  `doctor`.

Anything **not** on that list is worth sending, including things you are unsure about.

Beta is the time to surface rough edges — your reports are gold. The most valuable report is
not "it crashed"; it is **"you showed me a number and I could not tell where it came from."**
