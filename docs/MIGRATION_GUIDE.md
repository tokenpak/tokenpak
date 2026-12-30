# Upgrade an old TokenPak

This page is for an upgrade from TokenPak 0.x or an early 1.x release to the current release.
The steps between current releases are in [How to Update TokenPak](updating.md).

**TL;DR:** Upgrade in place, then move the old data. Some module paths no longer exist, see [Import Changes](#import-changes).

---

## How to Upgrade

The current release needs Python 3.11 or later.

### Step 1: Upgrade the package

Do not remove the old package first. Your clients can have the address of the local
proxy in their settings, and they stop working when the proxy is gone.

```bash
python -m pip install --upgrade tokenpak
```

### Step 2: Check the installation

```bash
tokenpak version
tokenpak doctor
tokenpak home path
```

`tokenpak home path` shows the data folder in use and says if an older `~/.tokenpak` exists.

### Step 3: Move the old data

Old releases kept their data in `~/.tokenpak`. New installations use `~/.tpk`. The first
command shows the plan and moves nothing. The second one merges the old folder, with its
request history in `monitor.db`, into the new one:

```bash
tokenpak home migrate
tokenpak home migrate --apply
```

`--apply` needs an idle TokenPak and does not change the old folder. If it names a conflict,
keep the old folder until you have resolved it. If neither folder has a history, TokenPak
reads `~/tokenpak/monitor.db`, but `home migrate` does not move that file. It looks in another
place only if you set `TOKENPAK_HOME`, `TOKENPAK_DB` or `TOKENPAK_MONITOR_DB`.

---

## Remove TokenPak

Undo the client settings before you remove the package. `tokenpak uninstall` does not undo the
settings of Aider, Continue and Cursor. Run the `--revert` line of each one that you connected
with `tokenpak integrate`:

```bash
tokenpak integrate aider --revert
tokenpak integrate continue --revert
tokenpak integrate cursor --revert
tokenpak uninstall --soft --dry-run
tokenpak uninstall --soft
python -m pip uninstall tokenpak
```

If a `--revert` line reports a problem, see [Offline repair](offline-repair.md) first.
Releases before 1.9.0 do not have `tokenpak uninstall`. Upgrade first, then use these steps.
For a system service, see [Uninstall](DEPLOYMENT.md#uninstall).

---

## Import Changes

Import from the top-level package:

```python
from tokenpak import Block, BlockRegistry, HeuristicEngine, TelemetryCollector
```

The old module paths `tokenpak.engines` and `tokenpak.registry` do not exist in the current release. Change such imports to the line above. `tokenpak.telemetry.collector` still exists.

---

## Code Examples

### Compression Engine

```python
from tokenpak import get_engine

engine = get_engine("heuristic")
result = engine.compact("This is a test.  " * 100)
print(len(result))
```

`HeuristicEngine` takes no `mode` argument, and its method is `compact`.

### Block Registry

```python
from tokenpak import Block, BlockRegistry

with BlockRegistry("blocks.db") as registry:
    registry.add_block(
        Block(
            path="notes/intro.md",
            content_hash="abc",
            version=1,
            file_type="text",
            raw_tokens=3,
            compressed_tokens=3,
            compressed_content="Store UTC timestamps.",
        )
    )
    print(registry.get_block("notes/intro.md").compressed_content)
```

`BlockRegistry` takes the path of a database file.

---

## Commands

```bash
# View cost/usage reports
tokenpak cost
tokenpak cost --week --by-model

# Set and monitor budgets
tokenpak budget set --daily 10 --monthly 200
tokenpak budget status
tokenpak budget alert --at 80

# Diagnose issues
tokenpak doctor
tokenpak doctor --fix

# Replay past requests
tokenpak replay list
tokenpak replay show <id>
tokenpak replay run <id> --diff
```

---

## Configuration Changes

Earlier versions of this page named the settings `vault_path`, `cache_control`,
`tool_schema_freeze` and `canon_enabled`. They have no effect in the current release. Set
budgets with `tokenpak budget set`. The first command checks your configuration file. The second
one shows four main settings with their sources: data folder, port, profile and vault index:

```bash
tokenpak home validate
tokenpak home explain
```

---

## Need Help?

- **Issues:** https://github.com/tokenpak/tokenpak/issues
- **Changelog:** [CHANGELOG.md](https://github.com/tokenpak/tokenpak/blob/main/CHANGELOG.md)
