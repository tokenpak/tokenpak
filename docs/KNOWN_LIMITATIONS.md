# TokenPak — Known Limitations & When NOT to Use

An honest list of what isn't yet at production quality in the open-source release, and where TokenPak is *not* the right fit today. Each entry names a **retirement condition** — the concrete signal that removes it.

## A license key alone does not unlock Pro features

- **What this affects:** `tokenpak activate <key>` and any Pro-gated feature.
- **Intentional vs. bug:** intentional fail-safe.
- **Current behavior:** `tokenpak activate <file>` checks the signature of a license file and activates it. Without the running Pro service, `activate` can check only the *shape* of a key. It stores the key with the status `pending_validation`, and Pro features stay locked. The Pro features themselves are in the separate Pro package.
- **Workaround:** use the license file. For open-source use you need neither: every open-source feature works without activation.
- **Retirement condition:** `activate` can check a key without the Pro service and reports a verified entitlement.

## TokenPakGuard stops a request and waits for you; Pro automation is not shipped

- **What this affects:** what happens when a request crosses a TokenPakGuard limit in the open-source proxy.
- **Intentional vs. bug:** intentional (tier boundary and roadmap).
- **Current behavior:** the open-source build enforces TokenPakGuard limits locally, and the guard is on by default. Before a request leaves your machine, the proxy estimates its size and cost against the selected model.
    - **Block (held):** by default, a request estimated at 90% or more of the model's context window gets HTTP `402` with `error.type` `tokenpak_spend_guard_blocked` and a `pending_id`. The proxy holds it and sends it to the provider only after you release it with a `yes` reply or a leading `[TPK: allow=once]` directive. A `no` reply cancels it.
    - **Models without a window:** only the GPT-6 and GPT-5.6 models with a maximum input of 922,000 tokens have a window; other GPT-5 models, such as `gpt-5.5` and `gpt-5.3-codex`, have none. Fixed limits apply to them: a hold at 500,000 tokens of input and output, and a hard stop at 1,000,000. A request can exceed the maximum input of the provider before that. `tokenpak doctor` shows the rule for each model that you used last.
    - **Encrypted reasoning:** the estimate of the encrypted reasoning that Codex sends back is most often too high. It can hold a request too early, but it alone never causes a hard stop by tokens.
    - **Hard stop:** a request estimated at 100% or more of the context window gets HTTP `402` with `error.type` `tokenpak_spend_guard_hard_blocked`. No reply or directive releases it.
    - The local proxy answers a blocked request itself and does not forward it. Guard decisions are recorded in the local `spend_guard.db` audit log in your TokenPak home.
    - Limits apply only to requests sent through the TokenPak proxy, and they use pre-send estimates, not your provider's final bill.
    - A new setup also gets a command in the `402` that moves the held task into a new session (`reroute.handoff_mode: confirm`). You run it in a terminal and paste the handoff yourself. TokenPak starts no client, `auto` is not available, and how each client shows the text is not verified yet. With `confirm`, TokenPak makes a forecast before the first `402` of a held request, so this answer takes longer for a large request. The forecast has a time budget of 0.25 seconds, not a guaranteed limit. When it is used up, the answer has no recommendation, only the command for a preview. A request of about 1 MB often gets none, and on a slow machine also a smaller one. It makes no forecast for a request above 2 MiB or with `reroute=skip`.
    - The open-source build has no automation that acts on a block for you. Pro reroute recommendations are planned and are not part of this release.
- **Workaround:** release or cancel held requests yourself. For a run you expect to be large, pre-declare it with `[TPK: allow=once max=$N]`. Thresholds, the `402` response shape and audit queries are in the [TokenPakGuard guide](spend-guard.md).
- **Retirement condition:** Pro automation for held requests ships and is documented as available.

## A request that is not valid JSON goes to the provider without the full guard check

- **What this affects:** a request whose body TokenPak receives as malformed JSON, for example from a script with an error. The usual clients send valid JSON.
- **Intentional vs. bug:** known gap.
- **Current behavior:** TokenPakGuard cannot read a model from such a body. Unless the URL names the model, it does not check the context window. The token limits (`block_tokens` and `hard_block_tokens`) and the cost limits that you set still apply. Below them the proxy sends the body unchanged, and the provider normally refuses it. The outbound secret scan still reads the text.
- **Workaround:** none is needed for normal clients. In your own scripts, build the body with a JSON library.
- **Retirement condition:** the proxy refuses a body that is not valid JSON before it sends anything.

