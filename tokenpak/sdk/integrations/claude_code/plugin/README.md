# tokenpak-claude-code plugin

A Claude Code plugin that adds corpus-aware context packing and skills for [tokenpak](https://github.com/tokenpak/tokenpak) users. See the upstream docs at `tokenpak/docs/claude-code-plugin.md` for the full quickstart and reference.

---

## Before you install

### Required: `ENABLE_TOOL_SEARCH=true`

When `ANTHROPIC_BASE_URL` points at a non-Anthropic gateway (such as the tokenpak proxy on
`http://localhost:8766`), Claude Code silently drops MCP tool-use requests **unless**
`ENABLE_TOOL_SEARCH=true` is set in the environment where Claude Code is launched.

Set it once in your shell profile so every session picks it up automatically:

**bash** (`~/.bashrc` or `~/.bash_profile`):
```bash
export ENABLE_TOOL_SEARCH=true
export ANTHROPIC_BASE_URL=http://localhost:8766
```

**zsh** (`~/.zshrc`):
```zsh
export ENABLE_TOOL_SEARCH=true
export ANTHROPIC_BASE_URL=http://localhost:8766
```

**fish** (`~/.config/fish/config.fish`):
```fish
set -gx ENABLE_TOOL_SEARCH true
set -gx ANTHROPIC_BASE_URL http://localhost:8766
```

**PowerShell (Windows — best-effort):** add to your `$PROFILE`:
```powershell
$env:ENABLE_TOOL_SEARCH = "true"
$env:ANTHROPIC_BASE_URL = "http://localhost:8766"
```

After setting these, verify with:

```bash
python3 -m tokenpak doctor --claude-code
```

Expected output when correctly configured:

```
✅  ENABLE_TOOL_SEARCH   true — MCP tool-use enabled on http://localhost:8766
```

### IDE compatibility

| Environment | Plugin loads? | Notes |
|---|---|---|
| Claude Code CLI (terminal) | ✅ Yes | Standard path |
| Claude Code VSCode extension | ✅ Yes | `TERM_PROGRAM=vscode` |
| Cursor | ❌ No | Does not load `--plugin-dir` plugins; use the proxy directly or the SDK helpers |
| Windsurf | ❌ No | Same as Cursor |

---

## Install

The Python package of TokenPak does not contain this plugin. Load it from a checkout of the repository:

```bash
claude --plugin-dir tokenpak/sdk/integrations/claude_code/plugin
```

`python` on your `PATH` must be one that has TokenPak installed.

---

## Vault search

The MCP tools search one folder. Index it, then set the plugin option `vault_root` to the same folder:

```bash
tokenpak index /path/to/notes
```

1. If the folder has a `.tokenpak/index.json`, the tools search only this index, also when it is empty or damaged.
2. Without that file, they search what `tokenpak index` stored. A file counts only if it still exists and `tokenpak index` of this folder would take it now: no link to another place, no file with secrets, no file that `.gitignore` or `.tokenpakignore` names, and no file that is empty or larger than 10 MiB.

In the second case, the text is the one from the last `tokenpak index`, so run the command again after you change files. At most 256 MiB of stored text takes part in a search (`TOKENPAK_VAULT_MEMORY_MAX`, in bytes). The tools read the files in the order of their names. They also read the first file that goes above this limit, and then leave out this file and all later ones.

---

## Hooks

This version has no active hooks. It does not protect paths, validate files after an edit, or record tool calls. The scripts in `scripts/` are not in use.
