# Token counts, the local index and provider cache reads

A repeated local token count, a match in the index and a provider cache hit measure different things. The first two need no model request.

| Mechanism | Where it lives | What a hit means |
| --- | --- | --- |
| Token count cache | The running Python process | The same text was counted before |
| Vault registry | A local SQLite database | The query matched a stored path or text |
| Provider prompt cache | Your provider | The provider reports that it reused input tokens |

---

## Token Count Cache (LRU)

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

The counter keeps up to 8,192 recent texts in memory. The text itself is the cache key. `count_tokens_uncached` from the same module counts a text without keeping it. `clear_cache()` empties the cache.

If no tokenizer is available, the count is an estimate: the number of characters divided by four, rounded down, and at least 1 for a text that is not empty. The optional `tokenpak[tokens]` extra installs `tiktoken`, and TokenPak then uses its `cl100k_base` encoding. A provider can bill a different number.

---

## Vault Registry (Semantic Index Cache)

```console
tokenpak index notes
tokenpak index --status
tokenpak search "violet checkerboard" --top-k 3 --budget 256
```

Replace `notes` and the search words with your own folder and terms.

### What's stored

Each record has the full path of the file, a SHA-256 hash of its content, the file type, the token counts, the time of processing and a shortened text of the file.

**The registry holds text of your files.** A short file can be there in full. It stays on your computer, but keep it as private as the files, and keep it out of commits.

The database is `registry.db` in your TokenPak home, `~/.tpk` for a new installation. An existing installation can use another folder. `tokenpak index --status` prints the path. To use another database, put `--db PATH` **before** the command:

```console
tokenpak --db trial.db index notes
tokenpak --db trial.db search checkerboard
```

### What the index leaves out

These files are in no index. An index of an older version can still have them: `tokenpak index` takes them out of the registry, and `tokenpak vault repair` out of the index in `~/vault`.

- Files with secrets, by their name: `.env*`, `*.env`, `*.pem`, `*.key`, `*.p12`, `*.pfx`, SSH keys (`id_rsa*`, `id_ed25519*`), `*.secret*`, `.netrc`, `.npmrc` and `.pypirc`, and data files with the word "secret", "credential" or "service account" in their name, such as `prod-secret.yaml`, `credentials.json` or `clientSecret.json`. A `.txt` file only with the word at its end, such as `db-secret.txt`. Source code and guides such as `secrets.py` or `credentials.md` stay in the index, but not names such as `id_rsa.py`, `app.secrets.ts` or `secrets.sh`.
- Images (besides SVG), and folders with a dot at the start or with output, such as `.git`, `node_modules` and `build`.
- Files that a `.gitignore` in the folder or below it names. Use `.tokenpakignore` with the same format for files that only TokenPak has to leave out, or write `!name` there to take a file in again. A file with secrets stays out also then.
- Links to a place outside the folder, or into a folder that the index skips.

TokenPak looks at the name of a file, not at its text. A password in `notes.md` is in the index.

### Change detection

When you index a folder again, TokenPak compares the hash of each file with the stored one. An unchanged file counts as unchanged and is not stored again. Files that you deleted from the folder are removed from the registry.

### Search

Search splits the query at spaces into lowercase terms. Each term that occurs in the path or in the stored text adds to the score. A phrase in quotes is still a set of separate terms. If an earlier miss was recorded for a similar query, TokenPak returns up to twice as many matches. The budget limits the text of the passages. The references around them need more tokens. No model is called.

### Choose a worker count

`calibrate` measures indexing on your computer and saves the result as `calibration.json` in your TokenPak home. Add `--auto-workers` to use a recommended count, or set a count with `--workers`. The default is 4.

```console
tokenpak calibrate notes --max-workers 2 --rounds 2
tokenpak index notes --auto-workers --max-workers 2
tokenpak index notes --workers 1
```

### File watching

```console
tokenpak index notes --watch
```

With `--watch`, TokenPak indexes the folder and then updates the registry when files change. It runs until you stop it with Ctrl+C.

---

## Provider Prompt Caching

```console
tokenpak cache-audit --hours 24
```

This report needs recorded provider traffic. A hit in the local token count cache says nothing about what the provider reused. See [reading your reports](guides/telemetry.md).

---

## Cache Locations

| Cache | Location | Type | Cleared by |
|---|---|---|---|
| Token count | In-process LRU | Memory | End of the process |
| Vault registry | `registry.db` in the TokenPak home | SQLite | Delete the file and index again |
| Calibration | `calibration.json` in the TokenPak home | JSON | Delete the file and calibrate again |
| Request ledger | `monitor.db` in the TokenPak home | SQLite | `tokenpak cleanup --older-than 90d --apply` |
