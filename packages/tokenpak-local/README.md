# Local models with TokenPak

Fit whole trusted blocks into a local model’s input allowance. Inspect the message before connecting Ollama, LM Studio or another OpenAI-compatible server.

## Try it locally

Use a virtual environment from the repository root. Install the core and this adapter from the same checkout. Published versions may differ.

```bash
python -m pip install -e . -e ./packages/tokenpak-local
```

```python
from tokenpak_local import Block, TokenPak, auto_budget

pack = TokenPak(budget=40, instructions="Keep refunds working.")
pack.add(Block(type="log", content="old build " * 80, quality=0.1))
pack.add(Block(type="code", content="assert cart([]) == 0", quality=1))
prompt = pack.compile().to_messages()[0]["content"]
assert "cart([])" in prompt and "old build" not in prompt
assert len(prompt) <= 40*4
print(prompt)
print(auto_budget("local", context_length=4096, output_fraction=0.25))
```

## Connect a local server

| Transport | Install from this checkout | Method |
| --- | --- | --- |
| Ollama | `"./packages/tokenpak-local[ollama]"` | `TokenPakOllama().chat(model=..., tokenpak=pack, messages=...)` |
| LM Studio | `"./packages/tokenpak-local[openai]"` | `TokenPakLMStudio().complete(model=..., tokenpak=pack, user_message=...)` |
| OpenAI-compatible | `"./packages/tokenpak-local[openai]"` | `TokenPakOpenAICompat(base_url=...).complete(...)` |

These methods contact the configured server. `stream=True` returns the native stream. The caller supplies the actual model name and question.

- `compile()` selects whole optional blocks by quality, then renders survivors in source order. Required instructions that cannot fit raise `ValueError`. The pack renders a system message. Put untrusted material in ordinary user messages.
- `total_tokens` sums block estimates. The selection also accounts for headings and instructions. Wrappers reserve room for the current turn and answer before selecting evidence.
- By default `auto_budget` reserves 25% for output and uses a 512-token input floor on larger windows. Set `minimum=0` for a strict output reserve. Override `context_length` with the actual server setting when available. Model defaults and four-character estimates can differ from a server’s tokenizer.
- `blocks_from_texts` and `pack_from_blocks` convert local retrieval results. Keep source citations in the text when they must reach the model.

See the [coding workflow](https://github.com/tokenpak/tokenpak/blob/main/docs/guides/sdk-workflows.md) for a full prompt budget, retention checks and an example that requires no provider. Licensed under Apache-2.0.
