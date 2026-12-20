# TokenPak Live Monitor

A small page with the live numbers of the running proxy.

```bash
tokenpak monitor              # http://localhost:8767/
tokenpak monitor --port 9000
```

Start the proxy with `tokenpak start` before, or while the monitor runs. The monitor
listens on 127.0.0.1 only. Stop it with Ctrl+C.

## What it shows

| Part | Contents |
|------|----------|
| State | Whether the proxy answers, with a link to its dashboard |
| Numbers since the proxy started | Requests, errors, input and output tokens, tokens read from cache, tokens saved, cost, cost saved |
| Logged errors | The newest 50 entries of `logs/errors-*.jsonl` in the TokenPak folder, from the last three files |

The numbers change each 3 seconds, the errors each 30 seconds. A hidden browser tab asks
for nothing.

TokenPak writes error files only for programs that use `tokenpak.telemetry.error_logger`.
The proxy does not write them, so the table is normally empty. `tokenpak status` and the
dashboard of the proxy show the errors of requests.

## Settings

`TOKENPAK_PROXY_URL` selects another proxy:

```bash
TOKENPAK_PROXY_URL=http://192.168.1.100:8766 tokenpak monitor
```

A proxy on another computer needs the token in `TOKENPAK_PROXY_AUTH_TOKEN`. Without
`TOKENPAK_PROXY_URL`, the monitor uses the port that `tokenpak start` uses.

## Interface

| Address | Answer |
|---------|--------|
| `GET /api/stats` | The answer of `/stats` of the proxy, or `{"error": "…"}` |
| `GET /api/errors` | `{"errors": […], "count": 2}` |

`/api/errors` takes `limit` (1 to 1000, 100 when it is missing) and `model` (the exact
name).

Other web pages get HTTP 403. Programs such as `curl` on this computer work. See
[Other TokenPak servers](configuration/proxy-auth.md#other-tokenpak-servers).

## When something is wrong

| Problem | Do this |
|---------|---------|
| "The proxy does not answer" | `tokenpak start`, or `tokenpak status` to see its port |
| HTTP 403 `forbidden_host` | Open `http://localhost:8767/`, or put the name that you use in `TOKENPAK_ALLOWED_HOSTS` |
| The port is in use | `tokenpak monitor --port 8768` |
