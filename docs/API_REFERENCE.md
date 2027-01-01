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

<!-- Generated by scripts/generate_api_reference.py. Edit scripts/sdk_reference_intro.md or the public API. -->

## Prompts and compilation

### `tokenpak.pack_prompt`

Compile instructions, documents and conversation history into plain text.

```text
pack_prompt(
    system: Optional[str] = None,
    docs: Optional[str] = None,
    history: Optional[str] = None,
    budget: int = 8000,
) -> str
```

### `tokenpak.count_tokens`

Count text locally using the configured tokenizer or the fallback estimator.

```text
count_tokens(text: str) -> int
```

### `tokenpak.ContextPack`

Compile named blocks in priority order within a token budget.

```text
ContextPack(
    budget: int = 8000,
    quality_threshold: float = 0.5,
    separator: str = '\n\n---\n\n',
)
```

#### `ContextPack.add`

```text
add(block: PackBlock) -> ContextPack
```

Add a block. Returns self for chaining.

#### `ContextPack.clear`

```text
clear() -> ContextPack
```

Remove all blocks.

#### `ContextPack.compile`

```text
compile() -> CompiledResult
```

Compile the prompt and inspect the budget decisions in the returned report.

### `tokenpak.PackBlock`

One named input to a context pack. Keep its ID stable across compilations.

```text
PackBlock(
    id: str,
    type: str,
    content: str,
    priority: str = 'medium',
    quality: Optional[float] = None,
    max_tokens: Optional[int] = None,
)
```

### `tokenpak.CompiledResult`

The compiled text and the report that explains how the budget was used.

```text
CompiledResult(text: str, report: CompileReport)
```

#### `CompiledResult.to_prompt`

```text
to_prompt() -> str
```

Return compiled context as plain text.

#### `CompiledResult.to_messages`

```text
to_messages() -> List[Dict[str, Any]]
```

Return compiled context as OpenAI-format messages list.

#### `CompiledResult.to_messages_with_system`

```text
to_messages_with_system(system: Optional[str] = None) -> List[Dict[str, Any]]
```

Return compiled context with an optional separate system message.

#### `CompiledResult.to_anthropic`

```text
to_anthropic() -> Tuple[str, List[Dict[str, Any]]]
```

Return `(system_prompt, messages)` in Anthropic SDK format.

#### `CompiledResult.to_json`

```text
to_json() -> Dict[str, Any]
```

Return the full compiled result as a JSON-serializable dict.

### `tokenpak.CompileReport`

Full report of a single compile() call.

```text
CompileReport(
    input_blocks: int,
    output_blocks: int,
    input_tokens: int,
    output_tokens: int,
    budget: int,
    compile_time_ms: float,
    decisions: List[Decision] = <factory>,
    final_order: List[str] = <factory>,
)
```

#### `CompileReport.tokens_saved`

Property of type `int`.

Calculate total tokens saved in this compilation.

#### `CompileReport.savings_percent`

Property of type `float`.

Calculate percentage of tokens saved.

#### `CompileReport.budget_used_percent`

Property of type `float`.

Calculate percentage of allocated budget used.

#### `CompileReport.to_text`

```text
to_text() -> str
```

Human-readable terminal report.

#### `CompileReport.to_json`

```text
to_json() -> Dict[str, Any]
```

Machine-readable dict. Suitable for json.dumps(), Langfuse metadata, etc.

#### `CompileReport.to_markdown`

```text
to_markdown() -> str
```

Markdown-formatted report for documentation or logging.

### `tokenpak.Decision`

Record of what happened to a single block during compile.

```text
Decision(
    block_id: str,
    block_type: str,
    action: Action,
    reason: str,
    priority: str = 'medium',
    tokens_before: int = 0,
    tokens_after: int = 0,
    quality: Optional[float] = None,
    method: Optional[str] = None,
)
```

#### `Decision.tokens_saved`

Property of type `int`.

Calculate tokens saved by this decision.

#### `Decision.to_dict`

```text
to_dict() -> Dict[str, Any]
```

Convert decision to dictionary for serialization.

### `tokenpak.Action`

The outcome of a block decision during compilation.

| Member | Value |
| --- | --- |
| `Action.KEPT` | `'kept'` |
| `Action.COMPACTED` | `'compacted'` |
| `Action.REMOVED` | `'removed'` |
| `Action.TRUNCATED` | `'truncated'` |

#### `Action.icon`

Property of type `str`.

Return emoji icon representing this action.

#### `Action.label`

Property of type `str`.

Return label text representing this action.

## Clients and decisions

### `tokenpak.sdk.TokenPakClient`

Also available as `tokenpak.TokenPakClient`.

Synchronously inspect the local proxy and request projections.

```text
TokenPakClient(
    base_url: Optional[str] = None,
    *,
    auth_token: Optional[str] = None,
    session_id: str = '',
    agent_id: str = '',
    timeout_s: float = 30.0,
    http_client: Optional[httpx.Client] = None,
)
```

