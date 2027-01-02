# Proxy-Level Authentication (`TOKENPAK_PROXY_AUTH_TOKEN`)

`tokenpak serve` listens on a TCP port. By default it trusts every client on
``127.0.0.1`` / ``::1`` and rejects anything else — the long-standing
single-user developer workflow. To open the proxy to a non-localhost client
(LAN, VPN, sidecar container, …) set ``TOKENPAK_PROXY_AUTH_TOKEN`` to a
high-entropy shared secret and require ``Authorization: Bearer <token>`` on
every remote request.

## When to use it

- A second machine (e.g. another developer laptop, a CI runner, a phone) needs
  to hit your local proxy.
- You are running TokenPak behind a reverse proxy on another computer or in another
  container. **A reverse proxy on the same computer is different:** its requests come from
  ``127.0.0.1``, so TokenPak does not check the token, for no client. The reverse proxy must
  then check the clients itself
  ([example for nginx](../guides/enterprise/deployment.md#2-put-tls-in-front-of-it)).
- You are pre-staging for future multi-user RBAC work — the same env var
  is the v1 entry point.

For pure single-user, single-machine operation no change is required and the
gate stays off.

## Configuration

```sh
export TOKENPAK_PROXY_AUTH_TOKEN="$(openssl rand -hex 32)"
tokenpak serve
```

A token is any non-empty string; ``openssl rand -hex 32`` is the recommended
generator (256 bits, hex-encoded, 64 chars).

Rotation is by restart: stop the proxy, change the env var, start again. The
proxy holds no token state on disk.

## Decision tree

| Client IP        | `TOKENPAK_PROXY_AUTH_TOKEN` | Token in one of its two headers | Result |
|------------------|-----------------------------|---------------------------|--------|
| `127.0.0.1`/`::1` | (any)                      | (any)                     | allow  |
| non-localhost     | unset                      | (any)                     | 403 forbidden |
| non-localhost     | set                        | missing or wrong          | 401 unauthorized |
| non-localhost     | set                        | correct                   | allow  |

Token comparison uses ``hmac.compare_digest`` (timing-safe).

## Client usage

When the gate is active, your client must send **two** credentials on every
request:

1. ``Authorization: Bearer <TOKENPAK_PROXY_AUTH_TOKEN>`` — authenticates the
   client to the proxy.
2. ``x-api-key: <provider-key>`` — the upstream provider's own API key (or
   server-side credential injection via the creds router).

A client that sends its provider key in ``Authorization`` cannot do this, because a request
has only one such header. These are the OpenAI clients, and Claude clients that use a sign-in
and no API key. If TokenPak runs without a container, let them use an SSH tunnel, or a reverse
proxy on the computer of TokenPak that checks another header
([example for nginx](../guides/enterprise/deployment.md#2-put-tls-in-front-of-it)).

If clients use a DNS name, set ``TOKENPAK_ALLOWED_HOSTS`` to that name on the
proxy. Otherwise it answers HTTP 403 ``host_not_allowed``.

Example (Anthropic via curl):

```sh
curl https://your-proxy-host:8766/v1/messages \
  -H "Authorization: Bearer $TOKENPAK_PROXY_AUTH_TOKEN" \
  -H "x-api-key: $ANTHROPIC_API_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "content-type: application/json" \
  -d '{"model":"claude-sonnet-4-6","max_tokens":1024,"messages":[…]}'
```

If the provider needs ``Authorization`` for its own key, as OpenAI does, send the proxy
token in ``X-TokenPak-Auth`` (without the word ``Bearer``). ``Authorization`` then goes
to the provider as it is. One correct header is enough. ``wrap_openai`` and
``wrap_anthropic`` of the Python SDK send this header for their argument ``auth_token``.

```sh
curl https://your-proxy-host:8766/v1/chat/completions \
  -H "X-TokenPak-Auth: $TOKENPAK_PROXY_AUTH_TOKEN" \
  -H "Authorization: Bearer $OPENAI_API_KEY" \
  -H "content-type: application/json" \
  -d '{"model":"gpt-5.5","messages":[…]}'
```

## Security guarantees

- **``X-TokenPak-Auth`` stays here** — no header that starts with ``X-TokenPak-`` goes to
  a provider, and TokenPak stores no such token: not with a request that the guard
  holds and not in the record of a failed request.
- **I5 header-allowlist** — the ``Authorization`` header carrying the proxy
  auth token is stripped before the request is forwarded upstream. The
  upstream provider only ever sees its own credential
  (``x-api-key``/server-injected). This is asserted in
  ``tests/proxy/test_proxy_auth.py::test_path4_…`` against an in-process
  mock upstream.
- **Telemetry identity** — on a correct token, the request emits
  ``user_id`` = SHA-256 hex of the token into:
    1. the SQLite ``requests`` table (``~/.tokenpak/monitor.db``) via
       ``Monitor.log`` — this is the canonical telemetry-row identity that
       ``tokenpak status`` and downstream rollups read; and
    2. the structured JSON request log (``~/.tokenpak/logs/proxy-*.log``)
       under the ``extra.user_id`` key.
  The raw token is never logged, persisted, or copied between requests.
  Schema migration is additive (``ALTER TABLE requests ADD COLUMN user_id
  TEXT DEFAULT ''``), so existing databases upgrade in place — pre-A6 rows
  have an empty ``user_id``.
- **Timing-safe comparison** — ``hmac.compare_digest`` is used, not ``==``.

## Token of the web dashboard

`TOKENPAK_DASHBOARD_AUTH=1` (or `dashboard.require_token: true` in the configuration
file, then restart the proxy) makes the dashboard at `/dashboard` ask for a token.
`tokenpak dashboard --show-token` shows it, and `tokenpak dashboard --new-token` makes a
new one. The old one is invalid at once.

- Everybody can open the page, because a browser cannot send a header for an address
  that you type. The page has no data. It asks for the token, keeps it until you close
  the tab, and sends it in the header `X-TokenPak-Dashboard-Token` with each request.
- `http://127.0.0.1:8766/dashboard#token=<token>` gives the token to the page directly.
  A browser does not send the part after `#`, and the page removes it from the address.
  But the browser keeps the whole address in its history. On a computer that others use,
  type the token into the field, or make a new token after that.
- A token in the query (`?token=`) of a request for data is refused with HTTP 401,
  because such addresses are stored in histories and log files.
- The proxy does not forward the header and does not log it.

The token is for browsers. A program on this computer that is not a browser, such as
`tokenpak status` or `curl`, reads the data without it. A request with a header such as
`X-Forwarded-For` or `Via` needs the token, because its client can be on another
computer. So a reverse proxy in front of TokenPak must send one of them. To keep other
computers out, use `TOKENPAK_PROXY_AUTH_TOKEN`.

The routes below `/tpk/v1/` and `/pak/v1/` need the token in the same way, or their own
key if you set `TOKENPAK_PROXY_KEY`. They do not answer the question that a browser asks
before it sends a header to another address. So a web page from
`TOKENPAK_PROXY_CORS_ORIGINS` cannot use them while this setting is on. `/health` and `/ready` stay open. They have the
version, the state of the providers, and the counts of requests and errors.

`TOKENPAK_PROXY_KEY` also protects the saved handoffs (`GET /v1/paks/handoffs`). If you set
it, that list needs the key in the header `X-TPK-Key`, or the token while
`dashboard.require_token` is on. Otherwise the proxy answers with HTTP 401. So the dashboard
shows saved handoffs only if it asks for its token. While it does, a browser or a forwarded
request needs the token for this list even if it sends the key.

`tokenpak status --watch`, `list_handoffs()` of the Python SDK and `handoffs()` of the
TypeScript SDK send the key from their own environment, so set the same value there. They send this request
directly to the address of the proxy: not through `HTTP_PROXY`, and they do not follow a
redirect. If you give the Python SDK your own `http_client`, add the header to it yourself.

## Other TokenPak servers

The telemetry server (`tokenpak serve --telemetry`), the ingest service
(`tokenpak serve --ingest`) and the monitor (`tokenpak monitor`) listen on this computer
only, but a web page in your browser can send requests to them. So they use the same
settings as the proxy:

| Request | Answer |
|---------|--------|
| `Host` is an IP address, `localhost`, the name of this computer or a name in `TOKENPAK_ALLOWED_HOSTS` | Allowed. Another name: 403 `forbidden_host` |
| `Origin` is the server itself or a value in `TOKENPAK_PROXY_CORS_ORIGINS`, or there is none | Allowed. Another origin: 403 `forbidden_origin` |
| The client is on this computer | No token needed |
| The client is on another computer | As in the table above: `TOKENPAK_PROXY_AUTH_TOKEN` as a Bearer token, or 401 / 403. `TOKENPAK_PROXY_AUTH_REQUIRE_LOCALHOST=1` refuses it also with the token |
| The body is larger than 32 MiB | 413 `request_too_large` |

The client is the address of the connection. A reverse proxy on this computer must send
`X-Forwarded-For`, or each of its clients looks like a local one. Do not set
`FORWARDED_ALLOW_IPS=*`: then each client can say that it is on this computer. The monitor
does not read `X-Forwarded-For`, so do not put it behind a reverse proxy without a sign-in.

The servers send no CORS headers. A page from an origin in `TOKENPAK_PROXY_CORS_ORIGINS`
can send simple requests, but it cannot read the answers.

A browser cannot send the token when you type an address. To see the dashboard of
another computer, use an SSH tunnel (`ssh -L 8766:127.0.0.1:8766 host`), or a reverse
proxy that adds the `Authorization` header.

## Out of scope (today)

- Per-user / multi-tenant RBAC. This is a single shared secret. RBAC is a
  separate initiative built on top of this gate.
- Token rotation infrastructure / secret-manager integration. The env var is
  the store; rotate by restart.
- A CLI subcommand to mint tokens. Operators choose their own generator
  (``openssl rand``, ``python -c 'import secrets; print(secrets.token_hex(32))'``,
  password manager, …).
