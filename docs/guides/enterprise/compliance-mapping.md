# TokenPak and Compliance

TokenPak has no certification or attestation for SOC 2, GDPR, CCPA, HIPAA or any other standard. It is a program that you run on your own computer. This page says what it does with data, so that you can judge it in your own assessment.

TokenPak has no audit log that proves that nobody changed it, no user roles, no single sign-on, and no encryption of its files. If you need one of these, another system must do it.

---

## What TokenPak stores

All files are in the TokenPak home on your computer, and the index of your vault can also be in the vault itself. `tokenpak home path` shows it.

| File or folder | Content | Text of your requests? |
|----------------|---------|------------------------|
| `monitor.db` | For each request: time, provider, model, tokens, estimated cost, duration, HTTP status, session. If a client signs in with the proxy token: a hash of the token | No |
| `spend_guard.db` | Decisions of TokenPakGuard and requests awaiting approval | **Yes**, while a request waits (and in legacy terminal rows until disposed). The Guard removes replay content on approval, cancellation, retirement or the next expiry sweep. It keeps decisions, estimated costs, scope and one-way hashes (deterministic digests of short inputs can be guessed). |
| `recovery/upstream/` | Request ID, failure state, time, body hash and size for connection failures | **No** for new records. Earlier releases captured up to 2,048 bytes by default or the full body when full-body failure recording was enabled. That option no longer records the body. |
| `telemetry.db` | Local telemetry rollup metrics and usage counters when enabled | No |
| `companion/`, `capsules/`, `paks/`, `ctx_store.db` | Journal, summaries, handoffs and shared objects of your sessions, if you use these functions | **Yes**, parts of it |
| Vault index: `registry.db`, and `~/vault/.tokenpak` | The text of the files that you index | Text of your files |
| `logs/proxy-<date>.log` | One line for each request, with the network address of the client. TokenPak deletes these files after 30 days | No |
| `credentials.toml` | Provider keys that you add with `tokenpak creds add`, as normal text | No, but your keys |

Earlier releases kept terminal replay bodies on disk. Disposing those legacy records requires explicit selection and confirmation (`tokenpak cleanup --guard-record=<pending_id> --apply`, or `--guard-record=<pending_id>@<store>` / `--guard-store=<path>` when multiple stores exist) while the proxy is stopped; unsettled reservations stay protected. One run removes records from one store only; a selection from more than one store is refused. If a selected record cannot be removed, nothing changes, and the command names each such record with the reason. A record stays, for example, if its stored request is damaged or is larger than the 64 MiB that TokenPakGuard stores. An approval of an earlier version that has not ended stops the removal of records from its store. Expiry sweeps run when the proxy starts and during Guard admission, so an idle proxy can keep expired content until it resumes. An open SQLite reader can keep an older snapshot in the database or write-ahead log until a later checkpoint; if physical scrub is deferred while readers are active, cleanup reports a partial status and you can finish scrubbing after closing readers with `tokenpak cleanup --scrub-guard --apply`. Backups, external copies and storage-level remnants are outside this cleanup. Run `tokenpak cleanup --policy` to inspect the full retention and redaction policy, primary managed storage locations (including legacy `~/.tokenpak`), and external-copy disclosures.

For older connection failures, `tokenpak cleanup` lists recognized recordings in the configured recovery directory. With the proxy stopped, `tokenpak cleanup --recovery-record=NAME.json --apply` asks before removing recorded text and transport details from the selected file. Repeat `--recovery-record` to select more files. This action includes earlier full-body recordings. Unselected records, unrecognized files, links and records over 1 MiB stay in place. The command does not settle outstanding charges or resend failed requests.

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
| Does it find secrets and personal data in requests? | It looks for keys, tokens, US social security numbers and some forms of US phone numbers, and for e-mail addresses in the mode `redact` or with `TOKENPAK_DLP_PII_EMAIL=1`. By default (`TOKENPAK_DLP_MODE=block-keys`), a request with a complete provider key or a private key block is refused before transfer. Passwords, bearer tokens, personal data and a key in a field for the sign-in of an MCP server only give a warning by default; `TOKENPAK_DLP_MODE=block` refuses them too. `TOKENPAK_DLP_MODE=redact` replaces them where rewriting is allowed (and blocks on byte-exact routes), and `TOKENPAK_DLP_MODE=warn` logs warnings while permitting transfer. Unknown scanner modes are rejected fail-closed before transfer. It does not find everything |
| Can I limit the cost? | Yes, with [TokenPakGuard](../../spend-guard.md), for requests that go through the proxy |
| Can I export the records? | `tokenpak last --json` gives recent requests. The databases are normal SQLite files |
| Can I delete the records of one person? | Not with a command. The records have a session and the hash of a token, and no name |
| Can somebody change the records? | Yes, each person who can write to the files |
| Where does the data stay? | On your computer, except for your requests to the provider |

## Reports

TokenPak Pro has the command `tokenpak compliance report <soc2|gdpr|ccpa>`, if the license includes it. Such a report is a help for your own assessment. It is no certificate.