#### `TokenPakClient.close`

```text
close() -> None
```

Close the HTTP client if TokenPak created it.

#### `TokenPakClient.health`

```text
health() -> dict[str, Any]
```

Check whether the proxy is responding.

#### `TokenPakClient.status`

```text
status() -> dict[str, Any]
```

Read the current proxy status.

#### `TokenPakClient.stats`

```text
stats() -> dict[str, Any]
```

Fetch live proxy counters.

#### `TokenPakClient.savings`

```text
savings(*, since: Optional[str] = None) -> dict[str, Any]
```

Read savings over the requested interval.

#### `TokenPakClient.tpk_directive`

```text
tpk_directive(**options: Unpack[_DirectiveOptions]) -> str
```

Build a directive from the options of the function `tpk_directive()`. It asks the proxy for its version and writes `[TPK: ...]` if the proxy reads that, else the earlier form.

#### `TokenPakClient.count_tokens`

```text
count_tokens(
    model: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    system: Any = None,
) -> dict[str, Any]
```

Count input at the proxy without requesting a completion.

#### `TokenPakClient.forecast`

```text
forecast(
    model: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    system: Any = None,
    max_tokens: Optional[int] = None,
    session_id: Optional[str] = None,
) -> dict[str, Any]
```

Project input and output usage, cost and timing for a request.

#### `TokenPakClient.reroute`

```text
reroute(
    model: str,
    messages: Sequence[Mapping[str, Any]] = (),
    *,
    system: Any = None,
    session_id: Optional[str] = None,
    cache_state: Optional[str] = None,
    drift: Optional[float] = None,
    horizon_turns: Optional[int] = None,
    history_tokens: Optional[int] = None,
    system_tokens: Optional[int] = None,
    include_handoff: bool = True,
) -> dict[str, Any]
```

Evaluate session options. Disable `include_handoff` to skip handoff generation.

#### `TokenPakClient.session_economics`

```text
session_economics(*, session_id: Optional[str] = None) -> dict[str, Any]
```

Read the recorded cost, burn rate and guard state for a session.

#### `TokenPakClient.cache_audit`

```text
cache_audit(
    *,
    hours: Optional[int] = 24,
    model: str = '',
    session_id: str = '',
) -> dict[str, Any]
```

Inspect the selected cache history. Use `hours=None` for all recorded hours.

#### `TokenPakClient.list_handoffs`

```text
list_handoffs(*, limit: int = 20, session_id: str = '') -> dict[str, Any]
```

List saved handoff files, optionally filtering by session.

#### `TokenPakClient.handoffs`

```text
handoffs(*, limit: int = 20, session_id: str = '') -> dict[str, Any]
```

Alias for `list_handoffs()`.

### `tokenpak.sdk.AsyncTokenPakClient`

Also available as `tokenpak.AsyncTokenPakClient`.

Await the same proxy operations inside an async context manager.

```text
AsyncTokenPakClient(
    base_url: Optional[str] = None,
    *,
    auth_token: Optional[str] = None,
    session_id: str = '',
    agent_id: str = '',
    timeout_s: float = 30.0,
    http_client: Optional[httpx.AsyncClient] = None,
)
```

#### `AsyncTokenPakClient.aclose`

```text
await aclose() -> None
```

Close the async HTTP client if TokenPak created it.

#### `AsyncTokenPakClient.health`

```text
await health() -> dict[str, Any]
```

Check whether the proxy is responding.

#### `AsyncTokenPakClient.status`

```text
await status() -> dict[str, Any]
```

Read the current proxy status.

#### `AsyncTokenPakClient.stats`

```text
await stats() -> dict[str, Any]
```

Fetch live proxy counters.

#### `AsyncTokenPakClient.savings`

```text
await savings(*, since: Optional[str] = None) -> dict[str, Any]
```

Read savings over the requested interval.

#### `AsyncTokenPakClient.tpk_directive`

```text
await tpk_directive(**options: Unpack[_DirectiveOptions]) -> str
```

Build a directive from the options of the function `tpk_directive()`. It asks the proxy for its version and writes `[TPK: ...]` if the proxy reads that, else the earlier form.

#### `AsyncTokenPakClient.forecast`

```text
await forecast(
    model: str,
    messages: Sequence[Mapping[str, Any]],
    *,
    system: Any = None,
    max_tokens: Optional[int] = None,
    session_id: Optional[str] = None,
) -> dict[str, Any]
```

Project input and output usage, cost and timing for a request.

#### `AsyncTokenPakClient.reroute`

```text
await reroute(
    model: str,
    messages: Sequence[Mapping[str, Any]] = (),
    *,
    system: Any = None,
    session_id: Optional[str] = None,
    cache_state: Optional[str] = None,
    drift: Optional[float] = None,
    horizon_turns: Optional[int] = None,
    history_tokens: Optional[int] = None,
    system_tokens: Optional[int] = None,
    include_handoff: bool = True,
) -> dict[str, Any]
```

