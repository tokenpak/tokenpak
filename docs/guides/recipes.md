# Recipe Development Guide

Build custom compression recipes to squeeze more savings from your specific domain.

---

## What Are Recipes?

Recipes are declarative YAML files that tell TokenPak how to compress content. They're matched by file type, extension, or content pattern, then apply a sequence of operations to reduce the token count. Most operations are simple text rules: they do not know where a string or a code block starts, so look at the result with `tokenpak recipe test RECIPE` before you use it.

The operations run only when you call `tokenpak recipe test RECIPE`, `tokenpak recipe benchmark RECIPE` or the SDK. TokenPak does not apply them to requests.

TokenPak ships with 10 built-in recipes: for Python, TOML, lock files, HTML, XML, Jupyter notebooks, terminal output and white space. `tokenpak recipe list` shows them. Custom recipes let you target your own conventions.

---

## Quick Start

```bash
# Scaffold a new recipe
tokenpak recipe create my-legal-cleanup --category legal

# Edit it
$EDITOR my-legal-cleanup.yaml

# Validate the schema
tokenpak recipe validate my-legal-cleanup.yaml

# Test against sample input
tokenpak recipe test my-legal-cleanup.yaml --input-file contract.txt

# Benchmark compression performance
tokenpak recipe benchmark my-legal-cleanup.yaml --runs 10

# List available recipes
tokenpak recipe list
```

`create` never changes an existing file. If the file name is taken, it stops with an error; choose another name or pass `--output-dir`.

`validate` exits with status 1 when a setting would make the recipe fail, for example `extensions: null`, an invalid path pattern or a replacement that does not fit the pattern, such as `\1` without a group. It prints a warning when a setting has no effect, for example an unknown regex flag.

---

## Recipe Format

Every recipe is a YAML file with five top-level keys:

```yaml
name: my-recipe-name            # unique identifier; kebab-case
category: general               # see categories below
description: "What it does"     # shown in tokenpak demo --list

pattern:
  match: extension              # how to trigger this recipe
  extensions:
    - .txt
    - .md

action:
  compression_hint: 0.20        # expected fraction removed (0.0–1.0)
  operations:
    - type: strip_comments
    - type: collapse_whitespace
```

---

## Pattern Match Modes

| Mode | Required key | Description |
|------|-------------|-------------|
| `any` | — | Always triggers (use carefully) |
| `extension` | `extensions` | Match by file extension: `.py`, `.md`, etc. |
| `filename` | `filenames` | Exact filenames: `Makefile`, `Cargo.toml` |
| `content` | `keywords` | Triggers if content contains any keyword |
| `path_pattern` | `path_patterns` | Regex match on full file path |

**Examples:**

```yaml
# Match Python files
pattern:
  match: extension
  extensions: [.py]

# Match test files anywhere
pattern:
  match: path_pattern
  path_patterns: [".*/tests?/.*"]

# Match content with legal boilerplate
pattern:
  match: content
  keywords: ["WHEREAS", "INDEMNIFY", "hereinafter"]
```

---

## Built-in Operations

### Text Operations

| Operation | Params | Description |
|-----------|--------|-------------|
| `strip_comments` | `language`: `python` \| `toml` (optional) | Remove lines that start with `#`; see below for `language` |
| `collapse_whitespace` | — | Normalize spaces and newlines |
| `remove_empty_lines` | `max_consecutive` (default: 1) | Collapse blank lines |
| `deduplicate_lines` | — | Remove duplicate lines (preserves order) |
| `truncate_lines` | `max_length` (default: 120) | Truncate long lines |
| `remove_filler_phrases` | — | Remove hedging language ("Please note that...") |

Without `language`, `strip_comments` also removes such lines inside strings. With `language: python`
it reads the text with the Python parser and removes only real comments, also behind code. It keeps
the shebang and encoding lines, `# noqa`, `# nosec`, `# pragma`, `#:` and comments of the form
`# word:`. Text that does not compile, or that has a line over 10,000 characters, stays unchanged. With `language: toml`, text that has triple
quotes stays unchanged.

### Code Operations

| Operation | Params | Description |
|-----------|--------|-------------|
| `python_docstring_compress` | `mode`: `keep_summary` \| `remove` | Shorten Python docstrings; text that does not compile, or that has a line over 10,000 characters, stays unchanged |
| `regex_replace` | `pattern`, `replacement`, `flags` | Arbitrary regex substitution |

### Structured Data Operations

| Operation | Params | Description |
|-----------|--------|-------------|
| `json_compact` | — | Minify JSON (remove whitespace) |
| `keyword_filter` | `keep_keywords` (list) | Keep only lines containing these keywords |

---

## Recipe Examples

### Strip Python Type Annotations (Lossy)

