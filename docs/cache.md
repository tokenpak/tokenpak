# Token counts, the local index and provider cache reads

A repeated local token count, a matching note and a provider cache hit
measure different things. You can use the first two without a model request.

| Mechanism | Where it lives | What a hit means |
| --- | --- | --- |
| Token count cache | Current Python process | The same text was counted earlier |
| Search index | Local SQLite database | The query matched a stored path or passage |
| Provider prompt cache | Configured provider | The provider reports reusing input tokens |

## Inspect the token counter

```python
from tokenpak.core.tokens import cache_info, count_tokens, tokenizer_name

text = "Store timestamps in UTC."
first = count_tokens(text)
before = cache_info().hits
second = count_tokens(text)
print(tokenizer_name() or "character estimate", second)
assert first == second
assert cache_info().hits > before
```

The counter keeps up to 8,192 recent inputs in memory. The cache key includes
the text itself. Use `count_tokens_uncached` from the same module to count
a one-off document without adding it to that cache. `clear_cache()` clears
the process's cached counts.

Without an available tokenizer, the estimate for nonempty text is its
character length divided by four, rounded down with a minimum of one.
The optional `tokenpak[tokens]` extra supports `cl100k_base`. Counts can
differ from the tokens a particular provider bills.

## Search a folder

Try the [one-note example](getting-started.md#index-a-folder) or substitute
a folder you are comfortable indexing.

```console
tokenpak index notes
tokenpak index --status
tokenpak search "violet checkerboard" --top-k 3 --budget 256
```

The registry stores **compressed file content**, paths, content hashes,
versions, token counts and other metadata. A short document can appear in
full. Treat the database and its sidecar files with the same care as the
source. Keep them out of commits and shared example archives.

- A new installation normally uses `~/.tpk/registry.db`. Existing installations
  may have a legacy location. Check the path printed by `index --status`.
- To choose a database explicitly, pass `--db PATH` **before** each command.
  A separate database is useful for trying a smaller collection.
- Repeat `index` after editing a file. The content hash tells TokenPak which
  stored versions are unchanged. A directory scan does not guarantee removal
  of old entries for files you have moved or deleted.
- Search splits a query into lowercase terms. Each term found in the path or
  stored text contributes to the score. A phrase in shell quotes still becomes
  separate terms. A prior miss can increase the candidate count.
- The budget limits passage content. References and other wire-format headers
  take additional space. Check the complete prompt before sending it onward.

### Choose a worker count

Calibration measures indexing on your host and saves a recommendation.
Use `--auto-workers` to apply it, or select a count explicitly.

```console
tokenpak calibrate notes --max-workers 2 --rounds 2
tokenpak index notes --auto-workers --max-workers 2
tokenpak index notes --workers 1
```

Compare the same files and distinguish a fresh build from an unchanged scan.
Indexing throughput depends on the file types, processor and storage.

## Inspect provider reuse

```console
tokenpak cache-audit --hours 24
```

This report needs recorded provider traffic. A locally cached token count
says nothing about whether the provider reused an input prefix. Compare the
number of requests with hits and the number of input tokens read from cache.
A single large reused prefix can outweigh several small hits. See
[reading telemetry](guides/telemetry.md) for common discrepancies.
