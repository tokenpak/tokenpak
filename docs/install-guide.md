# TokenPak Python SDK: Installation Guide

## System Requirements

- **Python version:** 3.11 or later
- **OS:** Linux, macOS, or Windows
- **pip:** Version 20.0 or later (usually included with Python)

## Installing the CLI

TokenPak ships a command-line tool, so the most reliable installs put it in its
own isolated environment and place `tokenpak` on your `PATH`:

```bash
uv tool install tokenpak      # if you use uv
pipx install tokenpak         # if you use pipx
```

Either one keeps TokenPak's dependencies away from your projects and your
system Python, and both leave a clean uninstall behind.

### Installing with pip

If you want TokenPak importable inside a specific project, install it with pip
**into an activated virtual environment**:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install tokenpak
```

This installs the core library with heuristic-based compression.

> **`error: externally-managed-environment`?** Recent Debian, Ubuntu and Fedora
> ship a Python that refuses `pip install` outside a virtual environment
> ([PEP 668](https://peps.python.org/pep-0668/)). That error means pip is
> working as intended. Use `uv tool install tokenpak` or `pipx install
> tokenpak` above, or activate a virtual environment first. Prefer those to
> `--break-system-packages`, which writes into your user site and is easy to
> forget about later.

## Optional Dependencies

TokenPak has optional extras for advanced features:

```bash
# Install with LLMLingua compression support
pip install tokenpak[compression]

# Install with all optional feature bundles
pip install tokenpak[full]

# Install exact OpenAI-compatible token counts
pip install tokenpak tiktoken
```

## Using a Virtual Environment (Recommended)

**Option 1: venv (built-in)**

```bash
# Create a virtual environment
python3 -m venv ~/my_tokenpak_env

# Activate it
source ~/my_tokenpak_env/bin/activate # Linux/macOS
# or
~/my_tokenpak_env\Scripts\activate # Windows

# Install TokenPak with optional feature bundles
pip install tokenpak[full]

# Deactivate when done
deactivate
```

**Option 2: uv (faster, modern)**

```bash
# Install uv if you don't have it
curl -LsSf https://astral.sh/uv/install.sh | sh

# Create and activate environment
uv venv ~/my_tokenpak_env
source ~/my_tokenpak_env/bin/activate

# Install TokenPak with optional feature bundles.
# Use `uv pip`, not `pip`: a uv-created venv does not include pip itself.
uv pip install "tokenpak[full]"
```

If you only want the `tokenpak` command rather than an environment you import
from, `uv tool install tokenpak` is simpler than either option above.

## Verify Your Installation

After installing, verify that TokenPak works:

```bash
python3 -c "from tokenpak import HeuristicEngine; print('✓ TokenPak installed!')"
```

Or run a quick test:

```bash
python3 << 'EOF'
from tokenpak import HeuristicEngine
from tokenpak.compression.engines.base import CompactionHints

engine = HeuristicEngine()
text = "This is a test. " * 100
hints = CompactionHints(target_tokens=50)
result = engine.compact(text, hints)
print(f"Compressed {len(text)} chars to {len(result)} chars")
print("✓ Installation successful!")
EOF
```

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

### Issue: "ModuleNotFoundError: No module named 'tokenpak'"

**Solution:** Make sure you're running Python from the correct environment:
```bash
which python3 # Should show path in your venv
pip list | grep tokenpak # Should show tokenpak installed
```

If not in a venv, reinstall:
```bash
pip install --upgrade tokenpak
```

### Issue: "tiktoken not found" or encoding errors

**Solution:** Install TokenPak with tiktoken:
```bash
pip install tokenpak tiktoken
```

### Issue: "Permission denied" when installing

**Solution:** Use `--user` flag or a virtual environment:
```bash
pip install --user tokenpak # Install to user directory
# OR use a venv (recommended)
```

### Issue: Python version error (3.10 or earlier)

TokenPak 1.39 is the last minor version for Python 3.10. On Python 3.10, `pip`
reports no error:

- A new installation with `python -m pip install tokenpak` gets the newest 1.39
  release.
- An existing installation keeps its version with that command. To get the newest
  1.39 release, run `python -m pip install --upgrade tokenpak`.

**Solution:** TokenPak requires Python 3.11+. Upgrade Python or use a package manager:
```bash
# macOS (homebrew)
brew install python@3.11

# Ubuntu/Debian
sudo apt-get install python3.11

# Then install TokenPak with the new version
python3.11 -m pip install tokenpak
```

## Upgrading TokenPak

To upgrade to the latest version:

```bash
pip install --upgrade tokenpak
```

## What's Next?

- **[Quick Start Guide](./quickstart.md)** — Get running in 5 minutes
- **[API Reference](./API_REFERENCE.md)** — Explore the full API
- **[Examples](https://github.com/tokenpak/tokenpak/tree/main/examples)** — Real-world usage patterns
