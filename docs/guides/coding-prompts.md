# Build a prompt for a failing test

This preview needs Python 3.10 or later and a checkout containing the SDK changes. The public 1.34.0 wheel lacks this command. In a fresh virtual environment, start in the repository root.

```sh
python -m pip install .
python -m tokenpak.sdk
python -m tokenpak.sdk --short-log
```

Installation can download dependencies. Both demos run in memory, offline, using the same compiler as your own files. The first folds 40 identical lines into one and keeps the failure. The second shows what happens when there is nothing to fold. Both reserve 192 of 512 estimated tokens for a reply. Use `--demo --json` for the prompt and report together or `--demo --report-only` for the counts and decisions.

To preview the cost of including a real source file without printing its contents, run

```sh
python -m tokenpak.sdk --task "Which inputs could break this example?" --keep examples/coding_context.py --budget 2000 --reserve 500 --tokenizer estimate --report-only
```

This counts the task, a file heading, the code and the separator, and leaves 500 estimated tokens for other work. Remove `--report-only` to print the prompt. Review the selected text before pasting it into a coding assistant.

## Bring a real failure

In a project with the following files, try this command. Replace the names with your own. TokenPak reads the files you select.

```sh
python -m tokenpak.sdk --task "Fix the empty cart without changing other totals" --keep cart.py --keep test_cart.py --log tests.log --include notes.md --budget 4000 --reserve 1200 --tokenizer estimate --json
```

| Option | What happens |
| --- | --- |
| `--keep FILE` | The complete UTF-8 source or test must fit. A leading UTF-8 byte order mark is stripped. |
| `--log FILE` | A required log can fold repeated lines if doing so saves tokens. Use `--keep` instead when every occurrence matters. |
| `--include FILE` | Adds an optional file whole if it fits. List the most useful files first. |
| `-` | Use in place of one file to read standard input. For example, `--keep -` reads a piped diff. |
| `--json` | Returns the text and the report. Plain output is just the prompt. |
| `--report-only` | Returns the report without input text. File names and counts are still present. |

The allowed prompt size is `budget - reserve`. When required material does not fit, the command exits with status 2 and leaves standard output empty. Review the error before passing output to another tool.

In a full JSON result, read `report.workflow.log_tokens_saved` and `report.workflow.selection_tokens_saved` separately. Shortening a repetitive log and omitting an optional file have different consequences. A short log may save nothing. The figures measure prompt size. Provider charges also depend on cache behavior, outputs and pricing.

## Choose a counter

- `estimate` stays offline. It approximates one token per four characters. Leave extra space for code, emoji and non-English text.
- `cl100k_base` requires the optional tiktoken package. It measures this vocabulary only. A provider can use a different tokenizer and add wrappers or tool definitions.
- `auto` uses tiktoken when available and estimates otherwise. If tiktoken is installed but its vocabulary cannot load, prepare the data first or explicitly choose `estimate`.

To prepare the vocabulary while online, run both commands from the same environment and user account you will use offline.

```sh
python -m pip install ".[tokens]"
python -c "import tiktoken; print(tiktoken.get_encoding('cl100k_base').name)"
```

## Build the same kind of prompt in Python

```python
from tokenpak import ContextPack, PackBlock, pack_prompt

pack = ContextPack(budget=120)
pack.add(PackBlock("task", "instructions", "Test an empty cart.", priority="critical"))
pack.add(PackBlock("source", "code", "def total(xs): return sum(xs)", priority="high"))
result = pack.compile(strict=True, tokenizer="estimate")

print(result.tokenizer, result.report.output_tokens)
print(result.text)

prompt = pack_prompt(system="Test an empty cart.", docs="Keep existing prices.",
                     budget=120, strict=True, tokenizer="estimate")
print(prompt)
```

Use strict compilation for a limit on the complete rendered prompt. It keeps required blocks or raises `ValueError` when they cannot fit. An explicit block cap can still shorten a critical block. A high-priority block can be shortened under pressure. Mark the full source critical if it must be included verbatim.

The default compiler budgets block content and can trim required text. Its legacy reports group repeated block IDs. Assign a unique ID to every block. For strict compilation, `result.tokenizer` identifies the counter and `result.to_json()` keeps the existing text and report structure.

## Reuse an existing provider client

For an application using a running TokenPak proxy, import `wrap_openai` or `wrap_anthropic` from `tokenpak.sdk`. Wrap one fresh provider instance. Reapply its wrapper after the prior request or stream has finished to replace the session label, agent label and callback. Use separate provider instances for simultaneous tasks.

The provider's `tokenpak_last_reroute` is cleared when a response carries no recommendation. Close the provider when finished. Its attached `.tokenpak` control client remains synchronous on asynchronous providers, and the wrapper closes it for you. Use a fresh instance when switching wrapper implementations.
