# Search local project notes from an MCP client

Ask your coding assistant to find a design decision, show where it came from,
or prepare a review packet using a local folder. The TokenPak vault server uses
keyword search and deterministic extraction. You can test it offline with the
Python package and a few Markdown files.

## Try one decision

Create a folder named `notes`. Save this sentence in `notes/refunds.md` as UTF-8.

> Decision: PaymentGateway keeps refund receipts for seven days.

Run these commands from the parent directory.

```console
tokenpak index ./notes --mcp
tokenpak index ./notes --mcp --status
```

The status command should report one file. Point the server at the **notes
folder**. Use the same Python environment where you installed TokenPak.

**macOS and Linux**

```sh
export TOKENPAK_VAULT_ROOT="$PWD/notes"
python -m tokenpak.sdk.integrations.claude_code.mcp_server --self-test
```

**PowerShell**

```powershell
$env:TOKENPAK_VAULT_ROOT = (Resolve-Path ./notes).Path
python -m tokenpak.sdk.integrations.claude_code.mcp_server --self-test
```

Look for `self-test PASSED` and the folder you selected. The self-test also
supports running without a folder, so check the mode printed at startup.

## Connect your client

Use this entry in an MCP client with a JSON configuration. Replace both paths
with absolute paths on your machine. Run `python -c "import sys; print(sys.executable)"`
to locate the interpreter. Windows paths can use forward slashes.

```json
{
  "mcpServers": {
    "project-notes": {
      "command": "/path/to/venv/bin/python",
      "args": ["-m", "tokenpak.sdk.integrations.claude_code.mcp_server"],
      "env": {"TOKENPAK_VAULT_ROOT": "/path/to/notes"}
    }
  }
}
```

Ask your client to call `search_corpus` with `{"query":"PaymentGateway","top_k":3}`.
Check that the first result names `refunds.md`, shows the decision and reports
`start_line` as 1. Search works best with exact words or code identifiers.
The client decides which returned snippets to send to its model provider.

| When you want to… | Call | Example arguments |
| --- | --- | --- |
| Find a matching passage | `search_corpus` | `{"query":"PaymentGateway"}` |
| Pull decisions and dates out of pasted text | `extract_structured_fields` | `{"text":"Deadline: 2027-03-01"}` |
| Find related notes and symbols | `summarize_related_issues` | `{"query":"PaymentGateway"}` |
| Collect evidence for a task | `build_context_pack` | `{"query":"refund receipts","top_k":3}` |
| Review a change with relevant project notes | `prepare_review_packet` | `{"diff":"+ PaymentGateway.retain(receipt)"}` |

## Choose what to share

Start with a small folder you trust. Indexing creates **plain-text copies** in
`.tokenpak/mcp/blocks/` along with a manifest and a search cache. Treat this
folder as private project data. Its local `.gitignore` keeps new generated files
out of normal Git adds. Credentials or private information can still appear in
eligible source files. Review the folder before indexing.

The index accepts common source and document files up to 10 MiB, including
Python, JavaScript, TypeScript, Markdown and text. It skips dotfiles, linked
entries, common build directories, configuration formats such as JSON and YAML,
and directories named `private`, `secrets` or `credentials`. To exclude more,
put one glob per line in `notes/.tokenpakignore`. Use forward slashes for nested
paths. Patterns can match a relative path, filename or directory name. Save the
file as UTF-8. UTF-16 with a byte order mark and files that earlier releases
read in your system's encoding also work. If the command cannot read the file,
it stops and indexes nothing.

```text
drafts/
design/internal/
*.local.md
```

Run `tokenpak index ./notes --mcp` again after edits, deletions or changes to
the ignore file. The next tool call picks up the new index. There is no file
watcher for this mode. A failed build can leave the previous snapshot available.
Keep the client disconnected while removing sensitive material.

To remove a file from the index, delete it or add it to the ignore file, then
run the command again. The command publishes the new index first and then
deletes the old copies and the search cache. On Windows, a program that has one
of these files open can stop the deletion. The command then prints a warning
that the index was published and exits with status 0. Close that program and run
the command again until it prints no warning. Each run also deletes old copies
that an interrupted run left behind. It deletes only the `mcp-*.txt` copies it
generated and the search cache, so other files in `.tokenpak/mcp` stay.

## Troubleshoot

- **`no-corpus`** means the server could not resolve the vault root. Check the
  client environment and use an absolute path to the source folder.
- **`no-index`** means there are no readable indexed documents. Check
  `tokenpak index ./notes --mcp --status` and the ignore rules. Plain
  `tokenpak index` builds the separate registry used by other commands.
- **Empty results** mean the search returned no matching terms. Try a specific
  identifier from a file and rebuild after changing that file.
- **An existing vault** with a legacy `.tokenpak/index.json` remains usable.
  When both indexes exist, the server prefers `.tokenpak/mcp/index.json`.
  The MCP command leaves the legacy index and registry alone.
