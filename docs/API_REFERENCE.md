# Python SDK reference

Start with [SDK workflows](guides/sdk-workflows.md) for a runnable debugging example
or [Recipe SDK](guides/recipe-sdk.md) for local transformations.

| Task | Common imports |
| --- | --- |
| Build and measure a prompt | ``from tokenpak import ContextPack, PackBlock, count_tokens, pack_prompt`` |
| Preview a recipe | ``from tokenpak.compression.recipe_sdk import RecipeSDK`` |
| Select a bundled rule | ``from tokenpak.compression.recipes import get_oss_engine`` |
| Contact the proxy | ``from tokenpak.sdk import TokenPakClient, AsyncTokenPakClient`` |
| Connect a native client | ``from tokenpak.sdk import wrap_openai, wrap_anthropic`` |
| Handle an HTTP 402 pause | ``from tokenpak.sdk import SpendGuardBlockedError, SessionRerouteError`` |
| Exchange agent context | ``from tokenpak import HandoffManager, HandoffWire`` |

This page lists the modules where SDK functions and classes are defined.
Class sections show declared methods and annotated data fields. Inherited
methods appear on their base classes. Examples and optional framework
packages have their own guides. Regenerate with
`python scripts/generate_api_reference.py`.

## Clients and integrations

### `tokenpak.sdk.anthropic`

#### `AnthropicAdapter(TokenPakAdapter)`

TokenPak adapter for the Anthropic Messages API.

```python
provider_name: str = 'anthropic'
PROXY_PATH: str = '/v1/messages'
ANTHROPIC_VERSION: str = '2023-06-01'
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.autogen.assistant`

#### `TokenPakAssistant`

```python
def __init__(self, agent: Any, budget: int=6000) -> None: ...
def compress_history(self, messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]: ...
def initiate_chat(self, recipient: Any, message: str, **kwargs: Any) -> Any: ...
def generate_reply(self, messages: Optional[List[Dict[str, Any]]]=None, sender: Optional[Any]=None, **kwargs: Any) -> Any: ...
@property
def budget_status(self) -> Dict[str, int]: ...
```

### `tokenpak.sdk.autogen.context`

#### `TokenPakCompressionReport`

Report of compression metrics for an AutoGen conversation.

```python
agent_name: str
original_tokens: int
compressed_tokens: int
compression_ratio: float
messages_compressed: int
tools_compressed: int
system_prompt_length: int
def to_dict(self) -> Dict[str, Any]: ...
```

#### `AgentContextConfig`

Configuration for per-agent context compression.

```python
max_tokens: int = 4096
preserve_recent_messages: int = 5
compress_system_prompt: bool = True
compress_tools: bool = True
compress_history: bool = True
```

#### `TokenPakConversationHook`

Budget AgentChat model history or a custom agent's get_context() dictionary.

```python
def __init__(self) -> None: ...
def compress_agent(self, agent: Any, config: Optional[AgentContextConfig]=None) -> None: ...
def restore_agent(self, agent: Any) -> None: ...
def get_report(self, agent_name: str) -> Optional[TokenPakCompressionReport]: ...
```

#### `TokenPakAssistant`

Lightweight AutoGen-compatible assistant with TokenPak budget management.

```python
def __init__(self, name: str, budget: int=4000, manager=None): ...
def receive_message(self, content: str, sender_name: str='user') -> None: ...
def get_messages(self, compress: bool=False) -> List[Dict[str, Any]]: ...
def prepare_handoff(self, to_agent: str='', target: str='', what_was_done: str='', whats_next: str='', extra_blocks: Optional[List[Any]]=None, **kwargs) -> str: ...
def apply_handoff_wire(self, wire: str) -> List[Dict[str, Any]]: ...
```

### `tokenpak.sdk.autogen.groupchat`

#### `TokenPakGroupChat`

```python
def __init__(self, groupchat: Any, manager: Any, budget: int=4000) -> None: ...
def get_compressed_history(self) -> List[Dict[str, Any]]: ...
def run(self, initiator: Any, message: str, **kwargs: Any) -> Any: ...
@property
def message_count(self) -> int: ...
@property
def budget_status(self) -> Dict[str, Any]: ...
```

### `tokenpak.sdk.autogen.message`

#### `TokenPakMessage`

```python
def __init__(self, role: str, content: str, budget: Optional[int]=None, avg_tokens_per_char: float=0.25) -> None: ...
@property
def content(self) -> str: ...
@property
def token_count(self) -> int: ...
def to_dict(self) -> Dict[str, str]: ...
```

```python
def compress_messages(messages: List[Dict[str, Any]], budget: int=4000, avg_tokens_per_char: float=0.25) -> List[Dict[str, Any]]: ...
```

Keep system policy, the latest turn and complete tool exchanges.

### `tokenpak.sdk.base`

#### `TokenPakAdapterError(Exception)`

Base exception for all TokenPak adapter errors.

```python
def __init__(self, message: str, status_code: int | None=None, raw: Any=None) -> None: ...
```

#### `TokenPakTimeoutError(TokenPakAdapterError)`

Raised when the proxy does not respond within `timeout_s` seconds.

#### `TokenPakConfigError(TokenPakAdapterError)`

Raised when required configuration (base_url, api_key) is missing/invalid.

#### `TokenPakAuthError(TokenPakAdapterError)`

Raised on 401/403 responses from the proxy.

#### `TokenPakAdapter(ABC)`

Abstract base class for all TokenPak SDK/framework adapters.

```python
provider_name: str = 'unknown'
DEFAULT_TIMEOUT_S: float = 120.0
def __init__(self, base_url: str, api_key: str='', timeout_s: float | None=None, *, session_id: str='', agent_id: str='') -> None: ...
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
def call(self, request: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.claude_cli`

#### `ClaudeCLIAdapter(GenericAdapter)`

Forward CLI messages with a distinct provider name for attribution.

### `tokenpak.sdk.client`

#### `SpendGuardBlockedError(TokenPakAdapterError)`

Raised when TIP Spend Guard pauses or hard-blocks a request (HTTP 402).

```python
def __init__(self, message: str, *, error_type: str='tokenpak_spend_guard_blocked', reason: str='', threshold_hit: Optional[str]=None, projected_input_tokens: Optional[int]=None, projected_output_tokens: Optional[int]=None, projected_cost_usd: Optional[float]=None, pending_id: Optional[str]=None, approval_prompt: Optional[str]=None, retryable: bool=True, raw: Any=None) -> None: ...
@property
def is_hard_stop(self) -> bool: ...
```

#### `SessionRerouteError(TokenPakAdapterError)`

Raised when TIP Session Reroute (`enforce` mode) recommends cold-starting (HTTP 402).

```python
def __init__(self, message: str, *, action: str='reroute', cache_state: str='unknown', continue_horizon_usd: float=0.0, cold_start_horizon_usd: float=0.0, savings_usd: float=0.0, savings_pct: float=0.0, break_even_turns: Optional[int]=None, tokens_shed: int=0, topic_drift: Optional[dict[str, Any]]=None, reasons: Sequence[str]=(), handoff_pak_path: Optional[str]=None, seed_prompt: Optional[str]=None, bypass_directive: str='[TIP: reroute=skip]', raw: Any=None) -> None: ...
```

```python
def parse_control_plane_error(status_code: int, body: Any) -> Optional[TokenPakAdapterError]: ...
```

Translate a TokenPak HTTP 402 JSON error payload into a typed exception.

#### `RerouteHeaderSummary`

Structured view of `X-TokenPak-Reroute*` response headers.

```python
action: str = ''
mode: str = ''
cache_state: str = ''
drift_label: str = ''
savings_usd: Optional[float] = None
savings_pct: Optional[float] = None
break_even_turns: Optional[int] = None
handoff_pak_path: Optional[str] = None
bypassed: bool = False
request_id: Optional[str] = None
@property
def should_reroute(self) -> bool: ...
```

```python
def parse_reroute_headers(headers: Mapping[str, Any]) -> Optional[RerouteHeaderSummary]: ...
```

Parse `X-TokenPak-Reroute*` headers from an HTTP response mapping.

```python
def tip_directive(*, allow: Optional[str]=None, max_cost: Optional[float]=None, max_cost_usd: Optional[float]=None, max_tokens: Optional[int]=None, reroute: Optional[str]=None, bypass: Optional[bool]=None, estimate: bool=False, cancel: bool=False, reason: Optional[str]=None) -> str: ...
```

Build a canonical `[TIP: ...]` leading directive prefix.

```python
def prepend_tip_directive(messages: Sequence[Mapping[str, Any]], directive: str) -> list[dict[str, Any]]: ...
```

Return a shallow copy of `messages` with `directive` prepended to the latest user turn.

#### `TokenPakClient`

Synchronous client for TokenPak's local TIP control plane (`127.0.0.1:8766`).

