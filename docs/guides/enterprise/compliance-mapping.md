# TokenPak and Compliance

TokenPak has no certification or attestation for SOC 2, GDPR, CCPA, HIPAA or any other standard. It is a program that you run on your own computer. This page says what it does with data, so that you can judge it in your own assessment.

TokenPak has no audit log that proves that nobody changed it, no user roles, no single sign-on, and no encryption of its files. If you need one of these, another system must do it.

---

## What TokenPak stores

The files are in the TokenPak home on your computer, unless a setting gives another place. The index of your vault can also be in the vault itself. `tokenpak home path` shows the home.

| File or folder | Content | Text of your requests? |
|----------------|---------|------------------------|
| `monitor.db` | For each model request and Anthropic batch: time, provider, model, tokens, estimated cost, duration, HTTP status, session. If a client signs in with the proxy token: a hash of the token. The query of an address is not stored, except `?beta=true`; rows of earlier versions keep theirs | No |
| `execution_ledger.db` | The newest request of each plan ID: IDs, a hash of it, its address (as in `monitor.db`), state, reason of a failure, times. A new request with the same plan ID replaces the row. A start of the proxy deletes rows of requests that ended more than 7 days ago | No |
| `spend_guard.db` | Decisions of TokenPakGuard and requests awaiting approval | **Yes**, while a request waits (and in legacy terminal rows until disposed). The Guard removes replay content on approval, cancellation, retirement or the next expiry sweep. It keeps decisions, estimated costs, scope and one-way hashes (deterministic digests of short inputs can be guessed). |
| `recovery/upstream/` | Request ID, failure state, time, body hash and size for connection failures | **No** for new records. Earlier releases captured up to 2,048 bytes by default or the full body when full-body failure recording was enabled. That option no longer records the body. |
| `telemetry.db` | Local telemetry rollup metrics and usage counters when enabled | No. But an event that a program sends to `tokenpak serve --telemetry` is stored whole, also with messages and an answer |
| `companion/journal.db`, `companion/capsules/` | Journal and summaries of your sessions, if you use the companion. They have no age limit. Entries and summaries of earlier versions keep what they have, also a key | **Yes**, parts of it |
| `companion/titles/` | The title of each session: up to 44 characters of its first prompt. A prompt in which the scan finds a password, a token or a key gives no title | **Yes**, the start of the first prompt |
| `companion/run/handoff/` | The notes that one client leaves for another, up to 2,000 characters of each. The capsule of a session has up to 4,000 characters of its latest note. The lines `HANDOFF_MARKER` and `SECRET_DECISION` of a note are stored whole, whatever their length. A note with a complete provider key is refused, and a client name with a key is left out; in the default mode a password alone is stored. With `TOKENPAK_DLP_MODE=warn` or `TOKENPAK_DLP_ENABLED=0`, each note is stored as it is. They have no age limit | **Yes**, the notes |
| `paks/`, `paks/handoffs/checked/` | Paks, and the newest handoff of Session Reroute for each session. Paks stay until you delete them. A Pak that `pak create --ttl` made has an end, and after it `pak export` refuses the Pak; the `ttl_hint` of a Pak from version 1.41 or earlier is only a note. `retention.ttl` and the class `local_only` are labels that no program enforces. A handoff stays until a later one of the same session replaces it, or until `tokenpak cleanup --apply` deletes it: that command deletes an automatic handoff 30 days after TokenPak wrote it. If the credential check leaves the later one out, a record without text replaces the file, or the file goes | **Yes**, parts of it |
| `paks/handoffs/checked/transfers/` | The handoff of each held request that you moved with `tokenpak reroute transfer`. A later handoff replaces none of them, and they stay until you delete them | **Yes**, parts of it and the first prompt of the new session |
| `ctx_store.db` | Objects that you share with other readers. If nobody can read an object any more, its body and its summary go: with a withdrawal (`tokenpak context store withdraw`) at once, and with an end at the next writes. If another process reads the store at that moment, the text goes when the last reader has ended and TokenPak uses the store again. Names, times and the audit stay. If you put an older copy of the file back, what you withdrew later can be read again. An object with a complete provider key is refused; in the default mode a password alone is stored. With `TOKENPAK_DLP_MODE=warn` or `TOKENPAK_DLP_ENABLED=0`, each object is stored as it is | **Yes**, the objects |
| `handoffs/` | What `tokenpak agent handoff` passes from one agent to another. A handoff with a complete provider key is refused; in the default mode a password alone is stored. With `TOKENPAK_DLP_MODE=warn` or `TOKENPAK_DLP_ENABLED=0`, each handoff is stored as it is | The text that you give |
| `prove/logs/`, `test/logs/` | What `tokenpak prove` and `tokenpak test` sent and received. They stay until you delete them | **Yes**, whole prompts and answers |
| `dispatch/runs.db` | Jobs, plans and results of `tokenpak dispatch`. They stay until you delete the file | **Yes**, the text of the jobs |
| Vault index: `registry.db`, and `~/vault/.tokenpak` | The text of the files that you index. If only the project in which you start the command has a `.tokenpak/registry.db`, TokenPak uses that one, unless `TOKENPAK_HOME` is set | Text of your files |
| `routing_ledger.db` | The model and numbers of each event that a program sends to `tokenpak serve --telemetry`, and of each request that it gives to the router of the Python library. If only the project in which TokenPak starts has a `.tokenpak/routing_ledger.db`, it uses that one | **Yes**, the first 200 characters of the query |
| `logs/proxy-<date>.log` | One line for each request, with the network address of the client. With its first request of a day, the proxy deletes files that are older than 30 days | No |
| `proxy-startup.log` | What the proxy that `tokenpak setup --start` starts prints in its whole life: warnings and errors. `TOKENPAK_LOG_LEVEL=info` and `debug` add lines of TokenPak about its own work, but no query and no header of a provider. The next `tokenpak setup --start` begins a new file | No |
| `credentials.toml` | Provider keys that you add with `tokenpak creds add`, as normal text in a file that only you, the system and administrators can read. If Windows cannot set these access rights, the file has the rights of its folder, and `tokenpak creds doctor` reports it if others can read it | No, but your keys |

