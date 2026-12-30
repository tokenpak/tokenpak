# Why a shared Pak only warns of a password

`tokenpak pak create` and `tokenpak pak export` refuse a complete key: a provider key, a cloud key or a private key block. A password or a token only gives a warning. [Secrets in a Pak](pak-recall.md#secrets-in-a-pak) has the details. Only these two commands do this check: `tokenpak pak import` and `tokenpak pak migrate` do not look for secrets.

We tested a stricter default: refuse also a sign-in header, and a value after the name of a password, a token or a secret, if the value has at least 20 characters and looks random. **It did not pass, so the default did not change.** The limit was fixed before the measurement: at most 5% of the harmless texts in which the scan already sees such a pattern may be refused.

Read each warning before you share a Pak. A Pak that has left your computer cannot be called back.

## Harmless texts

One text is one file, or one generated snippet.

| Texts | All | With a name | With such a pattern | Would be refused |
|---|---:|---:|---:|---:|
| TokenPak, documentation | 337 | 302 | 3 | 0 |
| TokenPak, source code | 1612 | 1357 | 2 | 0 |
| TokenPak, tests | 1461 | 1366 | 44 | 5 |
| Python packages | 8448 | 980 | 3 | 0 |
| **Files** | 11858 | 4005 | 52 | 5 (9.6%) |
| Generated snippets | 280 | 280 | 114 | 17 (14.9%) |
| **Files and snippets** | 12138 | 4285 | 166 | 22 (13.3%) |

- "With a name" counts the texts with a word such as `password`, `token` or `secret`, with or without a value. 5 of 4005 such files are 0.1%. The limit was set for the smaller number, 52, because only there the scan sees a value.
- The refused files are all tests of TokenPak with made-up values. Most of these values look like real tokens, so no rule that looks only at the value can tell them apart. One is an ID in a field with the name `ChangeToken`.
- 16 of the 17 refused snippets are example JSON web tokens, as in a tutorial. The other one is Base64 text in a field with the name `cursor_token`. The mix of the snippets was chosen by hand: it shows which kind fails, not how often.
- Snippets with identifiers, file paths, class names, translation keys, sentences, placeholders and simple sequences were not refused. In those with git hashes, checksums, UUIDs and references, the scan saw no such pattern.

## Secrets

48 of 816 generated secrets after a name were missed (5.9%). In 26 of these cases, the scan sees no pattern today either. Most of the misses are random text with symbols (16), Base32 text, which has few digits (12), and UUIDs after a name with `token` (12). In four places the rule finds nothing at all, by its design: a password in a URL, a value after `api_key`, an argument of a call such as `withPassword("…")`, and a secret without a name. TokenPak warns of the first two.

## Limits of this measurement

- Only 52 files had such a pattern. This is a small number: two or three files decide the result.
- The files are the source of TokenPak and Python packages. Your notes and settings can be different.
- The secrets are generated. Real ones can have other forms.

## Repeat it

```bash
python scripts/eval/pak_secret_set.py --show-refused
python scripts/eval/pak_secret_set.py --files path/to/site-packages
```

The values come from a seed. The report shows counts, file names, line numbers and rules, never a value. It ends with 1 if the limit is not met. The script has the rule and its numbers.

The figures on this page are from 29 December 2026: Windows 11, Python 3.12.11, seed 20261229, and the files of TokenPak before 1.40.0. The packages came from two folders, each given with `--files`. Other versions give other counts.

- For Python 3.12: aiohappyeyeballs 2.7.1, aiohttp 3.14.5, aiosignal 1.4.0, annotated_doc 0.0.7, annotated_types 0.8.0, anyio 4.16.0, attrs 26.1.0, black 26.12.0, build 1.6.1, certifi 2026.11.20, cffi 2.1.1, charset_normalizer 3.5.3, click 8.5.1, colorama 0.4.6, coverage 7.18.0, cryptography 51.0.1, docutils 0.23.2, fastapi 0.168.4, frozenlist 1.8.0, grimp 3.21, h11 0.16.0, h2 4.4.1, hpack 4.2.0, httpcore 1.0.9, httpx 0.29.0, hyperframe 6.2.1, id 1.6.1, idna 3.22, import_linter 2.18, iniconfig 2.3.1, jaraco.classes 3.4.0, jaraco_context 6.1.2, jaraco_functools 4.6.0, jinja2 3.1.6, jsonschema 4.26.0, jsonschema_specifications 2025.9.1, keyring 25.7.0, markdown_it_py 4.4.0, markupsafe 3.0.4, mdurl 0.1.2, more_itertools 11.2.1, multidict 7.3.0, mypy_extensions 1.2.0, nh3 0.3.8, opentelemetry_api 1.45.3, packaging 26.4, pathspec 1.1.1, platformdirs 4.16.0, pluggy 1.7.0, propcache 0.5.4, psutil 7.2.2, py_cpuinfo2 10.1.1, pycparser 3.12, pydantic 2.14.4, pydantic_core 2.50.5, pygments 2.21.1, pyproject_hooks 1.3.3, pytest 9.2.0, pytest_asyncio 1.5.0, pytest_benchmark 5.3.1, pytest_cov 7.1.0, pytest_mock 3.17.0, pytest_timeout 2.4.0, python_multipart 0.0.37, pytokens 0.4.1, pywin32_ctypes 0.2.3, pyyaml 6.0.5, readme_renderer 46.0, referencing 0.37.0, requests 2.34.2, requests_toolbelt 1.0.0, rfc3986 2.0.0, rich 15.0.0, rpds_py 2026.9.1, ruff 0.17.6, setuptools 84.2.1, starlette 1.11.2, twine 7.0.0, typing_extensions 4.16.0, typing_inspection 0.4.5, urllib3 2.8.1, uvicorn 0.58.0, watchdog 7.1.1, websockets 17.4, yarl 1.25.1, zstandard 0.26.0.
- For Python 3.10: cloudpickle 3.1.3, joblib 1.6.0, numpy 1.24.0, pandas 2.0.0, pip 23.0.1, python_dateutil 3.0.0, pytz 2026.6, scikit_learn 1.6.1, scipy 1.15.3, setuptools 65.5.0, six 1.17.0, threadpoolctl 3.8.0, tzdata 2026.6.
