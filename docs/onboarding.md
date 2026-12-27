# Onboarding Guide: Day 1 → Day 30

Local command checks used TokenPak 1.37.1, CPython 3.12.11 and Windows build 10.0.26300.0.

Welcome to TokenPak. This guide takes you from a fresh install to running TokenPak in production, one milestone at a time. Each section ends with a checklist — complete it before moving on.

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

## Day 3: Check Your Savings

By day three you have a few sessions of real data. Let's look at what you've saved so far and understand the numbers.

### Weekly and Savings Reports

```bash
tokenpak cost --week
```

This covers the last seven calendar days, including today. For a model
breakdown, use `tokenpak cost --week --by-model`.

```bash
tokenpak savings
```

Check estimated savings, the cache hit rate and compressed tokens separately.
Preserved turns can show zero compression savings.

### What to Look For

A healthy setup records native provider traffic. Explicit compression
operations report their own before/after counts. If you see little or no
reduction, check these:

- Is your integration explicitly invoking a packing operation, companion
  `prune_context`, or `POST /tpk/v1/compress`?
- System, user, and assistant conversation turns remain preserved regardless
  of prompt length or profile.
- Inspect the explicit operation's own counts. Run `tokenpak demo` separately
  to inspect the offline fixture.

### Day 3 Checklist

- [ ] You checked the period covered by `tokenpak cost --week`
- [ ] You compared `tokenpak savings` with your recorded traffic
- [ ] You understand that profiles do not override conversation-turn preservation

---

## Day 7: Customize a Recipe

Each recipe is a YAML file that describes how to compress a specific content
type. Try one on local text without changing how the proxy handles requests.

### Find the Built-in Recipes

```bash
tokenpak recipe list
```

If you have a source checkout, the built-in files are in `tokenpak/recipes_oss/`.

### Write a Recipe

A recipe has a name, a category, a description, a pattern (which files it is for) and an action (what it changes). Save this as `my-recipe.yaml`:

```yaml
name: no-horizontal-rules
category: general
description: Remove the horizontal rules from Markdown.
pattern:
  match: extension
  extensions: [.md]
action:
  operations:
    - type: regex_replace
      pattern: '\n-{3,}\n'
      replacement: "\n"
```

### Test It

Save a small Markdown sample as `sample.md` beside the recipe. Put a line of
three hyphens between two paragraphs and check whether the rule removes it.

```bash
tokenpak recipe test my-recipe.yaml --input-file sample.md
```

This works offline. It shows the result of the recipe and sends nothing to your LLM. (`tokenpak compress` uses no recipes.)

### Create a Custom Recipe

You can create new recipes in `tokenpak/recipes_oss/` or in the folder `recipes` of your TokenPak home (`~/.tpk`, or the older `~/.tokenpak`). An upgrade does not change that folder.

See [Recipe Development](guides/recipes.md) for the full YAML reference and [Recipe SDK](recipe-sdk.md) for building recipes programmatically.

### Day 7 Checklist

- [ ] You've read at least one built-in recipe YAML
- [ ] You've checked the recipe's output against the sample text

---

## Day 14: Set a Budget and Configure Alerts

Review the active profile before saving a target. Use the example only if it
matches the budget you want to track.

### Set a Monthly Budget

```bash
tokenpak budget status
tokenpak budget set --monthly 50 --alert-at 80
```

For a $50 monthly target, 80% corresponds to $40 of recorded spend.
This setting alone does not block requests or configure a Slack webhook.
See [TokenPakGuard](spend-guard.md) for pre-send checks.

### Verify the Threshold

```bash
tokenpak budget status
tokenpak budget history --month --limit 10
```

### Day 14 Checklist

- [ ] `tokenpak budget status` shows the intended target and alert percentage
- [ ] You checked the dates and amounts recorded in the history

---

## Day 30: Deploy to Production

By now TokenPak is part of your workflow. Day 30 is about making it reliable, monitored, and ready for sustained use — whether that's a personal workstation, a team server, or a cloud VM.

### Option A: systemd Service (Linux)

Create a service file at `/etc/systemd/system/tokenpak.service`:

```ini
[Unit]
Description=TokenPak Proxy
After=network.target

[Service]
Type=simple
User=tokenpak
ExecStart=/usr/local/bin/tokenpak serve --port 8766
Restart=on-failure
RestartSec=5
Environment=TOKENPAK_LOG_LEVEL=info

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable tokenpak
sudo systemctl start tokenpak
sudo systemctl status tokenpak
```

### Option B: Docker

There is no ready image of TokenPak in a public registry. Build it from the source code. [Deployment](DEPLOYMENT.md) and the [Docker guide](DOCKER.md) have the steps.

### Monitoring

Check proxy health programmatically:

```bash
curl http://localhost:8766/health
# {"status": "ok", "version": "...", "uptime_seconds": ...}
```

Read the monthly estimate in JSON.

```bash
tokenpak cost --month --json
```

For longer-term monitoring, the `/metrics` endpoint exposes Prometheus-compatible metrics. Point Grafana or your existing monitoring stack at it.

### Recent Request Receipts

Inspect up to 50 receipts from the selected local ledger, newest first.

```bash
tokenpak last --limit 50 --line
```

Filter by exact model ID. Replace the example with a model from your receipts.

```bash
tokenpak last --limit 50 --model claude-3-5-sonnet
```

Save the latest 50 receipts for local analysis. Review identifying details
before sharing the file.

```bash
tokenpak last --limit 50 --json > audit.json
```

### Production Checklist

- [ ] Proxy is running as a managed service (systemd or Docker)
- [ ] Service restarts automatically on failure
- [ ] `curl http://localhost:8766/health` returns `"status": "ok"`
- [ ] Monthly budget is set
- [ ] You checked the configured alert threshold
- [ ] `tokenpak last --limit 50` returns recent request data
- [ ] You can identify the active home and restore the original client route

---

## Where to Go From Here

You've completed the onboarding journey. Here's what's next:

| Goal | Where to look |
|------|---------------|
| Run Claude Code / Codex with the companion (MCP tools) | [Companion & MCP Setup](companion-mcp.md) |
| Advanced proxy config (SSL, multi-provider) | [Proxy Setup](guides/proxy-setup.md) |
| Build a custom compression recipe | [Recipe Development](guides/recipes.md) |
| Deep dive on compression algorithms | [Compression](compression.md) |
| Deploy a shared team server | [Team Server](guides/team-server.md) |
| Production deployment deep dive | [DEPLOYMENT.md](DEPLOYMENT.md) |
| Full CLI reference | [CLI Reference](cli-reference.md) |
