# TokenPak v0.1 → v1.0 Migration Guide

**TL;DR:** Use the top-level public API. Some module paths from v0.1 no longer exist, see [Import Changes](#import-changes).

---

## What's New in v1.0

### Public API Surface
TokenPak now has a clean, documented public API. Import everything from the top-level package:

```python
from tokenpak import (
 TelemetryCollector,
 CompletionTracker,
 CacheManager,
 CompressionEngine,
 HeuristicEngine,
 Block,
 BlockRegistry,
 Budgeter,
 BudgetBlock,
 get_engine,
)
```

### New Features
- **Prompt caching** — Automatic Anthropic cache_control markers
- **Tool schema freezing** — 6-7K tokens saved per request on tool schemas
- **CANON deduplication** — Cross-turn content block deduplication
- **Cost/budget CLI** — `tokenpak cost`, `tokenpak budget` commands
- **Doctor command** — `tokenpak doctor` diagnoses issues
- **Replay system** — `tokenpak replay` to diff past requests

### Performance Improvements
- 27% average token reduction (production measured)
- 71.8% cache hit rate
- 25x tokenization speedup (LRU cache)

---

## Breaking Changes

Code that imports `tokenpak.engines` or `tokenpak.registry` must change. See [Import Changes](#import-changes).

---

## How to Upgrade

### Step 1: Uninstall v0.1
```bash
pip uninstall tokenpak
```

### Step 2: Install v1.0
```bash
pip install tokenpak==1.0.0
```

Or from source:
```bash
cd ~/Projects/tokenpak
pip install -e .
```

### Step 3: Verify
```bash
tokenpak doctor
```

Expected output:
```
TokenPak Doctor
===============
✅ Python version: 3.12.x
✅ tokenpak version: 1.0.0
✅ Required packages installed
✅ Configuration valid
```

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

## New CLI Commands

v1.0 adds several CLI tools:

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

### v0.1 Config (Still Works)
```json
{
 "mode": "hybrid",
 "vault_path": "~/.tokenpak/blocks"
}
```

### v1.0 Config (New Options)
```json
{
 "mode": "hybrid",
 "vault_path": "~/.tokenpak/blocks",
 "cache_control": true,
 "tool_schema_freeze": true,
 "canon_enabled": true,
 "budget": {
 "daily_limit": 10.0,
 "monthly_limit": 200.0,
 "alert_threshold": 0.8
 }
}
```

New options are optional — v0.1 configs work without modification.

---

## FAQ

### Q: Will my code break?
**A:** Code with old module paths must change. See [Import Changes](#import-changes).

### Q: Do I need to change my imports?
**A:** Yes, if you import `tokenpak.engines` or `tokenpak.registry`. Other code can use the top-level imports too.

### Q: What if I'm using internal APIs?
**A:** Internal APIs (anything not in `__all__`) may change in future versions. Consider migrating to the public API.

### Q: Where do I report issues?
**A:** GitHub Issues: https://github.com/tokenpak/tokenpak/issues

### Q: Where are the full docs?
**A:** See `/docs/` in the repo or https://tokenpak.dev (coming soon)

---

## Checklist

Before deploying v1.0:

- [ ] Uninstall v0.1: `pip uninstall tokenpak`
- [ ] Install v1.0: `pip install tokenpak==1.0.0`
- [ ] Run `tokenpak doctor` — all checks pass
- [ ] Run your tests — everything passes
- [ ] (Optional) Update imports to use top-level API
- [ ] (Optional) Enable new features (cache_control, canon, budgets)

---

## Need Help?

- **Docs:** `/docs/` directory
- **Issues:** https://github.com/tokenpak/tokenpak/issues
- **Changelog:** `/CHANGELOG.md`

Welcome to TokenPak v1.0! 🎉