```python
def __init__(self, base_url: Optional[str]=None, *, auth_token: Optional[str]=None, session_id: str='', agent_id: str='', timeout_s: float=30.0, http_client: Optional[httpx.Client]=None) -> None: ...
def close(self) -> None: ...
def health(self, *, deep: bool=False) -> dict[str, Any]: ...
def status(self) -> dict[str, Any]: ...
def stats(self) -> dict[str, Any]: ...
def savings(self, *, since: Optional[str]=None) -> dict[str, Any]: ...
def count_tokens(self, model: str, messages: Sequence[Mapping[str, Any]], *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, session_id: Optional[str]=None) -> dict[str, Any]: ...
def forecast(self, model: str, messages: Sequence[Mapping[str, Any]], *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, max_tokens: Optional[int]=None, session_id: Optional[str]=None) -> dict[str, Any]: ...
def reroute(self, model: str, messages: Sequence[Mapping[str, Any]]=(), *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, session_id: Optional[str]=None, cache_state: Optional[str]=None, drift: Optional[float]=None, horizon_turns: Optional[int]=None, history_tokens: Optional[int]=None, system_tokens: Optional[int]=None, max_tokens: Optional[int]=None, include_handoff: bool=True) -> dict[str, Any]: ...
def session_economics(self, *, session_id: Optional[str]=None) -> dict[str, Any]: ...
def cache_audit(self, *, hours: Optional[int]=24, model: str='', session_id: str='') -> dict[str, Any]: ...
def list_handoffs(self, *, limit: int=20, session_id: str='') -> dict[str, Any]: ...
```

#### `AsyncTokenPakClient`

Asynchronous client for TokenPak's local TIP control plane (`127.0.0.1:8766`).

```python
def __init__(self, base_url: Optional[str]=None, *, auth_token: Optional[str]=None, session_id: str='', agent_id: str='', timeout_s: float=30.0, http_client: Optional[httpx.AsyncClient]=None) -> None: ...
async def aclose(self) -> None: ...
async def health(self, *, deep: bool=False) -> dict[str, Any]: ...
async def status(self) -> dict[str, Any]: ...
async def stats(self) -> dict[str, Any]: ...
async def savings(self, *, since: Optional[str]=None) -> dict[str, Any]: ...
async def count_tokens(self, model: str, messages: Sequence[Mapping[str, Any]], *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, session_id: Optional[str]=None) -> dict[str, Any]: ...
async def forecast(self, model: str, messages: Sequence[Mapping[str, Any]], *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, max_tokens: Optional[int]=None, session_id: Optional[str]=None) -> dict[str, Any]: ...
async def reroute(self, model: str, messages: Sequence[Mapping[str, Any]]=(), *, system: Any=None, tools: Sequence[Mapping[str, Any]] | None=None, session_id: Optional[str]=None, cache_state: Optional[str]=None, drift: Optional[float]=None, horizon_turns: Optional[int]=None, history_tokens: Optional[int]=None, system_tokens: Optional[int]=None, max_tokens: Optional[int]=None, include_handoff: bool=True) -> dict[str, Any]: ...
async def session_economics(self, *, session_id: Optional[str]=None) -> dict[str, Any]: ...
async def cache_audit(self, *, hours: Optional[int]=24, model: str='', session_id: str='') -> dict[str, Any]: ...
async def list_handoffs(self, *, limit: int=20, session_id: str='') -> dict[str, Any]: ...
```

### `tokenpak.sdk.crewai.context`

#### `TokenPakContext`

```python
def __init__(self, total_budget=8000, avg_tokens_per_char=0.25): ...
def register_agent(self, agent_name, budget): ...
def add_context(self, agent_name, content): ...
def get_context(self, agent_name): ...
def get_usage(self, agent_name): ...
```

### `tokenpak.sdk.crewai.crew`

#### `TokenPakCrew`

```python
def __init__(self, crew, total_budget=8000): ...
def kickoff(self, inputs=None, **variables): ...
@property
def budget_status(self): ...
```

### `tokenpak.sdk.crewai.handoff`

#### `TokenPakHandoff`

Budget the values of a state dictionary, preserving structured metadata.

```python
def __init__(self, budget=2000, avg_tokens_per_char=0.25, *, keep_recent=10, manager=None): ...
def compress(self, state: dict[str, Any]) -> dict[str, Any]: ...
def package(self, agent_output, metadata=None): ...
def prepare_handoff(self, state: dict[str, Any], from_agent: str, to_agent: str, what_was_done: str='', whats_next: str='', extra_blocks: list[HandoffBlock] | None=None) -> str: ...
def receive_handoff_wire(self, wire: str) -> dict[str, Any]: ...
def prepare_handoff_dict(self, state: dict[str, Any]) -> dict[str, Any]: ...
def receive_handoff(self, state: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.generic`

#### `GenericAdapter(TokenPakAdapter)`

Generic fallback adapter for unknown environments.

```python
PROXY_PATH: str = '/v1/messages'
def __init__(self, base_url: str='', api_key: str='', timeout_s: float | None=None, *, session_id: str='', agent_id: str='') -> None: ...
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.integrations.claude_code.mcp_server`

```python
def main(argv: Optional[List[str]]=None) -> None: ...
```

### `tokenpak.sdk.integrations.litellm.formatter`

```python
def blocks_to_messages(blocks: List[Any], budget: int=8000, compaction: str='balanced', existing_messages: Optional[List[Dict]]=None, *, strict: bool=False) -> List[Dict[str, str]]: ...
```

Convert a list of `Block` objects into LiteLLM `messages`.

```python
def compile_pack(pack: Any, budget: int=8000, compaction: str='balanced', existing_messages: Optional[List[Dict]]=None, *, strict: bool=False) -> List[Dict[str, str]]: ...
```

Compile a TokenPak (BlockRegistry, list of Blocks, or dict) → messages.

### `tokenpak.sdk.integrations.litellm.middleware`

#### `TokenPakMiddleware`

Compile TokenPak packs before sending LiteLLM requests.

```python
def __init__(self, compaction: str='balanced', budget: int=8000, telemetry: bool=True, *, strict: bool=False) -> None: ...
def pre_call_hook(self, user_api_key_dict: Any, cache: Any, data: Dict[str, Any], call_type: str) -> Dict[str, Any]: ...
def post_call_success_hook(self, data: Dict[str, Any], user_api_key_dict: Any, response: Any) -> Any: ...
def wrap_kwargs(self, **kwargs: Any) -> Dict[str, Any]: ...
```

### `tokenpak.sdk.integrations.litellm.parser`

```python
def parse_tokenpak_request(kwargs: Dict[str, Any]) -> Tuple[Optional[Any], Dict[str, Any]]: ...
```

Extract a TokenPak from a LiteLLM completion kwargs dict.

```python
def extract_budget_from_kwargs(kwargs: Dict[str, Any]) -> int: ...
```

Read an exact budget from tokenpak_budget, max_tokens, or 8000.

```python
def extract_compaction_from_kwargs(kwargs: Dict[str, Any]) -> str: ...
```

Extract compaction strategy from LiteLLM kwargs.

### `tokenpak.sdk.integrations.litellm.proxy`

#### `ProxyHandler`

Request handler for the `/tokenpak` proxy endpoint.

```python
def __init__(self, default_model: str='gpt-4', budget: int=8000, compaction: str='balanced', *, strict: bool=False, **litellm_kwargs: Any) -> None: ...
async def handle(self, request: Any) -> Any: ...
```

### `tokenpak.sdk.langchain.context`

#### `TokenPakContextManager`

```python
def __init__(self, total_budget: int=8000, avg_tokens_per_char: float=0.25) -> None: ...
def allocate(self, source: str, tokens: int) -> int: ...
@property
def allocated(self) -> int: ...
@property
def remaining(self) -> int: ...
def estimate_tokens(self, text: str) -> int: ...
def fits(self, source: str, text: str) -> bool: ...
def trim_to_budget(self, source: str, text: str) -> str: ...
def status(self) -> dict[str, int | dict[str, int]]: ...
```

### `tokenpak.sdk.langchain.converters`

#### `Block`

```python
content: str
metadata: Dict[str, Any] = field(default_factory=dict)
priority: float = 1.0
source: Optional[str] = None
token_count: Optional[int] = None
def to_dict(self) -> Dict[str, Any]: ...
```

```python
def doc_to_block(doc: Any) -> Block: ...
```

```python
def block_to_doc(block: Block) -> Any: ...
```

```python
def docs_to_blocks(docs: List[Any]) -> List[Block]: ...
```

```python
def blocks_to_docs(blocks: List[Block]) -> List[Any]: ...
```

### `tokenpak.sdk.langchain.langgraph.state`

#### `TokenPakState`

```python
def __init__(self, budget: int=8000) -> None: ...
def add_context(self, key: str, content: str) -> bool: ...
def add_message(self, role: str, content: str) -> None: ...
@property
def used_tokens(self) -> int: ...
@property
def remaining_tokens(self) -> int: ...
def get_context(self, key: str) -> list[str]: ...
def to_dict(self) -> dict[str, Any]: ...
@classmethod
def from_dict(cls, data: dict[str, Any]) -> TokenPakState: ...
```

