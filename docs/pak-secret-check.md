# Why a shared Pak only warns of a password

`tokenpak pak create` and `tokenpak pak export` refuse a complete key: a provider key, a cloud key or a private key block. A password or a token only gives a warning. [Secrets in a Pak](pak-recall.md#secrets-in-a-pak) has the details.

We tested a stricter default: refuse also a sign-in header, and a value after the name of a password, a token or a secret, if the value has at least 20 characters and looks random. **It did not pass, so the default did not change.** The limit was fixed before the measurement: at most 5% of the harmless texts in which the scan already sees such a pattern may be refused.

Read each warning before you share a Pak. A Pak that has left your computer cannot be called back.

## Harmless texts

One text is one file, or one generated snippet.

| Texts | All | With such a pattern | Would be refused |
|---|---:|---:|---:|
| TokenPak, documentation | 337 | 3 | 0 |
| TokenPak, source code | 1612 | 2 | 0 |
| TokenPak, tests | 1461 | 44 | 5 |
| Python packages | 8448 | 3 | 0 |
| **Files** | 11858 | 52 | 5 (9.6%) |
| Generated snippets | 280 | 114 | 17 (14.9%) |
| **Files and snippets** | 12138 | 166 | 22 (13.3%) |

- 4005 of the files have the name of a password, a token or a secret, with or without a value. 5 of these are 0.1%. The limit was set for the smaller number, 52, because only there the scan sees a value.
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
