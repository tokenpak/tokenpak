# Prepare a request for OpenAI

Run `python examples/openai_wrapper/main.py` from the repository root with
this checkout installed. The example prints the request prepared by the
bundled `OpenAIAdapter`. It never sends the payload or reads your API key.

`ContextPack.compile(strict=True)` protects the test and constraint. Its
budget covers the compiled text. Allow additional room for the system message,
provider formatting, tools and generated output.

For a live integration with a native OpenAI client and a running TokenPak
proxy, see the [SDK workflow guide](../../docs/guides/sdk-workflows.md).
A live provider request may incur charges.
