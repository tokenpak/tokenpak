# Choose a TokenPak adapter

Start with the [local debugging workflow](../docs/guides/sdk-workflows.md) to build a prompt from a task, files and logs. The core package includes `ContextPack`, `RecipeSDK`, `TokenPakClient` and the provider wrappers. Add a framework adapter when you want to control the context inside that framework.

## Python packages

These adapters are developed in this repository. Each guide includes a small example and explains where the budget applies.

| Goal | Package |
| --- | --- |
| Limit retrieved documents before a LangChain call | [langchain-tokenpak](./langchain-tokenpak/) |
| Select sources before LlamaIndex synthesis | [llamaindex-tokenpak](./llamaindex-tokenpak/) |
| Compare estimated usage across traces | [langfuse-tokenpak](./langfuse-tokenpak/) |
| Budget a crew’s context and carry task state forward | [crewai-tokenpak](./crewai-tokenpak/) |
| Reduce an AgentChat conversation and restore the original method | [autogen-tokenpak](./autogen-tokenpak/) |
| Transfer state between agent helpers | [tokenpak-agents](./tokenpak-agents/) |
| Leave reply room for local model servers | [tokenpak-local](./tokenpak-local/) |
| Adapt vector search results into blocks | [tokenpak-vectordb](./tokenpak-vectordb/) |

### Install a matching pair

Use a virtual environment in the repository root. The installation example was checked on Windows 11 Home build 26300 with Python 3.12.11 for pip and Python 3.13.9 for uv 0.9.6. Install the core and adapter together from the **same checkout**. Installing an adapter alone with pip can select an older core that lacks its SDK helpers.

```bash
python -m pip install -e . -e "./packages/langchain-tokenpak[dev]"
python -m pytest packages/langchain-tokenpak/tests
```

For a different adapter, replace the directory in both commands. Omit `[dev]` if you only want to run the example. Each adapter also declares the local core as a uv project source.

```bash
uv run --project packages/langchain-tokenpak --extra dev python -m pytest packages/langchain-tokenpak/tests
```

Use a separate environment for each framework if its dependencies conflict with another adapter. Core budgeting and local tests can run without a paid model account.

### Before distribution

The adapters are source packages. A wheel does not carry the local uv source override. Before publishing an adapter, set its minimum `tokenpak` dependency to the first release containing its SDK helpers. Check both wheels together in a clean environment and run the adapter’s tests there.

## JavaScript and TypeScript

Use [tokenpak-js](./tokenpak-js/) to assemble and budget prompts locally in a browser or Node. Use the [HTTP SDK](../sdk/) to talk to a configured service. Both are private source builds named `tokenpak`. Follow the build instructions in the selected directory.

## Support

[Issues](https://github.com/tokenpak/tokenpak/issues) · [Discussions](https://github.com/tokenpak/tokenpak/discussions) · [Apache 2.0 license](./LICENSE)
