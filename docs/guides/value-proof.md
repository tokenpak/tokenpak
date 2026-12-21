# Value Proof

`tokenpak prove` runs the same multi-turn prompt scenario through two paths:
direct API and TokenPak. It then prints a side-by-side report for prompt tokens,
cache reads, output tokens, cost, and elapsed time.

Use it when you want to measure your own workload before you change a client
setup. A run sends real requests, so the provider charges for them.

## Quick Start

```bash
# Run the built-in default scenario.
tokenpak prove run

# List available scenarios.
tokenpak prove list

# Run a named custom scenario.
tokenpak prove run my-scenario

# Override the scenario model.
tokenpak prove run default --model gpt-4o

# Show a saved proof result.
tokenpak prove show prf_a1b2c3d4

# Create a new scenario.
tokenpak prove create --name my-scenario
```

## Reading the Report

The report has one column for each arm. It compares the other arms with the first
one, which is the direct API by default.

| Row | Meaning |
|---|---|
| result | `complete` if the arm has a whole answer for every turn. |
| Prompt tokens | All tokens of the prompts, with the cached ones. |
| of these, cache reads | The part that the provider read from its cache. It costs less, but it is not a smaller prompt. |
| Output tokens | Response tokens, as the provider counted them. |
| Total cost | Calculated from the token counts of the provider and the list prices. |
| Total time | The time of the requests. Waits before another attempt do not count. |

A negative difference means that the last arm used less than the first one. `n/a`
means that a number is not known: the provider sent no token counts, or there is no
price for the model. It never means zero.

Only complete arms are compared. An arm is not complete if a request failed (for
example with HTTP 402 or 429), if an answer ended early or has no text, or if an
answer was cut at the token limit. The report names the reason and marks the numbers
of such an arm with `*`. It is never the one with the lowest cost or the shortest
time. If an answer was cut, increase `max_tokens` in the scenario.

If fewer than two arms can run, for example because an API key is missing, `prove`
stops before the first request.

The arms run one after the other. A later arm can read what an earlier one wrote to
the cache of the provider, so repeat a run before you trust a small difference.

`tokenpak prove run` ends with exit code 0 if every arm is complete and the result is
saved, and with 1 if not.

## Custom Scenarios

Scenarios are Markdown files with YAML frontmatter and `## Turn` headings:

```markdown
---
name: My Scenario
model: claude-sonnet-4-6
provider: anthropic
max_tokens: 8192
---

## Turn 1: Initial question

Your first prompt here.

## Turn 2: Follow-up

Your follow-up that references context from Turn 1.
```

Store custom scenarios at `~/.tpk/prove/scenarios/<name>.md`, then run
`tokenpak prove list` to confirm discovery.

### More Arms

With a `matrix` in the frontmatter, a scenario runs any number of arms:

```yaml
matrix:
  - {name: Direct, platform: api, provider: anthropic, model: claude-sonnet-4-6}
  - {name: Proxy, platform: proxy, provider: anthropic, model: claude-sonnet-4-6}
  - {name: Codex, platform: cli, provider: openai, model: gpt-4o, cli_command: codex exec}
```

- `api` sends the requests to the provider, and `proxy` to your TokenPak proxy.
- `cli` runs Claude Code (`claude -p`) or Codex (`codex exec`), each one also behind
  `tokenpak`. These programs add their own instructions and tools to the prompt and do
  not get the `system` text of the scenario. Compare them with each other, not with an
  `api` arm.
- The TokenPak proxy has routes for Anthropic, OpenAI, and Google. Use `api` for
  another provider. An arm with `proxy` can also have a `base_url`, for a gateway of
  your own.

## Saved Results

Each run saves a JSON result under `~/.tpk/prove/results/`. There, `null` is a
number that is not known, and `best_cost_arm` and `best_time_arm` are empty if fewer
than two complete arms have the number, or if the lowest one is a tie. Use the proof
ID shown at the bottom of the report with `tokenpak prove show <proof_id>` to
replay the report later.

## See Also

- [CLI Reference: `tokenpak prove`](../cli-reference.md#tokenpak-prove)
- [Telemetry and Dashboard](telemetry.md)
