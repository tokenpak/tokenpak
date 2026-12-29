# Teacher Pack Builder

The recipe generator runs from a source checkout with TokenPak installed.
Review the input trees at `~/.tokenpak/vault` and `~/.tokenpak/commands`
before running it. The script selects those paths explicitly.

From the repository root, check the active CLI version and run the generator in the project's Python environment.

```bash
tokenpak --version
python scripts/generate_teacher_recipes.py
```

The script writes two files under `~/.tokenpak/teacher-output/<version>/`.

- `intent_recipes.json` lists the generated recipes.
- `validation_report.json` records the results of the validation checks.

Each recipe contains:

- `required_blocks`
- `optional_blocks`
- `token_budget` (`target`, `estimated`, `status`)

## Validation gates

Validation report includes:

- missing source coverage (`missing_sources`)
- stale/missing refs (`stale_refs`)
- token budget warnings (`token_budget_warnings`)

Both files carry the same `source_fingerprint`. It covers the text of each note
and the command names, so any edit of the text changes it. Line-end
style does not count. Regenerate older
reports once before you compare fingerprints. The link check reads
`[text](path)` and `[[Note#Heading|label]]` links to local files. It does not
check web addresses or headings.

## Governance / review workflow

1. Regenerate when vault structure, frontmatter conventions, or command intents change.
2. Compare the generated files with the last reviewed version before sharing them.
3. Block publish if validation summary reports non-zero stale refs or missing sources.
4. Keep generator inputs deterministic (stable source roots + sorted traversal) to prevent drift.