Evaluate session options. Disable `include_handoff` to skip handoff generation.

#### `AsyncTokenPakClient.session_economics`

```text
await session_economics(*, session_id: Optional[str] = None) -> dict[str, Any]
```

Read the recorded cost, burn rate and guard state for a session.

#### `AsyncTokenPakClient.cache_audit`

```text
await cache_audit(
    *,
    hours: Optional[int] = 24,
    model: str = '',
    session_id: str = '',
) -> dict[str, Any]
```

Inspect the selected cache history. Use `hours=None` for all recorded hours.

#### `AsyncTokenPakClient.list_handoffs`

```text
await list_handoffs(*, limit: int = 20, session_id: str = '') -> dict[str, Any]
```

List saved handoff files, optionally filtering by session.

#### `AsyncTokenPakClient.handoffs`

```text
await handoffs(*, limit: int = 20, session_id: str = '') -> dict[str, Any]
```

Alias for `list_handoffs()`.

### `tokenpak.sdk.DEFAULT_PROXY_URL`

The fallback loopback address when no proxy URL or port is supplied.

```text
DEFAULT_PROXY_URL = 'http://127.0.0.1:8766'
```

### `tokenpak.sdk.parse_control_plane_error`

Translate the HTTP 402 or 503 body of a refusal by TokenPak. Returns `None` for other responses.

```text
parse_control_plane_error(
    status_code: int,
    body: Any,
) -> Optional[TokenPakAdapterError]
```

### `tokenpak.sdk.parse_reroute_headers`

Read a recommendation from response headers. Returns `None` when the action is absent.

```text
parse_reroute_headers(headers: Mapping[str, Any]) -> Optional[RerouteHeaderSummary]
```

### `tokenpak.sdk.RerouteHeaderSummary`

Session routing advice and any measurements supplied by the proxy.

```text
RerouteHeaderSummary(
    action: str = '',
    mode: str = '',
    cache_state: str = '',
    drift_label: str = '',
    savings_usd: Optional[float] = None,
    savings_pct: Optional[float] = None,
    break_even_turns: Optional[int] = None,
    handoff_pak_path: Optional[str] = None,
    bypassed: bool = False,
    request_id: Optional[str] = None,
)
```

#### `RerouteHeaderSummary.should_reroute`

Property of type `bool`.

### `tokenpak.sdk.SpendGuardBlockedError`

Also available as `tokenpak.SpendGuardBlockedError`.

Raised when TokenPakGuard pauses or hard-blocks a request (HTTP 402).

```text
SpendGuardBlockedError(
    message: str,
    *,
    error_type: str = 'tokenpak_spend_guard_blocked',
    reason: str = '',
    threshold_hit: Optional[str] = None,
    projected_input_tokens: Optional[int] = None,
    projected_output_tokens: Optional[int] = None,
    projected_cost_usd: Optional[float] = None,
    pending_id: Optional[str] = None,
    approval_prompt: Optional[str] = None,
    retryable: bool = True,
    raw: Any = None,
)
```

#### `SpendGuardBlockedError.is_hard_stop`

Property of type `bool`.

### `tokenpak.sdk.SessionRerouteError`

Also available as `tokenpak.SessionRerouteError`.

Raised when Session Reroute (`enforce` mode) recommends cold-starting (HTTP 402).

```text
SessionRerouteError(
    message: str,
    *,
    action: str = 'reroute',
    cache_state: str = 'unknown',
    continue_horizon_usd: float = 0.0,
    cold_start_horizon_usd: float = 0.0,
    savings_usd: float = 0.0,
    savings_pct: float = 0.0,
    break_even_turns: Optional[int] = None,
    tokens_shed: int = 0,
    topic_drift: Optional[dict[str, Any]] = None,
    reasons: Sequence[str] = (),
    handoff_pak_path: Optional[str] = None,
    seed_prompt: Optional[str] = None,
    bypass_directive: str = '[TPK: reroute=skip]',
    raw: Any = None,
    retryable: bool = True,
)
```

### `tokenpak.sdk.tpk_directive`

Also available as `tokenpak.tip_directive`, `tokenpak.tpk_directive`, `tokenpak.sdk.tip_directive`.

Build a leading TokenPak directive. With a cost ceiling and a token ceiling, only the cost ceiling is sent. It is the same function under each name, and writes the earlier form of the prefix, which each proxy version reads. The clients have a `tpk_directive()` that asks the proxy.

```text
tpk_directive(
    *,
    allow: Optional[str] = None,
    max_cost: Optional[float] = None,
    max_cost_usd: Optional[float] = None,
    max_tokens: Optional[int] = None,
    reroute: Optional[str] = None,
    bypass: Optional[bool] = None,
    estimate: bool = False,
    cancel: bool = False,
    reason: Optional[str] = None,
) -> str
```

