# Offline repair

`tokenpak-repair` is new in version 1.39.0. It changes the settings of Aider, Continue and Cursor only. Its report is no proof that every client works without the proxy, so check your clients yourself before you stop the proxy or uninstall the package.

## Client settings

With the client closed, run `tokenpak-repair` for a report. Nothing changes without a confirmation. A preview lists the number of matching settings, unresolved items and a confirmation ID. Run only one selected operation, for example:

```text
tokenpak-repair --client aider
tokenpak-repair --client aider --confirm PREVIEW_ID
tokenpak-repair --client continue
tokenpak-repair --client continue --confirm PREVIEW_ID
tokenpak-repair --client cursor
tokenpak-repair --client cursor --confirm PREVIEW_ID
```

Replace PREVIEW_ID with the current confirmation for that client. Recheck after an interruption. The confirmation is invalidated by a change of inputs. The installation must have retained its receipt and, where applicable, its original backup. The command preserves edited values. Ambiguous YAML, unsupported clients, unavailable files and unverifiable ownership need manual review. A loopback URL does not establish ownership. For older installations of Aider and Continue without a receipt, see the next section.

If settings have changed since the last local installation, a new route may be refused. Keep the current receipt and backup. Preview recovery and check the affected settings before changing the route again. For a custom address the receipt holds only digests, never the address: `tokenpak integrate CLIENT --revert` takes the address from the settings, checks it against the receipt and the backup, restores the earlier values and keeps your other changes. If you changed an address that TokenPak wrote, nothing is changed. `tokenpak-repair` leaves a custom address for manual review. An unknown receipt or an interrupted installation requires manual review.

`tokenpak integrate aider --revert`, `tokenpak integrate continue --revert`, and `tokenpak integrate cursor --revert` also check the receipt. Automatic receipt-backed offline repair currently covers Aider, Continue, and Cursor; Claude Code, Codex, and Gemini receive inventory-level checks here and use their dedicated `tokenpak uninstall --soft`, `tokenpak codex uninstall`, `tokenpak gemini uninstall`, or `tokenpak integrate claude-code --revert` commands. An unsuccessful installation can leave a backup, so a backup alone cannot authorize a revert. These tools decline settings or proposed replacements over 8 MiB and refuse indirect, symlinked, or network-backed profile paths. If recovery needs manual review, preserve your current settings and compare them with the original backup before editing.

Keep the client and other settings editors closed throughout repair. The command checks the backup and receipt again immediately before replacing settings. The advisory lock coordinates TokenPak processes only. If another program changes these files, recheck all of them before continuing. Avoid copying an intermediate backup over your current settings. It can point to an earlier proxy.

## Aider and Continue routes without a receipt

Versions 1.5.1 to 1.38.0 wrote the routes of Aider and Continue without a receipt. TokenPak cannot prove that it wrote such a route, so only a person can decide about it. In a terminal, `tokenpak-repair` and `tokenpak uninstall` ask about each route separately. The question shows the file, the key, the text before and after, and what the removal means for this client. The default answer is No. Ctrl+C ends the questions. In `tokenpak uninstall` it also stops all steps that follow, and the package stays.

Only entries that have exactly the form which these versions wrote are offered:

| File | Entry | Address |
|---|---|---|
| `~/.aider.conf.yml` | the line `openai-api-base: ADDRESS/v1` | a local address, if both lines name the same one |
| `~/.aider.conf.yml` | the line `anthropic-api-base: ADDRESS` | the same |
| `~/.continue/config.json` | the model with title `"tokenpak-sonnet"`, provider `anthropic`, model `claude-sonnet-4-6` and `apiBase` ADDRESS | any local address |
| `~/.continue/config.json` | the model with title `"tokenpak-opus"`, provider `anthropic`, model `claude-opus-4-7` and `apiBase` ADDRESS | any local address |
| `~/.continue/config.json` | the model with title `"tokenpak-gpt4o"`, provider `openai`, model `gpt-4o` and `apiBase` ADDRESS/v1 | any local address |

An entry with a comment, quotes, another field or another order is only reported. The same is true for one of the two Aider lines without the other, also with the usual address, because these versions always wrote both. It is also true for a link, a read-only file, a file of another user and a file that cannot be edited without loss. TokenPak does not look at `~/.continue/config.yaml` or at environment variables here, because no version changed them for these clients. Check them yourself if you followed the printed instructions.