### `tokenpak.sdk.langchain.memory`

#### `TokenPakMemory`

```python
def __init__(self, budget: int=2000, compression_ratio: float=0.5, avg_tokens_per_char: float=0.25) -> None: ...
def add_message(self, role: str, content: str) -> None: ...
def get_history(self) -> list[dict[str, str]]: ...
def clear(self) -> None: ...
@property
def token_usage(self) -> dict[str, int]: ...
```

### `tokenpak.sdk.langchain.retrievers`

#### `TokenPakRetriever`

Select documents in stable score order within a content-only estimate.

```python
def __init__(self, retriever: Any, budget: int=4000, avg_tokens_per_char: float=0.25, *, keep_headers: bool=True, keep_code: bool=True, min_score: float | None=None) -> None: ...
def get_compression_stats(self) -> dict[str, int]: ...
def get_relevant_documents(self, query: str, **kwargs: Any) -> list[Any]: ...
async def aget_relevant_documents(self, query: str, **kwargs: Any) -> list[Any]: ...
def invoke(self, input: str, config: Any=None, **kwargs: Any) -> list[Any]: ...
async def ainvoke(self, input: str, config: Any=None, **kwargs: Any) -> list[Any]: ...
```

### `tokenpak.sdk.langchain_adapter`

#### `LangChainAdapter(TokenPakAdapter)`

TokenPak adapter for LangChain-style requests.

```python
provider_name: str = 'langchain'
def __init__(self, base_url: str, api_key: str, timeout_s: float | None=None, *, session_id: str='', agent_id: str='') -> None: ...
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.litellm`

#### `LiteLLMAdapter(TokenPakAdapter)`

TokenPak adapter for LiteLLM-style requests.

```python
provider_name: str = 'litellm'
def __init__(self, base_url: str, api_key: str, timeout_s: float | None=None, *, session_id: str='', agent_id: str='') -> None: ...
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.llamaindex.converters`

#### `LlamaBlock`

Portable Block representation compatible with TokenPak protocol.

```python
id: str
content: str
block_type: str = 'evidence'
quality: float = 1.0
tokens: int = 0
metadata: Dict[str, Any] = field(default_factory=dict)
provenance: Dict[str, Any] = field(default_factory=dict)
compressed: bool = False
def to_llamaindex_node(self) -> Dict[str, Any]: ...
def to_tokenpak_dict(self) -> Dict[str, Any]: ...
```

```python
def llamaindex_node_to_block(node: Any, block_type: str='evidence', block_id: Optional[str]=None) -> LlamaBlock: ...
```

Convert a LlamaIndex node to a LlamaBlock.

```python
def block_to_llamaindex_node(block: LlamaBlock, **extra_metadata) -> Dict[str, Any]: ...
```

Convert a LlamaBlock back to LlamaIndex node dict format.

```python
def llamaindex_nodes_to_blocks(nodes: List[Any], block_type: str='evidence') -> List[LlamaBlock]: ...
```

Batch convert LlamaIndex nodes to LlamaBlocks.

```python
def blocks_to_llamaindex_nodes(blocks: List[LlamaBlock]) -> List[Dict[str, Any]]: ...
```

Batch convert LlamaBlocks to LlamaIndex node dicts.

### `tokenpak.sdk.llamaindex.fusion`

#### `MultiIndexFusion`

Use retrieval where available, with explicit reporting for partial failures.

```python
def __init__(self, indexes: dict[str, Any], budget: int=6000, strategy: str='rank', weights: dict[str, float] | None=None, top_k_per_index: int=5, keep_headers: bool=True, keep_code: bool=True) -> None: ...
def query(self, query_str: str, **kwargs: Any) -> dict[str, Any]: ...
async def aquery(self, query_str: str, **kwargs: Any) -> dict[str, Any]: ...
def query_as_tokenpak(self, query_str: str, **kwargs: Any) -> dict[str, Any]: ...
async def aquery_as_tokenpak(self, query_str: str, **kwargs: Any) -> dict[str, Any]: ...
```

### `tokenpak.sdk.llamaindex.index`

#### `TokenPakIndex`

LlamaIndex Index wrapper with TokenPak compression.

```python
def __init__(self, index: Any, budget: int=2000, keep_headers: bool=True, keep_code: bool=True): ...
@classmethod
def from_documents(cls, documents: List[Any], budget: int=2000, index_class: Optional[Any]=None, **index_kwargs) -> 'TokenPakIndex': ...
def as_query_engine(self, **kwargs) -> 'TokenPakQueryEngine': ...
def as_retriever(self, **kwargs) -> Any: ...
def compress_nodes(self, nodes: List[Any]) -> List[Dict[str, Any]]: ...
```

### `tokenpak.sdk.llamaindex.query_engine`

#### `TokenPakQueryEngine`

Compress retrieved evidence before synthesis when the backend exposes both stages.

```python
def __init__(self, query_engine: Any, budget: int=4000, llm: Any=None, keep_headers: bool=True, keep_code: bool=True) -> None: ...
def query(self, query_str: str, **kwargs: Any) -> Any: ...
async def aquery(self, query_str: str, **kwargs: Any) -> Any: ...
def query_as_tokenpak(self, query_str: str, extra_nodes: list[Any] | None=None, **kwargs: Any) -> dict[str, Any]: ...
async def aquery_as_tokenpak(self, query_str: str, extra_nodes: list[Any] | None=None, **kwargs: Any) -> dict[str, Any]: ...
@property
def compression_stats(self) -> dict[str, Any]: ...
```

### `tokenpak.sdk.llamaindex.synthesizer`

#### `TokenPakSynthesizer`

Fit evidence to a character estimate including rendered source labels.

```python
def __init__(self, budget: int=4000, llm: Any=None, keep_headers: bool=True, keep_code: bool=True, system_prompt_reserve: int | None=None) -> None: ...
def synthesize(self, query: Any, nodes: list[Any], additional_source_nodes: list[Any] | None=None) -> Any: ...
async def asynthesize(self, query: Any, nodes: list[Any], additional_source_nodes: list[Any] | None=None) -> Any: ...
@property
def last_stats(self) -> dict[str, Any]: ...
```

### `tokenpak.sdk.local.auto_budget`

```python
def get_context_length(model: str, fallback: int=4096) -> int: ...
```

Return the known context length for a model name.

```python
def auto_budget(model: str, output_fraction: float=DEFAULT_OUTPUT_FRACTION, context_length: Optional[int]=None, minimum: int=512) -> int: ...
```

Compute a safe TokenPak input budget for a given model.

```python
def budget_info(model: str, output_fraction: float=DEFAULT_OUTPUT_FRACTION) -> dict: ...
```

Return a dict with full budget breakdown for a model.

### `tokenpak.sdk.local.lmstudio`

#### `TokenPakLMStudio(TokenPakOpenAICompat)`

TokenPak integration for LM Studio.

```python
def __init__(self, host: str='localhost', port: int=1234, output_fraction: float=0.25, context_length: Optional[int]=None, **client_kwargs: Any): ...
@property
def server_url(self) -> str: ...
def list_models(self) -> List[str]: ...
```

### `tokenpak.sdk.local.ollama`

#### `TokenPakOllama`

Ollama client wrapper with automatic TokenPak context compression.

```python
def __init__(self, host: str='http://localhost:11434', output_fraction: float=0.25, auto_detect_context: bool=True, **client_kwargs: Any): ...
def chat(self, model: str, tokenpak: Optional[TokenPak]=None, messages: Optional[List[Dict[str, Any]]]=None, stream: bool=False, **kwargs: Any) -> Union[Dict[str, Any], Iterator[Dict[str, Any]]]: ...
def generate(self, model: str, tokenpak: Optional[TokenPak]=None, prompt: str='', stream: bool=False, **kwargs: Any) -> Union[Dict[str, Any], Iterator[Dict[str, Any]]]: ...
def budget_for(self, model: str) -> int: ...
def budget_info(self, model: str) -> Dict[str, Any]: ...
```

### `tokenpak.sdk.local.openai_compat`

#### `TokenPakOpenAICompat`

TokenPak wrapper for any OpenAI-compatible local LLM server.

```python
def __init__(self, base_url: str='http://localhost:1234/v1', api_key: str='lm-studio', output_fraction: float=0.25, context_length: Optional[int]=None, **client_kwargs: Any): ...
def complete(self, model: str, tokenpak: Optional[TokenPak]=None, messages: Optional[List[Dict[str, Any]]]=None, user_message: Optional[str]=None, stream: bool=False, **kwargs: Any) -> Any: ...
def budget_for(self, model: str) -> int: ...
```

### `tokenpak.sdk.local.utils`

#### `Block`

