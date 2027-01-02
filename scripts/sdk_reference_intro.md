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
| Query a running proxy | `tokenpak.sdk.TokenPakClient` or `AsyncTokenPakClient` | Parsed response data |
| Recognize a policy decision | `tokenpak.sdk.parse_control_plane_error` | A typed exception for a refusal of TokenPak (HTTP 402 or 503) |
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
blocks to accept before using them. A handoff with a complete provider key gives a
`ValueError`, unless `TOKENPAK_DLP_MODE=warn` or `TOKENPAK_DLP_ENABLED=0` is set.

```python
from tokenpak import HandoffBlock, HandoffWire, TokenPak

context = TokenPak().add(HandoffBlock("note", "station", "Lake Street"))
packet = HandoffWire(context, from_agent="planner", to_agent="writer")
restored = HandoffWire.from_wire(packet.to_wire())
assert restored.pack.get("station").content == "Lake Street"
print(restored.to_agent)
```

## Try the proxy clients without a network

Both clients use the same method names and arguments. Only the synchronous client
has `count_tokens()`. Enter a context
manager to close the HTTP connection pool that TokenPak creates. If you
supply an HTTP client, you own its lifetime.

```python
import httpx
from tokenpak.sdk import TokenPakClient

def respond(request):
    assert request.url.path == "/health"
    return httpx.Response(200, json={"status": "ok"}, headers={"X-TokenPak-Reroute": "continue"})

with httpx.Client(transport=httpx.MockTransport(respond)) as http:
    with TokenPakClient("http://proxy.invalid", http_client=http, auth_token="") as client:
        assert client.health()["status"] == "ok"
        print(client.last_reroute.action)
```

The async example verifies the input message and returns a fixture forecast.
In an existing event loop, use `await check()` in place of `asyncio.run(check())`.

```python
import asyncio
import json
import httpx
from tokenpak.sdk import AsyncTokenPakClient

def respond(request):
    assert request.url.path == "/v1/messages/forecast"
    assert json.loads(request.content)["messages"][0]["content"] == "Hello"
    return httpx.Response(200, json={"projected_input_tokens": 1})

async def check():
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        async with AsyncTokenPakClient("http://proxy.invalid", http_client=http, auth_token="") as client:
            data = await client.forecast("example", [{"role": "user", "content": "Hello"}])
            assert data["projected_input_tokens"] == 1

asyncio.run(check())
```

For a running proxy, omit the mock HTTP client and pass your proxy's
`base_url`. When omitted, the SDK uses `TOKENPAK_PROXY_URL`, then
`TOKENPAK_PORT` on loopback, with `http://127.0.0.1:8766` as the default.
If you pass an HTTP client that has its own base URL, that one wins, also over
`base_url`, so its credentials go to no other address. `client.base_url` shows the
address in use. A URL can include a path prefix.
An explicit `auth_token` takes precedence over `TOKENPAK_PROXY_AUTH_TOKEN`.
If `TOKENPAK_PROXY_KEY` is set, `list_handoffs()` sends it in the header `X-TPK-Key`, directly and not through `HTTP_PROXY`. A client that you give as `http_client` gets no key: add the header to it yourself.

| Client methods | Use |
| --- | --- |
| `health()`, `status()`, `stats()`, `savings()` | Check readiness, counters and savings reports. |
| `tpk_directive()` | Build a directive in the form that the proxy reads. |
| `count_tokens()`, `forecast()` | Send input to the proxy for a local count or projection. |
| `session_economics()`, `cache_audit()` | Inspect recorded usage. Pass `hours=None` for the full cache history. |
| `reroute()`, `list_handoffs()` | Evaluate a session or list handoff files. Use `include_handoff=False` to skip creating a handoff. |

A proxy before 1.38 does not read a directive that starts with `[TPK:`. It sends the text
to the model and applies none of its limits. So the function `tpk_directive()` writes the
earlier form of the prefix, which each version reads. The method `tpk_directive()` of a
client takes the same options and asks the proxy for its version with `GET /health`. From
1.38.0 on it writes `[TPK: ...]`. With an earlier version, an unclear one or no answer it
writes the earlier form. The client remembers only an earlier version and otherwise asks
each time, because another proxy can take the place of the first. Call the method just
before you send the message, and send the message to the same proxy.