### `tokenpak.sdk.prepend_tpk_directive`

Also available as `tokenpak.sdk.prepend_tip_directive`.

Return a shallow copy of `messages` with `directive` in front of the latest user turn.

```text
prepend_tpk_directive(
    messages: Sequence[Mapping[str, Any]],
    directive: str,
) -> list[dict[str, Any]]
```

### `tokenpak.evaluate_reroute`

Compute continue-vs-cold-start economics, topic drift, and reroute recommendation.

```text
evaluate_reroute(
    body: Mapping[str, Any],
    *,
    db_path: Optional[Union[str, Path]] = None,
    session_id: str = '',
    config: Optional[RerouteConfig] = None,
    cache_state_override: Optional[CacheWarmth] = None,
    cache_lifetime_override: Optional[str] = None,
    history_tokens_override: Optional[int] = None,
    system_tokens_override: Optional[int] = None,
    current_turn_tokens_override: Optional[int] = None,
    drift_override: Optional[float] = None,
    horizon_turns_override: Optional[int] = None,
    now_epoch: Optional[float] = None,
    include_handoff: bool = True,
    live_request: bool = False,
    request_text: Optional[str] = None,
    reply_start: int = 0,
) -> RerouteDecision
```

### `tokenpak.RerouteDecision`

The result of evaluating whether to continue a session or start a new one.

```text
RerouteDecision(
    action: RerouteAction,
    model: str,
    session_id: str,
    cache_state: CacheWarmth,
    caching_active: bool,
    seconds_since_last_turn: Optional[float],
    system_tokens: int,
    history_tokens: int,
    current_turn_tokens: int,
    total_input_tokens: int,
    effective_handoff_tokens: int,
    tokens_shed: int,
    output_tokens_p50: int,
    horizon_turns: int,
    continue_cost_usd: float,
    cold_start_cost_usd: float,
    turn1_continue_usd: float,
    turn1_cold_start_usd: float,
    turn1_savings_usd: float,
    savings_usd: float,
    savings_pct: float,
    break_even_turns: Optional[int],
    context_utilization_pct: Optional[float],
    topic_drift: TopicDriftResult,
    reasons: tuple[str, ...] = (),
    turn_curve: tuple[TurnCostPoint, ...] = (),
    handoff_pak_path: Optional[str] = None,
    seed_prompt: Optional[str] = None,
    tip_handoff_pak: Optional[dict[str, Any]] = None,
    bypassed: bool = False,
)
```

#### `RerouteDecision.to_dict`

```text
to_dict() -> dict[str, Any]
```

#### `RerouteDecision.response_headers`

```text
response_headers() -> dict[str, str]
```

Compact advisory HTTP headers safe for every proxy response.

## Provider adapters

### `tokenpak.sdk.wrap_anthropic`

Also available as `tokenpak.wrap_anthropic`.

Configure an existing Anthropic client in place for the TokenPak proxy.

```text
wrap_anthropic(
    client: Any,
    *,
    base_url: Optional[str] = None,
    session_id: str = '',
    agent_id: str = '',
    auth_token: Optional[str] = None,
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]] = None,
) -> Any
```

### `tokenpak.sdk.wrap_openai`

Also available as `tokenpak.wrap_openai`.

Configure an existing OpenAI client in place for the TokenPak proxy.

```text
wrap_openai(
    client: Any,
    *,
    base_url: Optional[str] = None,
    session_id: str = '',
    agent_id: str = '',
    auth_token: Optional[str] = None,
    on_reroute: Optional[Callable[[RerouteHeaderSummary], None]] = None,
) -> Any
```

### `tokenpak.sdk.TokenPakAdapter`

Base class for provider adapters. Instantiate a concrete adapter for your provider.

```text
TokenPakAdapter(
    base_url: str,
    api_key: str = '',
    timeout_s: float | None = None,
    *,
    session_id: str = '',
    agent_id: str = '',
)
```

#### `TokenPakAdapter.prepare_request`

```text
prepare_request(request: dict[str, Any]) -> dict[str, Any]
```

Validate and normalise an SDK request dict into proxy format.

#### `TokenPakAdapter.send`

```text
send(prepared_request: dict[str, Any]) -> dict[str, Any]
```

POST *prepared_request* to the TokenPak proxy and return the response.

#### `TokenPakAdapter.parse_response`

```text
parse_response(response: dict[str, Any]) -> dict[str, Any]
```

Convert a raw proxy response into the provider's native SDK format.

#### `TokenPakAdapter.extract_tokens`

```text
extract_tokens(response: dict[str, Any]) -> dict[str, Any]
```

Extract token usage counts from a response.

#### `TokenPakAdapter.call`

```text
call(request: dict[str, Any]) -> dict[str, Any]
```

Prepare, send and parse a request through this adapter.

