# Onboarding Guide: Day 1 → Day 30

Start with a receipt, then use your own project to check costs, prompt changes and budget settings. You can work through these checks at your own pace.

> **Already signed in to Codex?** The Day 1 path reuses that OAuth session and
> the client's selected/default model. API keys and model overrides are optional.

---

## Day 1: Your First Measured Request

Your goal today: install TokenPak, send one real request, and see its measured
request receipt in the same session. The supported reference target is three
commands and no more than five minutes.

Before starting, have Python 3.10+ and an already-authenticated supported
client. The reference path uses Codex OAuth and its normal model selection; it
does not require an API-key variable or an explicit Anthropic model. Run it in
a real project. Provider usage may count against a subscription or incur
charges.

### Command 1: Install

```bash
python -m pip install tokenpak
```

### Command 2: Start the Proxy

In terminal 1:

```bash
tokenpak serve --profile aggressive --stats-footer
```

Leave this foreground process running. Both flags are session-scoped. The
receipt is printed in this terminal and does not modify the provider response.

### Command 3: Launch Your Authenticated Client

In terminal 2:

```bash
tokenpak codex
```

Make a substantive project request. Terminal 1 prints
`⚡ TokenPak: 0 tokens saved` after the provider responds. That zero is expected:
the built-in Pak builder preserves every system, user, and assistant
conversation turn, including long history. See
[First Measured Request Receipt](first-receipt.md) for the exact flow and the
separate explicit compression surfaces.

The receipt proves the real request traversed the proxy and was recorded
without a false savings claim. Use `tokenpak compress` or companion
`prune_context` for supported positive compression measurements. `tokenpak
demo` is an offline fixture, not a receipt from your own provider request.

After the proof, use `tokenpak integrate` to review client-specific routing.
Applying an integration is a separate, consented workflow and is not required
for the three-command reference path.

### Day 1 Checklist

- [ ] TokenPak installed with command 1
- [ ] The receipt-enabled proxy started with command 2
- [ ] Command 3 launched an already-authenticated client without requiring a key or model override
- [ ] A real request produced the truthful `0 tokens saved` receipt
- [ ] You understand that system, user, and assistant conversation turns are preserved

---

## Day 3 · Read the first week's traffic

```console
tokenpak status
tokenpak cost --week
tokenpak savings
tokenpak cache-audit --hours 24
```

The time windows differ. Use the weekly total to check activity, then
inspect the last day for cache reuse. A request can reuse provider input
without changing the prompt. A zero-savings receipt can therefore coexist
with cache hits.

- [ ] The client and proxy used the same port and profile.
- [ ] You can identify which figures are measured counts and which are estimates.
- [ ] A sample from `tokenpak demo` is separate from actual traffic.

See [usage reports](guides/telemetry.md) for a worked example.

## Day 7 · Try a change on local text

Save a representative prompt as `prompt.txt`. Choose text you can safely
print in the terminal. These commands let you review an explicit operation
without sending the prompt to a provider.

```console
tokenpak optimize --file prompt.txt --show-diff
tokenpak compress --file prompt.txt --verbose
```

Read the suggested changes. Check that constraints, examples and important
identifiers survived. If the shorter version loses a requirement, keep the
original. A local comparison does not change future proxy requests.

- [ ] The command read the file contents.
- [ ] The resulting text still expresses the task.
- [ ] You compared the source and result before using either in a client.

For more control over individual sections, use a [Python context pack](quickstart.md#sdk-path-protocol-first).
For processing rules, see [recipe development](guides/recipes.md).

## Day 14 · Check a budget target

Inspect the current settings. Change them only if the example matches the
target you want to save for this profile.

```console
tokenpak budget status
tokenpak budget set --monthly 50 --alert-at 80
tokenpak budget status
tokenpak budget history --month --limit 10
```

A target of $50 reaches an 80 percent threshold at $40. Check recorded
history before relying on the displayed percentage. Thresholds alone do not
configure external notifications or guarantee an enforced cap.

- [ ] The saved target and percentage match your intention.
- [ ] You know which requests the report covers.
- [ ] You reviewed [Spend Guard](spend-guard.md) separately if you need
  pre-send policy checks.

## Day 30 · Check an ongoing setup

Use a normal work session. Run the commands below without starting a second
proxy. Inspect logs locally and remove identifying details from anything
you share.

```console
tokenpak status
tokenpak cost --month --json
tokenpak logs --lines 25
```

- [ ] You can identify the running port, client route and active TokenPak home.
- [ ] You have compared a recent receipt with the matching report period.
- [ ] You know where [local data](telemetry.md) lives and what your backups include.
- [ ] You have a way to restore the original client route before changing it.

For a managed deployment, review [deployment options](DEPLOYMENT.md) and the
[CLI reference](cli-reference.md). The [team server](guides/team-server.md)
describes a proposed architecture.
