# Prepare a request for Anthropic

Run `python examples/claude_integration/main.py` from the repository root with
this checkout installed. The example prints the request prepared by the
bundled `AnthropicAdapter`. It never sends the payload or reads your API key.

`ContextPack.compile(strict=True)` protects the test and constraint. Its
budget covers the compiled text. Allow additional room for the user turn,
provider formatting, tools and generated output.

For a live integration with a native Anthropic client and a running TokenPak
proxy, see the [SDK workflow guide](../../docs/guides/sdk-workflows.md).
A live provider request may incur charges.
