# Recipe development

A recipe matches an input and applies an ordered list of transformations.
For example, collapse repeated build logs while keeping the first error
visible. Work on copies. Transformations can discard details, change
formatting or produce a snippet that no longer parses as source code.

## Try a local recipe

With the matching TokenPak checkout installed, run these commands in
an empty directory.

```bash
tokenpak recipe list
tokenpak recipe create clean-notes --ext txt
tokenpak recipe validate clean-notes.yaml
tokenpak recipe test clean-notes.yaml --filename-hint notes.txt --input-text "Keep this line."
tokenpak recipe benchmark clean-notes.yaml --runs 5
```

`list` shows the bundled catalog. Creating a YAML file leaves it in your
project. It does not register a proxy rule. Use a path with the
[Recipe SDK](recipe-sdk.md) to apply a custom rule in your own workflow.

## Preserve errors in build logs

Save the following as `build-log.yaml`.

```yaml
name: build-log
category: logs
description: Collapse runs of repeated log lines
pattern:
  match: extension
  extensions: [".log"]
action:
  compression_hint: 0.4
  operations:
    - type: dedup_repeated_lines
      min_run: 3
      annotation: " (x{count})"
```

```bash
tokenpak recipe validate build-log.yaml
tokenpak recipe test build-log.yaml --input-file build.log
```

Supply a real `build.log` containing three consecutive identical lines and
an error. Check that the repeated line appears once with a count and the
error remains intact. The hint is an expected fraction of characters
removed between 0 and 1. It helps order candidates. Actual savings vary.

## Choose a match rule

| `pattern.match` | Required value | Behavior |
| --- | --- | --- |
| `any` | None | Always applies |
| `extension` | `extensions: [".py"]` | Filename suffix |
| `filename` | `filenames: ["Makefile"]` | Exact final path component |
| `content` | `keywords: ["INFO", "ERROR"]` | Contains at least one literal keyword |
| `path_pattern` | `path_patterns: ['tests/']` | Regular expression on a slash-normalized path |

Matching is case-sensitive. Filename, extension and path rules need a
filename when using `RecipeSDK.apply`. The preview command can exercise
a file rule without a filename. Pass `--filename-hint` to verify the match.

## Inspect available operations

```python
from tokenpak.compression.recipe_sdk import RECIPE_SCHEMA
from tokenpak.compression.recipes import get_oss_engine

print(RECIPE_SCHEMA["known_operation_types"])
catalog = get_oss_engine()
print(catalog.categories())
print([item.name for item in catalog.by_category("python")])
```

| Example operation | Suitable input | Watch for |
| --- | --- | --- |
| `dedup_repeated_lines` | Repeated logs | Counts apply to consecutive runs |
| `json_compact` | Valid JSON | Whitespace inside strings must survive |
| `json_array_truncate` | Lists of similar records | A later record may contain the only failure |
| `notebook_strip_outputs` | Notebook JSON | Image output and execution counts change |
| `regex_replace` | A known project-specific pattern | A broad expression can remove a relevant match |

For actual rule parameters see the
[bundled recipes](https://github.com/tokenpak/tokenpak/tree/main/tokenpak/recipes_oss).
Syntax-aware JavaScript and TypeScript operations need the `recipe-js` extra.
A custom operation can validate with a warning yet remain unavailable locally.

## Decide whether to adopt a rule

Use a JSON list of representative strings with
`tokenpak recipe benchmark build-log.yaml --samples-file samples.json --runs 10`.
Include empty, unchanged and malformed inputs. Compare retained facts,
token estimates and task results alongside speed. The benchmark times
transformations. Use `apply` separately to confirm filename matching and
inspect skipped steps.