Minimal TokenPak Block shim.

```python
type: str = 'evidence'
content: str = ''
quality: float = 1.0
id: Optional[str] = None
metadata: Dict[str, Any] = field(default_factory=dict)
provenance: Dict[str, Any] = field(default_factory=dict)
tokens: int = 0
def to_dict(self) -> Dict[str, Any]: ...
```

#### `TokenPak`

Minimal TokenPak shim that compiles to OpenAI-style messages.

```python
def __init__(self, budget: Optional[int]=None, instructions: str=''): ...
@property
def budget(self) -> Optional[int]: ...
@budget.setter
def budget(self, value: Optional[int]) -> None: ...
def add(self, block: Block) -> 'TokenPak': ...
def to_messages(self) -> List[Dict[str, str]]: ...
def compile(self) -> 'TokenPak': ...
@property
def total_tokens(self) -> int: ...
```

```python
def blocks_from_texts(texts: Sequence[str], block_type: str='evidence', quality: float=1.0, metadata_list: Optional[Sequence[Dict[str, Any]]]=None) -> List[Block]: ...
```

Convert a list of text strings to TokenPak Blocks.

```python
def pack_from_blocks(blocks: Sequence[Block], instructions: str='', budget: Optional[int]=None) -> 'TokenPak': ...
```

Build a TokenPak from a list of blocks.

### `tokenpak.sdk.openai`

#### `OpenAIAdapter(TokenPakAdapter)`

TokenPak adapter for the OpenAI Chat Completions API.

```python
provider_name: str = 'openai'
PROXY_PATH: str = '/v1/chat/completions'
RESPONSES_PROXY_PATH: str = '/v1/responses'
def prepare_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def prepare_responses_request(self, request: dict[str, Any]) -> dict[str, Any]: ...
def send_responses(self, prepared_request: dict[str, Any]) -> dict[str, Any]: ...
def call_responses(self, request: dict[str, Any]) -> dict[str, Any]: ...
def parse_response(self, response: dict[str, Any]) -> dict[str, Any]: ...
def extract_tokens(self, response: dict[str, Any]) -> dict[str, Any]: ...
```

### `tokenpak.sdk.registry`

```python
def detect_platform() -> str: ...
```

Detect the current Claude Code consumption platform.

```python
def get_adapter(platform: Optional[str]=None) -> 'TokenPakAdapter': ...
```

Return the appropriate adapter for the detected platform.

```python
def setup_platform(platform: Optional[str]=None, **kwargs: Any) -> dict[str, Any]: ...
```

Run platform-specific setup/configuration.

### `tokenpak.sdk.wrappers`

```python
def wrap_anthropic(client: Any, *, base_url: Optional[str]=None, session_id: str='', agent_id: str='', auth_token: Optional[str]=None, on_reroute: Optional[Callable[[RerouteHeaderSummary], None]]=None) -> Any: ...
```

Wrap an `anthropic.Anthropic` or `anthropic.AsyncAnthropic` client for TokenPak TIP.

```python
def wrap_openai(client: Any, *, base_url: Optional[str]=None, session_id: str='', agent_id: str='', auth_token: Optional[str]=None, on_reroute: Optional[Callable[[RerouteHeaderSummary], None]]=None) -> Any: ...
```

Wrap an `openai.OpenAI` or `openai.AsyncOpenAI` client for TokenPak TIP.

## Prompts, data and workflow support

### `tokenpak.compression.pack`

#### `PackBlock`

A single content block to be evaluated during compile().

```python
id: str
type: str
content: str
priority: str = 'medium'
quality: Optional[float] = None
max_tokens: Optional[int] = None
```

#### `CompiledResult`

Return value of ContextPack.compile().

```python
text: str
report: CompileReport
def to_prompt(self) -> str: ...
def to_messages(self) -> List[Dict[str, Any]]: ...
def to_messages_with_system(self, system: Optional[str]=None) -> List[Dict[str, Any]]: ...
def to_anthropic(self, user: Optional[str]=None) -> Tuple[str, List[Dict[str, Any]]]: ...
def to_json(self) -> Dict[str, Any]: ...
```

```python
def pack_prompt(system: Optional[str]=None, docs: Optional[str]=None, history: Optional[str]=None, budget: int=8000, *, strict: bool=False) -> str: ...
```

Level 2 convenience helper — pack a prompt in one call.

#### `ContextPack`

Budget-aware context compiler with full transparency reports.

```python
def __init__(self, budget: int=8000, quality_threshold: float=0.5, separator: str='\n\n---\n\n') -> None: ...
def add(self, block: PackBlock) -> 'ContextPack': ...
def clear(self) -> 'ContextPack': ...
def compile(self, *, strict: bool=False) -> CompiledResult: ...
```

### `tokenpak.compression.report`

#### `Action(Enum)`

```python
@property
def icon(self) -> str: ...
@property
def label(self) -> str: ...
```

#### `Decision`

Record of what happened to a single block during compile.

```python
block_id: str
block_type: str
action: Action
reason: str
priority: str = 'medium'
tokens_before: int = 0
tokens_after: int = 0
quality: Optional[float] = None
method: Optional[str] = None
@property
def tokens_saved(self) -> int: ...
def to_dict(self) -> Dict[str, Any]: ...
```

#### `CompileReport`

Full report of a single compile() call.

```python
input_blocks: int
output_blocks: int
input_tokens: int
output_tokens: int
budget: int
compile_time_ms: float
decisions: List[Decision] = field(default_factory=list)
final_order: List[str] = field(default_factory=list)
@property
def tokens_saved(self) -> int: ...
@property
def savings_percent(self) -> float: ...
@property
def budget_used_percent(self) -> float: ...
def to_text(self) -> str: ...
def to_json(self) -> Dict[str, Any]: ...
def to_markdown(self) -> str: ...
```

### `tokenpak.core.tokens`

#### `CacheStats(Protocol)`

Public fields exposed by `functools.lru_cache` statistics.

```python
@property
def hits(self) -> int: ...
@property
def misses(self) -> int: ...
@property
def maxsize(self) -> int | None: ...
@property
def currsize(self) -> int: ...
```

```python
def tokenizer_name() -> Optional[str]: ...
```

Name of the live tokenizer, or `None` when the chars/4 fallback is active.

```python
def count_tokens(text: str) -> int: ...
```

Memoize counts in a bounded LRU.

```python
def count_tokens_uncached(text: str) -> int: ...
```

Count tokens without caching (for benchmarking).

```python
def truncate_to_tokens(text: str, max_tokens: int) -> Tuple[str, int]: ...
```

Truncate text to approximately max_tokens.

```python
def estimate_tokens(text: str) -> int: ...
```

Fast token estimate — ~4 chars per token for English text.

```python
def clear_cache() -> None: ...
```

Discard both short text keys and long document digests.

```python
def cache_info() -> CacheStats: ...
```

Report lookup counts and capacity for the local token count cache.

### `tokenpak.compression.engines`

```python
def get_engine(name: str='heuristic') -> CompactionEngine: ...
```

Get a compaction engine by name.

### `tokenpak.compression.engines.base`

#### `CompactionHints`

Compaction preferences.

```python
target_tokens: int = 1000
preserve_patterns: Optional[List[str]] = None
preserve_first_n_sentences: int = 1
preserve_last_n_sentences: int = 0
keep_headers: bool = True
keep_code_blocks: bool = True
aggressive: bool = False
def validate(self) -> None: ...
```

#### `CompactionEngine(ABC)`

Base class for compaction engines.

```python
name: str = 'base'
def compact(self, text: str, hints: Optional[CompactionHints]=None) -> str: ...
def estimate_tokens(self, text: str) -> int: ...
```

### `tokenpak.compression.engines.heuristic`

#### `HeuristicEngine(CompactionEngine)`

Compact prose locally while retaining code, identifiers and instructions.

```python
def __init__(self) -> None: ...
def compact(self, text: str, hints: Optional[CompactionHints]=None) -> str: ...
```

### `tokenpak.compression.engines.llmlingua`

#### `LLMLinguaEngine(CompactionEngine)`

ML-powered compaction using Microsoft LLMLingua.

```python
def __init__(self, model_name: str='microsoft/llmlingua-2-xlm-roberta-large-meetingbank'): ...
def compact(self, text: str, hints: Optional[CompactionHints]=None) -> str: ...
def estimate_tokens(self, text: str) -> int: ...
```

### `tokenpak.compression.recipes`

#### `MissingBlockError(KeyError)`

Raised when required blocks are missing from available_blocks.

#### `Recipe`

```python
intent: str
description: str
required_blocks: tuple[str, ...]
optional_blocks: tuple[str, ...]
max_tokens: int
priority_order: tuple[str, ...]
@classmethod
def from_dict(cls, data: dict[str, Any], *, source: str) -> 'Recipe': ...
```

#### `RecipeEngine`

Loads and resolves intent recipes for deterministic context assembly.

