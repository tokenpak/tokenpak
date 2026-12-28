# SPDX-License-Identifier: Apache-2.0
"""Known short provider resource paths, token-count mode resolution,
outbound DLP/inference classification, and actionable local refusal payloads.

Short non-POST requests for OpenAI and Anthropic (and resource-specific subpaths)
are admitted only through explicit, method-scoped rules. A safe path of Google goes
to Google, except with a method that a known path does not have.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Mapping
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx

from tokenpak.proxy.proxy_auth import _is_proxy_credential
from tokenpak.proxy.router import normal_path
from tokenpak.proxy.url_credentials import has_google_key

COUNT_MODE_ENV = "TOKENPAK_NATIVE_COUNT_TOKENS"
COUNT_MODE_HEADER = "X-TokenPak-Count-Mode"
TOKEN_COUNT_SOURCE_HEADER = "X-TokenPak-Token-Count-Source"
TOKEN_COUNTER_HEADER = "X-TokenPak-Token-Counter"

_LOCAL_MODES = frozenset({"", "local", "0", "false", "off"})
_NATIVE_MODES = frozenset({"native", "1", "true", "on"})
_AUTO_MODES = frozenset({"auto"})
_STREAM_TRUTHY = frozenset({"1", "true"})

# Explicit strict allowlist for provider resource ID segments (no "..").
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]+$")

# Reserved/named POST sub-paths under /v1/responses/ that are not response IDs.
_RESPONSES_RESERVED_SUBPATHS = frozenset({"input_tokens", "compact"})

# Explicit compatibility subpaths under /v1/messages/ used by durable-guard forwarding tests.
_ANTHROPIC_MESSAGES_COMPAT_SUBPATHS = frozenset({"missing-cache", "partial", "retry"})

# API version segments (e.g. v1, v1beta, v1beta1, v1alpha, v2).
_API_VERSION_RE = re.compile(r"^v\d+(?:(?:alpha|beta)\d*)?$", re.IGNORECASE)
_SCOPE_ANCHORS = frozenset({"openai", "codex"})
_NAMESPACE_ROOT_EXCLUSIONS = frozenset(
    {"messages", "completions", "threads", "responses", "batches", "files"}
)
_AZURE_HOST_SUFFIXES = (
    ".openai.azure.com",
    ".openai.azure.us",
    ".openai.azure.cn",
    ".cognitiveservices.azure.com",
    ".services.ai.azure.com",
)
_NON_AZURE_PROVIDER_HOSTS = (
    "api.groq.com",
    "api.openai.com",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "api.mistral.ai",
    "api.deepseek.com",
    "api.x.ai",
    "openrouter.ai",
    "api.together.xyz",
    "api.fireworks.ai",
    "api.perplexity.ai",
    "chatgpt.com",
)
_AZURE_OPENAI_PATH_SEGMENTS = frozenset(
    {"deployments", "responses", "assistants", "threads", "files", "batches"}
)

_GEMINI_POST_OPERATIONS = frozenset(
    {
        "generateContent",
        "streamGenerateContent",
        "batchGenerateContent",
        "countTokens",
        "embedContent",
        "batchEmbedContents",
        "predict",
    }
)


@dataclass(frozen=True)
class ResourcePathSpec:
    """Policy rule for one allowlisted short provider path shape."""

    template: str
    allowed_methods: frozenset[str]
    providers: frozenset[str] | None = None
    shared_provider: bool = False
    reject_codex_oauth: bool = False
    raw_stream_on_get: bool = False
    sse_query_stream_on_get: bool = False


_FILES_LIST_SPEC = ResourcePathSpec(
    template="/v1/files",
    allowed_methods=frozenset({"GET", "POST"}),
    providers=None,
    shared_provider=True,
)
_FILES_ITEM_SPEC = ResourcePathSpec(
    template="/v1/files/{id}",
    allowed_methods=frozenset({"GET", "DELETE"}),
    providers=None,
    shared_provider=True,
)
_FILES_CONTENT_SPEC = ResourcePathSpec(
    template="/v1/files/{id}/content",
    allowed_methods=frozenset({"GET"}),
    providers=None,
    shared_provider=True,
    raw_stream_on_get=True,
)
_OPENAI_BATCHES_LIST_SPEC = ResourcePathSpec(
    template="/v1/batches",
    allowed_methods=frozenset({"GET", "POST"}),
    providers=frozenset({"openai"}),
)
_OPENAI_BATCHES_ITEM_SPEC = ResourcePathSpec(
    template="/v1/batches/{id}",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"openai"}),
)
_OPENAI_BATCHES_CANCEL_SPEC = ResourcePathSpec(
    template="/v1/batches/{id}/cancel",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"openai"}),
)
_ANTHROPIC_BATCHES_LIST_SPEC = ResourcePathSpec(
    template="/v1/messages/batches",
    allowed_methods=frozenset({"GET", "POST"}),
    providers=frozenset({"anthropic"}),
)
_ANTHROPIC_BATCHES_ITEM_SPEC = ResourcePathSpec(
    template="/v1/messages/batches/{id}",
    allowed_methods=frozenset({"GET", "DELETE"}),
    providers=frozenset({"anthropic"}),
)
_ANTHROPIC_BATCHES_RESULTS_SPEC = ResourcePathSpec(
    template="/v1/messages/batches/{id}/results",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"anthropic"}),
    raw_stream_on_get=True,
)
_ANTHROPIC_BATCHES_CANCEL_SPEC = ResourcePathSpec(
    template="/v1/messages/batches/{id}/cancel",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"anthropic"}),
)
_OPENAI_RESPONSES_INPUT_TOKENS_SPEC = ResourcePathSpec(
    template="/v1/responses/input_tokens",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"openai"}),
    reject_codex_oauth=True,
)
_OPENAI_RESPONSES_COMPACT_SPEC = ResourcePathSpec(
    template="/v1/responses/compact",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"openai", "openai-codex"}),
    reject_codex_oauth=False,
)
_OPENAI_RESPONSES_ITEM_SPEC = ResourcePathSpec(
    template="/v1/responses/{id}",
    allowed_methods=frozenset({"GET", "DELETE"}),
    providers=frozenset({"openai"}),
    reject_codex_oauth=True,
    sse_query_stream_on_get=True,
)
_OPENAI_RESPONSES_INPUT_ITEMS_SPEC = ResourcePathSpec(
    template="/v1/responses/{id}/input_items",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"openai"}),
    reject_codex_oauth=True,
)
_OPENAI_RESPONSES_CANCEL_SPEC = ResourcePathSpec(
    template="/v1/responses/{id}/cancel",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"openai"}),
    reject_codex_oauth=True,
)
_MODELS_ITEM_SPEC = ResourcePathSpec(
    template="/v1/models/{id}",
    allowed_methods=frozenset({"GET"}),
    providers=None,
)

# Known Google short paths and their methods. Another safe path is not refused.
_GOOGLE_MODEL_OP_SPEC = ResourcePathSpec(
    template="/{version}/models/{model}:{operation}",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"google"}),
)
_GOOGLE_MODELS_SPEC = ResourcePathSpec(
    template="/{version}/models",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"google"}),
)
_GOOGLE_MODELS_ITEM_SPEC = ResourcePathSpec(
    template="/{version}/models/{id}",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"google"}),
)
_GOOGLE_UPLOAD_FILES_SPEC = ResourcePathSpec(
    template="/upload/{version}/files",
    allowed_methods=frozenset({"POST", "PUT"}),
    providers=frozenset({"google"}),
)
_GOOGLE_CACHED_LIST_SPEC = ResourcePathSpec(
    template="/{version}/cachedContents",
    allowed_methods=frozenset({"GET", "POST"}),
    providers=frozenset({"google"}),
)
_GOOGLE_CACHED_ITEM_SPEC = ResourcePathSpec(
    template="/{version}/cachedContents/{id}",
    allowed_methods=frozenset({"GET", "PATCH", "DELETE"}),
    providers=frozenset({"google"}),
)
_GOOGLE_BATCHES_LIST_SPEC = ResourcePathSpec(
    template="/{version}/batches",
    allowed_methods=frozenset({"GET", "POST"}),
    providers=frozenset({"google"}),
)
_GOOGLE_BATCHES_ITEM_SPEC = ResourcePathSpec(
    template="/{version}/batches/{id}",
    allowed_methods=frozenset({"GET", "DELETE"}),
    providers=frozenset({"google"}),
)
_GOOGLE_BATCHES_CANCEL_SPEC = ResourcePathSpec(
    template="/{version}/batches/{id}:cancel",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"google"}),
)
_GOOGLE_OPERATIONS_LIST_SPEC = ResourcePathSpec(
    template="/{version}/operations",
    allowed_methods=frozenset({"GET"}),
    providers=frozenset({"google"}),
)
_GOOGLE_OPERATIONS_ITEM_SPEC = ResourcePathSpec(
    template="/{version}/operations/{id}",
    allowed_methods=frozenset({"GET", "DELETE"}),
    providers=frozenset({"google"}),
)
_GOOGLE_OPENAI_CHAT_SPEC = ResourcePathSpec(
    template="/{version}/openai/chat/completions",
    allowed_methods=frozenset({"POST"}),
    providers=frozenset({"google"}),
)

# Known model / utility short paths so wrong HTTP verbs produce actionable 405s.
_EXACT_SHORT_SPECS: dict[tuple[str, ...], ResourcePathSpec] = {
    ("v1", "files"): _FILES_LIST_SPEC,
    ("v1", "batches"): _OPENAI_BATCHES_LIST_SPEC,
    ("v1", "messages", "batches"): _ANTHROPIC_BATCHES_LIST_SPEC,
    ("v1", "responses", "input_tokens"): _OPENAI_RESPONSES_INPUT_TOKENS_SPEC,
    ("v1", "responses", "compact"): _OPENAI_RESPONSES_COMPACT_SPEC,
    ("v1", "messages"): ResourcePathSpec(
        template="/v1/messages",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"anthropic"}),
    ),
    ("v1", "messages", "count_tokens"): ResourcePathSpec(
        template="/v1/messages/count_tokens",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"anthropic"}),
    ),
    ("v1", "chat", "completions"): ResourcePathSpec(
        template="/v1/chat/completions",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"openai"}),
    ),
    ("v1", "completions"): ResourcePathSpec(
        template="/v1/completions",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"openai"}),
    ),
    ("v1", "responses"): ResourcePathSpec(
        template="/v1/responses",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"openai", "openai-codex"}),
    ),
    ("v1", "embeddings"): ResourcePathSpec(
        template="/v1/embeddings",
        allowed_methods=frozenset({"POST"}),
        providers=None,
    ),
    ("v1", "moderations"): ResourcePathSpec(
        template="/v1/moderations",
        allowed_methods=frozenset({"POST"}),
        providers=frozenset({"openai"}),
    ),
    ("v1", "models"): ResourcePathSpec(
        template="/v1/models",
        allowed_methods=frozenset({"GET"}),
        providers=None,
    ),
}


def _has_control_or_sep(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch in ("/", "\\", "#"):
            return True
    return False


def _is_safe_id_segment(segment: str) -> bool:
    """Return True when *segment* matches the strict provider resource ID allowlist."""
    if not segment or len(segment) > 256:
        return False
    if not _SAFE_ID_RE.fullmatch(segment):
        return False
    if segment == "." or ".." in segment:
        return False
    return True


def _decoded_ids(raw_path: str) -> list[str]:
    """Split a short path. Segments that can hold an ID are decoded once, as a provider does."""
    parts = raw_path[1:].split("/")
    return parts[:2] + [unquote(part) for part in parts[2:]]


def has_unsafe_short_path(target: str) -> bool:
    """Return True if a short request-target carries traversal, fragments, or control bytes."""
    if not isinstance(target, str) or not target.startswith("/"):
        return True
    if "#" in target:
        return True
    raw_path = target.partition("?")[0]
    if "//" in raw_path or "\\" in raw_path or "\x00" in raw_path:
        return True
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_path):
        return True
    segments = [seg for seg in raw_path.split("/") if seg]
    for seg in segments:
        once = unquote(seg)
        twice = unquote(once)
        for variant in (seg, once, twice):
            if variant == "." or ".." in variant or _has_control_or_sep(variant):
                return True
    return False


def _normalized_outbound_path(target_url: str) -> str:
    """Return the RFC 3986 dot-normalized, single-percent-decoded outbound path httpx sends."""
    if "://" in target_url:
        try:
            # raw_path is already RFC 3986 dot-normalized by httpx without percent-decoding,
            # so passing it to normal_path() performs exactly one percent-decode pass.
            raw_path = httpx.URL(target_url).raw_path.decode("latin-1").partition("?")[0]
        except (httpx.InvalidURL, ValueError, UnicodeError):
            raw_path = urlsplit(target_url).path
    else:
        raw_path = target_url.partition("?")[0]
    return normal_path(raw_path)


def _repeatedly_decoded_outbound_path(target_url: str) -> str:
    """Decode percent-encoding repeatedly (bounded) for fail-safe outbound DLP matching."""
    path = _normalized_outbound_path(target_url)
    for _ in range(2):
        next_path = normal_path(path)
        if next_path == path:
            break
        path = next_path
    return path


def _before_encoded_delimiter(decoded: str) -> str:
    """Return *decoded* up to an encoded ``?``, ``#``, ``;`` or space.

    Some gateways read an encoded delimiter as a real one: they serve
    ``/v1/chat/completions%3Froute=blue`` as ``/v1/chat/completions``.
    """
    return re.split(r"[?#;\s]", decoded, maxsplit=1)[0]


def _path_readings(target_url: str) -> tuple[str, str]:
    """The decoded path in full, and up to an encoded delimiter."""
    decoded = _normalized_outbound_path(target_url)
    return decoded, _before_encoded_delimiter(decoded)


def match_short_resource_path(target: str) -> ResourcePathSpec | None:
    """Match an allowlisted short provider path (ignoring query string).

    Returns ``None`` for unknown, unallowlisted, or unsafe paths.
    """
    if is_models_catalog_path(target):
        exact = target.partition("?")[0] == "/v1/models"
        return _EXACT_SHORT_SPECS[("v1", "models")] if exact else _MODELS_ITEM_SPEC
    if has_unsafe_short_path(target):
        return None
    raw_path = target.partition("?")[0]
    parts = _decoded_ids(raw_path)
    if not parts or any(not p for p in parts):
        return None

    key = tuple(parts)
    exact = _EXACT_SHORT_SPECS.get(key)
    if exact is not None:
        return exact

    if len(parts) == 3 and parts[0] == "v1" and parts[1] == "files":
        return _FILES_ITEM_SPEC if _is_safe_id_segment(parts[2]) else None
    if len(parts) == 4 and parts[0] == "v1" and parts[1] == "files" and parts[3] == "content":
        return _FILES_CONTENT_SPEC if _is_safe_id_segment(parts[2]) else None

    if len(parts) == 3 and parts[0] == "v1" and parts[1] == "batches":
        return _OPENAI_BATCHES_ITEM_SPEC if _is_safe_id_segment(parts[2]) else None
    if len(parts) == 4 and parts[0] == "v1" and parts[1] == "batches" and parts[3] == "cancel":
        return _OPENAI_BATCHES_CANCEL_SPEC if _is_safe_id_segment(parts[2]) else None

    if len(parts) == 4 and parts[0] == "v1" and parts[1] == "messages" and parts[2] == "batches":
        return _ANTHROPIC_BATCHES_ITEM_SPEC if _is_safe_id_segment(parts[3]) else None
    if len(parts) == 5 and parts[0] == "v1" and parts[1] == "messages" and parts[2] == "batches":
        if not _is_safe_id_segment(parts[3]):
            return None
        if parts[4] == "results":
            return _ANTHROPIC_BATCHES_RESULTS_SPEC
        if parts[4] == "cancel":
            return _ANTHROPIC_BATCHES_CANCEL_SPEC
        return None

    if len(parts) == 3 and parts[0] == "v1" and parts[1] == "responses":
        if parts[2] not in _RESPONSES_RESERVED_SUBPATHS and _is_safe_id_segment(parts[2]):
            return _OPENAI_RESPONSES_ITEM_SPEC
        return None
    if len(parts) == 4 and parts[0] == "v1" and parts[1] == "responses":
        if parts[2] in _RESPONSES_RESERVED_SUBPATHS or not _is_safe_id_segment(parts[2]):
            return None
        if parts[3] == "input_items":
            return _OPENAI_RESPONSES_INPUT_ITEMS_SPEC
        if parts[3] == "cancel":
            return _OPENAI_RESPONSES_CANCEL_SPEC
        return None

    return None


def _is_plain_id(segment: str) -> bool:
    """Return True for an ID without a Google ``{id}:{operation}`` suffix."""
    return ":" not in segment and _is_safe_id_segment(segment)


def match_google_short_path(target: str) -> ResourcePathSpec | None:
    """Match a known Google short path, to refuse a method that it does not have.

    ``None`` is no refusal: Google has more resources and operations than these
    (``/models/{m}/operations/{id}``, ``/openai/models``, ``/operations/{id}:cancel``),
    and a safe path goes to Google.
    """
    if has_unsafe_short_path(target):
        return None
    raw_path = target.partition("?")[0]
    parts = _decoded_ids(raw_path)
    if not parts or any(not p for p in parts):
        return None

    if parts[0] == "upload" and len(parts) == 3 and parts[1] in ("v1", "v1beta", "v1alpha"):
        if parts[2] == "files":
            return _GOOGLE_UPLOAD_FILES_SPEC
        return None

    if parts[0] not in ("v1", "v1beta", "v1alpha"):
        return None

    if len(parts) == 2:
        if parts[1] == "models":
            return _GOOGLE_MODELS_SPEC
        if parts[1] == "files":
            return _FILES_LIST_SPEC
        if parts[1] == "cachedContents":
            return _GOOGLE_CACHED_LIST_SPEC
        if parts[1] == "batches":
            return _GOOGLE_BATCHES_LIST_SPEC
        if parts[1] == "operations":
            return _GOOGLE_OPERATIONS_LIST_SPEC
        return None

    if len(parts) == 3:
        if parts[1] == "models":
            if ":" in parts[2]:
                model_part, _, op = parts[2].rpartition(":")
                if _is_safe_id_segment(model_part) and op in _GEMINI_POST_OPERATIONS:
                    return _GOOGLE_MODEL_OP_SPEC
                return None
            if _is_safe_id_segment(parts[2]):
                return _GOOGLE_MODELS_ITEM_SPEC
            return None
        if parts[1] == "files" and _is_plain_id(parts[2]):
            return _FILES_ITEM_SPEC
        if parts[1] == "cachedContents" and _is_plain_id(parts[2]):
            return _GOOGLE_CACHED_ITEM_SPEC
        if parts[1] == "batches":
            if parts[2].endswith(":cancel"):
                batch_id = parts[2][: -len(":cancel")]
                if _is_safe_id_segment(batch_id):
                    return _GOOGLE_BATCHES_CANCEL_SPEC
                return None
            if _is_plain_id(parts[2]):
                return _GOOGLE_BATCHES_ITEM_SPEC
            return None
        if parts[1] == "operations" and _is_plain_id(parts[2]):
            return _GOOGLE_OPERATIONS_ITEM_SPEC
        return None

    if len(parts) == 4:
        if parts[1] == "files" and parts[3] == "content" and _is_safe_id_segment(parts[2]):
            return _FILES_CONTENT_SPEC
        if parts[1] == "openai" and parts[2] == "chat" and parts[3] == "completions":
            return _GOOGLE_OPENAI_CHAT_SPEC

    return None


def is_models_catalog_path(target: str) -> bool:
    """Return True for ``/v1/models`` and for the address of one model below it.

    Compatible servers name a model in many ways: ``ft:gpt-4o:acme::id``,
    ``llama3.2:3b``, ``org/name`` or ``org%2Fname``. Only the provider knows its
    names, so this refuses a path that can leave ``/v1/models`` and a Gemini
    ``{model}:{operation}``, nothing else.
    """
    if not isinstance(target, str) or "#" in target:
        return False
    raw_path = target.partition("?")[0]
    if raw_path == "/v1/models":
        return True
    if not raw_path.startswith("/v1/models/"):
        return False
    name = unquote(raw_path[len("/v1/models/") :])
    if len(name) > 1024 or has_unsafe_short_path("/" + name):
        return False
    segments = name.split("/")
    _, colon, operation = segments[-1].rpartition(":")
    return all(segments) and not (colon and operation in _GEMINI_POST_OPERATIONS)


def _is_gemini_inference_segment(segment: str) -> bool:
    """Return True when *segment* has the ``{model}:{generateContent|streamGenerateContent}`` form."""
    if ":" not in segment:
        return False
    model_part, _, op = segment.rpartition(":")
    return bool(model_part) and op in ("generateContent", "streamGenerateContent")


def is_token_count_target(target_url: str) -> bool:
    """Return True if *target_url* targets a native provider token-count endpoint.

    A token count is free and has no spending limits. So a path is no token count
    when one of its readings is a model request.
    """
    readings = _path_readings(target_url)
    if any(_is_inference_path(reading) for reading in readings):
        return False
    decoded = readings[-1]
    if decoded.endswith(("/messages/count_tokens", "/responses/input_tokens")):
        return True
    # Vertex AI counts for a model, a deployed endpoint and, with rawPredict, Claude.
    model, _, operation = decoded.rsplit("/", 1)[-1].rpartition(":")
    return bool(model) and (
        operation == "countTokens" or (model, operation) == ("count-tokens", "rawPredict")
    )


def _is_azure_host(host: str) -> bool:
    return bool(host) and any(host.endswith(suffix) for suffix in _AZURE_HOST_SUFFIXES)


def _is_known_non_azure_host(host: str) -> bool:
    if not host:
        return False
    return any(
        host == domain or host.endswith(f".{domain}") for domain in _NON_AZURE_PROVIDER_HOSTS
    )


def _is_scope_anchor(segment: str) -> bool:
    return segment in _SCOPE_ANCHORS or bool(_API_VERSION_RE.fullmatch(segment))


def is_azure_api_key_target(target_url: str, custom_provider: object | None = None) -> bool:
    """Return True when *target_url* (or *custom_provider*) targets Azure OpenAI / AI Foundry,
    where native ``api-key`` header authentication is valid.

    Recognizes Azure hosts (``*.openai.azure.{com,us,cn}``,
    ``*.cognitiveservices.azure.com``, ``*.services.ai.azure.com``), Azure custom
    provider base URLs, and true Azure ``/openai/{deployments,responses,assistants,
    threads,files,batches}`` path shapes on non-vendor hosts (explicitly excluding
    ``/openai/v1/...`` such as Groq and known non-Azure provider hosts).
    """
    host = (urlsplit(target_url).hostname or "").lower()
    if _is_azure_host(host):
        return True
    if _is_known_non_azure_host(host):
        return False
    if custom_provider is not None:
        base_url = getattr(custom_provider, "base_url", "") or ""
        base_host = (urlsplit(str(base_url)).hostname or "").lower()
        if _is_azure_host(base_host):
            return True
    parts = [p for p in _normalized_outbound_path(target_url).split("/") if p]
    if len(parts) >= 2 and parts[0] == "openai" and parts[1] in _AZURE_OPENAI_PATH_SEGMENTS:
        return True
    for idx, seg in enumerate(parts[:-1]):
        if seg == "openai" and parts[idx + 1] == "deployments":
            return True
    return False


def _fitting_headers(
    headers: Mapping[str, str],
    target_url: str,
    custom_provider: object | None = None,
    *,
    google_gateway: bool = False,
) -> dict[str, str]:
    """*headers* without the key headers that only Google or Azure reads, for another target."""
    from tokenpak.proxy.circuit_breaker import provider_from_url

    google = (
        google_gateway
        or provider_from_url(target_url) == "google"
        or getattr(custom_provider, "format", "") == "google-generative-ai"
    )
    azure = is_azure_api_key_target(target_url, custom_provider=custom_provider)
    return {
        name: value
        for name, value in headers.items()
        if (google or name.lower() != "x-goog-api-key") and (azure or name.lower() != "api-key")
    }


def _is_inside_non_inference_namespace(parts: list[str], tail_len: int) -> bool:
    """Return True when the path enters a recognized resource or endpoint namespace
    (``messages``, ``completions``, ``chat/completions``, ``threads``, ``responses``,
    ``batches``, ``files``) before the terminal inference segment(s).

    Scans left-to-right across scope anchors (``v1``, ``v1beta1``, ..., ``openai``,
    ``codex``): once an anchor is immediately followed by a non-inference namespace
    prefix, later segments (including version-like resource IDs such as
    ``/v1/threads/v1/messages``) cannot reset the anchor. Upstream mount prefixes
    before the first anchor (``/threads/v1/chat/completions``) and Cloudflare AI
    Gateway slugs at index 1 after ``v1`` (``/v1/{acct}/files/groq/chat/completions``)
    remain inference targets.
    """
    prefix_end = len(parts) - tail_len
    if prefix_end <= 0:
        return False

    anchor_idx = -1
    for idx in range(prefix_end):
        if anchor_idx >= 0:
            ns_start = anchor_idx + 1
            if ns_start < prefix_end:
                if parts[ns_start] in _NAMESPACE_ROOT_EXCLUSIONS:
                    return True
                if ns_start + 1 < prefix_end and parts[ns_start : ns_start + 2] == [
                    "chat",
                    "completions",
                ]:
                    return True
        if _is_scope_anchor(parts[idx]):
            # When an unversioned path starts directly with a resource container
            # (e.g. /threads/openai/messages), only a version segment (like v1 in
            # /threads/v1/chat/completions) acts as an anchor, not openai/codex IDs.
            if (
                anchor_idx < 0
                and idx > 0
                and parts[0] in _NAMESPACE_ROOT_EXCLUSIONS
                and not _API_VERSION_RE.fullmatch(parts[idx])
            ):
                continue
            anchor_idx = idx

    ns_start = anchor_idx + 1 if anchor_idx >= 0 else 0
    if ns_start < prefix_end:
        if parts[ns_start] in _NAMESPACE_ROOT_EXCLUSIONS:
            return True
        if ns_start + 1 < prefix_end and parts[ns_start : ns_start + 2] == ["chat", "completions"]:
            return True
    return False


def is_model_inference_target(method: str, target_url: str) -> bool:
    """Return True for supported POST model-inference endpoint structures.

    Operates on the single-decoded, RFC 3986 normalized outbound path (never query text).
    Covers canonical OpenAI, Anthropic, Codex, Gemini, Vertex (``v1``/``v1beta1``,
    ``publishers/*``, ``endpoints/openapi/chat/completions``), Azure (``/openai/deployments/*``,
    ``/openai/responses``), Mistral (``/v1/fim/completions``), Cloudflare AI Gateway
    (including gateway names matching resource words like ``files``/``batches``),
    multi-segment custom gateways, and explicit durable-guard compatibility subpaths.

    Excludes token counts and subpaths inside recognized resource or endpoint namespaces
    such as ``/v1/messages/{responses,completions,unknown}``,
    ``/v1/chat/completions/{id}[/messages]``, ``/v1/threads/{id}/messages[/responses]``,
    ``/v1/responses/{id}/*``, ``/v1/batches/{id}/*``, and ``/v1/files/{id}/*``.
    """
    if method != "POST" or is_token_count_target(target_url):
        return False
    # The spending limits depend on this answer, so either reading of the path is enough.
    return any(_is_inference_path(reading) for reading in _path_readings(target_url))


def _is_inference_path(decoded: str) -> bool:
    parts = [p for p in decoded.split("/") if p]
    if not parts:
        return False

    # 1. Gemini / Vertex inference RPC operations (:generateContent / :streamGenerateContent)
    if _is_gemini_inference_segment(parts[-1]):
        # A gateway can mount the models at any prefix, such as /team/gateway/{model}:{op}.
        tail = 2 if parts[-2:-1] and parts[-2] in ("models", "tunedModels", "endpoints") else 1
        return not _is_inside_non_inference_namespace(parts, tail)

    # 2. Multi-segment terminal inference endpoints: chat/completions, fim/completions, responses/compact
    if len(parts) >= 2:
        last_two = tuple(parts[-2:])
        if last_two in {("chat", "completions"), ("fim", "completions")}:
            return not _is_inside_non_inference_namespace(parts, 2)
        if last_two == ("responses", "compact"):
            return not _is_inside_non_inference_namespace(parts, 2)
        if (
            parts[-2] == "messages"
            and parts[-1] in _ANTHROPIC_MESSAGES_COMPAT_SUBPATHS
            and len(parts) >= 3
            and _API_VERSION_RE.fullmatch(parts[-3]) is not None
        ):
            return True

    # 3. Single-segment terminal inference endpoints: messages, completions, responses
    last = parts[-1]
    if last in ("messages", "completions", "responses"):
        return not _is_inside_non_inference_namespace(parts, 1)

    return False


def _around_messages(target_url: str) -> list[tuple[str, str]]:
    """What stands before and after the last ``messages`` in each reading of the path."""
    readings = (*_path_readings(target_url), _repeatedly_decoded_outbound_path(target_url))
    paths = ("/" + "/".join(filter(None, path.split("/"))) + "/" for path in readings)
    split = (path.rpartition("/messages/") for path in paths)
    return [(before, after.rstrip("/")) for before, found, after in split if found]


def _is_batch_target(method: str, target_url: str) -> bool:
    """Whether the request creates an Anthropic batch, whatever stands before the path."""
    return method == "POST" and any(name == "batches" for _, name in _around_messages(target_url))


def _is_guarded_target(method: str, target_url: str) -> bool:
    """Whether TokenPakGuard checks the request before it is sent.

    These are the inference requests, and each other POST below ``messages``: an
    Anthropic batch costs money for every request in it, and a new name can too.
    To cancel a batch and to count tokens is free. The messages of an OpenAI
    thread or of a stored completion are data.
    """
    if is_model_inference_target(method, target_url) or _is_batch_target(method, target_url):
        return True
    if method != "POST" or is_token_count_target(target_url):
        return False
    return any(
        name
        and not re.fullmatch(r"count_tokens|batches/[^/]+/cancel", name)
        and before.split("/")[-2:-1] not in (["threads"], ["completions"])
        for before, name in _around_messages(target_url)
    )


def is_dlp_scanned_target(method: str, target_url: str) -> bool:
    """Dedicated outbound DLP classifier for unbounded prompt-bearing endpoints.

    Separated from inference billing so non-billed prompt endpoints (native token
    counts, Anthropic ``POST /v1/messages/batches``, stored-completion/thread prompt
    POSTs, Gemini ``:batchGenerateContent``/``:predict``, and single- or double-decoded
    variants) receive full outbound DLP scanning without the ``_DLP_MAX_OTHER_BODY`` cap.
    Other text bodies (e.g. ``/v1/embeddings``, file uploads) continue to be scanned
    via ``_is_scanned_text(body)``.
    """
    if method not in ("POST", "PUT", "PATCH"):
        return False
    if is_model_inference_target(method, target_url) or is_token_count_target(target_url):
        return True
    candidates = (
        _normalized_outbound_path(target_url).lower(),
        _repeatedly_decoded_outbound_path(target_url).lower(),
    )
    markers = (
        "/messages",
        "/chat/completions",
        "/completions",
        "/responses",
        ":generatecontent",
        ":streamgeneratecontent",
        ":batchgeneratecontent",
        ":counttokens",
        ":predict",
    )
    return any(marker in candidate for candidate in candidates for marker in markers)


def resource_stream_mode(method: str, target_url: str) -> tuple[bool, bool]:
    """Return ``(should_stream, is_sse)`` for resource-path GET requests.

    Matches from the tail of the normalized path so IDs literally named ``v1``
    and Google ``/v1beta/files/{id}/content`` / ``/v1alpha/files/{id}/content``
    are recognized accurately:
    - ``GET .../{v1,v1beta,v1alpha}/files/{id}/content`` and
      ``GET .../v1/messages/batches/{id}/results`` stream raw bytes (``(True, False)``).
    - ``GET .../v1/responses/{id}?stream=true`` streams SSE (``(True, True)``).
    """
    if method != "GET":
        return False, False
    parsed = urlsplit(target_url)
    decoded = _normalized_outbound_path(target_url)
    parts = [p for p in decoded.split("/") if p]
    if (
        len(parts) >= 4
        and parts[-4] in ("v1", "v1beta", "v1alpha")
        and parts[-3] == "files"
        and parts[-1] == "content"
        and _is_safe_id_segment(parts[-2])
    ):
        return True, False
    if (
        len(parts) >= 5
        and parts[-5] == "v1"
        and parts[-4] == "messages"
        and parts[-3] == "batches"
        and parts[-1] == "results"
        and _is_safe_id_segment(parts[-2])
    ):
        return True, False
    if (
        len(parts) >= 3
        and parts[-3] == "v1"
        and parts[-2] == "responses"
        and parts[-1] not in _RESPONSES_RESERVED_SUBPATHS
        and _is_safe_id_segment(parts[-1])
    ):
        for key, val in parse_qsl(parsed.query, keep_blank_values=True):
            if key.lower() == "stream" and val.strip().lower() in _STREAM_TRUTHY:
                return True, True
    return False, False


def has_explicit_vendor_signal(
    path: str,
    headers: Mapping[str, str],
    provider: str,
) -> bool:
    """Return True when a shared-path request identifies its target vendor."""
    if provider.startswith("custom-"):
        return True
    if has_google_key(path):
        return True
    for raw_key, raw_val in headers.items():
        name = str(raw_key).lower()
        val = str(raw_val or "").strip()
        if not val:
            continue
        if name in ("x-api-key", "anthropic-version", "anthropic-beta", "x-goog-api-key"):
            return True
        if name == "authorization" and not _is_proxy_credential(val):
            return True
    return False


def resolve_count_tokens_mode(headers: Mapping[str, str] | None) -> str:
    """Resolve the active ``POST /v1/messages/count_tokens`` mode.

    Precedence: per-request ``X-TokenPak-Count-Mode`` header over
    ``TOKENPAK_NATIVE_COUNT_TOKENS`` env var, defaulting to ``"local"``.

    Returns one of ``"local"``, ``"native"``, ``"auto"``.
    Raises ``ValueError`` on unrecognized mode values (fail closed).
    """
    raw = ""
    if headers is not None:
        for key, value in headers.items():
            if str(key).lower() == COUNT_MODE_HEADER.lower():
                candidate = str(value or "").strip()
                if candidate:
                    raw = candidate
                    break
    if not raw:
        raw = os.environ.get(COUNT_MODE_ENV, "").strip()
    lowered = raw.lower()
    if lowered in _LOCAL_MODES:
        return "local"
    if lowered in _NATIVE_MODES:
        return "native"
    if lowered in _AUTO_MODES:
        return "auto"
    raise ValueError(
        f"Unsupported count_tokens mode {raw!r}. "
        "Set TOKENPAK_NATIVE_COUNT_TOKENS or X-TokenPak-Count-Mode to "
        "'local', 'native', or 'auto'."
    )


def _clean_path(raw_target: str) -> str:
    """Return the path portion only (never echoing query parameters or credentials)."""
    if "://" in raw_target:
        return urlsplit(raw_target).path or "/"
    return raw_target.partition("?")[0] or "/"


def unsupported_path_error(method: str, raw_target: str) -> bytes:
    """Build an actionable 404 JSON error for an unallowlisted short path."""
    clean = _clean_path(raw_target)
    payload = {
        "error": {
            "type": "unsupported_path",
            "code": 404,
            "message": (
                f"Path '{clean}' is not a supported TokenPak short resource path for HTTP {method}."
            ),
            "path": clean,
            "method": method,
            "hint": (
                "Supported short provider resource paths: /v1/files, /v1/files/{id}, "
                "/v1/files/{id}/content, /v1/batches, /v1/batches/{id}, "
                "/v1/messages/batches, /v1/messages/batches/{id}, "
                "/v1/messages/batches/{id}/results, /v1/responses/{id}, "
                "/v1/responses/{id}/input_items, /v1/responses/compact, /v1/models, "
                "/v1/models/{id}, and allowlisted Google /{v1,v1beta,v1alpha} resource paths. "
                "For other provider endpoints, send an absolute provider URL to an allowed host."
            ),
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def method_not_allowed_error(
    method: str,
    raw_target: str,
    spec: ResourcePathSpec | None,
) -> tuple[bytes, str]:
    """Build an actionable 405 JSON error and ``Allow`` header value."""
    clean = _clean_path(raw_target)
    allowed = sorted(spec.allowed_methods) if spec is not None else []
    allow_header = ", ".join(allowed)
    if spec is not None:
        message = (
            f"HTTP {method} is not allowed on '{spec.template}'. Allowed method(s): {allow_header}."
        )
    else:
        message = (
            f"HTTP {method} is not supported on '{clean}'. "
            "TokenPak does not forward arbitrary or unsupported HTTP methods around policy."
        )
    payload = {
        "error": {
            "type": "method_not_allowed",
            "code": 405,
            "message": message,
            "path": clean,
            "method": method,
            "allowed_methods": allowed,
            "hint": (
                "Use one of the allowed HTTP methods for this provider resource path. "
                "TokenPak does not route unsupported methods around policy."
            ),
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8"), allow_header


def unsupported_codex_path_error(method: str, raw_target: str, spec: ResourcePathSpec) -> bytes:
    """Build an actionable 404 JSON error for OpenAI Platform subpaths called with Codex OAuth."""
    clean = _clean_path(raw_target)
    payload = {
        "error": {
            "type": "unsupported_provider_path",
            "code": 404,
            "message": (
                "The ChatGPT Codex OAuth backend only supports POST /v1/responses, "
                "POST /v1/responses/compact, and GET /v1/models; "
                f"'{spec.template}' is an OpenAI Platform API endpoint "
                "and is not supported with a Codex OAuth bearer token."
            ),
            "path": clean,
            "method": method,
            "hint": (
                "Send an OpenAI Platform API key (Authorization: Bearer sk-...) "
                "to call this endpoint on api.openai.com."
            ),
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def ambiguous_provider_path_error(method: str, raw_target: str, spec: ResourcePathSpec) -> bytes:
    """Build an actionable 400 JSON error for shared /v1/files* requests with no vendor header."""
    clean = _clean_path(raw_target)
    payload = {
        "error": {
            "type": "ambiguous_provider_path",
            "code": 400,
            "message": (
                f"'{spec.template}' is shared across OpenAI, Anthropic, and Google, "
                "and no provider-identifying header was supplied."
            ),
            "path": clean,
            "method": method,
            "hint": (
                "Supply x-api-key or anthropic-version for Anthropic, "
                "Authorization: Bearer for OpenAI, x-goog-api-key (or ?key=) for Google, "
                "configure a custom provider or credential router, or send an absolute provider URL."
            ),
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def provider_path_mismatch_error(
    method: str,
    raw_target: str,
    spec: ResourcePathSpec,
    provider: str,
) -> bytes:
    """Build an actionable 400 JSON error when a short path belongs to another provider."""
    clean = _clean_path(raw_target)
    expected = ", ".join(sorted(spec.providers or ()))
    payload = {
        "error": {
            "type": "provider_path_mismatch",
            "code": 400,
            "message": (
                f"Path '{spec.template}' is only supported for provider(s) [{expected}], "
                f"not '{provider}'."
            ),
            "path": clean,
            "method": method,
            "hint": "Use credentials matching the destination provider or an absolute URL.",
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# Path rules of the proxy; excluded from the frozen public API snapshot.
__all__: list[str] = []