A proxy with its guard switched off (`tokenpak_guard.enabled`) sends the directive to the
model too. So the method also asks for the state of the guard with
`GET /v1/spend-guard/summary` and raises `TokenPakConfigError` if it is off. Only
`reroute="skip"` alone needs no guard. If the proxy does not say it, there is no error. The
function `tpk_directive()` asks nothing and does not know whether the guard is on.

Read `last_reroute` immediately after the call. It describes the latest answer to a
client, also one that raises an error. It is `None` when that answer has no
recommendation, or when the request got no answer. Concurrent operations can update
it. For independent attribution use separate client instances. In contrast,
`tokenpak_last_reroute` of a wrapped provider client keeps the last recommendation.

The clients and adapters never follow a redirect, also when your HTTP client does. The
answer is a `TokenPakAdapterError` with its `status_code`, so your message and
credentials go to no other address.

## Handle a policy response

The clients raise a typed error when TokenPak refuses a request (HTTP 402 or 503).
`wrap_openai` and `wrap_anthropic` do the same for every method of a client of these
packages, also for `parse`, `beta`, batches and streams. An error of the provider keeps
its own type. Use `with_options()` or `copy()` before you wrap a client: these make a
new client that is not wrapped. If you wrap a client again, the new settings replace
the earlier ones, also the token and the session. Headers that you set yourself stay. Use `parse_control_plane_error` directly when you already have a
status and a JSON body.

`SpendGuardBlockedError.retryable` says whether the same request can still pass. It is
not an instruction to send it again: after HTTP 402, a program must not repeat a request
by itself.

| Answer | `retryable` | What to do |
| --- | --- | --- |
| HTTP 402 with an `approval_prompt` | `True` | Ask the user. The answer releases or cancels the request. |
| HTTP 402, `tokenpak_spend_guard_reservation_blocked` | `True` | Nobody can approve it. Other requests that still run hold a part of the cap. Send it again when they have ended. `raw["error"]["retry_after_seconds"]` says how long to wait. |
| HTTP 402, another type or without an `approval_prompt` | `True` | Follow the message, then send the request again. |
| HTTP 503, `tokenpak_spend_guard_unavailable` | `True` | The guard is busy. Send the same request again after `raw["error"]["retry_after_seconds"]`. |
| Each type | `False` | `is_hard_stop` is `True`. The same submission cannot simply be repeated. Change first what the message names, or, for a rolling cap, wait until usage has left the window. A request that is still held can be answered on its own route (model, provider and endpoint). |

A session recommendation (`SessionRerouteError`) is separate from a spend decision.
An empty `bypass_directive` says that no directive skips this pause. The answer for a
sub-agent has it now, with a `retryable` that is `False`, and its message names what works.
Each field is read by itself: an answer without `retryable` gives `True`.

```python
from tokenpak.sdk import SpendGuardBlockedError, parse_control_plane_error, parse_reroute_headers

error = parse_control_plane_error(402, {
    "error": {"type": "tokenpak_spend_guard_hard_blocked", "reason": "context_window"}
})
assert isinstance(error, SpendGuardBlockedError)
assert error.is_hard_stop and not error.retryable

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

## Other imports

These modules are not part of the reference below. Their guides describe them.

| Import | Guide |
| --- | --- |
| `tokenpak.sdk.integrations.litellm` (`TokenPakMiddleware`, `ProxyHandler`) | [LiteLLM](integrations/litellm.md) |
| `tokenpak.telemetry.error_logger` (`log_error`, `get_error_summary`) | [Observability](observability.md) |
| `tokenpak.cache` (`get_registry`, `fingerprint`) | [Stable prefix registry](stable_prefix_registry.md) |
| `tokenpak.proxy.tokenpak_guard.receipt` (`build_request_receipt`, `render_receipt`) | [Request receipts](receipt-v1.md) |
| `tokenpak.companion.journal.pak_aware` (`mark_promotion_candidate`, `list_promotion_candidates`) | [PakRecall](pak-recall.md) |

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