```python
def __init__(self) -> None: ...
def load_recipes(self, path: str) -> None: ...
def get_recipe(self, intent: str) -> Recipe | None: ...
def list_recipes(self) -> list[str]: ...
def to_segments(self, recipe: Recipe, available_blocks: Mapping[str, Any]) -> list[dict[str, Any]]: ...
```

```python
def user_recipes_dir() -> Path: ...
```

Return the user recipe overlay directory under the resolved TokenPak home.

#### `CompressionRecipe`

A declarative compression recipe loaded from YAML.

```python
name: str
category: str
description: str
pattern: dict[str, object]
action: dict[str, object]
@classmethod
def from_dict(cls, data: dict[str, Any], *, source: str) -> 'CompressionRecipe': ...
@property
def compression_hint(self) -> float: ...
@property
def operations(self) -> list[dict[str, object]]: ...
@property
def match_mode(self) -> str: ...
def matches(self, filename: str='', content_sample: str='') -> bool: ...
```

#### `CompressionRecipeEngine`

Loads and indexes OSS compression recipes from YAML files.

```python
def __init__(self) -> None: ...
def load_from_dir(self, path: str | Path | None=None, *, override_existing: bool=False) -> None: ...
def load_defaults(self) -> None: ...
def get_recipe(self, name: str) -> CompressionRecipe | None: ...
def list_recipes(self) -> list[str]: ...
def recipes_for_file(self, filename: str, content_sample: str='') -> list[CompressionRecipe]: ...
def by_category(self, category: str) -> list[CompressionRecipe]: ...
def categories(self) -> list[str]: ...
def summary(self) -> dict[str, Any]: ...
```

```python
def get_oss_engine() -> CompressionRecipeEngine: ...
```

Return the module-level CompressionRecipeEngine, loading recipes on first call.

#### `RecipeType(Enum)`

#### `ContentSegment`

Lightweight segment that carries raw text and its classification.

```python
raw_content: str
segment_type: str
raw_tokens: int = dataclasses.field(init=False)
def with_content(self, new_content: str) -> 'ContentSegment': ...
```

#### `CompressionRuleEngine`

Deterministic compression rule engine for ContentSegment objects.

```python
def __init__(self) -> None: ...
def select_recipes(self, segment: ContentSegment) -> List[RecipeType]: ...
def apply_recipes(self, segment: ContentSegment, recipes: List[RecipeType]) -> ContentSegment: ...
```

### `tokenpak.compression.recipe_sdk`

#### `RecipeValidationError(ValueError)`

Raised when a recipe file fails schema validation.

#### `RecipeSDK`

Tooling for developing, testing, and benchmarking custom recipes.

```python
def create(self, name: str, *, output_dir: str | Path='.', category: str='general', description: str='', match_mode: str='extension', ext: str='txt', domain_example: str | None=None) -> Path: ...
def validate(self, recipe_file: str | Path) -> list[str]: ...
def apply_builtin(self, name: str, *, input_text: str, filename_hint: str='', require_match: bool=True) -> dict[str, Any]: ...
def apply(self, recipe: str | Path | CompressionRecipe, *, input_text: str, filename_hint: str='') -> dict[str, Any]: ...
def test(self, recipe_file: str | Path, *, input_text: str | None=None, input_file: str | Path | None=None, filename_hint: str='') -> dict[str, Any]: ...
def benchmark(self, recipe_file: str | Path, *, samples: list[str] | None=None, runs: int=5) -> dict[str, Any]: ...
```

### `tokenpak.compression.wire`

```python
def make_slice_id(content: str, ref: str) -> str: ...
```

Generate a stable short slice_id from content + ref.

```python
def pack(blocks: List[Dict[str, Any]], budget: int, metadata: Dict[str, Any] | None=None, *, preserve_whitespace: bool=False) -> str: ...
```

Produce TOKPAK wire format.

### `tokenpak.core.validator`

#### `ValidationIssue`

A single validation error or warning.

```python
def __init__(self, level: str, field: str, message: str) -> None: ...
def to_dict(self) -> dict[str, str]: ...
```

#### `ValidationResult`

Complete result of a pack validation.

```python
def __init__(self) -> None: ...
def error(self, field: str, message: str) -> None: ...
def warning(self, field: str, message: str) -> None: ...
def info(self, field: str, message: str) -> None: ...
@property
def valid(self) -> bool: ...
@property
def errors(self) -> list[ValidationIssue]: ...
@property
def warnings(self) -> list[ValidationIssue]: ...
def summary(self) -> str: ...
def to_dict(self) -> dict[str, object]: ...
```

#### `TokenPakValidator`

Validates TokenPak packs against the v1.0 protocol spec.

```python
def validate(self, pack: Mapping[str, object], verbose: bool=False, *, strict: bool=False) -> ValidationResult: ...
def validate_file(self, path: str | Path, verbose: bool=False, *, strict: bool=False) -> ValidationResult: ...
```

### `tokenpak.core.registry`

#### `Block`

A processed content block.

```python
path: str
content_hash: str
version: int
file_type: str
raw_tokens: int
compressed_tokens: int
compressed_content: str
quality_score: float = 1.0
importance: float = 5.0
processed_at: float = field(default_factory=time.time)
slice_id: str = ''
provenance: Optional[object] = None
```

#### `BlockRegistry`

SQLite-backed registry with connection pooling and batch transactions.

```python
def __init__(self, db_path: Optional[str]=None): ...
def batch_transaction(self) -> Generator[sqlite3.Connection, None, None]: ...
def has_changed(self, path: str, content: str) -> bool: ...
def add_block(self, block: Block) -> Block: ...
def add_block_batch(self, block: Block, conn: sqlite3.Connection) -> Block: ...
def get_block(self, path: str) -> Optional[Block]: ...
def list_blocks(self, file_type: Optional[str]=None) -> List[Block]: ...
def search(self, query: str, top_k: int=10) -> List[Block]: ...
def get_stats(self) -> Dict[str, Any]: ...
def clear(self) -> None: ...
def close(self) -> None: ...
```

### `tokenpak.cache.cache_manager`

#### `CacheManager`

Unified interface over `VolatileCache` and `StableCache`.

```python
def __init__(self, volatile_cache: Optional[VolatileCache]=None, stable_cache: Optional[StableCache]=None, volatile_threshold: float=_VOLATILE_THRESHOLD) -> None: ...
def get(self, key: str, layer: Layer='auto', default: Any=None) -> Any: ...
def set(self, key: str, value: Any, ttl: Optional[float]=None, layer: Layer='auto') -> None: ...
def delete(self, key: str) -> bool: ...
def clear(self, layer: Layer='all') -> None: ...
@property
def volatile(self) -> VolatileCache: ...
@property
def stable(self) -> StableCache: ...
```

### `tokenpak.cache.stable_cache`

#### `StableCache`

LRU cache with a long (default 24 h) TTL.

```python
def __init__(self, max_size: int=_DEFAULT_MAX_SIZE, ttl: float=_DEFAULT_TTL, name: str='stable') -> None: ...
def is_cached(self, key: Any) -> bool: ...
def retrieve(self, key: Any) -> Optional[Any]: ...
def get(self, key: Any, default: Any=None) -> Any: ...
def set(self, key: Any, value: Any, ttl: Optional[float]=None) -> None: ...
def invalidate(self, key: Any) -> bool: ...
def clear(self) -> None: ...
def size(self) -> int: ...
```

### `tokenpak.cache.volatile_cache`

#### `VolatileCache`

Short-lived TTL cache.

```python
def __init__(self, ttl: float=_DEFAULT_TTL, max_size: int=_DEFAULT_MAX_SIZE, name: str='volatile') -> None: ...
def sweep(self) -> int: ...
def is_cached(self, key: Any) -> bool: ...
def retrieve(self, key: Any) -> Optional[Any]: ...
def get(self, key: Any, default: Any=None) -> Any: ...
def set(self, key: Any, value: Any, ttl: Optional[float]=None) -> None: ...
def invalidate(self, key: Any) -> bool: ...
def clear(self) -> None: ...
def size(self) -> int: ...
```

### `tokenpak.telemetry`

#### `CostTracker(CompletionTracker)`

Deprecated alias for CompletionTracker.

```python
def __init__(self, *args: Any, **kwargs: Any) -> None: ...
```

### `tokenpak.telemetry.collector`

#### `CollectorConfig`

Configuration for the TelemetryCollector file watcher.

```python
watch_paths: list[Path] = field(default_factory=list)
ingest_url: str = 'http://localhost:17888/v1/telemetry/ingest'
batch_size: int = 10
batch_timeout_seconds: float = 5.0
file_patterns: list[str] = field(default_factory=lambda: ['*.jsonl', '*.json'])
backfill_on_start: bool = False
state_file: Optional[Path] = None
```

#### `FileState`

Tracks last-seen mtime and size of a watched file.

```python
path: Path
last_position: int = 0
last_modified: float = 0.0
events_sent: int = 0
```