```yaml
name: python-strip-types
category: python
description: Remove type annotations to save tokens in large Python files

pattern:
  match: extension
  extensions: [.py]

action:
  compression_hint: 0.15
  operations:
    - type: regex_replace
      pattern: ':\s*(str|int|float|bool|list|dict|Optional\[.*?\]|List\[.*?\])\s*='
      replacement: ' ='
      flags: MULTILINE
    - type: python_docstring_compress
      mode: keep_summary
    - type: remove_empty_lines
      max_consecutive: 1
```

### Legal Boilerplate Squasher

```yaml
name: legal-boilerplate
category: legal
description: Compress repetitive legal preamble while preserving operative clauses

pattern:
  match: content
  keywords: ["WHEREAS", "NOW, THEREFORE", "hereinafter referred to"]

action:
  compression_hint: 0.30
  operations:
    - type: regex_replace
      pattern: 'WHEREAS.*?(?=WHEREAS|NOW, THEREFORE)'
      replacement: '[WHEREAS clause omitted]\n'
      flags: DOTALL
    - type: remove_filler_phrases
    - type: collapse_whitespace
```

### Test File Compressor

```yaml
name: test-file-compress
category: python
description: Strip verbose test descriptions, keep assertions

pattern:
  match: path_pattern
  path_patterns: [".*/tests?/.*\\.py$", ".*test_.*\\.py$"]

action:
  compression_hint: 0.25
  operations:
    - type: python_docstring_compress
      mode: remove
    - type: strip_comments
    - type: remove_empty_lines
      max_consecutive: 1
```

### Obsidian Note Cleaner

```yaml
name: obsidian-notes
category: markdown
description: Strip Obsidian-specific syntax before sending notes to LLMs

pattern:
  match: content
  keywords: ["%%", "^", "[["]

action:
  compression_hint: 0.10
  operations:
    - type: regex_replace
      pattern: '%%.*?%%'
      replacement: ''
      flags: DOTALL
    - type: regex_replace
      pattern: '\[\[([^\]|]+)\|([^\]]+)\]\]'
      replacement: '\2'
    - type: regex_replace
      pattern: '\[\[([^\]]+)\]\]'
      replacement: '\1'
    - type: remove_empty_lines
      max_consecutive: 1
```

---

## Testing & Benchmarking

### Test Against Sample Input

```bash
tokenpak recipe test my-recipe.yaml --input-file sample.py
# Shows: characters before and after, reduction %
```

### Benchmark Multiple Runs

```bash
tokenpak recipe benchmark my-recipe.yaml --runs 10
# Reports: mean, lowest and highest reduction and time
```

### Compare Two Recipes Offline

Run the same sample input through each candidate recipe and compare the reduction and the time:

```bash
tokenpak recipe benchmark my-recipe-v1.yaml --runs 10
tokenpak recipe benchmark my-recipe-v2.yaml --runs 10
```

---

## Known Categories

`python`, `javascript`, `typescript`, `markdown`, `yaml`, `json`, `sql`, `html`,
`css`, `shell`, `go`, `rust`, `java`, `kotlin`, `swift`, `ruby`, `php`,
`legal`, `medical`, `financial`, `ops`, `general`

Use an existing category when possible — it helps TokenPak apply category-level heuristics.

---

## Storing & Sharing Recipes

Store custom recipe YAML files in the `recipes/` directory inside your active
TokenPak home (`~/.tpk/recipes/` on new installs; check `tokenpak config path`
to see which home is active). You can version recipe files in your project's
git repository, validate them, and list active recipes with the CLI:

```bash
# Validate a local recipe file
tokenpak recipe validate my-recipe.yaml

# List available recipes
tokenpak recipe list
```

### Recipes that are no longer included

TokenPak no longer ships these recipes, because their simple rules could damage the text:

- `cp-base64-truncation`
- `cp-shell-script-comment-stripping`
- `gen-filler-phrase-removal`
- `gen-markdown-formatting-normalization`
- `go-comment-density-reduction`
- `js-console-log-removal`
- `js-css-in-js-extraction`
- `js-react-prop-types-compression`
- `py-fstring-simplification`
- `rs-comment-density-reduction`

It also no longer ships `gen-long-url-shortening`, because that recipe left most files unchanged.

The old files are in the TokenPak repository, in the folder
[`tokenpak/recipes_oss/` at the tag v1.39.1](https://github.com/tokenpak/tokenpak/tree/v1.39.1/tokenpak/recipes_oss).
To keep one, copy its file into your `recipes/` folder and look at the result with
`tokenpak recipe test RECIPE` before you use it. Your own recipe may have the same name.

---

## Tips

- **Start with `compression_hint: 0.10`** — be conservative, test, then increase
- **Never compress code that will be executed** — recipes are for context, not output
- **Use `regex_replace` with `flags: MULTILINE`** for multiline patterns
- **Test with real files** from your domain, not toy examples
- **Check `tokenpak last --verbose`** to inspect a recent local request receipt
