# TokenPak Adapter Packages

Standalone in-repo adapter packages for integrating TokenPak with external AI frameworks.

## Packages

| Package | Framework | Status |
|---------|-----------|--------|
| **[langchain-tokenpak](./langchain-tokenpak/)** | LangChain pipelines | In-repo (not yet published to PyPI) |
| **[llamaindex-tokenpak](./llamaindex-tokenpak/)** | LlamaIndex query engines | In-repo (not yet published to PyPI) |
| **[langfuse-tokenpak](./langfuse-tokenpak/)** | Langfuse observability | In-repo (not yet published to PyPI) |
| **[crewai-tokenpak](./crewai-tokenpak/)** | CrewAI multi-agent systems | In-repo (not yet published to PyPI) |
| **[autogen-tokenpak](./autogen-tokenpak/)** | AutoGen conversations | In-repo (not yet published to PyPI) |

> Core `tokenpak` is published on PyPI (`pip install tokenpak`). For most Python
> workloads, use `from tokenpak.sdk import TokenPakClient, wrap_anthropic, wrap_openai`
> directly rather than installing a separate adapter package.

## Local Installation & Development

Each package is a standalone Python project you can install from this repository:

```bash
cd packages/langchain-tokenpak
pip install -e ".[dev]"
pytest
```

## What is TokenPak?

TokenPak is a local **TIP (Token Intelligence Protocol) Control Plane** for coding agents and LLM workflows:

- **Pre-send Spend Guard**: Hard token and cost caps before a request hits the provider API
- **Automatic Session Reroute**: Continue-vs-cold-start forecasting across cache warmth, TTL cliffs, and topic drift with portable TIP Handoff Paks
- **Prompt-Cache Forensics**: Cache hit-rate attribution and invalidation root-cause auditing
- **Portable Knowledge Paks**: Reusable session context and selective `ctx://` resolution across agents

Learn more: https://github.com/tokenpak/tokenpak

## Support

- Issues: https://github.com/tokenpak/tokenpak/issues
- Discussions: https://github.com/tokenpak/tokenpak/discussions
- Email: hello@tokenpak.ai

## License

Apache-2.0