### `tokenpak.sdk.AnthropicAdapter`

Prepare and send Messages requests to a proxy using a provider key.

```text
AnthropicAdapter(
    base_url: str,
    api_key: str = '',
    timeout_s: float | None = None,
    *,
    session_id: str = '',
    agent_id: str = '',
)
```

#### `AnthropicAdapter.prepare_request`

```text
prepare_request(request: dict[str, Any]) -> dict[str, Any]
```

Validate and normalise an Anthropic request.

#### `AnthropicAdapter.send`

```text
send(prepared_request: dict[str, Any]) -> dict[str, Any]
```

POST to `{base_url}/v1/messages` through the proxy.

#### `AnthropicAdapter.parse_response`

```text
parse_response(response: dict[str, Any]) -> dict[str, Any]
```

Validate proxy response and surface provider errors.

#### `AnthropicAdapter.extract_tokens`

```text
extract_tokens(response: dict[str, Any]) -> dict[str, Any]
```

Extract Anthropic usage block.

#### `AnthropicAdapter.call`

```text
call(request: dict[str, Any]) -> dict[str, Any]
```

Prepare, send and parse a request through this adapter.

### `tokenpak.sdk.OpenAIAdapter`

Prepare and send Chat Completions and Responses requests to a proxy using a provider key.

```text
OpenAIAdapter(
    base_url: str,
    api_key: str = '',
    timeout_s: float | None = None,
    *,
    session_id: str = '',
    agent_id: str = '',
)
```

#### `OpenAIAdapter.prepare_request`

```text
prepare_request(request: dict[str, Any]) -> dict[str, Any]
```

Validate and normalise an OpenAI request.

#### `OpenAIAdapter.send`

```text
send(prepared_request: dict[str, Any]) -> dict[str, Any]
```

POST to `{base_url}/v1/chat/completions` through the proxy.

#### `OpenAIAdapter.prepare_responses_request`

```text
prepare_responses_request(request: dict[str, Any]) -> dict[str, Any]
```

Validate and normalise an OpenAI Responses API (`/v1/responses`) payload.

#### `OpenAIAdapter.send_responses`

```text
send_responses(prepared_request: dict[str, Any]) -> dict[str, Any]
```

POST to `{base_url}/v1/responses` through the proxy.

#### `OpenAIAdapter.call_responses`

```text
call_responses(request: dict[str, Any]) -> dict[str, Any]
```

Full pipeline for OpenAI's Responses API (`/v1/responses`).

#### `OpenAIAdapter.parse_response`

```text
parse_response(response: dict[str, Any]) -> dict[str, Any]
```

Validate proxy response and surface provider errors.

#### `OpenAIAdapter.extract_tokens`

```text
extract_tokens(response: dict[str, Any]) -> dict[str, Any]
```

Extract OpenAI Chat Completions or Responses API usage block.

#### `OpenAIAdapter.call`

```text
call(request: dict[str, Any]) -> dict[str, Any]
```

Prepare, send and parse a request through this adapter.

### `tokenpak.sdk.LangChainAdapter`

TokenPak adapter for LangChain-style requests.

```text
LangChainAdapter(base_url: str, api_key: str, timeout_s: float | None = None)
```

#### `LangChainAdapter.prepare_request`

```text
prepare_request(request: dict[str, Any]) -> dict[str, Any]
```

Normalise LangChain roles and delegate to provider adapter.

#### `LangChainAdapter.send`

```text
send(prepared_request: dict[str, Any]) -> dict[str, Any]
```

Delegate send to the matching provider adapter.

#### `LangChainAdapter.parse_response`

```text
parse_response(response: dict[str, Any]) -> dict[str, Any]
```

Delegate response parsing to the matching provider adapter.

#### `LangChainAdapter.extract_tokens`

```text
extract_tokens(response: dict[str, Any]) -> dict[str, Any]
```

Delegate token extraction to the matching provider adapter.

#### `LangChainAdapter.call`

```text
call(request: dict[str, Any]) -> dict[str, Any]
```

Prepare, send and parse a request through this adapter.

### `tokenpak.sdk.LiteLLMAdapter`

TokenPak adapter for LiteLLM-style requests.

```text
LiteLLMAdapter(base_url: str, api_key: str, timeout_s: float | None = None)
```

#### `LiteLLMAdapter.prepare_request`

```text
prepare_request(request: dict[str, Any]) -> dict[str, Any]
```

Parse LiteLLM model string, strip provider prefix, delegate.

#### `LiteLLMAdapter.send`

```text
send(prepared_request: dict[str, Any]) -> dict[str, Any]
```

Delegate send based on the resolved provider.

#### `LiteLLMAdapter.parse_response`

```text
parse_response(response: dict[str, Any]) -> dict[str, Any]
```

Delegate response parsing based on response shape.

#### `LiteLLMAdapter.extract_tokens`

