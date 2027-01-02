# TokenPak — The TPK Control Plane for Coding Agents

[![PyPI version](https://img.shields.io/pypi/v/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![Python 3.11+](https://img.shields.io/pypi/pyversions/tokenpak.svg)](https://pypi.org/project/tokenpak/)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-green.svg)](LICENSE)

**See what your coding agent sends, how much context it reuses, and when
starting a fresh session could cost less.**

TokenPak is the open, local logistics layer for AI context. It helps AI tools
organize, pack, hand off, protect, and track context across models, agents, and
sessions — metering and guarding the requests you route through it while
preserving request fidelity and provider-cache economics. Its local proxy sits
between your client and its model provider and records a receipt for each
monitored request. Inspect the last turn, compare models and estimate the
cost of continuing a long conversation from the terminal. Claude Code,
Codex and SDK clients keep their own authentication and model selection.

| What you want to know | Start here |
| --- | --- |
| Did that request go through? | `tokenpak last` shows the model, status, tokens, latency and estimated cost. |
| Why was this turn expensive? | `tokenpak cache-audit --hours 24` separates request hits from the share of input the provider reused. |
| Should I continue this thread? | `tokenpak reroute status --hours 24` estimates the tradeoff between continuing and starting with a handoff. |
| What happened while I was away? | `tokenpak stats --local` summarizes the latest 100 receipts, even after you stop the proxy. |
| Can I shorten my prompt before sending it? | `tokenpak optimize --file prompt.txt --show-diff` previews edits locally and leaves the file intact. |

## Try it without a provider account

Install with Python 3.11 or newer. Use `uv` to install the CLI in its own
environment. For a project that imports
TokenPak, use `python -m pip install tokenpak` in its virtual environment.

```bash
uv tool install tokenpak
tokenpak demo
```

The demo uses a built-in fixture. Try changing the size and cache state of
a hypothetical conversation to see how that affects the recommendation.
These simulations make no provider request.

```bash
tokenpak reroute simulate --history-tokens 80000 --cache expired
tokenpak reroute simulate --history-tokens 95000 --cache warm --drift 0.85
```

The break-even turn is the point where the estimated savings from carrying
less history cover the cost of starting over. For a final small edit, you
might finish before that point. For another hour of work, a shorter handoff
may pay for itself.

## Get your first real receipt

Use a coding client you already have signed in. Real turns use your existing
subscription or API account and can incur charges. Start the proxy in one
terminal and leave it running.

```bash
tokenpak serve --profile balanced --stats-footer
```

In your project, open a second terminal and launch your client. Use
`tokenpak claude` for Claude Code or the following for Codex.

```bash
tokenpak codex
```

Ask the client to explain a change in your project, then ask a follow-up
about the same files. Look for a receipt in the proxy terminal after each
turn. From a shell, compare the most recent requests.

```bash
tokenpak last --limit 5 --line
tokenpak cache-audit --hours 24
```

**Seeing zero tokens saved can be correct.** The default passthrough path
preserves the conversation. A provider can reuse most of a prompt even when
TokenPak removes nothing. To test explicit compression, run
`tokenpak compress --file request.json` on a local example and review the
result separately. Text that is not JSON stays as it is, unless you add `--lossy`.

If there is no receipt, check `tokenpak status` and the client launch message.
For example, Codex can continue on its usual upstream when the proxy is
unavailable. Check that your terminal and the server use the same profile
and monitor database. The [first receipt guide](docs/first-receipt.md)
walks through a complete session, including what the numbers mean.

## Read a cache report

Imagine two successful requests. The first sends 1,000 input tokens and
gets no cache read. The next sends 9,000 input tokens, of which the provider
reuses 8,000. Two different measurements describe that session.

| Measurement | Calculation | Result |
| --- | --- | --- |
| Request hit rate | One of two requests had a cache read | 50% |
| Input reuse | 8,000 of 10,000 input tokens came from cache | 80% |

Check the number of complete observations alongside the percentages.
Some providers include cache reads in their input total. Others report
uncached input, reads and writes separately. TokenPak accounts for these
conventions when provider usage is available.

A client can arrange cache reuse on its own. On databases with cache origin
information, `tokenpak savings` credits the proxy only for the requests it
managed. Cost estimates depend on pricing and recorded usage. If the individual request has no recorded price, `tokenpak last` shows
`n/a` in text and `null` in JSON.

## Use the records in a script

```bash
tokenpak last --limit 5 --json
tokenpak stats --local --json
tokenpak models --raw
```

`last --json` returns `state`, `requests` and `message`. Its exit code is
0 for matching receipts, 5 for no matching data and 1 when it cannot read
the selected database. Inspect each record's `status_code` to tell whether
the provider request succeeded. Use `--db PATH` with `last`, `stats` or
`cache-audit` to examine a specific monitor database.

For prompt pipelines, `tokenpak compress --file request.json --raw` writes
only the result to standard output. Review the resulting request before
using it. Structured request objects keep their fields, tool arguments
and string content.

## More ways to use TokenPak

- **Estimate a request.** Send a Messages payload to the local
  `POST /v1/messages/forecast` endpoint. It uses available history to
  estimate output size, cost, time to first token and duration. With little
  history, estimates rely on defaults. Compare the forecast against your
  next receipt.
- **Check spending before sending.** [TokenPakGuard](docs/tokenpak-guard.md)
  can pause a request with HTTP 402 before the provider receives it.
  Inspect the reason and the expected cost before deciding whether to
  continue.
- **Move a task into a new session.** [Session Reroute](docs/reroute.md)
  compares continuing with starting over. The default advice is delivered
  in response headers. Enforcement is opt-in. A Handoff Pak carries a
  compact summary and next task to the new conversation.
- **Reuse project context.** Index local notes and source files for search.
  [Knowledge Paks](docs/pak-recall.md) use the TokenPak Protocol
  (TPK) to carry context between tools. Include the revision, key decisions
  and verification steps so a teammate can pick up the task.
- **Explore Dispatch.** The [Dispatch preview](docs/guides/dispatch.md)
  documents the optional `dispatch` extra and its current limitations.

## Clients and configuration

Claude Code and Codex have dedicated launch commands. Anthropic SDK,
OpenAI SDK and LiteLLM have tested adapters. Cursor, Cline, Continue.dev
and Aider are compatibility targets. Run `tokenpak integrate` for setup
guidance and see the [installation guide](docs/install-guide.md) and
[quickstart](docs/quickstart.md) for client-specific instructions.

The proxy listens on loopback by default. Provider requests still travel
to your configured upstream. Local databases, indexes and exported Paks can contain source code or
prompts. Check their contents before sharing them. Review the
[proxy authentication guide](docs/configuration/proxy-auth.md) before
exposing a listener beyond `127.0.0.1`.

<details>
<summary>Offline TPK Control-Plane demo (<code>tokenpak demo</code>)</summary>

`tokenpak demo` shows the estimated cost of each option on the same fixture.
The optional compaction section compares the size of the text before and
after compression.

```
┌──────────────────────────────────────────────────────────────┐
│  TokenPak — TPK Control Plane (Offline Fixture Demo)         │
├──────────────────────────────────────────────────────────────┤
│  Data source                        built-in sample fixture  │
│  Receipt status                       not a savings receipt  │
├──────────────────────────────────────────────────────────────┤
│  Session Reroute        80k stale history, 5m cache expired  │
│    Verdict                     REROUTE (break-even: turn 1)  │
│    6-turn cost            $0.52 vs $0.11 (save $0.42 / 80%)  │
│    Handoff Pak                      ~250 tok (sheds 79,750)  │
├──────────────────────────────────────────────────────────────┤
│  TokenPakGuard  HTTP 402 pre-send pause + [TPK: allow=once]  │
│  Cache Audit           tracks hit rate & tools/system busts  │
├──────────────────────────────────────────────────────────────┤
│  Optional compaction                      747 -> 502 tokens  │
│  Fixture delta                          245 tokens  (32.8%)  │
│  Fixture cost delta                    $0.00073 per fixture  │
└──────────────────────────────────────────────────────────────┘
```

The example scripts are not bundled in the PyPI wheel. To try one in an
environment where `python -m pip install tokenpak` has completed, run the following from a new directory.

```bash
git clone https://github.com/tokenpak/tokenpak.git
cd tokenpak
python examples/basic_compression.py
```

See [examples/README.md](examples/README.md) for setup details and more examples.

</details>

---

## Support

- **Docs:** [docs/quickstart.md](docs/quickstart.md) · [Session Reroute](docs/reroute.md) · [TokenPakGuard](docs/tokenpak-guard.md) · [API reference](docs/api-tpk-v1.md)
- **Issues:** [github.com/tokenpak/tokenpak/issues](https://github.com/tokenpak/tokenpak/issues)
- **Questions:** [Open a question](https://github.com/tokenpak/tokenpak/issues/new?template=question.md) · [Support policy](https://github.com/tokenpak/tokenpak/blob/main/SUPPORT.md)
- **Email:** hello@tokenpak.ai

---

## License

TokenPak is licensed under the Apache License 2.0 — see [LICENSE](LICENSE).

### Trademark

"TokenPak", the TokenPak name, logo, and brand assets are trademarks of TokenPak and are **not** licensed under Apache-2.0 (Apache-2.0 §6 grants no trademark rights). Nominative and reference use — for example "works with TokenPak" or "a plugin for TokenPak" — is fine. Using the name or logo in a way that implies endorsement, sponsorship, or affiliation, or naming a fork, product, or service "TokenPak" (or something confusingly similar), is not.
