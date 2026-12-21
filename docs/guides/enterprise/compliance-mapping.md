# TokenPak and Compliance

TokenPak has no certification or attestation for SOC 2, GDPR, CCPA, HIPAA or any other standard. It is a program that you run on your own computer. This page says what it does with data, so that you can judge it in your own assessment.

TokenPak has no audit log that proves that nobody changed it, no user roles, no single sign-on, and no encryption of its files. If you need one of these, another system must do it.

---

## What TokenPak stores

All files are in the TokenPak home on your computer, and the index of your vault can also be in the vault itself. `tokenpak home path` shows it.

| File or folder | Content | Text of your requests? |
|----------------|---------|------------------------|
| `monitor.db` | For each request: time, provider, model, tokens, estimated cost, duration, HTTP status, session. If a client signs in with the proxy token: a hash of the token | No |
| `spend_guard.db` | Decisions of TokenPakGuard, and each request that it held | **Yes**, the full held request without its sign-in headers. It stays after you release or cancel the request. The secret scan did not see it yet |
| `recovery/upstream/` | One file for each request whose connection to the provider failed. Errors that a provider sends, such as 429 or 500, make no file | **Yes**, the first 2,048 bytes. With `TOKENPAK_RETRY_PERSIST_BODY=1`, all of it |
| `companion/`, `capsules/`, `paks/`, `ctx_store.db` | Journal, summaries, handoffs and shared objects of your sessions, if you use these functions | **Yes**, parts of it |
| Vault index: `registry.db`, and `~/vault/.tokenpak` | The text of the files that you index | Text of your files |
| `logs/proxy-<date>.log` | One line for each request, with the network address of the client. TokenPak deletes these files after 30 days | No |
| `credentials.toml` | Provider keys that you add with `tokenpak creds add`, as normal text | No, but your keys |

TokenPak does not delete rows of `monitor.db`, held requests or failed requests by itself. The other files in the home have settings, totals and caches.

## What TokenPak sends

- It sends your request to the provider that you use. The provider's own terms apply there.
- Anonymous metrics are off. `TOKENPAK_METRICS_ENABLED=1` allows them. [Telemetry](../../telemetry.md) has the list of fields.
- `tokenpak update` asks the Python package index (`pypi.org`) for the latest version. A check once per day runs only if you allowed it.

---

## Questions that assessments ask

| Question | Answer |
|----------|--------|
| Who can use the proxy? | By default, only programs on the same computer. Other computers need [one shared token](../../configuration/proxy-auth.md). Clients of a reverse proxy on the same computer need none, so [the reverse proxy must check them](deployment.md#2-put-tls-in-front-of-it). There are no accounts and no roles |
| Is the traffic encrypted? | To the provider: yes, HTTPS. From your client to the proxy: no. Put a reverse proxy with TLS in front of TokenPak if clients are on other computers |
| Are the files encrypted? | No. Use the encryption of your disk |
| Does it find secrets and personal data in requests? | It looks for keys, tokens, US social security numbers and some forms of US phone numbers, and for e-mail addresses in the mode `redact` or with `TOKENPAK_DLP_PII_EMAIL=1`. By default it only writes a warning. `TOKENPAK_DLP_MODE=redact` replaces them, and `block` refuses the request. It does not find everything |
| Can I limit the cost? | Yes, with [TokenPakGuard](../../spend-guard.md), for requests that go through the proxy |
| Can I export the records? | `tokenpak last --json` gives recent requests. The databases are normal SQLite files |
| Can I delete the records of one person? | Not with a command. The records have a session and the hash of a token, and no name |
| Can somebody change the records? | Yes, each person who can write to the files |
| Where does the data stay? | On your computer, except for your requests to the provider |

## Reports

TokenPak Pro has the command `tokenpak compliance report <soc2|gdpr|ccpa>`, if the license includes it. Such a report is a help for your own assessment. It is no certificate.