```text
extract_tokens(response: dict[str, Any]) -> dict[str, Any]
```

Delegate token extraction based on response shape.

#### `LiteLLMAdapter.call`

```text
call(request: dict[str, Any]) -> dict[str, Any]
```

Prepare, send and parse a request through this adapter.

### `tokenpak.sdk.TokenPakAdapterError`

Base exception for all TokenPak adapter errors.

```text
TokenPakAdapterError(message: str, status_code: int | None = None, raw: Any = None)
```

### `tokenpak.sdk.TokenPakConfigError`

Raised when required configuration (base_url, api_key) is missing/invalid.

```text
TokenPakConfigError(message: str, status_code: int | None = None, raw: Any = None)
```

### `tokenpak.sdk.TokenPakAuthError`

Raised on 401/403 responses from the proxy.

```text
TokenPakAuthError(message: str, status_code: int | None = None, raw: Any = None)
```

### `tokenpak.sdk.TokenPakTimeoutError`

Raised when the proxy does not respond within `timeout_s` seconds.

```text
TokenPakTimeoutError(message: str, status_code: int | None = None, raw: Any = None)
```

## Handoffs and portable context

### `tokenpak.TokenPak`

A container of named handoff blocks. For prompt budgets use `ContextPack`.

```text
TokenPak(blocks: Optional[List[HandoffBlock]] = None)
```

#### `TokenPak.add`

```text
add(block: HandoffBlock) -> TokenPak
```

Append a block to the pack. Returns self for chaining.

#### `TokenPak.remove`

```text
remove(block_id: str) -> bool
```

Remove a block by id. Returns True if found and removed.

#### `TokenPak.get`

```text
get(block_id: str) -> Optional[HandoffBlock]
```

Return the first block with the given id, or None.

#### `TokenPak.blocks_by_type`

```text
blocks_by_type(block_type: str) -> List[HandoffBlock]
```

Return all blocks with the given type.

#### `TokenPak.blocks`

Property of type `List[HandoffBlock]`.

#### `TokenPak.to_dict`

```text
to_dict() -> JsonObject
```

#### `TokenPak.from_dict`

```text
from_dict(d: Mapping[str, JsonValue]) -> TokenPak
```

#### `TokenPak.to_prompt`

```text
to_prompt() -> str
```

Render all blocks as a structured prompt string.

### `tokenpak.HandoffBlock`

A single content block inside a TokenPak.

```text
HandoffBlock(type: str, id: str, content: str, metadata: JsonObject = <factory>)
```

#### `HandoffBlock.to_dict`

```text
to_dict() -> JsonObject
```

#### `HandoffBlock.from_dict`

```text
from_dict(d: Mapping[str, JsonValue]) -> HandoffBlock
```

### `tokenpak.HandoffWire`

Also available as `tokenpak.Handoff`.

A serializable handoff with a sender, a recipient and a `TokenPak` of context.

```text
HandoffWire(
    pack: TokenPak,
    from_agent: str,
    to_agent: str,
    summary: str = '',
    metadata: Optional[Mapping[str, JsonValue]] = None,
    handoff_id: Optional[str] = None,
)
```

#### `HandoffWire.to_wire`

```text
to_wire() -> str
```

Serialise to a JSON string (the "wire" format).

#### `HandoffWire.from_wire`

```text
from_wire(wire: str) -> HandoffWire
```

Deserialise from JSON wire string.

#### `HandoffWire.to_dict`

```text
to_dict() -> JsonObject
```

Return the wire payload as a JSON-compatible mapping.

### `tokenpak.HandoffManager`

Manage context handoffs between agents.

```text
HandoffManager(
    handoff_dir: Optional[Path] = None,
    allowed_agents: Optional[Iterable[str]] = None,
)
```

#### `HandoffManager.create_handoff`

```text
create_handoff(
    from_agent: str,
    to_agent: str,
    context_refs: Optional[List[ContextRef]] = None,
    what_was_done: str = '',
    whats_next: str = '',
    relevant_files: Optional[List[str]] = None,
    ttl_hours: float = 24,
    metadata: Optional[Mapping[str, JsonValue]] = None,
) -> Handoff
```

Create a new handoff and persist it to disk.

#### `HandoffManager.receive_handoff`

```text
receive_handoff(handoff_id: str) -> Handoff
```

Validate context refs and mark handoff as received.

#### `HandoffManager.apply_handoff`

```text
apply_handoff(handoff_id: str) -> Handoff
```

Mark handoff as applied and return loaded context.

#### `HandoffManager.expire_stale`

```text
expire_stale(failed: Optional[List[Path]] = None) -> int
```

Expire all handoffs that have passed their TTL. Returns count expired.

#### `HandoffManager.list_handoffs`

```text
list_handoffs(
    to_agent: Optional[str] = None,
    from_agent: Optional[str] = None,
    status: Optional[HandoffStatus] = None,
) -> List[Handoff]
```