If you answer Yes, TokenPak makes a backup beside the file (`.bak.` and a number), checks that the content, the owner and the permissions of the file are still the ones that it showed, and removes only this entry. All other bytes stay. After that:

- Aider sends the requests directly to the provider, or to the address in `OPENAI_API_BASE` or `ANTHROPIC_API_BASE`. It needs your own provider key. With the line `anthropic-api-base` in its settings, Aider does not start at all (see below).
- Continue loses the model. If no model stays, add one with your own provider key.
- No limit of TokenPak applies to these requests, also when TokenPak stays installed.

If you answer No, the route stays. After an uninstall, the client cannot connect through it. The report lists what to edit.

Without a terminal, with `--json`, `--dry-run`, `--yes` or `--no-tui`, and if `CI` or `TOKENPAK_NONINTERACTIVE` is set, nobody is asked and no route changes. The report then lists what to edit. `--yes` confirms the other steps of `tokenpak uninstall`, but never the removal of a route without a receipt. With `--hard --yes` the package is removed and the route stays.

`tokenpak uninstall` does not remove a route that has a receipt. It names the command that does. Run that command before you remove the package.

## Aider does not start: unrecognized arguments --anthropic-api-base

Versions 1.5.1 to 1.39.1 wrote the line `anthropic-api-base: ADDRESS` to `~/.aider.conf.yml`. Aider has no such setting, and stops with this message. This was tested with Aider 0.82.3, 0.86.1 and 0.86.2. TokenPak now writes these two settings, which these Aider versions use for OpenAI and for Anthropic models:

```yaml
openai-api-base: http://localhost:8766/v1
set-env: ["ANTHROPIC_API_BASE=http://localhost:8766"]
```

If you already have a `set-env` list with one item on each line, TokenPak adds its item to the list. If `set-env` has another form, or already names an address, nothing is changed and the message says what to do.

To repair an old file, choose one:

- Keep Aider on TokenPak: `tokenpak integrate aider --apply`. It replaces the old lines if a receipt proves them, or if they have exactly the old form with the usual address or the address that you give with `--proxy-url`. Your other settings stay, and a backup is made.
- Use Aider without TokenPak: `tokenpak-repair --client aider`. For a route with a receipt, confirm its preview. For a route without a receipt, answer the question.
- In all other cases, remove the line `anthropic-api-base` yourself.

An `.aider.conf.yml` in a project replaces the settings of your home folder. If it has its own `set-env`, requests to Anthropic models from this project go directly to the provider, without limits by TokenPak. Add the same item there.

## Continue: config.yaml comes first

Continue calls `~/.continue/config.json` deprecated, and reads it only if `~/.continue/config.yaml` does not exist. This was read in the source of Continue 1.2.24 to 2.1.0 for VS Code.

- Without a `config.yaml`, `tokenpak integrate continue --apply` writes its models to `config.json`. If `config.yaml` is created later, these models have no effect.
- Up to version 1.39.1 the address of the two Anthropic models had no `/v1` at the end. These models do not work: TokenPak answers with error 404. If a receipt proves the models and the file is unchanged, `tokenpak integrate continue --apply` corrects them. Otherwise add `/v1` to their `apiBase` yourself.
- With a `config.yaml`, the command changes nothing and ends with exit status 1. It prints the text that you can add to `config.yaml`. TokenPak does not edit that file, because your comments could be lost.

This is the text for the usual address. If the file already has a `models:` list, add only the entries. Each entry also needs your own provider key as `apiKey`:

```yaml
models:
  - name: tokenpak-sonnet
    provider: anthropic
    model: claude-sonnet-4-6
    apiBase: http://localhost:8766/v1
  - name: tokenpak-opus
    provider: anthropic
    model: claude-opus-4-7
    apiBase: http://localhost:8766/v1
  - name: tokenpak-gpt4o
    provider: openai
    model: gpt-4o
    apiBase: http://localhost:8766/v1
```

If older TokenPak models are still in `config.json` beside a `config.yaml`, `tokenpak-repair` and `tokenpak uninstall` say that they have no effect.

The inventory reports counts for known locations. A skipped store is an unknown. Exit status 1 means a partial or unverified operation. A success for a selected client says nothing about other clients. Verify every dependent client and its settings independently before any decision to stop a proxy.
