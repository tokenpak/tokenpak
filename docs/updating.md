# How to Update TokenPak

TokenPak provides CLI commands to update the proxy, CLI, and configuration from a centralized source.

## Update Notifications

Automatic checks are disabled until you opt in. At the end of the first eligible
interactive command, TokenPak asks before making an automatic PyPI update-check
request:

```text
TokenPak can check PyPI once per day for new releases.
    The check sends no TokenPak project, prompt, completion, usage, credential,
    file, tool-inventory, vault, or proxy-log data.
    PyPI still sees ordinary HTTPS/TLS transport metadata such as your IP,
    TLS handshake metadata, and HTTP headers.
    Enable daily update checks? [y/N]:
```

Enter defaults to **No**. If you opt in, every automatic attempt—successful or
failed—is cached for 24 hours. When a newer release is available, the end of a
successful command shows:

```text
⚠️  TokenPak 1.14.0 is available (you have 1.13.0).
    Options: [U]pdate now  [S]kip this version
    Choose [u/S]:
```

- **Update** runs the existing safe `tokenpak update` flow. It uses the program
  that installed TokenPak: pip, pipx or uv. Sometimes it changes nothing and
  prints the command for you instead:
  - on Windows with pip or pipx, because these cannot replace `tokenpak.exe`
    while it runs;
  - when the new version does not work with your TokenPak Pro;
  - for `uvx` and for a source folder (`pip install -e`).

  An installation of `uv tool install` gets the new version with `uv pip install`,
  in the environment of the tool. `uv tool upgrade` is not the same: it goes back
  to a version that you gave with `uv tool install tokenpak==...`, and it removes
  packages that you added in another way, such as TokenPak Pro. On Windows, uv keeps
  copies of the commands. If a later version has a new command, add it with
  `uv tool install --force tokenpak@latest`, and then install your other packages again.
- **Skip** suppresses that exact release. A later release can notify again.
- JSON/CSV/JSONL/raw/Markdown output, quiet, non-interactive, CI, server,
  browser-launching, and long-running invocations never prompt or check.
- Set `TOKENPAK_NO_UPDATE_CHECK=1` to disable both the check and notification.

The local update-check state contains only your consent choice, attempt time,
latest public version with the Python that it needs, and skipped release. The check is a bodyless HTTPS GET to
`https://pypi.org/pypi/tokenpak/json`; it sends no TokenPak project, prompt,
completion, usage, credential, file, tool-inventory, vault, or proxy-log data.
Ordinary network transport metadata remains visible to PyPI.

If the newest release needs a newer Python than yours, TokenPak offers the newest
release that your Python can install. One line names the release that you cannot
install and the Python that it needs. The daily check shows this line once for each
request to PyPI. If no release works with your Python, `tokenpak update` says so and
installs nothing.

Manage the saved preference without making a request:

```bash
tokenpak update --check-status
tokenpak update --enable-checks
tokenpak update --disable-checks
```

`tokenpak update --check` is a one-time explicit check. It does not enable
future automatic checks.

## Quick Update

```bash
# Check if updates are available (no changes)
tokenpak update --check

# Apply updates
tokenpak update

# Preview what would change without applying
tokenpak update --dry-run
```

## What Gets Updated

| Component | Update Source | User Files Touched? |
|-----------|--------------|---------------------|
| CLI / Library | PyPI, with pip, pipx or uv | No |
| Proxy (`proxy.py`) | Git / PyPI | Yes — core only |
| Config defaults | Git vault | No (user config preserved) |
| Lock file | Auto-updated after update | Yes |

## Update Flags

```bash
tokenpak update # Full update (proxy + config)
tokenpak update --check # Check for updates, don't install
tokenpak update --check-status # Show automatic-check consent/cache state
tokenpak update --enable-checks # Enable automatic checks (no request now)
tokenpak update --disable-checks # Disable automatic checks (no request)
tokenpak update --dry-run # Preview changes
tokenpak update --force # Run the installation and restart the proxy even if already up to date
tokenpak update --core-only # Skip config merge
```

## Update Flow

1. Check PyPI for latest `tokenpak` version
2. Download and install with the program that installed TokenPak (pip, pipx or uv)
3. Read the version that is installed now. If the program changed nothing, say so and stop
   here. With `--force`, continue: the proxy restarts and the lock names the version that is
   still installed
4. If proxy was running → restart it
5. Refresh the configured TokenPak version lock with the new version and hash

## Multi-Agent Environments

When multiple TokenPak instances share configuration, all installations should
run the same version.

```bash
# On each agent machine:
tokenpak update
tokenpak version # verify all match
```

The configured lock file acts as the canonical version pin. An installation
with version drift warns on startup.

## Config Sync

To pull the latest config from the configured Git source:

```bash
tokenpak config sync # sync from the configured Git source
tokenpak config sync --dry-run # preview only
tokenpak config pull --source=url --url=https://example.com/tokenpak-config.json
```

## Rollback

There is no command for this. Install the earlier version yourself, then restart the proxy:
```bash
python -m pip install "tokenpak==<version>"
tokenpak restart
```

## Troubleshooting

See the [troubleshooting guide](troubleshooting.md) for common issues.

Run `tokenpak doctor` for a full diagnostics report.