## The macOS upgrade is checked by a script, not in a user session

- **What this affects:** what you can conclude from our upgrade and downgrade check on macOS.
- **Intentional vs. bug:** known gap in the tests.
- **Current behavior:** a script on a hosted macOS machine installs the previous release, upgrades and goes back, with held requests and approvals. It uses a provider on the same machine and no real client. It does not show a real user session, permission dialogs, sleep of the computer or a login.
- **Workaround:** answer or cancel open holds before you upgrade, and run `tokenpak doctor` afterwards.
- **Retirement condition:** the same steps are recorded in a real user session on a Mac.

## `tokenpak codex uninstall` can miss a Codex that starts at the same moment

- **What this affects:** a shared Codex home that still has the TokenPak hooks of an older version.
- **Intentional vs. bug:** known gap.
- **Current behavior:** the uninstall refuses beside a launch, and a launch waits for a running uninstall, but not if the launch uses another `TOKENPAK_COMPANION_JOURNAL_DIR`, if only one of the two runs in a container, or, on macOS, if the two terminals have different time zones (`TZ`).
- **Workaround:** close Codex before the uninstall, and start it again when the uninstall is done.
- **Retirement condition:** both find each other also in these cases.

## A response that the client stops shows two different results

- **What this affects:** diagnostics of a streamed response when the client closes the connection before the end.
- **Intentional vs. bug:** known bug (records only).
- **Current behavior:** the request trace (`/trace/last`) and the execution ledger say `complete` and `completed`, and the execution receipt of the same request says `error`. The usage can be incomplete, because the provider sends the final counts at the end.
- **Workaround:** do not read `complete` in a trace as proof that the client got the whole answer.
- **Retirement condition:** all records give the same result for a response that the client stopped.

## Some CLI messages still print the legacy path string

- **What this affects:** cosmetic output outside `tokenpak doctor`.
- **Intentional vs. bug:** cosmetic bug (display only).
- **Current behavior:** `tokenpak doctor` prints the active home. A few other messages still print the legacy `~/.tokenpak/` path when the canonical `~/.tpk/` home is in use. For example, `tokenpak logs` prints `~/.tokenpak/proxy.log` when no log file exists yet, and `tokenpak index --help` names `~/.tokenpak/vault.yaml`. Path resolution follows the active home; only these printed strings lag.
- **Workaround:** run `tokenpak home path` to see the active home. A legacy string in a message does not change behavior.
- **Retirement condition:** CLI messages and help text print the active home path.

## Pro Cloud, marketplace, and additional-language SDKs are not shipped

- **What this affects:** expectations about roadmap surface.
- **Intentional vs. bug:** intentional (roadmap, not current scope).
- **Current behavior:** these are roadmap items, not present in the current release.
- **Workaround:** use the shipped Python package and local proxy.
- **Retirement condition:** each ships and is documented as available.

## When NOT to use TokenPak

TokenPak earns trust by being honest about non-fit. It is **not** the right choice today when:

- **There is nothing to measure or reuse** — a pure byte-pass path (no repeated context to pack, no eligible savings) won't show savings; TokenPak reports "unknown" rather than a fabricated percentage.
- **You need a spend limit across all of your provider usage** — TokenPakGuard blocks only requests sent through the local TokenPak proxy. It does not replace the limits you set in your provider account.
- **You want TokenPak to act on a spend limit for you** — the open-source TokenPakGuard blocks the request and waits for your decision. Pro reroute recommendations are planned, not shipped.
- **You need at-rest encryption of local stores** — the open-source build does not encrypt local cache or telemetry at rest, and plugins run in-process (it is not a sandbox).
- **You want a managed cloud service** — TokenPak runs locally on your machine, loopback-only; there is no hosted offering in this release.

## Reporting issues

Please include:

1. `tokenpak --version`
2. Platform (`uname -srm` on Linux/macOS)
3. The command and its full output, without keys, names and private text
4. `tokenpak home path` (shows which home is active), without your user name
5. `tokenpak doctor --conformance --json` (if conformance-related)
