# TokenPak Adapter Packages

Standalone in-repo adapter packages for integrating TokenPak with external AI frameworks.

## Packages

| Package | Framework | Status |
|---------|-----------|--------|
| **[langchain-tokenpak](./langchain-tokenpak/)** | LangChain pipelines | In-repo (not yet published to PyPI; canonical in-repo SDK path: `tokenpak.sdk.langchain`) |
| **[llamaindex-tokenpak](./llamaindex-tokenpak/)** | LlamaIndex query engines | Inactive / Archived (`Development Status :: 7 - Inactive`; use core `tokenpak`) |
| **[langfuse-tokenpak](./langfuse-tokenpak/)** | Langfuse observability | Inactive / Archived (`Development Status :: 7 - Inactive`; use core `tokenpak`) |
| **[crewai-tokenpak](./crewai-tokenpak/)** | CrewAI multi-agent systems | Inactive / Archived (`Development Status :: 7 - Inactive`; use core `tokenpak`) |
| **[autogen-tokenpak](./autogen-tokenpak/)** | AutoGen conversations | Inactive / Archived (`Development Status :: 7 - Inactive`; use core `tokenpak`) |
| **[tokenpak-agents](./tokenpak-agents/)** | CrewAI, AutoGen, and Semantic Kernel wrappers | Inactive / Archived (`Development Status :: 7 - Inactive`; use core `tokenpak`) |

> Core `tokenpak` is published on PyPI (`pip install tokenpak`). The five
> archived standalone wrapper packages above are no longer actively published;
> use the core `tokenpak` package and its local proxy / SDK routes
> (`from tokenpak.sdk import TokenPakClient, wrap_anthropic, wrap_openai`, or
> `tokenpak.sdk.langchain` for LangChain) instead.

## Local Installation & Development

Each package is a standalone Python project you can install from this repository:

```bash
cd packages/langchain-tokenpak
pip install -e ".[dev]"
pytest
```

## What is TokenPak?

TokenPak is a local **TokenPak Protocol (TPK-1.0) Control Plane** for coding agents and LLM workflows:

- **Pre-send TokenPakGuard**: Hard token and cost caps before a request hits the provider API
- **Automatic Session Reroute**: Continue-vs-cold-start forecasting across cache warmth, TTL cliffs, and topic drift with portable TokenPak Handoff Paks
- **Prompt-Cache Forensics**: Cache hit-rate attribution and invalidation root-cause auditing
- **Portable Knowledge Paks**: Reusable session context and selective `ctx://` resolution across agents

Learn more: https://github.com/tokenpak/tokenpak

## Support

- Issues: https://github.com/tokenpak/tokenpak/issues
- Questions: https://github.com/tokenpak/tokenpak/issues/new?template=question.md
- Support policy: https://github.com/tokenpak/tokenpak/blob/main/SUPPORT.md
- Email: hello@tokenpak.ai

## License

Apache-2.0
