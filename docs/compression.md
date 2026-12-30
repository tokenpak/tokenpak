# Compression: How It Works

TokenPak provides explicit compression APIs and the `tokenpak compress` CLI.
The built-in default HTTP proxy does not invoke the legacy
`compact_request_body` helper. Request bodies are transformed only when a
calling integration explicitly invokes a compression path; Claude Code request
bodies remain byte-preserved.

---

## When the Legacy Helper Runs

`compact_request_body` runs only when application code calls it. For those
explicit calls, `TOKENPAK_COMPACT_THRESHOLD_TOKENS` supplies the minimum input
size (default in the balanced profile: **1,500 tokens**). Inputs below that
threshold are returned unchanged.

```
Explicit helper call
 │
 ├── input_tokens < threshold → unchanged
 │
 └── input_tokens ≥ threshold → compression pipeline
```

`TOKENPAK_COMPACT` and `compression.enabled` are compatibility-only settings:
they are parsed and exported, but neither the helper nor the default HTTP path
uses them as an on/off switch. Changing the threshold on `tokenpak serve` does
not wire the helper into that path.

---

## The Pipeline

### Stage 1: Dedup

Scans the message history for duplicate or near-duplicate turns. If the same content appears multiple times (common when context is repeatedly injected), duplicates after the first occurrence are removed.

```python
# Before
messages = [
 {"role": "user", "content": "Here is the code:\n<500 lines>"},
 {"role": "assistant", "content": "I'll review it."},
 {"role": "user", "content": "Here is the code:\n<500 lines>"}, # ← duplicate
 {"role": "user", "content": "Now fix line 42."},
]

# After dedup
messages = [
 {"role": "user", "content": "Here is the code:\n<500 lines>"},
 {"role": "assistant", "content": "I'll review it."},
 {"role": "user", "content": "Now fix line 42."},
]
```

---

### Stage 2: Segmentize

The segmentizer classifies message content into typed blocks:

| Segment type | Content | Compression strategy |
|---|---|---|
| `code` | Fenced code blocks | Signature extraction |
| `markdown` | Headers, lists, prose | Sentence filtering |
| `json` | JSON objects/arrays | Schema + sampling |
| `tool_call` | Tool use / function calls | Keep as-is |
| `tool_result` | Tool outputs | Truncation |
| `system` | System prompt | No recipe; the instruction table can replace a repeated prompt with a short mark |
| `text` | Plain prose | Token filtering |

Each segment carries metadata: estimated token count, language (for code), and priority score.

---

### Stage 3: Directives

The last stage hands the messages to a `DirectiveApplier`. In this version it returns them
unchanged. It does not read recipe files.

---

### Result

After the pipeline, the `PipelineResult` object contains:

```python
@dataclass
class PipelineResult:
 messages: List[Dict] # compressed messages (same format, fewer tokens)
 segments: List[Segment] # per-segment metadata
 tokens_raw: int # tokens before compression
 tokens_after: int # tokens after compression
 duration_ms: float # pipeline wall time
 stages_run: List[str] # which stages ran

 @property
 def savings_pct(self) -> float: ...
```

---

## Compression Modes

| Mode | `TOKENPAK_MODE` | Explicit-helper behavior |
|---|---|---|
| **Hybrid** (default) | `hybrid` | Applies eligible helper stages after the threshold check |
| **Strict** | `strict` | Returns the body unchanged |
| **Aggressive** | `aggressive` | Allows more eligible helper stages after the threshold check |

These values do not activate compaction in the default HTTP proxy.

---

## Engines

### Heuristic engine (default)

Rule-based compression. Runs in <5ms, zero ML dependencies. Handles:

- Regex-based whitespace normalization
- Comment stripping (configurable per language)
- Boilerplate removal (common patterns: `# type: ignore`, `pylint: disable=...`)
- Markdown flattening

### LLMLingua engine (optional)

ML-powered token-level compression using the [LLMLingua-2](https://github.com/microsoft/LLMLingua) model. Achieves 2–20x compression with <5% quality loss (per Microsoft benchmarks).

Install:

```bash
pip install tokenpak[compression]
```

LLMLingua activates automatically when installed. It runs locally — no API calls.

---

## Custom Hooks

In your own program, you can add a step to the pipeline with a hook. A hook gets the list of messages and returns a list of messages.

```python
from tokenpak.compression.pipeline import CompressionPipeline

def my_hook(messages):
    # Keep the last 10 messages
    return messages[-10:]

pipeline = CompressionPipeline()
pipeline.add_hook(my_hook)
messages = [{"role": "user", "content": f"Question {number}"} for number in range(20)]
result = pipeline.run(messages)
print(len(result.messages))
```

Hooks run in the order in which you add them, after the deduplication, alias and instruction table stages and before the directive stage.

---

## Recipe Development

A recipe is a YAML file that says which files it is for and which operations shorten them.
Today, only `tokenpak recipe test RECIPE` and `tokenpak recipe benchmark RECIPE` apply the operations.
They show what a recipe does to a sample; they do not change requests or files.

Minimal recipe:

```yaml
name: my-recipe
category: general
description: Trim log files

pattern:
  match: extension
  extensions: [.log]

action:
  compression_hint: 0.1
  operations:
    - type: collapse_whitespace
    - type: truncate_lines
      max_length: 200
```

Check it and try it on a file:

```bash
tokenpak recipe validate my-recipe.yaml
tokenpak recipe test my-recipe.yaml --input-file app.log
```

The bundled recipes are in `tokenpak/recipes_oss/`. Put your own in the `recipes/` folder of
your TokenPak home to see them in `tokenpak recipe list`.

See [Recipe Development](guides/recipes.md) for all match modes and operations.

---

## Try It on a File

`tokenpak compress` works offline. It makes JSON smaller without loss:

```bash
tokenpak compress --file request.json          # show the numbers
tokenpak compress --file request.json --raw    # write only the result
```

Code, YAML, diffs, logs and prose stay as they are, byte for byte. To shorten such
content, use `--lossy`. It removes lines and cuts long sentences, and it says how many
lines are gone or shorter. Do not use the result as code or as complete instructions.
In a plain array of messages, `--lossy` also keeps only the last one of exact copies.
Other JSON stays complete, and so does text that starts like JSON, such as a log with
`[` at its beginning. The command then says that nothing changed.

```bash
tokenpak compress --file notes.md --lossy --verbose
tokenpak compress --file notes.md --lossy --target-tokens 500 --raw
```

The numbers of tokens are estimates (four characters for one token). Recipes have no
effect on this command.

---

## Performance

| Optimization | Speedup |
|---|---|
| LRU token count cache | 25x faster repeated counting |
| Pre-compiled regex | 30% faster processing |
| Batch SQLite WAL writes | 60% faster telemetry |

Only explicit callers incur compression work. Benchmark the full calling
integration with representative inputs; default HTTP proxy latency does not
include a `compact_request_body` call.