List handoffs, optionally filtered by agent or status.

#### `HandoffManager.get_handoff`

```text
get_handoff(handoff_id: str) -> Optional[Handoff]
```

Get a single handoff by ID.

### `tokenpak.HandoffStatus`

State of a handoff as it moves between participants.

| Member | Value |
| --- | --- |
| `HandoffStatus.PENDING` | `'pending'` |
| `HandoffStatus.RECEIVED` | `'received'` |
| `HandoffStatus.APPLIED` | `'applied'` |
| `HandoffStatus.EXPIRED` | `'expired'` |
| `HandoffStatus.INVALID` | `'invalid'` |

### `tokenpak.ContextRef`

A single context reference passed in a handoff.

```text
ContextRef(type: str, path: str, description: str = '', valid: Optional[bool] = None)
```

#### `ContextRef.to_dict`

```text
to_dict() -> JsonObject
```

#### `ContextRef.from_dict`

```text
from_dict(d: Mapping[str, JsonValue]) -> ContextRef
```

### `tokenpak.Pak`

A portable knowledge bundle with scope, provenance and retention information.

```text
Pak(
    pak_id: str,
    pak_type: PakSubtype,
    title: str,
    summary: str,
    scope: PakScope,
    source: PakSource,
    status: PakStatus,
    authority: PakAuthority,
    confidence: PakConfidence,
    retention: PakRetentionPolicy,
    privacy: PakPrivacy = <factory>,
    anchors: tuple[PakAnchor, ...] = (),
    relationships: PakRelationships = <factory>,
)
```

#### `Pak.to_dict`

```text
to_dict() -> dict[str, Any]
```

Render to a JSON-serializable dict matching the wire schema.

#### `Pak.from_dict`

```text
from_dict(data: Mapping[str, Any]) -> Pak
```

Parse a Pak from its wire form. Unknown enum values raise `ValueError`.

### `tokenpak.PakSubtype`

Canonical Pak subtype taxonomy.

| Member | Value |
| --- | --- |
| `PakSubtype.VAULT` | `'vault'` |
| `PakSubtype.INTERACTION` | `'interaction'` |
| `PakSubtype.DECISION` | `'decision'` |
| `PakSubtype.RECALL` | `'recall'` |
| `PakSubtype.HANDOFF` | `'handoff'` |

#### `PakSubtype.parse`

```text
parse(value: str) -> PakSubtype
```

Parse a subtype string, resolving deprecated aliases with a warning.

## Storage and budgeting

### `tokenpak.Block`

An indexed content record. Use `PackBlock` for prompt compilation.

```text
Block(
    path: str,
    content_hash: str,
    version: int,
    file_type: str,
    raw_tokens: int,
    compressed_tokens: int,
    compressed_content: str,
    quality_score: float = 1.0,
    importance: float = 5.0,
    processed_at: float = <factory>,
    slice_id: str = '',
    provenance: Optional[object] = None,
)
```

### `tokenpak.BlockRegistry`

SQLite-backed registry with connection pooling and batch transactions.

```text
BlockRegistry(db_path: Optional[str] = None, *, read_only: bool = False)
```

#### `BlockRegistry.batch_transaction`

```text
batch_transaction() -> Generator[sqlite3.Connection, NoneType, NoneType]
```

Context manager for batched writes.

#### `BlockRegistry.has_changed`

```text
has_changed(path: str, content: str) -> bool
```

Check if file content has changed since last processing.

#### `BlockRegistry.add_block`

```text
add_block(block: Block) -> Block
```

Add or update a block (auto-commit per call).

#### `BlockRegistry.add_block_batch`

```text
add_block_batch(block: Block, conn: sqlite3.Connection) -> Block
```

Add or update a block within a batch transaction (no auto-commit).

#### `BlockRegistry.get_block`

```text
get_block(path: str) -> Optional[Block]
```

Retrieve a block by path.

#### `BlockRegistry.list_blocks`

```text
list_blocks(file_type: Optional[str] = None) -> List[Block]
```

List all blocks, optionally filtered by type.

#### `BlockRegistry.search`

```text
search(query: str, top_k: int = 10) -> List[Block]
```

Find indexed content that matches the search terms.

#### `BlockRegistry.get_stats`

```text
get_stats() -> Dict[str, Any]
```

Get registry statistics.

#### `BlockRegistry.clear`

```text
clear() -> None
```

Clear all blocks.

#### `BlockRegistry.close`

```text
close() -> None
```

Close the connection pool.

### `tokenpak.CacheManager`

Unified interface over `VolatileCache` and `StableCache`.

```text
CacheManager(
    volatile_cache: Optional[VolatileCache] = None,
    stable_cache: Optional[StableCache] = None,
    volatile_threshold: float = 300.0,
)
```

#### `CacheManager.get`

```text
get(key: str, layer: Layer = 'auto', default: Any = None) -> Any
```

