# FAQ & Troubleshooting

Local command checks used TokenPak 1.37.1, CPython 3.12.11 and Windows build 10.0.26300.0.

---

## General

### How much will TokenPak save me?

It depends on the request path and the features you explicitly enable. The
default HTTP proxy does not invoke `compact_request_body`, so its legacy
threshold does not predict proxy savings.

Check your actual savings:

```bash
tokenpak cost --week
tokenpak savings
```

### Does TokenPak change my responses?

The provider response is forwarded unchanged by the receipt display. Explicit
request hooks may transform eligible input; the default HTTP path does not call
the legacy compact helper, and Claude Code request bodies remain byte-preserved.

Optionally, TokenPak can print a one-line stats footer to the proxy terminal's
standard error:

```bash
TOKENPAK_STATS_FOOTER=1 tokenpak serve
# ⚡ TokenPak: -1,847 tokens (38%) | $0.014 saved
```

Disable by unsetting or setting `TOKENPAK_STATS_FOOTER=0`.

### Will TokenPak break if a provider changes their API?

The proxy applies provider-specific routing, header, credential, validation,
and optional request-hook policies. Adapters fail open where their contract
allows it, but a provider protocol change can still require an adapter update.
Claude Code request bodies retain their byte-preserved route policy.

### Does TokenPak send my data anywhere?

The proxy runs locally and forwards model requests to your provider. Review
[local storage and optional exports](telemetry.md) before sharing diagnostics.

### How does TokenPak affect my API key?

Your client manages its sign-in. The proxy handles the credentials needed for
the selected route. Keep keys and request headers out of bug reports.

### Can I use TokenPak with multiple providers at once?

Yes. Review each client's routing with `tokenpak integrate`. Anthropic and
OpenAI clients can use the same proxy port.

### What's the performance overhead?

Latency varies with the request and provider. Use `tokenpak last --verbose`
to inspect time to first byte. That figure includes upstream time.

---

## Installation

### `pip install tokenpak` fails with Python version error

TokenPak requires Python 3.11+. Check your version:

```bash
python --version
```

If the interpreter is older, create a virtual environment with a supported
Python version. Run `python -m pip install tokenpak` in that environment.

TokenPak 1.39 is the last minor version for Python 3.10. On Python 3.10, `pip`
reports no error:

- A new installation with `python -m pip install tokenpak` gets the newest 1.39
  release.
- An existing installation keeps its version with that command. To get the newest
  1.39 release, run `python -m pip install --upgrade tokenpak`.

### `tokenpak: command not found` after install

Your pip scripts directory isn't in `PATH`. Find it:

```bash
python -m site --user-base
# e.g. /home/user/.local

# Add to PATH:
export PATH="$HOME/.local/bin:$PATH"
```

Add to `~/.bashrc` or `~/.zshrc` to persist.

### Permission errors on install

```bash
pip install --user tokenpak
# or use a virtual environment:
python -m venv .venv && source .venv/bin/activate
pip install tokenpak
```

---

## Proxy

### Proxy won't start — port already in use

```bash
# Check what's on 8766
lsof -i :8766

# Use a different port if you need a new proxy
tokenpak serve --port 8767
```

If the existing proxy serves this project, use its port. Otherwise, point
the client at the new port and leave unrelated processes running.

### My LLM client gets connection refused

Make sure the proxy is running:

```bash
tokenpak status
# If not running:
tokenpak serve
```

Check the URL format for your client:

- Anthropic clients: `http://localhost:8766` (no `/v1`)
- OpenAI clients: `http://localhost:8766/v1`

### Requests are timing out

The proxy might be waiting on the provider. Check provider connectivity:

```bash
tokenpak doctor
```

Check the provider's status and the client's timeout. If you use a custom
compression hook, measure its latency separately.

### I'm getting 401 Unauthorized errors

Check the client's sign-in, selected provider and proxy authentication
settings. Inspect recent logs locally and remove identifying details before
sharing them.

```bash
tokenpak logs --lines 25
```

### Stats footer shows wrong costs

Local cost estimates depend on the recorded usage and [available pricing](workload-pricing.md).

Check which model is being detected:

```bash
tokenpak last --verbose
```

