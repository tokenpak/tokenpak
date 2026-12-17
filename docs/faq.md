# FAQ & Troubleshooting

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
# ⚡ TokenPak: 0 tokens saved
```

Disable by unsetting or setting `TOKENPAK_STATS_FOOTER=0`.

### Will TokenPak break if a provider changes their API?

The proxy applies provider-specific routing, header, credential, validation,
and optional request-hook policies. Adapters fail open where their contract
allows it, but a provider protocol change can still require an adapter update.
Claude Code request bodies retain their byte-preserved route policy.

### Where does my request go?

The client connects to the local TokenPak proxy. A provider-bound request
continues to the configured upstream, which can process its contents and
charge for usage. The proxy handles the request headers and body along that
route. Keep authentication in the client and avoid posting credentials,
headers or raw logs when troubleshooting. See [local data](telemetry.md).

### Can I use multiple clients?

Review the supported integrations with `tokenpak integrate`. Each client
needs the right base URL, model and credentials for its provider. Start by
verifying one route and one receipt before adding a second.

### How do I measure overhead?

Use comparable requests and the same model. Record first-run and warmed
latencies separately. [Value proof](guides/value-proof.md) describes a
comparison that sends real provider requests and can incur charges.

## Installation

### The package installs but the command is missing

Use the interpreter from your active project environment. Check that it is
Python 3.10 or newer and that it can find the package.

```console
python --version
python -m pip show tokenpak
python -m tokenpak --version
```

If the module works and the command does not, activate the environment
where you installed it or continue using `python -m tokenpak`. If the
package is missing, use `python -m pip install tokenpak` in that environment.
See the [installation guide](install-guide.md) for other options.

## Proxy

### The port is in use or the client gets a connection error

Run `tokenpak status`. If the proxy is already serving this project,
connect the client to the address in use. If another service owns the
port, choose an unused one for a foreground session.

```console
tokenpak serve --port 8767
```

In another terminal, use the same port in the client. Clients that append
`/chat/completions` need the `/v1` suffix. Clients that append `/v1/messages`
need the base address without that suffix. Stop the foreground server with
Ctrl+C when finished.

### Requests time out or the provider returns 401

```console
tokenpak doctor
tokenpak logs --lines 25
```

Check the configured provider, the client's sign-in and the selected port.
If the proxy is healthy, check the upstream service and your network.
Review any logs locally before sharing a minimal, redacted issue report.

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

## Cost and telemetry

### Why is the estimate different from my invoice?

Check the period and profile first. A live session can overlap today's
recorded traffic. A local estimate depends on model identification, usage
reported by the provider and available pricing. See [workload pricing](workload-pricing.md)
and [reading reports](guides/telemetry.md).

### Where is my data stored?

A fresh installation normally uses `~/.tpk/`. Existing installations may
use `~/.tokenpak/`, and `TOKENPAK_HOME` selects a profile. Check
`tokenpak config path` and the database path printed by `tokenpak index --status`.
See [local data and telemetry](telemetry.md) before moving or sharing files.

## Indexing

### How do I refresh or narrow the results?

```console
tokenpak index notes
tokenpak index --status
tokenpak search "violet checkerboard" --top-k 3 --budget 256
```

Use the folder you actually indexed. A search can match file paths as
well as stored text. If you see results from other projects, try a new
database for this directory.

```console
tokenpak --db review.db index notes
tokenpak --db review.db search checkerboard
```

### What if the index is missing or unreadable?

Check that every command uses the same home and `--db` value. If a writer is
busy, retry after it finishes. For a damaged file, keep the original and
build a separate index from your source directory. Verify the new one before
changing your setup. See [local indexing](cache.md) for storage details and
calibration commands.

## Budget and alerts

### How do I set a threshold?

```console
tokenpak budget set --monthly 50 --alert-at 80
tokenpak budget status
```

This example saves a $50 monthly target with an 80 percent threshold.
If the status looks low, check `tokenpak budget history --month` and compare
the recorded dates. For alerts, distinguish the CLI's reported threshold
from an external notification or a pre-send [Spend Guard](spend-guard.md)
decision.

## Getting help

Include the TokenPak version, operating system, exact command with private
values removed, expected result and actual output. Start with a minimal
example in a temporary folder.

```console
tokenpak --version
tokenpak doctor
```

[Report a reproducible issue](https://github.com/tokenpak/tokenpak/issues).
