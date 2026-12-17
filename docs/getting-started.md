# Getting started

You can try the CLI, search local notes or build a prompt in Python without
a provider account. To measure a real request, you'll also need an authenticated
client and access to your provider.

## Install

Use Python 3.10 or newer in your project environment. Run these commands in
the same terminal.

```console
python -m pip install tokenpak
tokenpak --version
tokenpak demo
```

The demo runs an offline fixture. Its counts describe the sample input.
If the shell cannot find `tokenpak`, try `python -m tokenpak --version`
with the same interpreter you used for installation.

Choose a next step based on what you want to measure.

- [Search a local folder](#index-a-folder) to find relevant context.
- [Use the Python SDK](quickstart.md#sdk-path-protocol-first) to control a prompt's size.
- [Record one measured request](#record-one-measured-request) to see your own traffic.

## Record One Measured Request

For the canonical first-use path, follow
[First Measured Request Receipt](first-receipt.md). It installs TokenPak, starts
one receipt-enabled foreground proxy, and records one real project request with
truthful zero-savings attribution. Complete that path before starting another
proxy or applying a client integration.

`tokenpak demo` remains an optional offline fixture; it is not a receipt from
your own provider request.

---

## Configure a Saved Local Proxy (optional wizard)

Run the setup wizard once after installing:

```bash
tokenpak setup
```

The wizard detects available clients and any optional provider credentials,
asks for a port and compression profile, writes `~/.tokenpak/config.yaml`, and
starts a background proxy. It does not require or persist a provider key and
does not silently rewrite client configuration.

!!! tip "Non-interactive / CI"
 Configure the proxy with environment variables and use the manual client
 connection instructions below; the interactive setup wizard exits without
 reconfiguration when no terminal is attached.

To connect supported clients with preview, backup, verification, and revert
guidance, use `tokenpak integrate` after the proxy is running.

---

## Start the Proxy Without the Wizard

```bash
tokenpak serve --port 8766
```

The proxy starts on `http://localhost:8766` and is ready to accept requests
immediately. Skip this command if `tokenpak setup` already started the proxy.

!!! tip "Run in background"
 ```bash
 tokenpak serve --port 8766 &
 # Stop with:
 tokenpak stop
 ```

---

## Connect Your LLM Client

With a single proxy running, check its status and review integration options.

```console
tokenpak status
tokenpak integrate
```

The following addresses assume the default port. Substitute the port shown
by your running proxy if you selected another one.

| Client | How to connect |
| --- | --- |
| Codex | Run `tokenpak codex` from the project. Check the launch message to confirm the local proxy passed its health check. |
| Claude Code | Review `tokenpak integrate claude-code`. Its native API base is `http://127.0.0.1:8766`. |
| OpenAI Python | In the environment where the SDK already works, construct `OpenAI(base_url="http://127.0.0.1:8766/v1")`. Keep your existing authentication method. |

Use one route at a time. A healthy proxy can still have no traffic if the
client is pointed at its usual upstream. After one normal provider request,
check the proxy terminal and inspect the reports.

```console
tokenpak cost
tokenpak savings
```

Cost is an estimate for the selected period. Look for receipt-backed savings
after an explicit transformation. Preserved conversation turns can legitimately
show zero reduction. [Read the reports](guides/telemetry.md) for interpretation.

## Index a folder

Create a directory named `notes`. Save this sentence in `notes/intro.md`.

> The thumbnail generator uses a violet checkerboard for unavailable images.

From the directory containing `notes`, run the following commands.

```console
tokenpak index notes
tokenpak index --status
tokenpak search checkerboard --top-k 1 --budget 128
```

A fresh index shows one file. The result includes `intro.md` and the sentence
above. Edit the note and repeat `tokenpak index notes` to refresh the stored
text. Repeating the command with the same content should count it as unchanged.

**Choose the folder carefully.** The SQLite index contains local paths and
compressed text, which may include the entire note. For an isolated trial,
choose a new database and pass the same `--db` before each command.

```console
tokenpak --db trial.db index notes
tokenpak --db trial.db index --status
tokenpak --db trial.db search checkerboard
```

Keep the database out of version control. See [local indexing](cache.md)
for ranking, calibration and storage details.

## Track a monthly budget

Check existing limits before changing them. The following example sets a
monthly target of $50 and a threshold of 80 percent. Omit the percent sign
in the command.

```console
tokenpak budget status
tokenpak budget set --monthly 50 --alert-at 80
tokenpak budget status
```

At $40 of recorded spend the threshold is reached. A saved target alone cannot guarantee
request blocking or delivery of an external notification. Check [Spend Guard](spend-guard.md) for pre-send policies.

## Next Steps

- [Follow a project from first receipt to routine checks](onboarding.md)
- [Review the available CLI commands](cli-reference.md)
- [Connect a companion client](companion-mcp.md)
- [Troubleshoot a missing request or cost estimate](faq.md)
