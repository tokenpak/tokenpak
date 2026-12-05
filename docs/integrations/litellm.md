# TokenPak × LiteLLM Integration

LiteLLM is a de-facto LLM gateway used by thousands of teams to route model
calls across providers. TokenPak compiles context packs into messages for
LiteLLM completion requests.

## Installation

```bash
pip install "tokenpak[integrations-litellm]"
```

## Quick Start

### Option 1 — LiteLLM Router

Configure the provider credentials for your deployment, such as
`OPENAI_API_KEY` for the OpenAI model below. Call `wrap_kwargs()` before
passing the request to `Router.completion()` or `Router.acompletion()`.

```python
from litellm import Router
from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

router = Router(
    model_list=[
        {"model_name": "gpt-4", "litellm_params": {"model": "openai/gpt-4"}},
    ],
)
mw = TokenPakMiddleware()

pack = {
    "blocks": [{"ref": "docs/intro", "content": "TokenPak compiles context packs."}],
}
response = router.completion(
    **mw.wrap_kwargs(
        model="gpt-4",
        tokenpak=pack,
        messages=[{"role": "user", "content": "Summarize the docs."}],
    )
)
```

### Option 2 — Standalone Wrapper

Works with plain `litellm.completion()` (no Router needed):

```python
import litellm
from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

mw = TokenPakMiddleware(compaction="balanced")

response = litellm.completion(
    **mw.wrap_kwargs(
        model="gpt-4",
        tokenpak=pack,
        messages=[{"role": "user", "content": "Summarize the docs."}],
    )
)
```

### Option 3 — Auto-Detection in Messages

```python
import litellm
from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

mw = TokenPakMiddleware()
response = litellm.completion(
    **mw.wrap_kwargs(
        model="gpt-4",
        messages=[
            {
                "role": "user",
                "content": {"type": "tokenpak", "pack": pack},
            },
            {"role": "user", "content": "Summarize the docs."},
        ],
    )
)
```

### Option 4 — `/tokenpak` Proxy Endpoint

Add a dedicated endpoint for non-streaming completions. The wrapper sends the
handler's error status over HTTP and adds `tokenpak_stats` to the LiteLLM
completion JSON.

```python
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from tokenpak.sdk.integrations.litellm import ProxyHandler

handler = ProxyHandler(default_model="gpt-4", budget=8000)


async def tokenpak_endpoint(request):
    result = await handler.handle(request)
    if isinstance(result, dict):
        return JSONResponse(result, status_code=result["error"]["status"])
    payload = result.model_dump(mode="json")
    payload["tokenpak_stats"] = result.tokenpak_stats
    return JSONResponse(payload)


app = Starlette(routes=[
    Route("/tokenpak", tokenpak_endpoint, methods=["POST"]),
])
```

The example was verified on Windows 11 (build 26300) with Python 3.12.11,
Starlette 1.10.0, and LiteLLM 1.112.2.

Call it with curl:

```bash
curl -X POST http://localhost:8000/tokenpak \
  -H "Content-Type: application/json" \
  -d '{
    "model": "gpt-4",
    "tokenpak": {
      "version": "1.0",
      "blocks": [
        {"ref": "docs/intro", "type": "text", "content": "...", "tokens": 200}
      ],
      "policies": {"compaction": "balanced", "budget": 8000}
    },
    "messages": [
      {"role": "user", "content": "Summarize the docs."}
    ]
  }'
```

## Compaction Strategies

| Strategy      | Description                                    | Use when                          |
|---------------|------------------------------------------------|-----------------------------------|
| `"none"`      | No compaction — raw blocks concatenated        | Small packs, debugging            |
| `"balanced"`  | Heuristic compaction (default)                 | Most production use cases         |
| `"aggressive"`| Hard-truncate to fit budget                    | Very large packs, tight budgets   |

Override per-call:

```python
mw.wrap_kwargs(model="gpt-4", tokenpak=pack, tokenpak_compaction="aggressive", tokenpak_budget=4000)
```

## Middleware API

### `TokenPakMiddleware(compaction, budget, telemetry)`

| Param        | Type   | Default      | Description                              |
|--------------|--------|--------------|------------------------------------------|
| `compaction` | str    | `"balanced"` | Default compaction strategy              |
| `budget`     | int    | `8000`       | Default token budget                     |
| `telemetry`  | bool   | `True`       | Enable stats when using the pre- and post-call hooks directly |

### `TokenPakMiddleware.wrap_kwargs(**kwargs)`

Prepares completion keyword arguments for LiteLLM or a Router. It compiles
`tokenpak=` into `messages=` and removes TokenPak-specific arguments.

## Low-Level API

```python
from tokenpak.sdk.integrations.litellm import compile_pack, blocks_to_messages

# Convert a BlockRegistry or list of Blocks to messages
messages = compile_pack(pack, budget=8000, compaction="balanced")

# Convert a list of Block objects directly
messages = blocks_to_messages(blocks, budget=4000)
```

## How It Works

1. **Detection** — `parser.parse_tokenpak_request()` detects TokenPak in four ways:
   explicit kwarg, message content type, raw body dict, or wire-format passthrough.
2. **Compilation** — `formatter.compile_pack()` converts blocks to TOKPAK wire
   format, applying the chosen compaction strategy if the pack exceeds budget.
3. **Injection** — The compiled wire format becomes the `system` message; any
   existing messages follow (existing system messages are replaced).

## Contributing to LiteLLM Core

The long-term goal is a PR to [litellm/litellm](https://github.com/BerriAI/litellm)
adding `tokenpak=` as a first-class parameter. This integration serves as the
reference implementation. See `../roadmap.md` for status.