Retrieve *key* from the cache.

#### `CacheManager.set`

```text
set(key: str, value: Any, ttl: Optional[float] = None, layer: Layer = 'auto') -> None
```

Store *value* under *key*.

#### `CacheManager.delete`

```text
delete(key: str) -> bool
```

Remove *key* from both layers.

#### `CacheManager.clear`

```text
clear(layer: Layer = 'all') -> None
```

Clear one or both layers.

#### `CacheManager.volatile`

Property of type `VolatileCache`.

Direct access to the underlying `VolatileCache`.

#### `CacheManager.stable`

Property of type `StableCache`.

Direct access to the underlying `StableCache`.

### `tokenpak.TelemetryCollector`

Watches the tokenpak telemetry DB and emits events to subscribers.

```text
TelemetryCollector(config: CollectorConfig)
```

#### `TelemetryCollector.start`

```text
start(blocking: bool = True) -> None
```

Start the file watcher background thread.

#### `TelemetryCollector.stop`

```text
stop() -> None
```

Stop the file watcher and clean up resources.

#### `TelemetryCollector.backfill`

```text
backfill(paths: Optional[list[Path]] = None) -> None
```

Emit stored events from before the watcher was started.

### `tokenpak.CompletionTracker`

Track per-request LLM cost with SQLite persistence.

```text
CompletionTracker(db_path: str | Path | None = ':memory:')
```

#### `CompletionTracker.record_request`

```text
record_request(
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    http_status: int = 200,
    session_id: str = '',
    timestamp: Optional[str] = None,
) -> float
```

Record a completed request and return the estimated cost_usd.

#### `CompletionTracker.get_summary`

```text
get_summary(period: str = 'day') -> dict[str, Any]
```

Return summary dict for the given period.

#### `CompletionTracker.get_by_model`

```text
get_by_model(period: str = 'day') -> list[dict[str, Any]]
```

Return per-model breakdown for the given period.

#### `CompletionTracker.close`

```text
close() -> None
```

### `tokenpak.Budgeter`

Token budget allocator and trim controller.

```text
Budgeter(config_path: Optional[str] = None)
```

#### `Budgeter.allocate`

```text
allocate(components: Dict[str, Any]) -> Dict[str, Any]
```

Allocate token budget across components, trimming as needed.

#### `Budgeter.budget_report`

```text
budget_report(components: Dict[str, Any]) -> Dict[str, Any]
```

Return token usage per bucket.

### `tokenpak.BudgetBlock`

Block metadata for budget allocation.

```text
BudgetBlock(
    ref: str,
    relevance_score: float = 0.5,
    recency_score: float = 0.5,
    quality_score: float = 1.0,
    type_weight: float = 0.5,
    slice_id: Optional[str] = None,
    utility_weight: float = 1.0,
)
```

#### `BudgetBlock.importance`

Property of type `float`.

Composite importance score (0-10), modulated by utility weight.

## Engines and entry point

### `tokenpak.CompressionEngine`

Base interface for compaction. Use `get_engine()` to choose an implementation.

```text
CompressionEngine()
```

#### `CompressionEngine.compact`

```text
compact(text: str, hints: Optional[CompactionHints] = None) -> str
```

Compact text according to hints.

#### `CompressionEngine.estimate_tokens`

```text
estimate_tokens(text: str) -> int
```

Estimate token count for text.

### `tokenpak.HeuristicEngine`

Fast heuristic compaction using rule-based text processing.

```text
HeuristicEngine()
```

#### `HeuristicEngine.compact`

```text
compact(text: str, hints: Optional[CompactionHints] = None) -> str
```

Compact using heuristic rules.

#### `HeuristicEngine.estimate_tokens`

```text
estimate_tokens(text: str) -> int
```

Estimate token count for text.

### `tokenpak.get_engine`

Get a compaction engine by name.

```text
get_engine(name: str = 'heuristic') -> CompactionEngine
```

### `tokenpak.main`

Run the command-line interface using the current process arguments.

```text
main() -> None
```

## Public submodules

These names export modules. Their integrations may need extra dependencies.

- `tokenpak.connectors`
- `tokenpak.proxy`
- `tokenpak.sdk.anthropic`
- `tokenpak.sdk.autogen`
- `tokenpak.sdk.base`
- `tokenpak.sdk.claude_cli`
- `tokenpak.sdk.client`
- `tokenpak.sdk.crewai`
- `tokenpak.sdk.generic`
- `tokenpak.sdk.langchain`
- `tokenpak.sdk.langchain_adapter`
- `tokenpak.sdk.litellm`
- `tokenpak.sdk.llamaindex`
- `tokenpak.sdk.local`
- `tokenpak.sdk.openai`
- `tokenpak.sdk.openclaw`
- `tokenpak.sdk.registry`
- `tokenpak.sdk.wrappers`
- `tokenpak.watchdog`