#### `TelemetryCollector`

Deliver JSONL records and single-object JSON files to the configured ingest service.

```python
def __init__(self, config: CollectorConfig): ...
def start(self, blocking: bool=True) -> None: ...
def stop(self) -> None: ...
def backfill(self, paths: Optional[list[Path]]=None) -> None: ...
```

```python
def create_collector(watch_paths: list[str], ingest_url: str='http://localhost:17888/v1/telemetry/ingest', backfill: bool=False, state_file: Optional[str]=None) -> TelemetryCollector: ...
```

Factory: create a TelemetryCollector from a config dict.

### `tokenpak.telemetry.cost_tracker`

```python
def estimate_cost(model: str, prompt_tokens: int, completion_tokens: int) -> float: ...
```

Return estimated cost in USD for the given model and token counts.

#### `CostTracker`

Track per-request LLM cost with SQLite persistence.

```python
def __init__(self, db_path: str | Path | None=':memory:'): ...
def record_request(self, model: str, prompt_tokens: int, completion_tokens: int, *, http_status: int=200, session_id: str='', timestamp: Optional[str]=None) -> float: ...
def get_summary(self, period: str='day') -> dict[str, Any]: ...
def get_by_model(self, period: str='day') -> list[dict[str, Any]]: ...
def close(self) -> None: ...
```

```python
def get_cost_tracker(db_path: str | Path | None=None) -> CostTracker: ...
```

Share the default tracker, keeping explicitly selected databases separate.

### `tokenpak.telemetry.budgeter`

#### `Budgeter`

Token budget allocator and trim controller.

```python
def __init__(self, config_path: Optional[str]=None) -> None: ...
def allocate(self, components: Dict[str, Any]) -> Dict[str, Any]: ...
def budget_report(self, components: Dict[str, Any]) -> Dict[str, Any]: ...
```

### `tokenpak.telemetry.budget_allocator`

#### `BudgetBlock`

Block metadata for budget allocation.

```python
ref: str
relevance_score: float = 0.5
recency_score: float = 0.5
quality_score: float = 1.0
type_weight: float = 0.5
slice_id: Optional[str] = None
utility_weight: float = 1.0
@property
def importance(self) -> float: ...
```

```python
def quadratic_allocate(blocks: List[BudgetBlock], total_budget: int, floor_ratio: float=0.03, utility_path: Optional[str]=None) -> Dict[str, int]: ...
```

Allocate token budget with quadratic weighting + citation utility.

### `tokenpak.orchestration.handoff`

#### `HandoffStatus(str, Enum)`

#### `ContextRef`

A single context reference passed in a handoff.

```python
type: str
path: str
description: str = ''
valid: Optional[bool] = None
def to_dict(self) -> JsonObject: ...
@classmethod
def from_dict(cls, d: Mapping[str, JsonValue]) -> 'ContextRef': ...
```

#### `Handoff`

A context handoff record.

```python
id: str
from_agent: str
to_agent: str
context_refs: List[ContextRef] = field(default_factory=list)
status: HandoffStatus = HandoffStatus.PENDING
created_at: float = field(default_factory=time.time)
expires_at: float = field(default_factory=lambda: time.time() + DEFAULT_TTL_HOURS * 3600)
received_at: Optional[float] = None
applied_at: Optional[float] = None
summary: str = ''
what_was_done: str = ''
whats_next: str = ''
relevant_files: List[str] = field(default_factory=list)
metadata: JsonObject = field(default_factory=dict)
def to_dict(self) -> JsonObject: ...
@classmethod
def from_dict(cls, d: Mapping[str, JsonValue]) -> 'Handoff': ...
def is_expired(self) -> bool: ...
def ttl_remaining_s(self) -> float: ...
```

#### `HandoffManager`

Manage context handoffs between agents.

```python
def __init__(self, handoff_dir: Optional[Path]=None, allowed_agents: Optional[Iterable[str]]=None): ...
def create_handoff(self, from_agent: str, to_agent: str, context_refs: Optional[List[ContextRef]]=None, what_was_done: str='', whats_next: str='', relevant_files: Optional[List[str]]=None, ttl_hours: float=DEFAULT_TTL_HOURS, metadata: Optional[Mapping[str, JsonValue]]=None) -> Handoff: ...
def receive_handoff(self, handoff_id: str) -> Handoff: ...
def apply_handoff(self, handoff_id: str) -> Handoff: ...
def expire_stale(self) -> int: ...
def list_handoffs(self, to_agent: Optional[str]=None, from_agent: Optional[str]=None, status: Optional[HandoffStatus]=None) -> List[Handoff]: ...
def get_handoff(self, handoff_id: str) -> Optional[Handoff]: ...
```

#### `HandoffBlock`

A single content block inside a TokenPak.

```python
type: str
id: str
content: str
metadata: JsonObject = field(default_factory=dict)
def to_dict(self) -> JsonObject: ...
@classmethod
def from_dict(cls, d: Mapping[str, JsonValue]) -> 'HandoffBlock': ...
```

#### `TokenPak`

A lightweight container of `HandoffBlock` objects.

```python
def __init__(self, blocks: Optional[List[HandoffBlock]]=None): ...
def add(self, block: HandoffBlock) -> 'TokenPak': ...
def remove(self, block_id: str) -> bool: ...
def get(self, block_id: str) -> Optional[HandoffBlock]: ...
def blocks_by_type(self, block_type: str) -> List[HandoffBlock]: ...
@property
def blocks(self) -> List[HandoffBlock]: ...
def to_dict(self) -> JsonObject: ...
@classmethod
def from_dict(cls, d: Mapping[str, JsonValue]) -> 'TokenPak': ...
def to_prompt(self) -> str: ...
```

#### `HandoffWire`

JSON-serialisable wire representation of a `Handoff` + `TokenPak`.

```python
def __init__(self, pack: TokenPak, from_agent: str, to_agent: str, summary: str='', metadata: Optional[Mapping[str, JsonValue]]=None, handoff_id: Optional[str]=None): ...
def to_wire(self) -> str: ...
@classmethod
def from_wire(cls, wire: str) -> 'HandoffWire': ...
def to_dict(self) -> JsonObject: ...
```

### `tokenpak.proxy.reroute`

#### `RerouteConfig`

Configuration for TokenPak automatic Session Reroute.

```python
enabled: bool = True
mode: RerouteMode = 'advise'
horizon_turns: int = 6
min_history_tokens: int = 12000
min_savings_usd: float = 0.02
min_savings_pct: float = 15.0
drift_threshold: float = 0.72
cache_ttl_seconds: int = 300
handoff_compression_ratio: float = 0.08
min_handoff_tokens: int = 400
max_handoff_tokens: int = 2500
pivot_handoff_tokens: int = 250
write_handoff_pak: bool = True
handoff_dir: str = ''
def resolved_handoff_dir(self) -> Path: ...
```

```python
def load_reroute_config(config_path: Optional[Union[str, Path]]=None) -> RerouteConfig: ...
```

Load RerouteConfig from `config.yaml` / `config.json` (`reroute:`) + env overrides.

#### `TopicDriftResult`

Lexical + file/identifier topic-drift assessment between prior history and current turn.

```python
score: float
label: DriftLabel
reason: str
explicit_pivot_cue: bool = False
shared_terms: int = 0
current_terms: int = 0
new_files: tuple[str, ...] = ()
history_files: tuple[str, ...] = ()
def to_dict(self) -> dict[str, Any]: ...
```

#### `TurnCostPoint`

Cumulative continue-vs-cold-start cost at turn `turn`.

```python
turn: int
continue_cum_usd: float
cold_start_cum_usd: float
net_savings_usd: float
```

#### `RerouteDecision`

Complete continue-vs-cold-start decision and break-even forecast.

```python
action: RerouteAction
model: str
session_id: str
cache_state: CacheWarmth
caching_active: bool
seconds_since_last_turn: Optional[float]
system_tokens: int
history_tokens: int
current_turn_tokens: int
total_input_tokens: int
effective_handoff_tokens: int
tokens_shed: int
output_tokens_p50: int
horizon_turns: int
continue_cost_usd: float
cold_start_cost_usd: float
turn1_continue_usd: float
turn1_cold_start_usd: float
turn1_savings_usd: float
savings_usd: float
savings_pct: float
break_even_turns: Optional[int]
context_utilization_pct: Optional[float]
topic_drift: TopicDriftResult
reasons: tuple[str, ...] = ()
turn_curve: tuple[TurnCostPoint, ...] = ()
handoff_pak_path: Optional[str] = None
seed_prompt: Optional[str] = None
tip_handoff_pak: Optional[dict[str, Any]] = None
bypassed: bool = False
pricing_source: str = 'fallback'
rate_bands: tuple[str, ...] = ()
assumed_cache_rates: bool = False
def to_dict(self) -> dict[str, Any]: ...
def response_headers(self) -> dict[str, str]: ...
```

