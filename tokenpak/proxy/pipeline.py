"""Modular request pipeline for the tokenpak proxy.

Orchestrates request-processing stages that were previously inline in
``proxy.py._proxy_to()`` (~lines 7786-8680).  Each stage is a pure
function that accepts a ``ProxyRequest`` and a ``route_policy`` dict and
returns a (possibly modified) ``ProxyRequest``.

Two top-level paths:
- **byte-preserved** (Claude Code): saves original bytes, runs vault
  search, restores bytes, applies byte-level vault splice.  JSON
  re-serialization is forbidden — Anthropic billing routes on the exact
  byte representation.
- **full pipeline** (OpenClaw / SDK): JSON-level processing with
  compaction, cache control, compression, etc.

Usage::

    from tokenpak.proxy.pipeline import process_request
    from tokenpak.proxy.route_policy import get_policy

    policy = get_policy(route)
    result = process_request(request, policy)
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Tuple

from tokenpak.proxy.request import ProxyRequest

# ---------------------------------------------------------------------------
# Pipeline trace — lightweight record of what each stage did
# ---------------------------------------------------------------------------


@dataclass
class StageResult:
    """What a single pipeline stage produced."""

    name: str
    skipped: bool = False
    skip_reason: str = ""
    tokens_delta: int = 0
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class PipelineResult:
    """Outcome of a full ``process_request()`` call."""

    request: ProxyRequest
    stages: List[StageResult] = field(default_factory=list)
    vault_injection_text: str = ""


# ---------------------------------------------------------------------------
# Individual stage functions
# ---------------------------------------------------------------------------


def stage_cache_poison_removal(
    request: ProxyRequest,
    policy: Dict[str, Any],
) -> Tuple[ProxyRequest, StageResult]:
    """Strip dynamic UUIDs, timestamps, heartbeat counters from the body.

    Delegates to ``tokenpak.proxy.cache_poison.strip_cache_poisons``.
    """
    result = StageResult(name="cache_poison_removal")

    if policy.get("cache_poison_removal") != "enabled":
        result.skipped = True
        result.skip_reason = "disabled_by_policy"
        return request, result

    if not request.body:
        result.skipped = True
        result.skip_reason = "empty_body"
        return request, result

    from tokenpak.proxy.cache_poison import strip_cache_poisons

    original = request.body
    scrubbed = strip_cache_poisons(original)
    request.body = scrubbed
    result.details["changed"] = scrubbed != original
    return request, result


def stage_vault_injection(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    adapter: Any = None,
    inject_fn: Callable[..., Tuple[bytes, int, List[str], str]] | None = None,
) -> Tuple[ProxyRequest, StageResult]:
    """Inject vault context into the request body.

    For ``byte_splice`` mode (Claude Code), this stage only *computes*
    the injection text — the actual byte splicing happens later in
    ``stage_byte_restore``.  For ``json_inject`` mode (OpenClaw/SDK),
    the injection is applied directly via ``inject_vault_context()``.

    Args:
        inject_fn: Override for the retrieval+injection callable, matching
            ``vault_bridge._inject_vault_context_with_text``'s signature
            ``(body_bytes, adapter=None, *, request=None) -> (body,
            injected_tokens, injected_sources, injection_text)``. Defaults
            to the real implementation. This is the injection seam for
            tests that need a double here — pass it explicitly rather than
            monkeypatching the ``vault_bridge`` module attribute.

    Returns:
        (request, result) — result.details["injection_text"] is set
        when vault content was found (used by byte_restore stage).
    """
    result = StageResult(name="vault_injection")
    injection_mode = policy.get("vault_injection", "disabled")

    # Resolve the route-specific fact before the global default. A route that
    # never requested injection (or has no body to inject into) must not be
    # reported as operator-disabled merely because the master switch is OFF.
    if injection_mode == "disabled" or not request.body:
        result.skipped = True
        result.skip_reason = "disabled_or_empty"
        return request, result

    # Master switch, independent of per-route policy. Read through the module
    # rather than imported by value so it can be flipped in tests and at runtime
    # without a restart-ordering dependency.
    from tokenpak.proxy import config as _cfg_mod

    if not getattr(_cfg_mod, "VAULT_INJECTION_ENABLED", False):
        result.skipped = True
        result.skip_reason = "disabled_by_config"
        return request, result

    try:
        from tokenpak.proxy.vault_bridge import (
            _inject_vault_context_with_text,
            _VaultNumberChange,
            _VaultRetrievalBacklog,
            _VaultRetrievalTimeout,
        )
    except ImportError:
        result.skipped = True
        result.skip_reason = "vault_bridge_unavailable"
        return request, result

    if inject_fn is None:
        inject_fn = _inject_vault_context_with_text

    if adapter is None:
        try:
            from tokenpak.proxy.adapters.utils import _detect_adapter

            adapter = _detect_adapter(request.url or "", request.headers or {}, request.body)
        except Exception:
            adapter = None

    from tokenpak.proxy.adapters.anthropic_adapter import _VAULT_ALLOW_CACHE_MARKERS

    allow_vault_markers = bool(
        policy.get("vault_cache_markers", policy.get("cache_control") != "client_managed")
    )
    marker_tok = _VAULT_ALLOW_CACHE_MARKERS.set(allow_vault_markers)
    try:
        body, injected_tokens, injected_sources, injection_text = inject_fn(
            request.body,
            adapter=adapter,
            request=request,
        )
    except _VaultRetrievalTimeout as error:
        result.skipped = True
        result.skip_reason = "retrieval_timeout"
        result.details["timeout_ms"] = error.timeout_ms
        return request, result
    except _VaultRetrievalBacklog:
        result.skipped = True
        result.skip_reason = "retrieval_backlog"
        return request, result
    except _VaultNumberChange:
        result.skipped = True
        result.skip_reason = "number_would_change"
        return request, result
    finally:
        _VAULT_ALLOW_CACHE_MARKERS.reset(marker_tok)

    if injection_mode == "byte_splice":
        # Don't apply the JSON-mutated body — save the text for byte splicing
        result.details["injection_text"] = injection_text
        result.details["injected_tokens"] = injected_tokens
        result.details["injected_sources"] = injected_sources
        result.tokens_delta = injected_tokens
    else:
        # json_inject: apply the modified body
        request.body = body
        result.details["injection_text"] = injection_text
        result.details["injected_tokens"] = injected_tokens
        result.details["injected_sources"] = injected_sources
        result.tokens_delta = injected_tokens

    return request, result


def stage_header_forwarding(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    route: str = "",
    client_has_auth: bool = False,
) -> Tuple[ProxyRequest, StageResult]:
    """Apply per-route header allowlisting.

    Delegates to ``tokenpak.proxy.headers.forward_headers``.
    """
    result = StageResult(name="header_forwarding")

    from tokenpak.proxy.headers import forward_headers

    original_count = len(request.headers)
    request.headers = forward_headers(
        request.headers,
        route=route,
        client_has_auth=client_has_auth,
    )
    result.details["headers_before"] = original_count
    result.details["headers_after"] = len(request.headers)
    return request, result


def stage_auth_injection(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    client_has_auth: bool = False,
    get_pool_key: Any = None,
    get_cli_token: Any = None,
) -> Tuple[ProxyRequest, StageResult]:
    """Inject proxy-side auth credentials when the client has none.

    For ``passthrough`` mode, headers are left untouched.
    For ``inject`` mode, credentials come from the key pool or CLI token.

    Args:
        get_pool_key: Callable returning ``(key_str, key_index)`` or None.
        get_cli_token: Callable returning a token string or None.
    """
    result = StageResult(name="auth_injection")
    auth_mode = policy.get("auth", "passthrough")

    if auth_mode == "passthrough" or client_has_auth:
        result.skipped = True
        result.skip_reason = "passthrough_or_client_auth"
        return request, result

    pool_key = ""
    if get_pool_key is not None:
        try:
            pool_key, _ = get_pool_key()
        except Exception:
            pass

    if not pool_key and get_cli_token is not None:
        try:
            pool_key = get_cli_token()
        except Exception:
            pass

    if pool_key:
        request.headers["x-api-key"] = pool_key
        # Remove competing auth headers
        for k in list(request.headers.keys()):
            if k.lower() in ("authorization",):
                del request.headers[k]
        result.details["injected"] = True
    else:
        result.details["injected"] = False
        result.skip_reason = "no_credentials_available"

    return request, result


def _build_builtin_full_pipeline_snapshots() -> tuple[frozenset[tuple[str, Any]], ...]:
    from tokenpak.proxy.route_policy import (
        _DEFAULT_POLICY,
        _OPENCLAW_POLICY,
        _SDK_POLICY,
        ROUTE_DEFAULT,
        ROUTE_POLICIES,
    )

    return tuple(
        frozenset(builtin.items())
        for builtin in (
            ROUTE_POLICIES[ROUTE_DEFAULT],
            _SDK_POLICY,
            {**_SDK_POLICY, "cache_control": "client_managed"},
            {**_SDK_POLICY, "cache_control": "sdk_markers"},
            _OPENCLAW_POLICY,
            _DEFAULT_POLICY,
        )
    )


_BUILTIN_FULL_PIPELINE_SNAPSHOTS: tuple[frozenset[tuple[str, Any]], ...] = (
    _build_builtin_full_pipeline_snapshots()
)


def _is_builtin_full_pipeline_policy(policy: Dict[str, Any]) -> bool:
    """True only for unmodified built-in full-pipeline policies from ``get_policy()``."""
    try:
        return frozenset(policy.items()) in _BUILTIN_FULL_PIPELINE_SNAPSHOTS
    except TypeError:
        return False


def stage_cache_control(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    exclude_last_system: bool = False,
) -> Tuple[ProxyRequest, StageResult]:
    """Apply stable cache control stamps to the request body.

    Delegates to ``tokenpak.proxy.prompt_builder.apply_stable_cache_control``.
    Skipped for ``client_managed`` routes (Claude Code).
    """
    result = StageResult(name="cache_control")

    if policy.get("cache_control") == "client_managed":
        result.skipped = True
        result.skip_reason = "client_managed"
        return request, result

    if _is_subscription_request(request):
        result.skipped = True
        result.skip_reason = "oauth_subscription"
        return request, result

    if policy.get("stable_cache_stamps") == "disabled" or (
        policy.get("stable_cache_stamps") != "enabled"
        and policy.get("cache_control") != "sdk_markers"
        and not _is_builtin_full_pipeline_policy(policy)
    ):
        result.skipped = True
        result.skip_reason = "stamps_disabled"
        return request, result

    if not request.body:
        result.skipped = True
        result.skip_reason = "empty_body"
        return request, result

    try:
        from tokenpak.proxy.prompt_builder import (
            apply_stable_cache_control,
            is_anthropic_messages_url,
        )

        if policy.get("cache_control") == "sdk_markers":
            from ._sdk_transforms import mark_cache

            original = request.body
            if is_anthropic_messages_url(request.url):
                request.body = mark_cache(original, exclude_last_system=exclude_last_system)
            result.details["applied"] = request.body != original
        else:
            original = request.body
            request.body = apply_stable_cache_control(
                original, exclude_last_system=exclude_last_system
            )
            result.details["applied"] = request.body != original
    except ImportError:
        result.skipped = True
        result.skip_reason = "prompt_builder_unavailable"
    except RecursionError:
        result.skipped = True
        result.skip_reason = "recursion_limit"

    return request, result


def stage_compaction(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    adapter: Any = None,
    compact_fn: Any = None,
) -> Tuple[ProxyRequest, StageResult]:
    """Run compaction on the request body to reduce token count.

    Skipped for ``byte_preserved`` routes (Claude Code).

    Args:
        compact_fn: Callable matching ``compact_request_body(body, adapter=)``
            signature. Injected from the monolith during migration.
    """
    result = StageResult(name="compaction")

    if (
        policy.get("body") == "byte_preserved"
        or policy.get("compaction") == "disabled"
        or (policy.get("compaction") != "enabled" and not _is_builtin_full_pipeline_policy(policy))
    ):
        result.skipped = True
        result.skip_reason = "disabled_by_policy"
        return request, result

    if not request.body or compact_fn is None:
        result.skipped = True
        result.skip_reason = "no_body_or_no_compactor"
        return request, result

    try:
        body, sent_tokens, original_tokens, protected_tokens = compact_fn(
            request.body, adapter=adapter
        )
        request.body = body
        result.tokens_delta = -(original_tokens - sent_tokens) if original_tokens else 0
        result.details["original_tokens"] = original_tokens
        result.details["sent_tokens"] = sent_tokens
        result.details["protected_tokens"] = protected_tokens
    except Exception as e:
        result.details["error"] = str(e)

    return request, result


def stage_ttl_hotfix(
    request: ProxyRequest,
    policy: Dict[str, Any],
) -> Tuple[ProxyRequest, StageResult]:
    """Strip default-TTL cache_control blocks that precede explicit-TTL blocks.

    Anthropic rejects when a ``cache_control`` block with ``ttl="1h"``
    appears AFTER a default-ttl (5m) block in document order.

    Skipped for ``client_managed`` routes (Claude Code manages its own ordering).
    """
    result = StageResult(name="ttl_hotfix")

    if (
        policy.get("platform_tag") == "sdk"
        or policy.get("cache_control") in ("client_managed", "sdk_markers")
        or policy.get("cache_cap") == "disabled"
        or (policy.get("cache_cap") != "enabled" and not _is_builtin_full_pipeline_policy(policy))
    ):
        result.skipped = True
        result.skip_reason = "cache_cap_disabled"
        return request, result

    if not request.body:
        result.skipped = True
        result.skip_reason = "empty_body"
        return request, result

    try:
        body_data = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        result.skipped = True
        result.skip_reason = "json_parse_error"
        return request, result

    # Collect all blocks with cache_control in document order
    blocks: list[dict[str, Any]] = []
    for item in body_data.get("system") or []:
        if isinstance(item, dict):
            blocks.append(item)
    for item in body_data.get("tools") or []:
        if isinstance(item, dict):
            blocks.append(item)
    for msg in body_data.get("messages") or []:
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    blocks.append(block)

    # Find the last block with an explicit TTL
    last_explicit_ttl_idx = None
    for i, block in enumerate(blocks):
        cc = block.get("cache_control") if isinstance(block, dict) else None
        if isinstance(cc, dict) and cc.get("ttl") is not None:
            last_explicit_ttl_idx = i

    if last_explicit_ttl_idx is None:
        result.skipped = True
        result.skip_reason = "no_explicit_ttl"
        return request, result

    # Strip default-TTL blocks before the last explicit-TTL block
    stripped = 0
    for i in range(last_explicit_ttl_idx):
        cc = blocks[i].get("cache_control") if isinstance(blocks[i], dict) else None
        if isinstance(cc, dict) and cc.get("ttl") is None:
            blocks[i].pop("cache_control", None)
            stripped += 1

    if stripped > 0:
        request.body = json.dumps(body_data, ensure_ascii=False).encode("utf-8")
        result.details["stripped_count"] = stripped
    else:
        result.skipped = True
        result.skip_reason = "no_default_ttl_before_explicit"

    return request, result


def stage_byte_restore(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    original_body: bytes = b"",
    vault_injection_text: str = "",
    max_inject_chars: int = 2000,
    min_query_len: int = 50,
    adapter: Any = None,
) -> Tuple[ProxyRequest, StageResult]:
    """Restore original body bytes and apply byte-level vault injection.

    This is the final stage for the byte-preserved path (Claude Code).
    It discards any JSON-mutated body and restores the exact original
    bytes, then splices vault context at the byte level.

    Args:
        original_body: The unmodified request body captured before pipeline.
        vault_injection_text: Text computed by ``stage_vault_injection``.
        max_inject_chars: Max chars for vault injection (env TOKENPAK_CC_INJECT_MAX_CHARS).
        min_query_len: Skip injection if user query is shorter (env TOKENPAK_CC_INJECT_MIN_QUERY).
    """
    result = StageResult(name="byte_restore")

    if policy.get("body") != "byte_preserved":
        result.skipped = True
        result.skip_reason = "not_byte_preserved"
        return request, result

    if not original_body:
        result.skipped = True
        result.skip_reason = "no_original_body"
        return request, result

    # Import byte-level injection functions (modular request.py)
    byte_inject: Callable[[bytes, str], bytes] | None = None
    try:
        from tokenpak.proxy.request import (
            _byte_inject_system_block as imported_byte_inject,
        )

        byte_inject = imported_byte_inject
    except ImportError:
        pass

    if not vault_injection_text or max_inject_chars <= 0 or byte_inject is None:
        request.body = original_body
        result.details["action"] = "restored_original"
        return request, result

    # Check query length relevance gate
    query_signal = ""
    try:
        from tokenpak.proxy.adapters.utils import extract_query_signal

        query_signal = extract_query_signal(original_body, adapter=adapter)
    except Exception:
        pass

    if len(query_signal) < min_query_len:
        request.body = original_body
        result.details["action"] = "restored_original_short_query"
        return request, result

    trimmed = vault_injection_text[:max_inject_chars]
    request.body = byte_inject(original_body, trimmed)
    result.details["action"] = "byte_spliced"
    result.details["injected_chars"] = len(trimmed)
    return request, result


# ---------------------------------------------------------------------------
# Pipeline orchestrator
# ---------------------------------------------------------------------------


def _is_subscription_request(request: ProxyRequest) -> bool:
    """True when *request* carries OAuth/subscription credentials subject to byte preservation."""
    from tokenpak.proxy.headers import _merge_repeated_header_items
    from tokenpak.proxy.url_credentials import _is_subscription_request as _is_subscription

    merged_headers = dict(_merge_repeated_header_items(request.headers or {}))
    return _is_subscription(merged_headers, request.url or "")


def process_request(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    route: str = "",
    client_has_auth: bool = False,
    adapter: Any = None,
    compact_fn: Any = None,
    get_pool_key: Any = None,
    get_cli_token: Any = None,
) -> PipelineResult:
    """Run all request-side pipeline stages based on route policy.

    Args:
        request: The incoming ``ProxyRequest``.
        policy: Route behavior dict from ``get_policy(route)``.
        route: Route classification string (for header forwarding).
        client_has_auth: Whether the client supplied its own auth.
        adapter: Token-counting adapter (passed to vault/compaction).
        compact_fn: Compaction function (injected from monolith).
        get_pool_key: Key-pool callable for auth injection.
        get_cli_token: CLI-token callable for auth injection.

    Returns:
        ``PipelineResult`` with the processed request and stage traces.
    """
    is_sub = _is_subscription_request(request)
    if policy.get("body") == "byte_preserved" or is_sub:
        effective_policy = (
            policy
            if policy.get("body") == "byte_preserved" and not is_sub
            else {
                **policy,
                "body": "byte_preserved",
                "cache_control": "client_managed",
                "compaction": "disabled",
                "stable_cache_stamps": "disabled",
                "vault_injection": "disabled",
                "vault_cache_markers": False,
            }
        )
        return _passthrough_pipeline(
            request,
            effective_policy,
            route=route,
            client_has_auth=client_has_auth,
            adapter=adapter,
            get_pool_key=get_pool_key,
            get_cli_token=get_cli_token,
        )
    return _full_pipeline(
        request,
        policy,
        route=route,
        client_has_auth=client_has_auth,
        adapter=adapter,
        compact_fn=compact_fn,
        get_pool_key=get_pool_key,
        get_cli_token=get_cli_token,
    )


def _passthrough_pipeline(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    route: str = "",
    client_has_auth: bool = False,
    adapter: Any = None,
    get_pool_key: Any = None,
    get_cli_token: Any = None,
) -> PipelineResult:
    """Byte-preserved path — Claude Code requests.

    Saves original body, computes vault injection text (via JSON parse),
    restores original bytes, applies byte-level splice.
    """
    pipeline = PipelineResult(request=request)
    original_body = bytes(request.body) if request.body else b""

    # Stage 0.9: Cache poison removal
    # (runs on a copy to compute vault query; body is restored later)
    request, stage = stage_cache_poison_removal(request, policy)
    pipeline.stages.append(stage)

    # Stage 1: Vault injection (computes injection text only — no body mutation)
    request, stage = stage_vault_injection(request, policy, adapter=adapter)
    pipeline.stages.append(stage)
    vault_text = stage.details.get("injection_text", "")
    pipeline.vault_injection_text = vault_text

    # Stage: Header forwarding
    request, stage = stage_header_forwarding(
        request, policy, route=route, client_has_auth=client_has_auth
    )
    pipeline.stages.append(stage)

    # Stage: Auth injection (passthrough for Claude Code, but included for completeness)
    request, stage = stage_auth_injection(
        request,
        policy,
        client_has_auth=client_has_auth,
        get_pool_key=get_pool_key,
        get_cli_token=get_cli_token,
    )
    pipeline.stages.append(stage)

    # Stage: Byte restore + vault splice
    request, stage = stage_byte_restore(
        request,
        policy,
        original_body=original_body,
        vault_injection_text=vault_text,
        adapter=adapter,
    )
    pipeline.stages.append(stage)

    pipeline.request = request
    return pipeline


def _full_pipeline(
    request: ProxyRequest,
    policy: Dict[str, Any],
    *,
    route: str = "",
    client_has_auth: bool = False,
    adapter: Any = None,
    compact_fn: Any = None,
    get_pool_key: Any = None,
    get_cli_token: Any = None,
) -> PipelineResult:
    """Full JSON pipeline — OpenClaw / SDK requests.

    Runs all stages: cache poison removal, vault injection,
    stable cache control, compaction, TTL hotfix, header forwarding,
    auth injection.
    """
    pipeline = PipelineResult(request=request)

    # Stage 0.9: Cache poison removal
    request, stage = stage_cache_poison_removal(request, policy)
    pipeline.stages.append(stage)

    # Stage 1: Vault injection (JSON-level)
    # Defer Anthropic cache-marker placement to stage_cache_control below so
    # Vault never inserts a hardcoded ephemeral marker ahead of sdk_markers /
    # configured TOKENPAK_CACHE_TTL and tool breakpoints.
    from tokenpak.proxy.prompt_builder import is_anthropic_messages_url

    will_run_cache_stage = (
        is_anthropic_messages_url(request.url)
        and policy.get("body") != "byte_preserved"
        and policy.get("cache_control") != "client_managed"
        and (
            policy.get("stable_cache_stamps") == "enabled"
            or policy.get("cache_control") == "sdk_markers"
            or _is_builtin_full_pipeline_policy(policy)
        )
    )
    vault_policy = {**policy, "vault_cache_markers": False} if will_run_cache_stage else policy
    body_before_vault = request.body
    request, stage = stage_vault_injection(request, vault_policy, adapter=adapter)
    pipeline.stages.append(stage)
    pipeline.vault_injection_text = stage.details.get("injection_text", "")

    vault_appended_system_block = False
    if request.body != body_before_vault and is_anthropic_messages_url(request.url):
        try:
            _sys_before = json.loads(body_before_vault).get("system")
            _sys_after = json.loads(request.body).get("system")
            _len_before = (
                len(_sys_before)
                if isinstance(_sys_before, list)
                else (1 if isinstance(_sys_before, str) and _sys_before else 0)
            )
            if (isinstance(_sys_after, list) and len(_sys_after) > _len_before) or (
                _sys_before in (None, "", []) and _sys_after not in (None, "", [])
            ):
                vault_appended_system_block = True
        except Exception:
            pass

    # Stage: Stable cache control
    request, stage = stage_cache_control(
        request, policy, exclude_last_system=vault_appended_system_block
    )
    pipeline.stages.append(stage)

    # Stage 2: Compaction
    request, stage = stage_compaction(request, policy, adapter=adapter, compact_fn=compact_fn)
    pipeline.stages.append(stage)

    # Stage: TTL ordering hotfix
    request, stage = stage_ttl_hotfix(request, policy)
    pipeline.stages.append(stage)

    # Stage: Header forwarding
    request, stage = stage_header_forwarding(
        request, policy, route=route, client_has_auth=client_has_auth
    )
    pipeline.stages.append(stage)

    # Stage: Auth injection
    request, stage = stage_auth_injection(
        request,
        policy,
        client_has_auth=client_has_auth,
        get_pool_key=get_pool_key,
        get_cli_token=get_cli_token,
    )
    pipeline.stages.append(stage)

    pipeline.request = request
    return pipeline
