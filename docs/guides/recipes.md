# Recipe Development Guide

A recipe selects text by filename, path, or content and applies an ordered list of edits. Try it locally before you depend on it. An edit that saves space can also drop a useful comment, a timestamp, or whitespace that matters to a program.

## Quick Start

Try a bundled recipe before creating a file. These commands run locally with the TokenPak CLI. They need no provider or API key.

```bash
tokenpak recipe test gen-whitespace-normalization --input-text "hello   world" --json
```

The preview should say `hello world`. You can pass a name from `tokenpak recipe list` to `validate`, `test`, or `benchmark`, exactly as listed. Quote a name that has spaces. An existing local file with the same name takes priority. Pass the YAML path explicitly when testing unlisted edits.

When the text is neither an existing file nor a listed name, the error depends on its form. Text with a `/` or `\` or a `.yaml` or `.yml` ending reports a missing file. Other text reports an unknown recipe.

To create your own recipe, start in a new working directory.

```bash
tokenpak recipe create tidy-log --ext log
tokenpak recipe validate tidy-log.yaml
tokenpak recipe test tidy-log.yaml --filename-hint app.log --input-text "hello   world"
```

Look for a positive pattern match, **13 input characters**, **11 output characters**, and a preview of `hello world`. The two removed spaces account for a 15.4% reduction. The default recipe also strips lines starting with `#`. Check whether you want both operations on your data.

Running `create` again with the same name stops before changing the existing file. To start another example, choose a different name or pass `--output-dir`.

## Recipe Format

For a less aggressive edit, save the following as `spaces.yaml`. It only collapses whitespace. The hint records your estimate and has no effect on the result.

```yaml
name: spaces
category: logs
description: Collapse repeated whitespace in log messages
pattern:
  match: extension
  extensions: [".log"]
action:
  compression_hint: 0.15
  operations:
    - type: collapse_whitespace
```

```bash
tokenpak recipe validate spaces.yaml --json
tokenpak recipe test spaces.yaml --filename-hint app.log --input-text "hello   world" --json
```

Each command with `--json` emits one JSON object. On validation or input failure, the process exits with status 1 and the object includes `error`. Fix the named field or YAML location first. Warnings allow the command to finish, so check `warnings` before trusting the result.

## Pattern Match Modes

Choose `--match-mode` at creation, then edit the generated pattern. Matching is case sensitive. For a real file use `--input-file` in place of `--input-text`. Its path becomes the filename hint unless you supply one separately.

| Mode | Field to edit | Positive example |
| --- | --- | --- |
| `any` | No extra field | Any input |
| `extension` | `extensions: [".py", ".pyi"]` | `src/app.py` |
| `filename` | `filenames: ["Dockerfile"]` | `api/Dockerfile` |
| `content` | `keywords: ["ERROR", "WARN"]` | `WARN low memory` in the first 2,000 characters |
| `path_pattern` | `path_patterns: ['(^|[/\\])tests[/\\]']` | `tests/test_store.py` |

`test` reports whether the pattern matches and always previews the operations. A negative `pattern_match` means this recipe would miss the input during selection. Check the name, capitalization, path separator, or sample text.

## Built-in Operations

Operations run in the order you list them. Some useful starting points are below.

| Operation | What to check in the preview |
| --- | --- |
| `collapse_whitespace` | Spaces and tabs collapse, and long blank runs shrink. Indentation can change. |
| `strip_comments` | Lines starting with optional whitespace and `#` disappear. This also removes shebangs and Markdown headings. |
| `deduplicate_lines` | Only the first copy of a line survives, comparing trimmed text. |
| `truncate_lines` | Set a positive integer `max_length` for each line. |
| `keyword_filter` | Set `keep_keywords` to a nonempty list of strings worth retaining. |
| `json_compact` | Valid JSON is serialized without formatting whitespace. |
| `regex_replace` | Check both the changed lines and lines you expect to stay intact. A pattern of only whitespace, such as `"\t"`, is valid; an empty pattern is not. |

For example, replace the operations in `spaces.yaml` with the following to remove a log prefix while keeping each message.

```yaml
  operations:
    - type: regex_replace
      pattern: '^debug:\s*'
      replacement: ''
      flags: [MULTILINE, IGNORECASE]
    - type: collapse_whitespace
```

Single-quoted YAML keeps the backslash in the regular expression. Validate after editing. The SDK checks regex syntax, flag names and group references. A custom operation can require a separate engine. The local preview warns when it skips one.

## Testing & Benchmarking

Save the next two strings as a UTF-8 file named `samples.json`.

```json
["hello   world", "a  b"]
```

```bash
tokenpak recipe benchmark tidy-log.yaml --samples-file samples.json --runs 5 --json
```

Expect `samples_tested` to be 2, `input_chars` to be 17 per pass, and `total_chars_processed` to be 85 over ten timed operations. The mean reduction gives each sample equal weight. `timing_ms` summarizes one call on one sample. Use the same sample file and run count when comparing recipes. Without a file, TokenPak generates three examples for the category.

The benchmark measures character counts and elapsed time. Token counts and provider charges require a separate measurement using the target model. Neither `test` nor `benchmark` changes the source file. A preview shows up to 500 characters, so use synthetic or redacted examples when sharing output.

## Installing & Sharing Recipes

```bash
tokenpak recipe list --category python
tokenpak recipe list --json
```

The list includes the bundled catalog and any local YAML files in the `recipes` directory under your active TokenPak home. A local recipe with a matching name shadows the packaged one. Local files load in file name order, and a later valid file replaces an earlier one with the same name. To try a project recipe, validate it first, copy its YAML into that directory, and run `list` in a new process. Move the local copy out to restore the packaged definition. Listing a recipe does not turn on proxy compression.

An invalid local file never brings back the packaged recipe. Its name becomes unavailable: `list` names the file and the error (under `unavailable` with `--json`), `validate`, `test` and `benchmark` fail for that name, and a route policy that names it skips it. Fix or remove the file to use the name again. When TokenPak cannot read the `name` field, it uses the file name without its extension.

Share the YAML with an example input, expected output, and one test where the pattern should miss. This makes changes reviewable without using production traffic.

These commands were checked on Windows 10.0.26300 with CPython 3.10.11, 3.11.14, 3.12.11 and 3.13.9.
