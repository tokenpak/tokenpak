# Recipe SDK

Use a recipe to create a model-facing excerpt from a copy of the original.
For the CLI and YAML format see [recipe development](recipes.md).
The examples were checked on Windows 11 Home build 26300 with Python 3.12.11.

## Select a bundled rule

When you know the packaged name, load just that rule. It is cached in
memory and independent of the current folder and user recipe overrides.

```python
from tokenpak import RecipeSDK

log = "INFO waiting\n" * 8 + "ERROR exit 2"
receipt = RecipeSDK().apply_builtin(
    "cp-log-output-compression", input_text=log, filename_hint="ci.log"
)
assert receipt["output"].count("INFO waiting") == 1
assert "ERROR exit 2" in receipt["output"]
```

By default a rule only runs when its pattern matches. For a known log
with no severity tags, pass `require_match=False` to `apply_builtin`.
The receipt still reports `pattern_match=False` and a warning when you
override a mismatch. Review the selected output before sharing it.

To discover rules and include the local overlay, use the catalog instead.

```python
from tokenpak.compression.recipe_sdk import RecipeSDK
from tokenpak.compression.recipes import get_oss_engine

sdk = RecipeSDK()
engine = get_oss_engine()
sample = "INFO waiting\n" * 8 + "ERROR exit 2"
candidates = engine.recipes_for_file("ci.log", sample)
rule = engine.get_recipe("cp-log-output-compression")
assert rule is not None and rule in candidates
receipt = sdk.apply(rule, input_text=sample, filename_hint="ci.log")
assert receipt["pattern_match"] and "ERROR exit 2" in receipt["output"]
print(receipt["ops_changed"], receipt["input_tokens"], receipt["output_tokens"])
```

`apply` accepts either a catalog record or a YAML file path. Passing a
catalog name as a string asks the SDK to open a file by that name.
Supply `filename_hint` for file-based matches. Unmatched inputs retain
their original text.

## Read the receipt

| Field | Meaning |
| --- | --- |
| `pattern_match` | Whether the input met the rule |
| `forced_preview` | Whether `test` exercised a file rule with no filename |
| `ops_applied` | Operations that ran, including those that had nothing to change |
| `ops_changed` | Steps whose output differed from the previous step |
| `ops_skipped` | Operation index, name and reason when a step could not run |
| `input_tokens`, `output_tokens`, `tokenizer` | Estimates and the counter used |
| `compression_ratio` | Fraction of **characters** removed. It can be negative when annotations add text. |
| `output` | Full transformed text from `apply` |

A match alone says nothing about the result. Review warnings and skipped
operations, then assert that the facts needed by the model survived.
Syntax-aware JavaScript and TypeScript operations use the optional
`recipe-js` extra. Install it with `python -m pip install -e ".[recipe-js]"`
from the checkout. Without the parser, affected steps explain the skip.
Other applicable steps can still run.

## Develop and measure a local rule

```python
from tempfile import TemporaryDirectory
from tokenpak.compression.recipe_sdk import RecipeSDK

sdk = RecipeSDK()
with TemporaryDirectory() as folder:
    path = sdk.create("notes", output_dir=folder, ext="txt")
    warnings = sdk.validate(path)
    sample = "# internal comment\nKeep this assertion.\n"
    preview = sdk.test(path, input_text=sample, filename_hint="notes.txt")
    assert "Keep this assertion." in preview["output_preview"]
    report = sdk.benchmark(path, samples=[sample], runs=5)
    print(warnings, report["samples_changed"], report["timing_ms"])
```

`create` refuses to overwrite an existing file. `validate` returns a list
of warnings and raises `RecipeValidationError` for invalid rules. Unknown
custom operations are reported and skipped by the local executor.
`test` returns a preview of up to 500 characters plus an ellipsis when
clipped. Use `apply` for downstream processing.

`benchmark` runs the operation list directly on each supplied sample.
Timing excludes loading YAML, matching rules and counting tokens. Totals
represent one pass over the samples. The mean compression ratio weights
each sample equally. Check `samples_changed` and `ops_skipped` before
comparing timings.
