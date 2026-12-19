# Install TokenPak

Use Python 3.10 or newer. For the Python SDK, install into the environment
where your application runs. For a standalone CLI, an isolated tool
installation also works.

## Install in a project

From your project directory, create a virtual environment. These examples
call the environment's interpreter directly so that installation and
verification use the same Python.

### Windows PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install tokenpak
.\.venv\Scripts\python.exe -m tokenpak --version
.\.venv\Scripts\python.exe -m tokenpak demo
```

### Linux and macOS

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install tokenpak
./.venv/bin/python -m tokenpak --version
./.venv/bin/python -m tokenpak demo
```

The version command identifies the installed package. The demo uses sample
data. Activate the environment to run `tokenpak` directly, or keep the
interpreter prefix when following the rest of the guides.

## Install just the command

If you use uv or pipx, choose one of `uv tool install tokenpak` and
`pipx install tokenpak`. Check that the tool directory is on your path with
`tokenpak --version`. A tool install does not automatically make the package
importable from another project's Python.

## Verify the library

Run this in the environment that contains TokenPak.

```python
from tokenpak import pack_prompt

prompt = pack_prompt(system="Summarize the error.", docs="Missing column.", budget=128)
assert "Missing column." in prompt
print(prompt)
```

## Optional dependencies

Install only the extras needed by your project. In an activated environment,
`python -m pip install "tokenpak[tokens]"` adds the optional tokenizer.
Its first use may need access to the encoding data.

| Extra | Provides |
| --- | --- |
| `tokens` | Token counting with tiktoken |
| `compression` | LLMLingua support |
| `retrieval` | Sentence Transformers for integrations that use embeddings |
| `code-compression` | Optional code parsers, subject to Python and platform support |

The basic CLI, keyword search and examples above work without the larger
model dependencies.

## Verification scope

The offline examples were exercised on Windows build 26300 with CPython
3.10.11, 3.11.14, 3.12.11 and 3.13.9. These checks use sample inputs
without paid provider traffic. The optional model packages and authenticated
client flows have separate requirements.

## Retaining Claude Code settings backups

TokenPak saves a full copy of an existing `~/.claude/settings.json` before
writing Claude Code routing settings. Each copy is named
`settings.json.bak.<timestamp>` in the same directory. Older installations
may also have `settings.json.bak`. If the first install created the settings
file, there is no pre-install snapshot from that write. TokenPak does not
expire these backups.

Keep these recovery points regardless of age:

- **Known-good pre-install settings.** Before a first install, save a private
  copy of the working settings file and record its SHA-256 hash. Match that
  hash to the backup created during install and record its exact filename.
  For an existing install, compare candidate backups with any earlier copy
  and check that they contain your expected settings and original provider
  URLs, if any. The oldest filename alone cannot establish that the settings
  predate routing. Preserve plausible candidates if you cannot verify which
  one is correct, including a legacy `settings.json.bak` if it is a candidate.
- **Recent rollback settings.** Keep the snapshot taken just before the
  latest routing change whose previous configuration you know worked.
  TokenPak's Claude Code integration revert selects the highest numeric
  timestamp, falling back to `settings.json.bak` when there are no timestamped
  backups. Keep the verified snapshot that revert should select in place.
  Check its contents before relying on it: the highest timestamp identifies
  the latest backup, which may contain settings from an earlier TokenPak run.

Keep the original filenames in `~/.claude` and make an additional copy of
each protected point in a private backup location. Settings can contain
credentials. Record which snapshot serves each purpose and keep the copies
private. Keeping the pre-install backup in place also lets
`tokenpak uninstall --soft` recover prior routing values. Soft uninstall
looks for the newest readable snapshot without active TokenPak routing and
updates routing keys in the live file while preserving unrelated settings.

Before pruning, rehearse a full restore of each protected copy. Save the
following as `verify-claude-backup.py` and run
`python verify-claude-backup.py "path/to/backup"` for each copy and its
original. This copies the selected snapshot to a temporary `settings.json`,
checks that its bytes match and that it parses as a JSON object, then prints
its SHA-256 hash.

```python
import hashlib
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

backup = Path(sys.argv[1])
with TemporaryDirectory() as directory:
    restored = Path(directory) / "settings.json"
    shutil.copyfile(backup, restored)
    data = restored.read_bytes()
    if data != backup.read_bytes() or not isinstance(json.loads(data), dict):
        raise SystemExit("Restore verification failed")
    print(hashlib.sha256(data).hexdigest())
```

Compare the hashes for each original and private copy, and compare against any
previously recorded hash. Inspect the staged configuration or the selected
backup privately to confirm it contains the expected routing and personal
settings. A full restore replaces the entire settings file. If you later need
an older snapshot, close Claude Code, save a separate copy of the current
`settings.json`, and copy the verified snapshot over `settings.json`.

After both recovery points are verified, manually remove only individually
identified, older superseded snapshots you no longer need. Keep snapshots
needed for other recovery points and defer pruning if a required point is
uncertain or fails verification.

## Troubleshooting

If the module is missing, run `python -m pip show tokenpak` from the intended
environment. Compare the interpreter with the one you used to install the
package. On systems that manage the system Python, use a virtual environment
or an isolated tool install.

For an update, run `python -m pip install --upgrade tokenpak` in the same
environment. Check the version again before changing a client integration.

## Next steps

- [Record a measured request](first-receipt.md)
- [Try the Python SDK](quickstart.md#sdk-path-protocol-first)
- [Get runnable examples](https://github.com/tokenpak/tokenpak/blob/main/examples/README.md)