```python
def has_reroute_skip_directive(body: Mapping[str, Any]) -> bool: ...
```

Return True if the latest user message starts with `[TIP: reroute=skip]` / `allow=once`.

```python
def compute_topic_drift(messages: list[Any], *, drift_threshold: float=0.72) -> TopicDriftResult: ...
```

Detect whether the latest user turn pivots away from the session's cached history.

```python
def decompose_request_tokens(body: Mapping[str, Any]) -> tuple[int, int, int, bool]: ...
```

Return `(system_and_tools_tokens, history_tokens, current_turn_tokens, has_cache_markers)`.

```python
def build_reroute_handoff_pak(body: Mapping[str, Any], *, session_id: str, model: str, topic_drift: TopicDriftResult, tokens_shed: int, savings_usd: float, max_summary_chars: int=2400) -> tuple[dict[str, Any], str]: ...
```

Build a local-only TIP-1.x `handoff` Pak and concise seed prompt for cold-starting.

```python
def persist_handoff_pak(pak_dict: dict[str, Any], seed_prompt: str, cfg: RerouteConfig, session_id: str) -> Optional[str]: ...
```

Write a TIP Handoff Pak to `&lt;tokenpak_home&gt;/paks/handoffs/` best-effort.

```python
def evaluate_reroute(body: Mapping[str, Any], *, db_path: Optional[Union[str, Path]]=None, session_id: str='', config: Optional[RerouteConfig]=None, cache_state_override: Optional[CacheWarmth]=None, history_tokens_override: Optional[int]=None, system_tokens_override: Optional[int]=None, current_turn_tokens_override: Optional[int]=None, drift_override: Optional[float]=None, horizon_turns_override: Optional[int]=None, now_epoch: Optional[float]=None, include_handoff: bool=True) -> RerouteDecision: ...
```

Compute continue-vs-cold-start economics, topic drift, and reroute recommendation.

```python
def build_reroute_block_response(decision: RerouteDecision) -> bytes: ...
```

Build structured HTTP 402 JSON response for `reroute.mode == 'enforce'`.

```python
def scan_recent_reroute_opportunities(db_path: Union[str, Path], *, hours: int=24, config: Optional[RerouteConfig]=None) -> dict[str, Any]: ...
```

Read-only retrospective scan of `monitor.db` sessions to quantify reroute savings.

## TIP contracts

### `tokenpak.tip.cache_contract`

#### `CachePolicy`

Per-request cache behavior contract.

```python
enabled: bool = True
semantic_enabled: bool = False
scope: CacheScopeType = 'session'
ttl_seconds: int = 300
similarity_threshold: float = 0.96
bypass_reason: Optional[str] = None
provider_prompt_cache_key: Optional[str] = None
allow_response_reuse: bool = False
allow_context_reuse: bool = True
def is_active(self) -> bool: ...
def with_bypass(self, reason: str) -> 'CachePolicy': ...
```

#### `CacheMissReason`

Canonical vocabulary for semantic cache miss reasons.

```python
ALL: frozenset[str] = frozenset({SEMANTIC_CACHE_DISABLED, ADAPTER_MISSING_CAPABILITY, ROUTE_NOT_CACHEABLE, FIDELITY_LOSSLESS_REQUIRED, STREAMING_NOT_SUPPORTED, NO_SCOPE_KEY, BELOW_SIMILARITY_THRESHOLD, TTL_EXPIRED, TOOL_SCHEMA_DIGEST_MISMATCH, GENERATION_PARAMS_MISMATCH, MODEL_FAMILY_MISMATCH, SAFETY_POLICY_BYPASS})
```

### `tokenpak.tip.compression_contract`

#### `CompressionPolicy`

Per-request compression behavior contract.

```python
enabled: bool = True
recipe_ids: List[str] = field(default_factory=list)
target_ratio: Optional[float] = None
protected_span_types: List[str] = field(default_factory=list)
preserve_exact_blocks: bool = True
bypass_reason: Optional[str] = None
def is_active(self) -> bool: ...
def with_bypass(self, reason: str) -> 'CompressionPolicy': ...
```

#### `ProtectedSpanType`

Canonical vocabulary of content fragment types that must survive compression.

```python
ALL: frozenset[str] = frozenset({FILE_PATH, FUNCTION_SIGNATURE, CLASS_SIGNATURE, COMMAND, EXIT_CODE, STACK_TRACE_FRAME, EXCEPTION_MESSAGE, JSON_SCHEMA, YAML_KEY, CONFIG_VALUE, LINE_NUMBER, DIFF_HUNK_HEADER, DIFF_ADDED_REMOVED_LINES, URL, CREDENTIAL_PLACEHOLDER})
ALWAYS_PROTECTED: frozenset[str] = frozenset({CREDENTIAL_PLACEHOLDER, JSON_SCHEMA})
```

### `tokenpak.tip.context_package`

#### `ContextLevel(IntEnum)`

How much of each referenced Pak is materialized in the package.

```python
def context_level_label(level: ContextLevel) -> str: ...
```

Wire-form (`snake_case` string) for a `ContextLevel`.

```python
def parse_context_level(value: int | str) -> ContextLevel: ...
```

Parse a level from either the integer or string wire form.

#### `CoverageState(str, Enum)`

Reported coverage of a Context Package vs.

#### `CoverageConfidence(str, Enum)`

Confidence tier on the coverage assessment.

#### `CoverageReport`

Per-package coverage scoring.

```python
state: CoverageState
required_paks: int = 0
included_paks: int = 0
hydrated_anchors: int = 0
missing_context: tuple[str, ...] = ()
confidence: CoverageConfidence = CoverageConfidence.MEDIUM
```

#### `ContextScope`

Scoping fields on a package — mirrors `PakScope` but for the package as a whole.

```python
user_scope: str = 'local_user'
project_scope: Optional[str] = None
target_platform: Optional[str] = None
target_task: Optional[str] = None
```

#### `AnchorBlockPosition(str, Enum)`

Where hydrated anchor snippets sit relative to the rest of the package.

#### `OrderingHints`

Optional cache-aware ordering preferences for a Context Package.

```python
stable_first: bool = True
task_delta_after_stable_context: bool = True
output_requirements_near_end: bool = True
cache_sensitive_blocks: tuple[str, ...] = ()
anchor_block_position: AnchorBlockPosition = AnchorBlockPosition.END
def to_wire(self) -> dict[str, Any]: ...
@classmethod
def from_wire(cls, data: Mapping[str, Any]) -> 'OrderingHints': ...
```

#### `PolicyDecision`

Records what the policy gate did (uses the `tip.context.policy` capability).

```python
cross_project_blocked: bool = False
sensitive_blocked: bool = False
hydration_budget_exceeded: bool = False
blocked_pak_ids: tuple[str, ...] = ()
blocked_anchor_ids: tuple[str, ...] = ()
reasons: tuple[str, ...] = ()
```

#### `ContextPackage`

A bundle of context delivered to the current AI session.

```python
package_id: str
scope: ContextScope
recall_query: str
context_level: ContextLevel
included_pak_ids: tuple[str, ...]
hydrated_anchor_ids: tuple[str, ...]
coverage: CoverageReport
policy: PolicyDecision
generated_at: str
memory_horizon: str = 'recent'
privacy_class: str = 'local_only'
ordering_hints: Optional[OrderingHints] = None
def to_dict(self) -> dict[str, Any]: ...
@classmethod
def from_dict(cls, data: Mapping[str, Any]) -> 'ContextPackage': ...
def is_empty(self) -> bool: ...
def has_complete_coverage(self) -> bool: ...
```

### `tokenpak.tip.control_plane_contract`

#### `CacheInvalidationReason(str, Enum)`

Canonical reasons a prompt-cache prefix broke or missed.

#### `SpendGuardBlockPayload`

Formal wire contract for a TIP Spend Guard HTTP 402 response body.

```python
error_type: str = ERR_SPEND_GUARD_BLOCKED
message: str = ''
reason: str = ''
threshold_hit: Optional[str] = None
projected_input_tokens: Optional[int] = None
projected_output_tokens: Optional[int] = None
projected_cost_usd: Optional[float] = None
pending_id: Optional[str] = None
approval_prompt: Optional[str] = None
retryable: bool = True
def to_dict(self) -> dict[str, Any]: ...
@classmethod
def from_dict(cls, payload: Mapping[str, Any]) -> 'SpendGuardBlockPayload': ...
```

#### `SessionReroutePayload`

Formal wire contract for a TIP Session Reroute HTTP 402 response body.

