# TokenPak Troubleshooting Guide

Find your problem fast. Every section follows **Problem → Cause → Fix** with copy-paste commands.

---

## Table of Contents

1. [Can't Connect](#1-cant-connect)
2. [401 Unauthorized](#2-401-unauthorized)
3. [Provider Errors (502)](#3-provider-errors-502)
4. [Rate Limit Errors (429)](#4-rate-limit-errors-429)
5. [Config Won't Load](#5-config-wont-load)
6. [Docker Container Exits Immediately](#6-docker-container-exits-immediately)
7. [pip install Fails](#7-pip-install-fails)
8. [High Latency](#8-high-latency)
9. [Cost Data Missing or Zero](#9-cost-data-missing-or-zero)
10. [Logs Not Showing / Wrong Level](#10-logs-not-showing-wrong-level)
11. [Cache Not Working](#11-cache-not-working)
12. [Compression Not Reducing Tokens](#12-compression-not-reducing-tokens)
13. [Missing Python Dependencies](#13-missing-python-dependencies)
14. [Permission Errors at Startup](#14-permission-errors-at-startup)
15. [Memory Leaks](#15-memory-leaks)
16. [CPU Spikes](#16-cpu-spikes)
17. [Performance Profiling](#17-performance-profiling)
18. [Cloud Deployments](#18-cloud-deployments)
19. [Quick Triage Runbook](#19-quick-triage-runbook)
21. [Getting More Help](#getting-more-help)

---

## 1. Can't Connect

### Problem

Client gets "Connection refused" or hangs when trying to reach the TokenPak proxy.

### Diagnose

```bash
# Is the proxy running?
ps aux | grep -E 'tokenpak|proxy' | grep -v grep

# Is anything listening on the expected port?
ss -ltnp | grep :8766

# Can you reach it locally?
curl -fsS http://127.0.0.1:8766/health
```

### Cause A: Proxy not running

**Fix:**
```bash
# Start the proxy
tokenpak serve

# Or start via Python module
python -m tokenpak serve --port 8766
```

### Cause B: Wrong port

The default port is `8766`. If you changed it, make sure your client matches.

**Fix:**
```bash
# Check what port the proxy is configured to use
echo $TOKENPAK_PORT

# Start on a specific port
tokenpak serve --port 8766

# Or set via environment
export TOKENPAK_PORT=8766
tokenpak serve
```

### Cause C: Firewall blocking the port

**Fix:**
```bash
# Check if firewall is blocking (Linux)
sudo iptables -L -n | grep 8766

# Allow the port (ufw)
sudo ufw allow 8766/tcp

# Allow the port (firewalld)
sudo firewall-cmd --add-port=8766/tcp --permanent
sudo firewall-cmd --reload
```

### Cause D: Port already in use by another process

**Fix:**
```bash
# Find what's using the port
sudo lsof -iTCP:8766 -sTCP:LISTEN -n -P

# Kill the conflicting process (replace PID)
kill <PID>

# Or use a different port
export TOKENPAK_PORT=8767
tokenpak serve
```

See also: [TP-E101: Connection Error](errors.md#tp-e101-connection-error)

---

## 2. 401 Unauthorized

### Problem

Requests to providers through TokenPak fail with `401 Unauthorized` or `Authentication failed`.

### Diagnose

```bash
# Check if API keys are set
printenv | grep -iE 'ANTHROPIC_API_KEY|OPENAI_API_KEY'

# Test the key directly (Anthropic example)
curl -s -o /dev/null -w "%{http_code}" \
 -H "x-api-key: $ANTHROPIC_API_KEY" \
 -H "content-type: application/json" \
 -d '{"model":"claude-haiku-3-5","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}' \
 https://api.anthropic.com/v1/messages

# Should return 200. If 401, the key is bad.
```

### Cause A: API key not set or empty

**Fix:**
```bash
# Set the key (Anthropic)
export ANTHROPIC_API_KEY="sk-ant-..."

# Set the key (OpenAI)
export OPENAI_API_KEY="sk-..."

# Restart TokenPak after setting keys
tokenpak serve
```

### Cause B: API key is wrong or expired

**Fix:**
1. Go to the provider's console:
 - Anthropic: https://console.anthropic.com/settings/keys
 - OpenAI: https://platform.openai.com/api-keys
2. Generate a new API key
3. Update your environment variable
4. Restart TokenPak

### Cause C: Key not passed correctly through proxy

The proxy must forward the `Authorization` or `x-api-key` header to the upstream provider.

**Fix:**
```bash
# Verify the proxy is forwarding auth headers
curl -v -H "x-api-key: $ANTHROPIC_API_KEY" http://127.0.0.1:8766/v1/messages 2>&1 | grep -i "authorization\|x-api-key"
```

If headers are stripped, check your proxy config for header forwarding rules.

See also: [TP-E202: Invalid API Key](errors.md#tp-e202-invalid-api-key), [TP-E203: Missing API Key](errors.md#tp-e203-missing-api-key)

---

## 3. Provider Errors (502)

### Problem

TokenPak returns 502 Bad Gateway. The upstream provider (Anthropic, OpenAI, etc.) is unreachable or erroring.

### Diagnose

```bash
# Check proxy health (should be 200)
curl -fsS http://127.0.0.1:8766/health

# Test upstream provider directly (bypass TokenPak)
curl -s -o /dev/null -w "%{http_code}" https://api.anthropic.com/v1/messages
# Should return 401 (no key) or 200 (with key). If timeout/5xx, provider is down.

# Check provider status pages
# Anthropic: https://status.anthropic.com
# OpenAI: https://status.openai.com
```

### "The provider may have processed and charged the request"

The connection ended, timed out or gave an incomplete answer after TokenPak sent
the request. TokenPak does not send such a request again, because the provider
can charge for each send. If the request goes out again, from you or from your
client, the provider can charge it again. Claude Code and Codex repeat many
failed requests themselves. TokenPak does not control that, and counts each
repeat as a new request. There is no warning in a stream that your client gets
compressed, or that TokenPak cannot decompress. If it breaks off, it only ends.

HTTP 502 and 504 from the provider mean the same: **the provider may have charged
for the request**, also when the message does not say so. A gateway sends them when
the server behind it gave no good answer, which can be after the work. TokenPak
passes them on at once, with their status. A JSON body is the text of the gateway:
it stays unchanged and has no warning. If the body is empty or not JSON, such as
an HTML page, your client gets a JSON error of TokenPak with the warning. The
experimental async server passes on every complete body unchanged, so no 502 or
504 of the provider has the warning there.

TokenPakGuard keeps the projected spend of such a request, because no usage tells
what the provider charged. Until the hold ends, a cap can refuse a request that
would fit without it. The hold ends after 10 minutes or at a restart of the proxy.
When `reservations_enabled` is on, the hold is in the database: it survives a
restart and ends after `reservation_ttl_seconds` (default 600).

TokenPak still repeats a request that did not reach the provider, and one that
the provider refused with HTTP 429, HTTP 503 or the HTTP/2 error
`REFUSED_STREAM`, up to `TOKENPAK_UPSTREAM_RETRIES` sends in all (default 3).
After an approval for one request, such as `yes` or `[TPK: allow=once]`, it does
not repeat a 503. This applies to TokenPakGuard and to a pause of Session Reroute.

When a connection from an earlier request ends at once after the next send, or
fails during the answer, the requests to that host and port get new connections
for 5 minutes.

### Cause A: Provider is having an outage

**Fix:**
1. Check the provider status page (links above)
2. Wait for the outage to resolve
3. Or select a model of another provider in your client. TokenPak does not change the provider

### Cause B: Your API key is invalid for the requested model

**Fix:**
```bash
# Test with a cheaper model first
curl -s -H "x-api-key: $ANTHROPIC_API_KEY" \
 -H "content-type: application/json" \
 -d '{"model":"claude-haiku-3-5","max_tokens":10,"messages":[{"role":"user","content":"test"}]}' \
 https://api.anthropic.com/v1/messages
```

If Haiku works but Opus doesn't, your account may not have access to that model tier.

### Cause C: Network issue between TokenPak and provider

**Fix:**
```bash
# Check DNS resolution
nslookup api.anthropic.com

# Check connectivity
curl -v --max-time 10 https://api.anthropic.com 2>&1 | head -20

# Check proxy/firewall rules for outbound HTTPS
```

See also: [TP-E501: Provider Error](errors.md#tp-e501-provider-error)

### Matching a forwarded response to a proxy log

Use `X-TokenPak-Request-ID` to find the request in the local proxy log.
The synchronous proxy strips any upstream `X-TokenPak-Request-ID` and stamps
its own correlation ID once per hop across buffered, streaming SSE, compressed,
error, and cancelled responses.

The synchronous proxy preserves the provider's first nonempty `X-Request-ID`
once (and preserves `Request-ID` separately with the same first-value rule)
for upstream support requests. If the provider omits `X-Request-ID`, the proxy
supplies its own correlation ID in that field.

### Native vs local-estimate token counting

Every successful token-count response labels its source with
`X-TokenPak-Token-Count-Source` (any upstream copy of TokenPak count headers is
suppressed):

- `POST /v1/messages/count_tokens` defaults to local estimation without an
  upstream round-trip (`X-TokenPak-Token-Count-Source: local-estimate` and
  `X-TokenPak-Token-Counter: <counter>`). The `input_tokens` value is an
  estimate computed on this machine — use provider usage data for billed counts.
- To forward `POST /v1/messages/count_tokens` natively to Anthropic, set
  `TOKENPAK_NATIVE_COUNT_TOKENS=native` (always forward) or
  `TOKENPAK_NATIVE_COUNT_TOKENS=auto` (forward when Anthropic credentials or a
  configured route are present, falling back to a labelled `local-estimate`
  only when no upstream credential is supplied). You can also override per
  request with the `X-TokenPak-Count-Mode: local | native | auto` header
  (stripped before forwarding upstream). Native forwarding never silently
  substitutes a local estimate on an upstream error or credential mismatch.
- Successful native count responses (`POST /v1/messages/count_tokens` in native
  mode or via an absolute Anthropic URL, `POST /v1/responses/input_tokens` on
  the OpenAI API-key route, and Google `POST /v1/models/<model>:countTokens` /
  `/v1beta/models/<model>:countTokens`) return
  `X-TokenPak-Token-Count-Source: provider` without `X-TokenPak-Token-Counter`.
  Error responses (`4xx`/`5xx`) omit both headers.

### Supported short provider resource paths (404 / 405 / 400 explanations)

TokenPak distinguishes strictly allowlisted non-POST resource forwarding from
short `POST` routing (while preserving query strings, headers, streaming/binary
downloads with length or chunked truncation framing, outbound DLP scanning,
errors, and credential-to-vendor isolation):

- **Non-POST short resource paths (`GET`, `DELETE`, `PUT`, `PATCH`)** are
  allowlisted for OpenAI and Anthropic to the table below. Any other such path
  returns `404 unsupported_path`. A Google path that the table does not name
  goes to Google, such as `/v1beta/openai/models` or
  `/v1beta/models/{m}/operations/{id}`, and so does every `GET /v1/models/{name}`
  to its provider, also for a name with `:` or `/`. A method that a known path
  does not have returns `405 method_not_allowed` with an `Allow` header.
- **Short `POST` paths** support the documented model, token-counting, and
  resource endpoints (including `/v1/messages`, `/v1/messages/count_tokens`,
  `/v1/messages/batches`, `/v1/messages/batches/{id}/cancel`,
  `/v1/chat/completions`, `/v1/completions`, `/v1/responses`,
  `/v1/responses/compact`, `/v1/responses/input_tokens`,
  `/v1/responses/{id}/cancel`, `/v1/embeddings`, `/v1/moderations`,
  `/v1/images/*`, `/v1/audio/*`, `/v1/files`, `/v1/batches`,
  `/v1/batches/{id}/cancel`, `/codex/*`, and Google `/{v1,v1beta,v1alpha}/*` /
  `/upload/{v1,v1beta,v1alpha}/files` / `:generateContent` /
  `:streamGenerateContent` / `:batchGenerateContent` / `:countTokens` /
  `:embedContent` / `:batchEmbedContents` / `:predict`), while rejecting `POST`
  on `GET`/`DELETE`-only resource subpaths with `405 method_not_allowed`,
  rejecting path traversal/fragments on `/v1/*`, `/codex/*`, and Google short
  paths with `404 unsupported_path`, and preserving forward-compatible
  passthrough for unrecognized `/v1/*`, `/v1/messages/*`, and Google `POST`
  subpaths.
- **`HEAD`, `OPTIONS`, and unknown HTTP verbs (`TRACE`, etc.)** are never
  forwarded (`405 method_not_allowed` with an `Allow` header and empty body on
  `HEAD`, or `501 proxy_error` JSON via the proxy's JSON `send_error` override
  for unknown verbs).

| Resource family | Short paths | Allowed methods |
|---|---|---|
| Files (OpenAI / Anthropic / Google) | `/v1/files`, `/v1/files/{id}`, `/v1/files/{id}/content`, `/{v1beta,v1alpha}/files[/{id}[/content]]` | `GET`/`POST` (list/upload), `GET`/`DELETE` (metadata/delete), `GET` (framed raw stream) |
| OpenAI Batches | `/v1/batches`, `/v1/batches/{id}`, `/v1/batches/{id}/cancel` | `GET`/`POST`, `GET`, `POST` |
| Anthropic Message Batches | `/v1/messages/batches`, `/v1/messages/batches/{id}`, `/v1/messages/batches/{id}/results`, `/v1/messages/batches/{id}/cancel` | `GET`/`POST`, `GET`/`DELETE`, `GET` (framed JSONL stream), `POST` |
| OpenAI Responses | `/v1/responses`, `/v1/responses/compact`, `/v1/responses/input_tokens`, `/v1/responses/{id}`, `/v1/responses/{id}/input_items`, `/v1/responses/{id}/cancel` | `POST`, `POST` (API key or Codex OAuth), `POST` (API key), `GET` (buffered or `?stream=true` SSE)/`DELETE` (API key), `GET` (API key), `POST` (API key) |
| Models & Google resources | `/v1/models`, `/v1/models/{id}` (including OpenAI `ft:...` fine-tuned IDs; `DELETE /v1/models/{id}` returns `405` on short paths — use an absolute OpenAI URL to delete fine-tuned models), `/{v1,v1beta,v1alpha}/models/{m}:{op}`, `/{v1,v1beta,v1alpha}/cachedContents[/{id}]`, `/{v1,v1beta,v1alpha}/batches[/{id}[:cancel]]`, `/{v1,v1beta,v1alpha}/operations[/{id}]`, `/upload/{v1,v1beta,v1alpha}/files` | `GET` (catalog), `POST` (Gemini RPC ops), `GET`/`POST` & `GET`/`PATCH`/`DELETE` (cachedContents), `GET`/`POST`/`DELETE` (batches/operations), `POST`/`PUT` (upload) |

Raw binary and JSONL downloads (`/v1/files/{id}/content`,
`/v1/messages/batches/{id}/results`) stream exact wire bytes with
`Content-Encoding` preserved unchanged and forward a single valid upstream
`Content-Length` when present, or use HTTP/1.1 `Transfer-Encoding: chunked`
(omitting the terminal chunk on upstream drop) so HTTP/1.1 clients raise an
incomplete-read error when a framed upstream response is interrupted. For
HTTP/1.0 clients receiving an unknown-length upstream raw download, TokenPak
spools up to 16 MiB before committing `200 OK` headers (returning a `502` JSON
error on mid-stream interruption of a chunked upstream response, or
`raw_stream_requires_http11` if the spool limit is exceeded). Note that
truncation detection requires the upstream response to use `Content-Length` or
`Transfer-Encoding: chunked` framing; if an upstream sends a close-delimited
response (neither `Content-Length` nor chunked encoding), HTTP transport cannot
distinguish an unexpected connection close from normal EOF, so both HTTP/1.0
spooled and HTTP/1.1 chunked forwarding treat the received bytes as complete.

Requests refused locally return structured JSON errors with
`X-TokenPak-Request-ID`:

- **`404 unsupported_path`** — OpenAI or Anthropic short path is not allowlisted (or a path contains
  traversal, invalid ID characters, or fragments); send an absolute URL to an
  allowed provider host for other endpoints.
- **`404 unsupported_provider_path`** — OpenAI Platform `/v1/responses/*`
  subpaths (`/v1/responses/input_tokens`, `/v1/responses/{id}`,
  `/v1/responses/{id}/input_items`, `/v1/responses/{id}/cancel`) were called
  with a ChatGPT Codex OAuth bearer token; send an OpenAI API key
  (`Authorization: Bearer sk-...`) instead. (`POST /v1/responses` and
  `POST /v1/responses/compact` are supported on Codex OAuth.)
- **`405 method_not_allowed`** (always includes an `Allow` header; zero body on
  `HEAD`) — HTTP method is not permitted on that resource path (for example
  `PUT /v1/files/{id}`, `DELETE /v1/batches/{id}`, `DELETE /v1/models/{id}`,
  `GET` on Gemini `:countTokens`/`:batchGenerateContent`/`:predict`, `HEAD`, or
  `OPTIONS`).
- **`400 ambiguous_provider_path`** — shared `/v1/files*` path (`GET`, `POST`,
  or `DELETE`) called without a provider-identifying header (`x-api-key` /
  `anthropic-version` / `anthropic-beta`, `Authorization: Bearer`, or
  `x-goog-api-key` / `?key=`), custom provider, or configured credential.
- **`400 credential_vendor_mismatch`** — credential prefix belongs to a
  different vendor than the resolved destination.
- **`400 provider_path_mismatch`** — short path belongs to a different built-in
  provider than the resolved route.
- **`400 invalid_count_mode`** — unrecognized value in `X-TokenPak-Count-Mode`
  or `TOKENPAK_NATIVE_COUNT_TOKENS` (valid values: `local`, `native`, `auto`).
- **`400 invalid_request`** — malformed framing (such as `Content-Length`
  mismatch) or invalid request parameters.
- **`500 credential_resolution_error`** — unexpected credential-router failure
  during `auto` token counting or shared-file credential lookup (fails closed
  instead of guessing a provider or returning an unrequested local estimate).
- **`501 proxy_error`** — unknown HTTP verb (such as `TRACE`); returned as JSON
  with `X-TokenPak-Request-ID` and never forwarded.

### Missing upstream recovery record

When the proxy saves metadata for an upstream failure, it uses the request ID
as the filename `<request_id>.json` in the upstream recovery directory. Both
proxy implementations use a nonempty `X-Request-ID` header when supplied and
generate an ID otherwise.

Use 1 to 128 ASCII characters from `A-Z`, `a-z`, `0-9`, `.`, `_`, and `-`.
For example, `Req_1.2` and standard UUIDs are supported. The IDs `.` and `..`
are excluded. The part before the first period also cannot be `CON`, `PRN`,
`AUX`, `NUL`, `COM1` through `COM9`, or `LPT1` through `LPT9`, regardless of
case. For example, `nul.backup` is excluded on POSIX as well as Windows.

On both Windows and POSIX, an unsupported ID skips the recovery write before
TokenPak accesses the recovery directory. The upstream error is still reported.
The error for the client contains the `request_id`, not the path of the record.
The proxy prints the path in its own output when it saved a record.

---

## 4. Rate Limit Errors (429)

### Problem

Getting `429 Too Many Requests` from the provider through TokenPak.

### Diagnose

```bash
# Check the Retry-After header in the error response
curl -v http://127.0.0.1:8766/v1/messages ... 2>&1 | grep -i "retry-after"
```

### Cause A: Exceeding provider rate limits

**Fix:**
1. Wait the duration specified in `Retry-After`
2. Reduce request frequency
3. Upgrade your provider plan for higher limits

### Cause B: Multiple clients sharing the same API key

**Fix:**
- Use separate API keys per client/agent if possible
- If sharing a key, coordinate rate limits across clients

See also: [TP-E301: Rate Limit Exceeded](errors.md#tp-e301-rate-limit-exceeded)

---

## 5. Config Won't Load

### Problem

TokenPak exits on startup with config-related errors, or loads with unexpected defaults.

### Diagnose

```bash
# Show the file in effect
tokenpak config path

# Check it: damaged lines, wrong values and names that TokenPak does not know
tokenpak config validate

# Check environment variable overrides
printenv | grep TOKENPAK_
```

### Cause A: YAML syntax errors

`tokenpak config validate` reports the line and column of the error. Common issues:

- A missing space after the colon: `port:8766` → should be `port: 8766`
- A tab in the indentation → use spaces
- A `:` or `#` in a text without quotes

### Cause B: Wrong data types

For example, `port` must be an integer, not a string. `tokenpak config validate`
names each wrong value. It also names each setting that TokenPak does not read, for
example after a typing error, because that setting has no effect.

| Exit code | Meaning |
|---|---|
| 0 | No wrong value. There can be warnings. |
| 1 | At least one wrong value |
| 3 | No configuration file |
| 8 | The file cannot be read |

`tokenpak config validate --config FILE` checks another file.

**Fix:**
```yaml
port: 8766
mode: hybrid
compression:
  enabled: true
  threshold_tokens: 1500
```

`tokenpak config set <name> <value>` checks the type before it writes:

```bash
tokenpak config set port 8766
```

The compression fields remain type-checked for compatibility. `enabled` does
not control body compaction in the default HTTP path; `threshold_tokens` is
used only by explicit `compact_request_body` callers.

### Cause C: Config file not found

TokenPak looks for a setting in this order:
1. Environment variables (`TOKENPAK_PORT`, `TOKENPAK_MODE`, etc.)
2. The configuration file: the one that `TOKENPAK_CONFIG` names, or `config.yaml`
   in `TOKENPAK_HOME`, `~/.tpk` or `~/.tokenpak`
3. Built-in defaults

**Fix:**
```bash
# Create the file with the default values
tokenpak config init

# Or use env vars (no config file needed)
export TOKENPAK_PORT=8766
export TOKENPAK_MODE=hybrid
tokenpak serve
```

See also: [TP-E001: Config Error](errors.md#tp-e001-config-error), [TP-E004: Invalid Config File](errors.md#tp-e004-invalid-config-file)

---

## 6. Docker Container Exits Immediately

### Problem

`docker run tokenpak` starts then immediately stops. `docker ps` shows the container as exited.

### Diagnose

```bash
# Check exit code and logs
docker ps -a | grep tokenpak
docker logs <container_id>

# Check if config volume is mounted
docker inspect <container_id> | grep -A5 Mounts
```

### Cause A: The container runs, but it does not answer

For the proxy in the container, your computer is another computer. So it needs the address
and a token.

**Fix:**
```bash
export TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)"
docker run -d \
 -e TOKENPAK_BIND_ADDRESS=0.0.0.0 \
 -e TOKENPAK_PROXY_AUTH_TOKEN \
 -p 127.0.0.1:8766:8766 \
 tokenpak:latest
```

Use these two variables in the commands below too.

### Cause B: Port conflict inside container

**Fix:**
```bash
# Ensure TOKENPAK_PORT matches the EXPOSE and -p mapping
docker run -d \
 -e TOKENPAK_PORT=8766 \
 -p 8766:8766 \
 tokenpak:latest

# If you change the port, update all three:
docker run -d \
 -e TOKENPAK_PORT=9000 \
 -p 9000:9000 \
 tokenpak:latest
```

### Cause C: Config path doesn't exist in container

**Fix:**
```bash
# Mount your config file
docker run -d \
 -v ~/.tpk/config.yaml:/app/config.yaml \
 -e TOKENPAK_CONFIG=/app/config.yaml \
 -p 8766:8766 \
 tokenpak:latest
```

### Cause D: Python version mismatch in image

TokenPak requires Python ≥ 3.11. The official Dockerfile uses 3.11.

**Fix:**
```bash
# Rebuild with correct base
docker build --no-cache -t tokenpak:latest .

# Verify Python version in container
docker run --rm tokenpak:latest python -V
```

---

## 7. pip install Fails

### Problem

`pip install tokenpak` fails with errors.

### Diagnose

```bash
# Check Python version
python3 --version
# Must be >= 3.11

# Check pip version
pip --version

# Try verbose install to see the full error
pip install tokenpak -v 2>&1 | tail -30
```

### Cause A: Python version too old

TokenPak requires Python ≥ 3.11.

**Fix:**
```bash
# Check version
python3 --version

# If < 3.11, install a newer Python
# Ubuntu/Debian:
sudo apt update && sudo apt install python3.11 python3.11-venv

# macOS (Homebrew):
brew install python@3.11

# Create a venv with the right version
python3.11 -m venv ~/.tokenpak-venv
source ~/.tokenpak-venv/bin/activate
pip install tokenpak
```

### Cause B: Dependency conflict

**Fix:**
```bash
# Use a fresh virtual environment (recommended)
python3 -m venv ~/.tokenpak-venv
source ~/.tokenpak-venv/bin/activate
pip install --upgrade pip
pip install tokenpak

# If a specific dependency conflicts:
pip install tokenpak --no-deps
pip install -r <(pip show tokenpak | grep Requires | sed 's/Requires: //' | tr ',' '\n')
```

### Cause C: Missing system dependencies

Some optional features need system libraries (e.g., Pillow for image compression).

**Fix:**
```bash
# Ubuntu/Debian
sudo apt install python3-dev libjpeg-dev zlib1g-dev

# macOS
brew install libjpeg zlib

# Then install the optional package
pip install pillow
```

---

## 8. High Latency

### Problem

Requests through TokenPak are noticeably slower than going directly to the provider.

### Diagnose

```bash
# Measure TokenPak overhead vs direct provider
# Step 1: Time through TokenPak
time curl -s -o /dev/null \
 -H "x-api-key: $ANTHROPIC_API_KEY" \
 -H "content-type: application/json" \
 -d '{"model":"claude-haiku-3-5","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}' \
 http://127.0.0.1:8766/v1/messages

# Step 2: Time direct to provider
time curl -s -o /dev/null \
 -H "x-api-key: $ANTHROPIC_API_KEY" \
 -H "anthropic-version: 2023-06-01" \
 -H "content-type: application/json" \
 -d '{"model":"claude-haiku-3-5","max_tokens":10,"messages":[{"role":"user","content":"hi"}]}' \
 https://api.anthropic.com/v1/messages

# The difference is TokenPak overhead. Should be < 50ms.
```

### Cause A: Provider latency (not TokenPak)

If both times are slow, the provider is slow. TokenPak can't fix upstream latency.

**Fix:**
- Check provider status page
- Try a different model (Haiku is faster than Opus)
- Wait for the provider to recover

### Cause B: An explicit integration performs compression work

The default HTTP path does not call `compact_request_body`, so changing
`TOKENPAK_COMPACT` or its threshold on `tokenpak serve` cannot remove latency
from that helper. If a calling integration invokes the helper explicitly,
profile that integration and disable or retune the call there.

### Cause C: Slow disk I/O (affects cache and telemetry)

**Fix:**
```bash
# Check disk performance
dd if=/dev/zero of=/tmp/testfile bs=1M count=100 oflag=direct 2>&1 | tail -1

# If slow, stop the proxy and move the folder of TokenPak to faster storage
tokenpak stop
mv ~/.tpk /fast-ssd/tokenpak
export TOKENPAK_HOME=/fast-ssd/tokenpak  # also in your shell profile
tokenpak start
```

---

## 9. Cost Data Missing or Zero

### Problem

The dashboard or `tokenpak cost` shows $0.00 or empty data even though requests are going through.

### Diagnose

```bash
# Check if telemetry DB has data
python3 -c "
from tokenpak.telemetry.storage import TelemetryDB
from pathlib import Path
db = TelemetryDB(str(Path.home() / '.tokenpak/telemetry.db'))
stats = db.stats()
print(stats)
db.close()
"

# Check if events are being recorded
python3 -c "
from tokenpak.telemetry.storage import TelemetryDB
from pathlib import Path
db = TelemetryDB(str(Path.home() / '.tokenpak/telemetry.db'))
traces = db.list_traces(limit=5)
for t in traces:
 print(f' trace={t[\"trace_id\"][:12]}... cost={t.get(\"actual_cost\", 0):.4f}')
db.close()
"
```

### Cause A: Telemetry database doesn't exist

**Fix:**
```bash
# Check the DB path
ls -la ~/.tokenpak/telemetry.db

# If missing, it will be created automatically on next proxy start
tokenpak serve
```

### Cause B: Events recorded but no cost data

The cost table may be empty even when events exist. This happens if the pricing lookup fails (unsupported model or missing pricing data).

**Fix:**
```bash
# Backfill baseline costs from existing data
python3 -c "
from tokenpak.telemetry.storage import TelemetryDB
from pathlib import Path
db = TelemetryDB(str(Path.home() / '.tokenpak/telemetry.db'))
result = db.backfill_baseline_costs()
print(f'Eligible: {result[\"eligible\"]}, Updated: {result[\"updated\"]}, Skipped: {result[\"skipped\"]}')
db.close()
"
```

### Cause C: Provider doesn't report usage

Some providers or endpoints don't include token usage in their response.

**Fix:**
Check the `usage_source` field in the tp_usage table:
```bash
python3 -c "
import sqlite3
from pathlib import Path
conn = sqlite3.connect(str(Path.home() / '.tokenpak/telemetry.db'))
for row in conn.execute('SELECT usage_source, COUNT(*) FROM tp_usage GROUP BY usage_source').fetchall():
 print(f' {row[0]}: {row[1]} records')
conn.close()
"
```

If most records show `unknown`, the provider responses aren't including usage data.

---

## 10. Logs Not Showing / Wrong Level

### Problem

TokenPak logs are missing, empty, or not showing enough detail to debug issues.

### Diagnose

```bash
# Check current log level
echo $TOKENPAK_LOG_LEVEL
# Empty means default (info)

# Check if logs are going to a file
ls -la ~/.tokenpak/*.log 2>/dev/null

# Check systemd journal (if running as service)
journalctl --user -u tokenpak -n 20 --no-pager
```

### Cause A: Log level too high (hiding useful messages)

**Fix:**
```bash
# Enable debug logging
export TOKENPAK_LOG_LEVEL=debug

# Restart the proxy
tokenpak serve
```

Log levels (least → most verbose): `error` → `warning` → `info` → `debug`

### Cause B: Logs going to wrong destination

**Fix:**
```bash
# Run in foreground to see stdout logs
tokenpak serve

# If running via systemd, check journal
journalctl --user -u tokenpak -f

# If running via Docker
docker logs -f <container_name>
```

### Cause C: Log file permissions

**Fix:**
```bash
# Check log directory permissions
ls -la ~/.tokenpak/

# Fix permissions
chmod 755 ~/.tokenpak
chmod 644 ~/.tokenpak/*.log 2>/dev/null

# If running as a different user (Docker/systemd)
chown -R $(whoami) ~/.tokenpak
```

---

## 11. Cache Not Working

### Problem

Same prompts aren't hitting the cache. Cache hit rate is 0% or unexpectedly low.

### Diagnose

```bash
# Check cache stats
curl -fsS http://127.0.0.1:8766/stats | python3 -m json.tool

```

`TOKENPAK_COMPACT` does not enable the proxy cache.

### Cause B: Prompts have varying metadata

If each request includes timestamps, random IDs, or other changing data in the prompt, the cache key will differ every time.

**Fix:**
- Normalize prompts before sending (strip timestamps, request IDs)
- Move variable data out of the system prompt into user messages
- Use stable message ordering

### Cause C: Cache evicted too quickly (too small)

`TOKENPAK_COMPACT_CACHE_SIZE` sizes only the explicit compact helper's internal
text cache; it does not resize the proxy request cache. Inspect the cache
implementation configured for the affected request path.

See also: [TP-E401: Cache Error](errors.md#tp-e401-cache-error)

---

## 12. Compression Not Reducing Tokens

### Problem

Token counts show minimal or no reduction.

### Diagnose

```bash
# Exercise an explicit local compression path
tokenpak compress --help
```

### Cause A: The default HTTP path has no compact-helper call

This is expected. `TOKENPAK_COMPACT` and `compression.enabled` are retained for
compatibility but do not toggle proxy request-body compaction.

Use `tokenpak compress` explicitly or an integration that explicitly invokes
`compact_request_body`.

### Cause B: An explicit helper input is below its threshold

`TOKENPAK_COMPACT_THRESHOLD_TOKENS` applies only after an integration calls
`compact_request_body`. Set it in that integration's process before the proxy
config module is imported; changing it on a default `tokenpak serve` process
does not add a call site.

### Cause C: Content isn't compressible

Some prompts (short, unique, no repetition) don't compress well. This is expected.

**Fix:**
- TokenPak works best on prompts with repeated context, system prompts, or structured data
- Check `tokenpak demo --list` to see which compression recipes are available
- Use `tokenpak demo --file <path>` to see which recipes match your content

---

## 13. Missing Python Dependencies

### Problem

Container starts then exits repeatedly, or the proxy crashes on import.

### Diagnose

```bash
# In container/shell
python -V
pip freeze | grep -E 'brotli|zstandard|uvicorn|fastapi'

# Validate image build layers
docker image inspect tokenpak:latest --format '{{.Id}}'
```

### Cause A: Missing optional library (brotli, zstd)

**Fix:**
```bash
# Rebuild image with clean cache
docker build --no-cache -t tokenpak:latest .

# Install missing package/version pin in requirements.txt and retry
```

### Cause B: Stale compiled bytecode

If source files changed but `__pycache__` wasn't invalidated:

**Fix:**
```bash
find ~/tokenpak -type d -name __pycache__ -exec rm -rf {} +
find ~/tokenpak -name "*.pyc" -delete
python3 -c "import tokenpak; print('recompiled')"
```

---

## 14. Permission Errors at Startup

### Problem

TokenPak works locally but fails in a container or cloud environment with permission denied errors.

### Diagnose

```bash
id
ls -lah /app /app/cache /var/log
```

### Example errors

```text
PermissionError: [Errno 13] Permission denied: '/var/log/tokenpak.log'
EACCES: permission denied, mkdir '/app/cache'
```

### Fix

1. Ensure the runtime user owns writable directories.
2. In Dockerfile, create and `chown` write paths during build.
3. In orchestrators (K8s/ECS), set the security context or attach a writable volume.

---

## 15. Memory Leaks

### Problem

Process RSS climbs continuously; container gets OOMKilled and restarts.

### Diagnose

```bash
# Process memory over time
ps -o pid,ppid,%mem,rss,vsz,cmd -p $(pgrep -f 'proxy.py|tokenpak')

# Container memory stats
docker stats --no-stream
```

### Fix

1. Confirm object/cache eviction policy is active.
2. If the heap profile identifies the explicit compact helper's text cache,
   bound that cache via env/config (this does not resize other proxy caches):
 ```bash
 export TOKENPAK_COMPACT_CACHE_SIZE=2000
 ```
3. Capture a heap profile in staging to identify retained objects.
4. Roll instances with a shorter lifetime until root cause is fixed.

---

## 16. CPU Spikes

### Problem

Requests queue up; autoscaler churns on high CPU usage.

### Diagnose

```bash
top -H -p $(pgrep -f 'proxy.py|tokenpak' | head -1)

# If pidstat is available
pidstat -u -p $(pgrep -f 'proxy.py|tokenpak' | tr '\n' ',') 1 5
```

### Fix

1. Reduce compression level for hot paths:
 ```bash
 export TOKENPAK_MODE=strict
 tokenpak serve
 ```
2. Tune worker count for available vCPU.
3. Offload expensive preprocessing to an async/background stage.

---

## 17. Performance Profiling

### Problem

You need to identify which functions are causing slowness.

### How to capture a profile

```bash
# Python profile snapshot
python -m cProfile -o /tmp/tokenpak.prof proxy.py

# Inspect hottest functions
python - <<'PY'
import pstats
p = pstats.Stats('/tmp/tokenpak.prof')
p.sort_stats('cumtime').print_stats(30)
PY
```

### Key fields to trace per request

- `request_id`
- `route` / `model`
- `original_bytes`
- `compressed_bytes`
- `ratio`
- `cache_hit`
- `compression_reason` for explicit reduction stages (for example,
  `"below_threshold"` or `"already_compressed"`)

---

## 18. Cloud Deployments

### 18.1 GCP Cloud Run

**Common issues:** Container not listening on `$PORT`; startup timeout due to slow init.

**Diagnose:**
```bash
gcloud run services logs read tokenpak --region us-central1 --limit 200
```

**Fix:**
1. Set `TOKENPAK_BIND_ADDRESS=0.0.0.0`, `TOKENPAK_PROXY_AUTH_TOKEN` and `--port 8766`.
2. Increase CPU allocation for startup-heavy workloads.
3. Set `min-instances > 0` to reduce cold starts.

---

### 18.2 AWS ECS

**Common issues:** Task exits due to bad env/secret; health check path mismatch.

**Diagnose:**
```bash
aws ecs describe-tasks --cluster <cluster> --tasks <task-arn>
aws logs tail /ecs/tokenpak --follow
```

**Fix:**
1. Validate task-definition env vars and secret ARNs.
2. Match container health check path/port to service config.
3. Increase task memory if OOM events are observed.

---

### 18.3 Azure Container Instances

**Common issues:** Image pull/auth errors; DNS/network resolution failures.

**Diagnose:**
```bash
az container logs --resource-group <rg> --name tokenpak
az container show --resource-group <rg> --name tokenpak --query "instanceView.events"
```

**Fix:**
1. Verify ACR credentials / managed identity access.
2. Confirm VNet/subnet and outbound egress rules.
3. Recreate the instance after correcting env and secrets.

---

## 19. Quick Triage Runbook

10-minute flow for any TokenPak issue:

1. **Is it up?** `curl http://127.0.0.1:8766/health`
2. **If down:** check startup logs + port / config / dependency / permission issues (sections 1, 5, 13, 14).
3. **If slow:** inspect latency + CPU/memory + upstream timings (sections 8, 15, 16).
4. **If reduction is absent:** confirm an explicit compression caller exists, then inspect that caller's threshold and evidence (sections 11, 12).
5. **If cloud-only:** use provider logs/events and fix runtime env/network mismatches (section 18).
6. **After fix:** validate health, run smoke test, and capture root cause + prevention note.

---

### 20.2 Broken local installation

**Fix:**
```bash
python3 -m pip install --force-reinstall --no-cache-dir tokenpak
python3 -c "import tokenpak; print('✅ Import works')"
```

---

### 20.3 Agent missing module updates

**Symptoms:** One machine has import errors for a module that exists on another.

**Fix:**
```bash
cd ~/tokenpak && git pull
python3 -c "from tokenpak.vault.semantic.term_card_resolver import TermCardResolver; print('✅ Updated')"
```

---

### 20.4 Case sensitivity collision in queue directories

**Symptoms:** Tasks in lowercase queue dirs (`~/project/agents/agent-a/queue/`) never execute; active tasks are in uppercase dirs.

**Fix:**
```bash
# Identify orphaned tasks first
find ~/project/agents/*/queue -name "*.md" 2>/dev/null
# Then archive each confirmed orphaned lowercase queue directory
mkdir -p ~/project/queue-archive
mv ~/project/agents/agent-a/queue ~/project/queue-archive/agent-a-queue
```

---

### 20.5 Stale compiled bytecode in __pycache__

**Symptoms:** Old `.pyc` still loads after source is updated; growing `__pycache__` dirs.

**Fix:**
```bash
find ~/tokenpak -type d -name __pycache__ -exec rm -rf {} +
find ~/tokenpak -name "*.pyc" -delete
python3 -c "import tokenpak; print('recompiled')"
```

---

### 20.6 Duplicate model aliases causing routing conflicts

**Symptoms:** Multiple aliases point to the same model; fallback routing is unpredictable.

**Diagnose:**
```bash
python3 << 'EOF'
import json
from pathlib import Path
models = cfg['agents']['defaults']['models']
aliases = {}
for model, spec in models.items():
 alias = spec.get('alias')
 if alias:
 if alias in aliases:
 print(f"Duplicate: {alias} → {aliases[alias]} AND {model}")
 else:
 aliases[alias] = model
EOF
```

**Fix:** Remove aliases from direct provider entries; keep aliases only on `tokenpak-*` versions.

---

## Getting More Help

### 1. Search existing issues

Check if someone has already reported your problem:
https://github.com/tokenpak/tokenpak/issues

### 2. File a bug report

Issues are public. Remove API keys, email addresses, user and computer names (also in
paths) and text from your prompts or files before you paste anything.

Include the following in your report:

```markdown
**Environment:**
- TokenPak version: `tokenpak --version`
- Python version: `python3 --version`
- OS: `uname -srm`
- Install method: pip / Docker / source

**Steps to reproduce:**
1. ...
2. ...

**Expected behavior:**
...

**Actual behavior:**
...

**Logs:**
<paste relevant log output, without names, keys and private text>

**Config (redact API keys and names!):**
<paste sanitized config>
```

File at: https://github.com/tokenpak/tokenpak/issues/new

### 3. Error codes reference

For detailed error code descriptions and fixes, see [Error Codes Reference](errors.md).

### 4. Standard health commands

```bash
# Health check
curl -fsS http://127.0.0.1:8766/health

# Stats (if enabled)
curl -fsS http://127.0.0.1:8766/stats | python3 -m json.tool

# Container logs
docker logs --tail 200 <container_name>

# Process + sockets
ps aux | grep -E 'proxy.py|tokenpak' | grep -v grep
ss -ltnp | grep 8766
```

### 5. Community

- **Questions:** [Open a question](https://github.com/tokenpak/tokenpak/issues/new?template=question.md)
- **Documentation:** See [Documentation Index](index.md) for the full documentation reference
