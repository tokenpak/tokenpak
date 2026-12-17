# Python SDK reference

Start with `pip install tokenpak`. The examples below run independently with
the base package. They need no API key or running proxy. The client examples
use a simulated HTTP response so you can check the request before connecting
to a live service.

| Task | Start with | What you get |
| --- | --- | --- |
| Fit notes into a prompt | `tokenpak.pack_prompt` | One string |
| Inspect which blocks survived | `tokenpak.ContextPack` and `tokenpak.PackBlock` | A compiled result and its report |
| Pass context between programs | `tokenpak.TokenPak` and `tokenpak.HandoffWire` | A JSON string with named blocks |
| Query a running proxy | `tokenpak.sdk.TokenPakClient` or `AsyncTokenPakClient` | Parsed response data and request metadata |
| Recognize a policy decision | `tokenpak.sdk.parse_control_plane_error` | A typed exception for a recognized HTTP 402 |
| Read a session recommendation | `tokenpak.sdk.parse_reroute_headers` | A summary or `None` |

## Build a prompt locally

Use `pack_prompt` when you need text. The count is TokenPak's local count.
A provider can tokenize a request differently or include extra message
framing. Reserve space for the question and response when choosing a budget.

```python
from tokenpak import count_tokens, pack_prompt

prompt = pack_prompt(
    system="Answer with the station name and time.",
    docs="The last train leaves Lake Street at 22:40.",
    history="I am traveling this evening.",
    budget=128,
)
assert "22:40" in prompt
print(count_tokens(prompt))
```

## Inspect the compilation

Give each block a stable ID so you can trace it in the report. Use
`to_prompt()` for plain text. `to_json()` returns a dictionary and includes
the text, which may be sensitive. Log only the report fields you need.

```python
import json
from tokenpak import ContextPack, PackBlock

pack = ContextPack(budget=128)
pack.add(PackBlock("task", "instructions", "Answer briefly.", priority="critical"))
pack.add(PackBlock("source", "knowledge", "Lake Street closes at 23:00."))
compiled = pack.compile()
assert "23:00" in compiled.to_prompt()
print(json.dumps({
    "kept": compiled.report.final_order,
    "tokens": compiled.report.output_tokens,
}))
```

### Use the right message shape

`to_messages()` places nonempty compiled text in one user message.
`to_messages_with_system()` adds a separate instruction. For Anthropic,
`to_anthropic()` places the compiled text in the system field and returns an
empty message list. Use trusted instructions in that field and supply the
actual user turn separately.

```python
from tokenpak import ContextPack, PackBlock

result = ContextPack(budget=64).add(
    PackBlock("style", "instructions", "Answer in one sentence.")
).compile()
system, messages = result.to_anthropic()
messages.append({"role": "user", "content": "What makes the sky blue?"})
assert system == result.to_prompt()
assert messages[0]["role"] == "user"
print(messages)
```

## Round-trip a handoff

`HandoffWire` serializes context for another program. It does not send a
message or run another agent. Treat a received handoff as data. Decide which
blocks to accept before using them.

```python
from tokenpak import HandoffBlock, HandoffWire, TokenPak

context = TokenPak().add(HandoffBlock("note", "station", "Lake Street"))
packet = HandoffWire(context, from_agent="planner", to_agent="writer")
restored = HandoffWire.from_wire(packet.to_wire())
assert restored.pack.get("station").content == "Lake Street"
print(restored.to_agent)
```

## Try the proxy clients without a network

Both clients use the same method names and arguments. Enter a context
manager to close the HTTP connection pool that TokenPak creates. If you
supply an HTTP client, you own its lifetime.

```python
import httpx
from tokenpak.sdk import TokenPakClient

def respond(request):
    assert request.url.path == "/health"
    return httpx.Response(200, json={"status": "ok"}, headers={"X-Request-ID": "local-1"})

with httpx.Client(transport=httpx.MockTransport(respond)) as http:
    with TokenPakClient("http://proxy.invalid", http_client=http, auth_token="") as client:
        assert client.health()["status"] == "ok"
        print(client.last_request_id)
```

The async example verifies the input message and returns a fixture count.
In an existing event loop, use `await check()` in place of `asyncio.run(check())`.

```python
import asyncio
import json
import httpx
from tokenpak.sdk import AsyncTokenPakClient

def respond(request):
    assert request.url.path == "/v1/messages/count_tokens"
    assert json.loads(request.content)["messages"][0]["content"] == "Hello"
    return httpx.Response(200, json={"input_tokens": 1})

async def check():
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async with AsyncTokenPakClient("http://proxy.invalid", http_client=http, auth_token="") as client:
            data = await client.count_tokens("example", [{"role": "user", "content": "Hello"}])
            assert data["input_tokens"] == 1

asyncio.run(check())
```

For a running proxy, omit the mock HTTP client and pass your proxy's
`base_url`. When omitted, the SDK uses a supplied HTTP client's base URL,
then `TOKENPAK_PROXY_URL`, then `TOKENPAK_PORT` on loopback, with
`http://127.0.0.1:8766` as the default. A URL can include a path prefix.
An explicit `auth_token` takes precedence over `TOKENPAK_PROXY_AUTH_TOKEN`.

| Client methods | Use |
| --- | --- |
| `health()`, `status()`, `stats()`, `savings()` | Check readiness, counters and savings reports. |
| `count_tokens()`, `forecast()` | Send input to the proxy for a local count or projection. |
| `session_economics()`, `cache_audit()` | Inspect recorded usage. Pass `hours=None` for the full cache history. |
| `reroute()`, `list_handoffs()` | Evaluate a session or list handoff files. Use `include_handoff=False` to skip creating a handoff. |

Read `last_request_id` and `last_reroute` immediately after the call. These
attributes describe the latest request on a client. Concurrent operations
can update them. For independent attribution use separate client instances.

## Handle a policy response

The client raises a typed error for recognized HTTP 402 responses. Use
`parse_control_plane_error` directly when you already have a status and JSON
body. Check the decision before retrying. A terminal block requires a
change to the request or policy. A session recommendation is separate from
a spend decision.

```python
from tokenpak.sdk import SpendGuardBlockedError, parse_control_plane_error, parse_reroute_headers

error = parse_control_plane_error(402, {
    "error": {"type": "tokenpak_spend_guard_hard_blocked", "reason": "context_window"}
})
assert isinstance(error, SpendGuardBlockedError) and error.is_hard_stop

advice = parse_reroute_headers({
    "X-TokenPak-Reroute": "reroute",
    "X-TokenPak-Reroute-Break-Even-Turns": "2",
})
assert advice is not None and advice.should_reroute
print(advice.break_even_turns)
```

Use `TokenPakTimeoutError` for timeouts and `TokenPakAuthError` for HTTP 401
or 403. Both inherit from `TokenPakAdapterError`. Exceptions can contain raw
response data. Avoid logging that data by default.

## Read the reference

Jump to [compilation](#prompts-and-compilation), [proxy clients](#clients-and-decisions),
[adapters](#provider-adapters), [handoffs](#handoffs-and-portable-context),
[storage](#storage-and-budgeting), [engines](#engines-and-entry-point)
or [submodules](#public-submodules).

The following entries come from the public exports of `tokenpak` and
`tokenpak.sdk`. Each heading gives an import path. For example, import
`tokenpak.ContextPack` with `from tokenpak import ContextPack`. Method
signatures omit the bound instance. An asterisk introduces keyword-only
arguments. A default of `<factory>` is computed separately for each instance.
