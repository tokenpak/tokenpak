# Offline repair

This is an unreleased recovery candidate for disposable profiles. The local version label may match an older public version. Identify the build by revision and file digest. Do not replace a running proxy, uninstall a package or start a live pilot on the strength of this check.

## Client settings

With the client closed, run `tokenpak-repair` for a read-only report. A preview lists the number of matching settings, unresolved items and a confirmation ID. Run only one selected operation, for example:

```text
tokenpak-repair --client aider
tokenpak-repair --client aider --confirm PREVIEW_ID
tokenpak-repair --client continue
tokenpak-repair --client continue --confirm PREVIEW_ID
tokenpak-repair --client cursor
tokenpak-repair --client cursor --confirm PREVIEW_ID
```

Replace PREVIEW_ID with the current confirmation for that client. Recheck after an interruption. The confirmation is invalidated by a change of inputs. The installation must have retained its receipt and, where applicable, its original backup. The command preserves edited values. Ambiguous YAML, unsupported clients, older installations without receipts, unavailable files and unverifiable ownership need manual review. A loopback URL does not establish ownership.

If settings have changed since the last local installation, a new route may be refused. Keep the current receipt and backup. Preview recovery and check the affected settings before changing the route again. For a custom address the receipt holds only digests, never the address: `tokenpak integrate CLIENT --revert` takes the address from the settings, checks it against the receipt and the backup, restores the earlier values and keeps your other changes. If you changed an address that TokenPak wrote, nothing is changed. `tokenpak-repair` leaves a custom address for manual review. An unknown receipt or an interrupted installation requires manual review.

`tokenpak integrate aider --revert`, `tokenpak integrate continue --revert`, and `tokenpak integrate cursor --revert` also check the receipt. Automatic receipt-backed offline repair currently covers Aider, Continue, and Cursor; Claude Code, Codex, and Gemini receive inventory-level checks here and use their dedicated `tokenpak uninstall --soft`, `tokenpak codex uninstall`, `tokenpak gemini uninstall`, or `tokenpak integrate claude-code --revert` commands. An unsuccessful installation can leave a backup, so a backup alone cannot authorize a revert. These tools decline settings or proposed replacements over 8 MiB and refuse indirect, symlinked, or network-backed profile paths. If recovery needs manual review, preserve your current settings and compare them with the original backup before editing.

Keep the client and other settings editors closed throughout repair. The command checks the backup and receipt again immediately before replacing settings. The advisory lock coordinates TokenPak processes only. If another program changes these files, recheck all of them before continuing. Avoid copying an intermediate backup over your current settings. It can point to an earlier proxy.

The inventory reports counts for known locations. A skipped store is an unknown. Exit status 1 means a partial or unverified operation. A success for a selected client says nothing about other clients. Verify every dependent client and its settings independently before any decision to stop a proxy.