---

## Compression

### How do I know compression is working?

```bash
tokenpak compress --help
# Run tokenpak compress with representative local input.
```

For an integration that explicitly calls `compact_request_body`, verify its
before/after token evidence. A config or status value alone is not proof that
the default proxy transformed a body.

### Some of my requests aren't being compressed

This is expected on the default HTTP path: it has no
`compact_request_body` call site. `TOKENPAK_COMPACT` /
`compression.enabled` do not toggle that path, and lowering
`TOKENPAK_COMPACT_THRESHOLD_TOKENS` on `tokenpak serve` does not activate it.

The threshold applies only inside an integration that explicitly calls the
legacy helper. Use `tokenpak compress` for explicit local compaction.

### Compression seems to be changing my prompt

Capture the exact bytes before and after the calling integration's request
hook, then disable or retune that explicit hook. The default HTTP path does not
call `compact_request_body`, and `TOKENPAK_COMPACT=0` does not disable other
request transformations such as an explicitly enabled Pak builder or schema
normalizer.

---

## Cost & Telemetry

### The cost numbers look wrong

Check the estimated cost of each model:

```bash
tokenpak models
```

The prices are part of TokenPak, so a new version can have newer ones:

```bash
tokenpak update
```

### How do I review old cost records?

Preview what cleanup would remove. Read the [retention rules](telemetry.md#data-retention)
before applying changes. The current month's requests stay in the ledger.

```bash
tokenpak cleanup --older-than 90d
```

### Where is my data stored?

A new install uses `~/.tpk`. Existing installations can use `~/.tokenpak`.
Check `tokenpak home path` and any `TOKENPAK_HOME` override first.

| Data | Location |
|------|----------|
| Configuration | `~/.tpk/config.yaml` (`tokenpak config path` shows the file in effect) |
| Session database | `~/.tpk/monitor.db` (`TOKENPAK_HOME` selects another folder) |
| Vault index | Check the database path with `tokenpak index --status` |
| Custom recipes | `recipes/` in the active home |

---

## Indexing

### Indexing is slow

Run calibration first:

```bash
tokenpak calibrate ~/notes --max-workers 8 --rounds 2
tokenpak index ~/notes --auto-workers
```

### Vault search returns irrelevant results

Re-index your vault and try a narrower query. Replace the example with
terms from your files.

```bash
tokenpak index ~/notes
tokenpak search "violet checkerboard" --top-k 3 --budget 256
```

### Index is using too much disk space

Check which database and source folder you are using. Indexing a smaller
directory in a separate database can help narrow the scope.

```bash
tokenpak index --status
```

### Registry DB is corrupt or missing

Keep the original file. Rebuild from your source directory in a new database
and verify it before switching.

```bash
tokenpak --db review.db index ./knowledge-base
tokenpak --db review.db index --status
```

---

## Budget & Cost Alerts

### How do I set a monthly budget?

```bash
tokenpak budget set --monthly 50 --alert-at 80
```

### Budget alert isn't triggering

```bash
tokenpak budget status
tokenpak budget history --month --limit 10
```

Check recorded spend against the target and threshold. A saved percentage
alone does not configure external notifications or [pre-send checks](spend-guard.md).

---

## Reading Logs

### Proxy startup

Use `tokenpak status` to check the running proxy and `tokenpak last` to
confirm that the selected home contains a recent request.

### Per-request trace from an explicitly enabled reduction hook

```
[DEBUG] POST /v1/messages → anthropic (claude-opus-4-6)
[DEBUG] Input tokens raw: 8,240 | after compression: 4,891 | saved: 3,349 (40.6%)
[DEBUG] Forwarding request to api.anthropic.com
[DEBUG] Response: 200 OK in 1,234ms
```

### Systemd log commands

```bash
journalctl --user -u tokenpak -f # live logs
journalctl --user -u tokenpak -n 100 # last 100 lines
journalctl --user -u tokenpak -p err # errors only
```

---

## Getting Help

```bash
tokenpak doctor # comprehensive self-diagnosis
tokenpak logs --lines 25 # recent log lines
tokenpak --version # version info for bug reports
```

File issues at: https://github.com/tokenpak/tokenpak/issues