These are the files that matter most. `tokenpak cleanup --policy` names each file.

To remove the text of the journal, stop your clients and delete `companion/journal.db` with the files beside it (`journal.db-wal`, `journal.db-shm`, `journal.db.nonempty`). No command does this. `tokenpak uninstall --hard` deletes the keys first and then its other files in the home. Among other things, it keeps the journal, the budget history, the capsules, `handoffs/`, each file that it does not know, and all that a setting put outside the home: delete these yourself. It names each file that stays, or the folder that it is in.

Earlier releases kept terminal replay bodies on disk. Disposing those legacy records requires explicit selection and confirmation (`tokenpak cleanup --guard-record=<pending_id> --apply`, or `--guard-record=<pending_id>@<store>` / `--guard-store=<path>` when multiple stores exist) while the proxy is stopped; unsettled reservations stay protected. One run removes records from one store only; a selection from more than one store is refused. If a selected record cannot be removed, nothing changes, and the command names each such record with the reason. A record stays, for example, if its stored request is damaged or is larger than the 64 MiB that TokenPakGuard stores. An approval of an earlier version that has not ended stops the removal of records from its store. Expiry sweeps run when the proxy starts and with a request, at most every 300 seconds, so an idle proxy can keep expired content until it resumes. An open SQLite reader can keep an older snapshot in the database or write-ahead log until a later checkpoint; if physical scrub is deferred while readers are active, cleanup reports a partial status and you can finish scrubbing after closing readers with `tokenpak cleanup --scrub-guard --apply`. Backups, external copies and storage-level remnants are outside this cleanup. Run `tokenpak cleanup --policy` to inspect the full retention and redaction policy, primary managed storage locations (including legacy `~/.tokenpak`), and external-copy disclosures.

For older connection failures, `tokenpak cleanup` lists recognized recordings in the configured recovery directory. With the proxy stopped, `tokenpak cleanup --recovery-record=NAME.json --apply` asks before removing recorded text and transport details from the selected file. Repeat `--recovery-record` to select more files. This action includes earlier full-body recordings. Unselected records, unrecognized files, links and records over 1 MiB stay in place. The command does not settle outstanding charges or resend failed requests.

## What TokenPak sends

- It sends your request to the provider that you use. The provider's own terms apply there.
- Anonymous metrics are off. `TOKENPAK_METRICS_ENABLED=1` allows them. [Telemetry](../../telemetry.md) has the list of fields.
- If `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` is in the environment of the proxy, the proxy can ask this provider each hour for its list of models. `TOKENPAK_MODEL_DISCOVERY=0` switches this off.
- Functions that you set up or start yourself send what they need, for example alerts by webhook or e-mail, and `tokenpak fingerprint sync`.
- `tokenpak update` asks the Python package index (`pypi.org`) for the latest version. A check once per day runs only if you allowed it.

---

## Questions that assessments ask

| Question | Answer |
|----------|--------|
| Who can use the proxy? | By default, only programs on the same computer. Other computers need [one shared token](../../configuration/proxy-auth.md). Clients of a reverse proxy on the same computer need none, so [the reverse proxy must check them](deployment.md#2-put-tls-in-front-of-it). There are no accounts and no roles |
| Is the traffic encrypted? | To the provider: yes, HTTPS. From your client to the proxy: no. Put a reverse proxy with TLS in front of TokenPak if clients are on other computers |
| Are the files encrypted? | No. Use the encryption of your disk |
| Does it find secrets and personal data in requests? | It looks for keys, tokens, US social security numbers and some forms of US phone numbers, and for e-mail addresses in the mode `redact` or with `TOKENPAK_DLP_PII_EMAIL=1`. By default (`TOKENPAK_DLP_MODE=block-keys`), a request with a complete provider key or a private key block is refused before transfer. Passwords, bearer tokens, personal data and a key in a field for the sign-in of an MCP server only give a warning by default; `TOKENPAK_DLP_MODE=block` refuses them too. `TOKENPAK_DLP_MODE=redact` replaces them where rewriting is allowed (and blocks on byte-exact routes), but not personal data in the name of a JSON field or a password that only the name of its field shows, and `TOKENPAK_DLP_MODE=warn` logs warnings while permitting transfer. Unknown scanner modes are rejected fail-closed before transfer. It does not find everything |
| Can I limit the cost? | Yes, with [TokenPakGuard](../../spend-guard.md), for model requests and Anthropic batches that go through the proxy. It does not check [other requests](../../tokenpak-guard.md#how-it-works-in-30-seconds), for example embeddings and images |
| Can I export the records? | `tokenpak last --json` gives recent requests. The databases are normal SQLite files |
| Can I delete the records of one person? | Not with a command. The records have a session and the hash of a token, and no name |
| Can somebody change the records? | Yes, each person who can write to the files |
| Where does the data stay? | On your computer, except for [what TokenPak sends](#what-tokenpak-sends) |

## Reports

TokenPak Pro has the command `tokenpak compliance report <soc2|gdpr|ccpa>`, if the license includes it. Such a report is a help for your own assessment. It is no certificate.