```python
action: str = 'reroute'
message: str = ''
cache_state: str = 'unknown'
continue_horizon_usd: float = 0.0
cold_start_horizon_usd: float = 0.0
savings_usd: float = 0.0
savings_pct: float = 0.0
break_even_turns: Optional[int] = None
tokens_shed: int = 0
reasons: tuple[str, ...] = field(default_factory=tuple)
handoff_pak_path: Optional[str] = None
seed_prompt: Optional[str] = None
bypass_directive: str = '[TIP: reroute=skip]'
topic_drift: dict[str, Any] = field(default_factory=dict)
def to_dict(self) -> dict[str, Any]: ...
@classmethod
def from_dict(cls, payload: Mapping[str, Any]) -> 'SessionReroutePayload': ...
```

#### `RerouteHeaderContract`

Typed view of `X-TokenPak-Reroute*` response headers.

```python
action: str = 'continue'
mode: Optional[str] = None
savings_usd: Optional[float] = None
savings_pct: Optional[float] = None
cache_state: Optional[str] = None
drift: Optional[str] = None
break_even_turns: Optional[int] = None
handoff_pak_path: Optional[str] = None
bypassed: bool = False
def to_headers(self) -> dict[str, str]: ...
def to_dict(self) -> dict[str, Any]: ...
```

### `tokenpak.tip.fidelity_contract`

#### `FidelityPolicy(str, Enum)`

Content preservation requirements for optimization stages.

```python
@property
def allows_response_reuse(self) -> bool: ...
@property
def allows_compression(self) -> bool: ...
@property
def requires_protected_span_check(self) -> bool: ...
```

```python
def default_policy_for_route(route_class: 'OptimizationRouteClass') -> FidelityPolicy: ...
```

Return the default fidelity policy, preserving exact text for unknown routes.

### `tokenpak.tip.optimization_contract`

#### `OptimizationContract`

Per-request optimization specification.

```python
request_id: str
adapter_format: str
model: str
capabilities: Set[str] = field(default_factory=set)
route_class: OptimizationRouteClass = OptimizationRouteClass.UNKNOWN
fidelity_policy: FidelityPolicy = FidelityPolicy.LOSSLESS_REQUIRED
cache_policy: CachePolicy = field(default_factory=CachePolicy)
compression_policy: CompressionPolicy = field(default_factory=CompressionPolicy)
telemetry_policy: TelemetryPolicy = field(default_factory=TelemetryPolicy)
platform: Optional[str] = None
safety_flags: List[str] = field(default_factory=list)
def has_capability(self, capability: str) -> bool: ...
def is_optimization_eligible(self) -> bool: ...
def effective_route_class_str(self) -> str: ...
def effective_fidelity_str(self) -> str: ...
```

### `tokenpak.tip.pak`

#### `PakSubtype(str, Enum)`

Canonical Pak subtype taxonomy.

```python
@classmethod
def parse(cls, value: str) -> 'PakSubtype': ...
```

#### `PakAuthority(str, Enum)`

Source-of-truth weight applied to a Pak in recall ranking.

#### `PakStatus(str, Enum)`

Lifecycle state of a Pak.

#### `PakConfidence(str, Enum)`

Confidence in the Pak's content.

#### `PakRetention(str, Enum)`

TTL bucket for a Pak.

#### `PakSourceType(str, Enum)`

How the Pak was originally produced.

#### `PakPrivacyClass(str, Enum)`

Privacy classification.

#### `PakScope`

User / project / topic scoping (`project_scope`, `topic_scope`).

```python
user: Optional[str] = None
project: Optional[str] = None
topic: Optional[str] = None
```

#### `PakSource`

Provenance of the Pak content.

```python
platform: str
source_type: PakSourceType
created_at: str
source_hash: str
```

#### `PakAnchor`

A content-addressed reference to exact source text.

```python
anchor_id: str
source_hash: str
snippet_available: bool = True
```

#### `PakRelationships`

Directed relationships between Paks (conflict_penalty).

```python
depends_on: tuple[str, ...] = ()
supersedes: tuple[str, ...] = ()
related: tuple[str, ...] = ()
conflicts_with: tuple[str, ...] = ()
```

#### `PakRetentionPolicy`

Retention configuration.

```python
ttl: PakRetention
```

#### `PakPrivacy`

Privacy classification.

```python
class_: PakPrivacyClass = PakPrivacyClass.LOCAL_ONLY
```

#### `Pak`

A Portable AI Knowledge bundle.

```python
pak_id: str
pak_type: PakSubtype
title: str
summary: str
scope: PakScope
source: PakSource
status: PakStatus
authority: PakAuthority
confidence: PakConfidence
retention: PakRetentionPolicy
privacy: PakPrivacy = field(default_factory=PakPrivacy)
anchors: tuple[PakAnchor, ...] = ()
relationships: PakRelationships = field(default_factory=PakRelationships)
def to_dict(self) -> dict[str, Any]: ...
@classmethod
def from_dict(cls, data: Mapping[str, Any]) -> 'Pak': ...
```

```python
def default_retention_for(subtype: PakSubtype) -> PakRetention: ...
```

Return the default retention bucket for a Pak subtype.

```python
def all_subtypes() -> Iterable[PakSubtype]: ...
```

Iterate the canonical Pak subtypes.

```python
def is_legacy_subtype(value: str) -> bool: ...
```

True when `value` is a deprecated subtype alias (silent probe).

### `tokenpak.tip.route_contract`

#### `OptimizationRouteClass(str, Enum)`

Semantic taxonomy of LLM request content types.

```python
@property
def is_code_task(self) -> bool: ...
@property
def allows_response_reuse_by_default(self) -> bool: ...
```

### `tokenpak.tip.telemetry_contract`

#### `TelemetryPolicy`

Per-request telemetry and attribution behavior contract.

```python
enabled: bool = True
hash_prompts: bool = True
attribute_savings: bool = True
emit_trace: bool = False
session_id: str | None = None
def is_active(self) -> bool: ...
```

#### `SavingsSource`

Canonical savings attribution source vocabulary.

```python
ALL: frozenset[str] = frozenset({PROVIDER_PROMPT_CACHE, PLATFORM_CACHE, TOKENPAK_SEMANTIC_CACHE, TOKENPAK_CAPSULES, TOKENPAK_COMPRESSION, TOKENPAK_TOOL_SCHEMA_STABILITY, TOKENPAK_RETRIEVAL_PRUNING, UNATTRIBUTED})
TOKENPAK_MANAGED: frozenset[str] = frozenset({TOKENPAK_SEMANTIC_CACHE, TOKENPAK_CAPSULES, TOKENPAK_COMPRESSION, TOKENPAK_TOOL_SCHEMA_STABILITY, TOKENPAK_RETRIEVAL_PRUNING})
```

### `tokenpak.tip.trace_contract`

#### `StageTrace`

Record of one optimization stage's decision for a request.

```python
name: str
applied: bool
skip_reason: Optional[str] = None
tokens_before: Optional[int] = None
tokens_after: Optional[int] = None
latency_ms: Optional[float] = None
metadata: dict[str, Any] = field(default_factory=dict)
def tokens_saved(self) -> Optional[int]: ...
```

#### `SavingsAttribution`

Per-source token savings record for one request.

```python
source: str
raw_tokens: int = 0
sent_tokens: int = 0
saved_tokens: int = 0
estimated_cost_saved: Optional[float] = None
credited_to_tokenpak: bool = False
cost_available: bool = False
notes: Optional[str] = None
```

#### `CacheTrace`

Cache behavior summary for one request.

```python
lookup_attempted: bool = False
hit: bool = False
scope: Optional[str] = None
miss_reason: Optional[str] = None
similarity_score: Optional[float] = None
cache_key_digest: Optional[str] = None
provider_cache_hit: bool = False
provider_prompt_cache_key: Optional[str] = None
```

#### `CompressionTrace`

Compression behavior summary for one request.

```python
attempted: bool = False
applied: bool = False
recipe_ids: List[str] = field(default_factory=list)
tokens_before: Optional[int] = None
tokens_after: Optional[int] = None
bypass_reason: Optional[str] = None
protected_spans_detected: int = 0
def compression_ratio(self) -> Optional[float]: ...
```

#### `Recommendation`

A single actionable recommendation derived from telemetry.

```python
impact: str
title: str
detail: str
action: Optional[str] = None
related_source: Optional[str] = None
```

#### `OptimizationTrace`

Top-level per-request optimization trace.

```python
request_id: str
model: str
platform: Optional[str] = None
adapter_format: str = 'unknown'
route_class: str = 'unknown'
fidelity_tier: str = 'unknown'
stages: List[StageTrace] = field(default_factory=list)
savings: List[SavingsAttribution] = field(default_factory=list)
cache: CacheTrace = field(default_factory=CacheTrace)
compression: CompressionTrace = field(default_factory=CompressionTrace)
recommendations: List[Recommendation] = field(default_factory=list)
total_raw_tokens: int = 0
total_sent_tokens: int = 0
total_saved_tokens: int = 0
status: str = 'ok'
def tokenpak_saved_tokens(self) -> int: ...
def add_stage(self, stage: StageTrace) -> None: ...
def add_savings(self, attribution: SavingsAttribution) -> None: ...
```
