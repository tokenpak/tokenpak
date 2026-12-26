# Proxy Setup Guide

How to connect any LLM client to TokenPak.

---

## How the Proxy Works

TokenPak acts as an HTTP proxy between your LLM client and the provider API:

```
Your Client → http://localhost:8766 → [Route / Optional Packing] → Provider API
                                      └──────── Local Stats ────────┘
```

1. Your client sends a normal API request to `localhost:8766`
2. TokenPak applies route policy and any explicitly enabled request hook
3. The resulting request is forwarded to the real provider
4. The response comes back unchanged by the receipt display
5. Cost and token data are recorded locally

The built-in default HTTP path does not call the legacy
`compact_request_body` helper. `TOKENPAK_COMPACT` and
`compression.enabled` therefore do not toggle proxy body compaction. The
`TOKENPAK_COMPACT_THRESHOLD_TOKENS` value is read only when an integration
explicitly calls that helper. Claude Code request bodies remain byte-preserved.

The proxy receives the provider credential header only to forward the request;
it does not persist or log that credential. Anthropic normally uses
`x-api-key`; OpenAI-compatible providers normally use `Authorization`.

---

## Start the Proxy

For a first measured receipt from a real request, use the canonical
[three-command first-receipt path](../first-receipt.md). Its second command is:

```bash
tokenpak serve --profile aggressive --stats-footer
```

The normal defaults remain `balanced` profile with the receipt footer off. The
flags above apply only to that process.

**Supported options:**

```bash
tokenpak serve \
  --port 8766 \
  --profile balanced \
  --stats-footer
```

**Workflow profiles:**

| Profile | When to use |
|---------|-------------|
| `safe` | Conservative operation; no legacy compact-helper invocation |
| `balanced` | Default routing and telemetry profile |
| `aggressive` | Enables opt-in legacy and explicit packing features; role-bearing turns stay preserved |
| `agentic` | Longer-context agent workflows |
| `transparent` | Compatibility passthrough; no body-reduction receipt expected |

---

## Provider Auto-Detection

TokenPak detects the target provider from your request headers and routes accordingly:

| Your `Authorization` format | Routes to |
|----------------------------|-----------|
| `x-api-key` or `anthropic-version` header | `api.anthropic.com` |
| `Bearer sk-...` | `api.openai.com` |
| Custom headers | Configurable via `proxy.passthrough_url` |

---

## Setup by Client

### Claude Code

=== "Environment variable"
    ```bash
    export ANTHROPIC_BASE_URL=http://localhost:8766
    claude
    ```

=== "Settings file"
    In `~/.claude/settings.json`:
    ```json
    {
      "env": {
        "ANTHROPIC_BASE_URL": "http://localhost:8766"
      }
    }
    ```

=== "Per-project"
    In `.claude/settings.json` at your project root:
    ```json
    {
      "env": {
        "ANTHROPIC_BASE_URL": "http://localhost:8766"
      }
    }
    ```

---

### OpenAI Python SDK

```python
from openai import OpenAI

client = OpenAI(
    api_key="sk-your-key",
    base_url="http://localhost:8766/v1"
)

response = client.chat.completions.create(
    model="gpt-4o",
    messages=[{"role": "user", "content": "Hello!"}]
)
```

---

### Config-file clients

In your config file:
```json
{
  "providers": {
    "anthropic": {
      "baseUrl": "http://localhost:8766"
    },
    "openai": {
      "baseUrl": "http://localhost:8766/v1"
    }
  }
}
```

---

### Cursor / Copilot

Set the OpenAI base URL in settings:
```
http://localhost:8766/v1
```

---

### Generic HTTP Client

Replace any provider base URL with `http://localhost:8766`. All standard REST API paths work as-is. TokenPak is protocol-transparent.

---

## Multi-Provider Setup

Use different upstream URLs per provider:

```json
{
  "proxy": {
    "port": 8766,
    "providers": {
      "anthropic": { "url": "https://api.anthropic.com" },
      "openai": { "url": "https://api.openai.com" },
      "custom": { "url": "https://your-openai-compatible.api" }
    }
  }
}
```

---

## Legacy Compact-Helper Configuration

The following compatibility settings remain accepted so existing config does
not break:

- `TOKENPAK_COMPACT` / `compression.enabled` are parsed and exported but have
  no consumer in the default HTTP path.
- `TOKENPAK_COMPACT_THRESHOLD_TOKENS` sets the threshold only for code that
  explicitly calls `compact_request_body`.

Neither setting activates proxy body compaction. Select `--profile` for the
profile's other route-policy and feature settings.

---

## Local Receipt Footer

The footer is off by default. Enable it for one proxy process with
`--stats-footer`. After each completed request, TokenPak prints a one-line
receipt to the proxy terminal's standard error:

```
⚡ TokenPak: 0 tokens saved
```

It does not alter the provider response. In the unmodified reference setup, the
built-in Pak builder preserves every system, user, and assistant conversation
turn, so the measured raw and sent counts are equal. To make the setting
explicit without a CLI flag, use:

```bash
TOKENPAK_STATS_FOOTER=1 tokenpak serve --profile aggressive
```

Use `tokenpak compress` or companion `prune_context` for explicit positive
compression measurements. The offline `tokenpak demo` remains a fixture rather
than a provider-request receipt.

---

## Environment Variables

Override any config value with env vars:

| Variable | Default | Description |
|----------|---------|-------------|
| `TOKENPAK_PORT` | `8766` | Proxy listen port |
| `TOKENPAK_MODE` | `hybrid` | Request-policy mode used by eligible explicit stages |
| `TOKENPAK_COMPACT` | `1` | Legacy compatibility value; no default-HTTP effect |
| `TOKENPAK_COMPACT_THRESHOLD_TOKENS` | `1500` in `balanced` | Threshold for explicit `compact_request_body` callers only |
| `TOKENPAK_DB` | `~/.tpk/monitor.db` | Path of a ledger that already exists |
| `TOKENPAK_PROFILE` | saved profile, or `balanced` | Workflow profile used by the proxy. `tokenpak setup` saves it as `profile` in `config.yaml`; `tokenpak explain` shows the settings of each profile |
| `TOKENPAK_STATS_FOOTER` | `0` | Print per-request receipt to proxy stderr |

---

## Systemd service on Linux

First confirm that the proxy starts in the intended account and environment.
For managed deployment, use the [deployment guide](../DEPLOYMENT.md).
Use the actual unit name and scope chosen by the administrator. A user
service and a system service have different configuration locations.

---

## Troubleshooting

**Proxy not reachable:**
```bash
tokenpak doctor
# Checks port binding, config, firewall
```

**`TOKENPAK_COMPACT` does not change proxy request bodies:** This is expected.
The default HTTP path does not call the legacy compact helper. Use
`tokenpak compress` for explicit, local compaction or an integration that
explicitly invokes `compact_request_body`; lowering the threshold on
`tokenpak serve` does not activate that path.

**Higher latency than expected:**
```bash
# Compare with the conservative profile for one process
tokenpak serve --profile safe
```

**API key errors**

Check the account that launches the proxy, the configured provider and
the client’s intended endpoint. Use `tokenpak doctor` for local configuration
checks. Keep authorization headers and request bodies out of diagnostic
reports. A successful local configuration check does not establish that
the provider accepted a request.
