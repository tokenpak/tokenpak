"""
TokenPak Provider Router

Routes requests to appropriate LLM providers (Anthropic, OpenAI, Google).
Handles provider detection, cost estimation, and URL construction.
"""

import hmac
import os
import posixpath
import re
from dataclasses import dataclass
from typing import Collection, Dict, Iterator, Mapping, Optional
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlsplit, urlunsplit

from tokenpak.core import shared_json
from tokenpak.core.provider_contracts import (
    ProviderSpec,
    builtin_intercept_hosts,
    builtin_provider_urls,
)
from tokenpak.models import estimate_cost
from tokenpak.proxy.url_credentials import (
    credential_vendor_hint,
    credential_vendor_mismatch,
    has_google_key,
    is_placeholder_credential,
    usable_key,
)

# Provider base URLs (derived from tokenpak.core.provider_contracts)
PROVIDER_URLS = builtin_provider_urls()

#: Starts of paths that only Google's Gemini API has. The last one is for files.
GOOGLE_PATHS = ("/v1beta/", "/v1alpha/", "/upload/v1")

# Hosts we intercept for logging/processing.
# Custom providers registered in config.yaml are added at startup by config.py.
INTERCEPT_HOSTS = builtin_intercept_hosts()

_DEFAULT_ENDPOINT_PORTS = {"http": 80, "https": 443}
_SENSITIVE_ENDPOINT_QUERY_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "apikey",
        "authorization",
        "key",
        "token",
    }
)


_NAMED_PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_LITERAL_TOKENPAK_KEY = "tokenpak"


def _has_ascii_control(value: str) -> bool:
    """True when *value* contains any ASCII control character (0x00–0x1F or 0x7F)."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def parse_named_provider_path(path: str) -> Optional[tuple[str, str]]:
    """Parse ``/p/<provider>/...`` into ``(provider_slug, stripped_upstream_path)``.

    Returns ``None`` if *path* is not under ``/p/``. Raises ``ValueError`` if
    *path* starts with ``/p/`` (or equals ``/p``) but carries a malformed
    provider slug, control characters, fragment, backslash, encoded slash,
    scheme-relative prefix, or path traversal segment.
    """
    if not path:
        return None
    raw_path, sep, query = path.partition("?")
    if raw_path != "/p" and not raw_path.startswith("/p/"):
        return None
    if _has_ascii_control(raw_path) or "\\" in raw_path or "#" in raw_path:
        raise ValueError("Forbidden character in named provider route path")
    if _has_ascii_control(query) or "#" in query:
        raise ValueError("Forbidden character in named provider route query")
    remainder = raw_path[3:] if raw_path.startswith("/p/") else ""
    if not remainder:
        raise ValueError("Named provider route requires a provider slug: /p/<provider>/...")
    slug, _, rest = remainder.partition("/")
    norm_slug = slug.strip().lower()
    if not _NAMED_PROVIDER_SLUG_RE.fullmatch(norm_slug):
        raise ValueError(f"Invalid provider slug {slug!r} in named provider route")
    if rest.startswith("/") or rest.startswith("@"):
        raise ValueError("Leading '//' or '@' is forbidden in named provider route")
    # Iteratively unquote each segment (up to 4 passes) to catch raw, double-,
    # and triple-encoded traversal, slashes, backslashes, or ASCII controls.
    for seg in rest.split("/"):
        cand = seg
        for _ in range(4):
            if cand in ("..", ".") or "/" in cand or "\\" in cand or _has_ascii_control(cand):
                raise ValueError(
                    "Path traversal, encoded slash, or control byte is forbidden in named provider route"
                )
            next_cand = unquote(cand)
            if next_cand == cand:
                break
            cand = next_cand
        else:
            if (
                cand in ("..", ".")
                or "/" in cand
                or "\\" in cand
                or _has_ascii_control(cand)
                or unquote(cand) != cand
            ):
                raise ValueError(
                    "Excessive percent-encoding or traversal is forbidden in named provider route"
                )
    upstream_path = f"/{rest}" if rest else "/"
    if sep:
        upstream_path = f"{upstream_path}?{query}"
    return norm_slug, upstream_path


def resolve_named_provider_url(spec: ProviderSpec, stripped_path: str) -> str:
    """Build the upstream target URL for a named provider route without duplicate ``/v1``.

    Delegates path joining and fixed-base query merging to
    :func:`_join_upstream_url` and pins the resulting scheme and authority to
    ``spec.base_url``.
    """
    url = _join_upstream_url(spec.base_url, stripped_path)
    parsed_base = urlparse(spec.base_url)
    parsed_url = urlparse(url)
    if (
        parsed_url.scheme.lower() != parsed_base.scheme.lower()
        or parsed_url.netloc.lower() != parsed_base.netloc.lower()
    ):
        raise ValueError("Named provider route cannot alter upstream scheme or host")
    return url


UPSTREAM_CREDENTIAL_HEADERS = frozenset(
    {
        "api-key",
        "anthropic-api-key",
        "authorization",
        "openai-api-key",
        "x-api-key",
        "x-goog-api-key",
    }
)


def _iter_credential_header_values(
    headers: Mapping[str, str],
) -> Iterator[tuple[str, str, str]]:
    """Yield ``(header_name, lower_name, raw_value)`` across every upstream credential header.

    Uses ``headers.get_all(...)`` when available (e.g. ``http.client.HTTPMessage``)
    so repeated headers of the same name are all inspected. Skips any
    ``Authorization`` header carrying TokenPak's own proxy-auth token
    (``TOKENPAK_PROXY_AUTH_TOKEN``), which authenticates the client to the proxy
    and is stripped before upstream forwarding.
    """
    from .proxy_auth import _is_proxy_credential

    seen_names: set[str] = set()
    get_all = getattr(headers, "get_all", None)
    for name in headers.keys():
        low = str(name).lower()
        if low not in UPSTREAM_CREDENTIAL_HEADERS or low in seen_names:
            continue
        seen_names.add(low)
        values = get_all(name) if callable(get_all) else [headers[name]]
        for val in values or ():
            raw = str(val).strip()
            if not raw:
                continue
            if low == "authorization" and _is_proxy_credential(raw):
                continue
            yield name, low, raw


def _extract_credential_token(low_header_name: str, raw_value: str) -> str:
    """Extract the credential token from a header value (stripping ``Bearer `` on Authorization)."""
    raw = raw_value.strip()
    if low_header_name == "authorization":
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    return raw


def is_literal_tokenpak_key(headers: Mapping[str, str], query_key: str = "") -> bool:
    """True when the caller sent the reserved literal ``tokenpak`` key sentinel."""
    if (query_key or "").strip().lower() == _LITERAL_TOKENPAK_KEY:
        return True
    for _, low, raw in _iter_credential_header_values(headers):
        if _extract_credential_token(low, raw).lower() == _LITERAL_TOKENPAK_KEY:
            return True
    return False


def has_ambiguous_literal_tokenpak_credentials(
    headers: Mapping[str, str],
    query_keys: Collection[str] = (),
) -> bool:
    """True when literal ``tokenpak`` is combined with any other non-empty credential.

    Inspects every upstream credential header in :data:`UPSTREAM_CREDENTIAL_HEADERS`
    (including repeated headers) plus every raw ``?key=`` query value.
    """
    has_literal = False
    has_other = False
    for qk in query_keys:
        val = str(qk).strip()
        if not val:
            continue
        if val.lower() == _LITERAL_TOKENPAK_KEY:
            has_literal = True
        else:
            has_other = True
    for _, low, raw in _iter_credential_header_values(headers):
        token = _extract_credential_token(low, raw)
        if not token:
            continue
        if token.lower() == _LITERAL_TOKENPAK_KEY:
            has_literal = True
        else:
            has_other = True
    return has_literal and has_other


def strip_literal_tokenpak_headers(fwd_headers: dict[str, str]) -> None:
    """Remove any literal ``tokenpak`` credential headers across all credential header names."""
    for name in list(fwd_headers.keys()):
        low = name.lower()
        if low not in UPSTREAM_CREDENTIAL_HEADERS:
            continue
        raw = str(fwd_headers[name]).strip()
        if _extract_credential_token(low, raw).lower() == _LITERAL_TOKENPAK_KEY:
            fwd_headers.pop(name, None)


def resolve_named_provider_credential(
    spec: ProviderSpec,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[tuple[str, str]]:
    """Resolve the configured API key for *spec* strictly from its own env var.

    Returns ``(header_name, header_value)`` or ``None`` if no usable non-placeholder
    key is set. Never falls back across providers and never reads subscription OAuth tokens.
    """
    if not spec.api_key_env:
        return None
    source = os.environ if env is None else env
    key = usable_key(source.get(spec.api_key_env))
    if not key or is_placeholder_credential(key):
        return None
    fmt = (spec.wire_format or "").strip().lower()
    if fmt == "anthropic-messages" or spec.name == "anthropic":
        return "x-api-key", key
    if fmt == "google-generative-ai" or spec.name == "google":
        return "x-goog-api-key", key
    return "Authorization", f"Bearer {key}"


def _normalize_endpoint_host(hostname: str) -> str:
    """Normalize a DNS/IP host for endpoint identity comparisons."""
    normalized = hostname.lower().rstrip(".")
    if not normalized:
        return ""
    try:
        return normalized.encode("idna").decode("ascii")
    except UnicodeError:
        return ""


def _endpoint_parts(value: str) -> tuple[str, str, int] | None:
    """Return ``(scheme, host, effective_port)`` for a safe HTTP endpoint.

    Userinfo and fragments are intentionally excluded from endpoint identity:
    accepting either would make credentials/log-only material part of routing.
    """
    candidate = str(value).strip()
    if not candidate or any(character.isspace() for character in candidate):
        return None
    try:
        parsed = urlsplit(candidate)
        scheme = parsed.scheme.lower()
        hostname = _normalize_endpoint_host(parsed.hostname or "")
        if (
            scheme not in _DEFAULT_ENDPOINT_PORTS
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or "#" in candidate
        ):
            return None
        port = parsed.port or _DEFAULT_ENDPOINT_PORTS[scheme]
    except (TypeError, ValueError):
        return None
    return scheme, hostname, port


def _endpoint_identity(value: str) -> str:
    """Return normalized ``scheme://host:effective-port`` or ``""``."""
    parts = _endpoint_parts(value)
    if parts is None:
        return ""
    scheme, hostname, port = parts
    rendered_host = f"[{hostname}]" if ":" in hostname else hostname
    return f"{scheme}://{rendered_host}:{port}"


def _normalize_configured_endpoint(value: str) -> tuple[str, str]:
    """Validate and canonicalize a configured custom-provider endpoint.

    The returned pair is ``(canonical_url, endpoint_identity)``. Query
    parameters are allowed for fixed gateway routing, but credential-shaped
    parameters are rejected because custom credentials belong in
    ``api_key_env`` and headers, not URLs that can enter logs.
    """
    candidate = str(value).strip()
    parts = _endpoint_parts(candidate)
    if parts is None:
        raise ValueError(
            "endpoint must be an absolute http(s) URL without userinfo, fragments, or whitespace"
        )
    parsed = urlsplit(candidate)
    scheme, hostname, effective_port = parts
    for key, _value in parse_qsl(parsed.query, keep_blank_values=True):
        normalized_key = key.lower().replace("-", "_")
        if normalized_key in _SENSITIVE_ENDPOINT_QUERY_KEYS:
            raise ValueError(
                f"endpoint query parameter {key!r} looks like a credential; use api_key_env"
            )

    rendered_host = f"[{hostname}]" if ":" in hostname else hostname
    explicit_port = parsed.port
    netloc = rendered_host
    if explicit_port is not None and explicit_port != _DEFAULT_ENDPOINT_PORTS[scheme]:
        netloc = f"{rendered_host}:{explicit_port}"
    path = parsed.path.rstrip("/")
    canonical = urlunsplit((scheme, netloc, path, parsed.query, ""))
    identity = f"{scheme}://{rendered_host}:{effective_port}"
    return canonical, identity


def _host_header_parts(value: str) -> tuple[str, int | None] | None:
    """Return normalized host and optional explicit port from a Host value."""
    candidate = str(value).strip()
    if not candidate or any(character.isspace() for character in candidate):
        return None
    try:
        parsed = urlsplit(f"//{candidate}")
        hostname = _normalize_endpoint_host(parsed.hostname or "")
        if not hostname or parsed.username is not None or parsed.password is not None:
            return None
        return hostname, parsed.port
    except (TypeError, ValueError):
        return None


def _is_proxy_auth_bearer(credential: str) -> bool:
    """Return True when *credential* matches the configured proxy auth token."""
    configured = os.environ.get("TOKENPAK_PROXY_AUTH_TOKEN", "").strip()
    if not configured or not credential:
        return False
    try:
        return hmac.compare_digest(credential.encode("utf-8"), configured.encode("utf-8"))
    except UnicodeEncodeError:
        return False


def _is_codex_oauth_authorization(headers: Dict[str, str]) -> bool:
    """Return true for a supplied Codex OAuth bearer rather than an API key.

    The token value is used only for in-memory route classification and is
    never copied into a route result or log record.

    Placeholder sentinels (``placeholder``, ``custom-local``, ``tokenpak``),
    recognized third-party API keys (``AIza...``, ``sk-ant-...``, ``xai-...``,
    ``gsk_...``, ``sk-or-...``, ``hf_...``), requests carrying Anthropic or
    Google auth headers, and TokenPak's own proxy-auth bearer are never
    classified as Codex subscription OAuth.
    """
    lower_headers = {key.lower(): value for key, value in headers.items()}
    if (
        lower_headers.get("x-api-key")
        or lower_headers.get("anthropic-version")
        or lower_headers.get("x-goog-api-key")
    ):
        return False
    authorization = lower_headers.get("authorization", "").strip()
    if not authorization.lower().startswith("bearer "):
        return False
    credential = authorization[7:].strip()
    if not credential or is_placeholder_credential(credential):
        return False
    if credential.lower().startswith("sk-"):
        return False
    if credential_vendor_hint(credential):
        return False
    if _is_proxy_auth_bearer(credential):
        return False
    return True


def normalize_hostname(value: str) -> str:
    """Return a lower-case hostname from a URL or Host-header value.

    Ports, userinfo, IPv6 brackets, and a terminal DNS dot are normalized by
    the parser.  Invalid or hostname-free values return an empty string.
    """
    candidate = str(value).strip()
    if not candidate:
        return ""
    try:
        parsed = urlsplit(
            candidate if "://" in candidate or candidate.startswith("//") else f"//{candidate}"
        )
        return _normalize_endpoint_host(parsed.hostname or "")
    except (TypeError, ValueError):
        return ""


def request_hostname(path: str, headers: Mapping[str, str]) -> str:
    """Resolve the destination hostname from absolute-form path or Host."""
    if "://" in path or path.startswith("//"):
        hostname = normalize_hostname(path)
        if hostname:
            return hostname
    for key, value in headers.items():
        if str(key).lower() == "host":
            return normalize_hostname(str(value))
    return ""


def should_intercept(url: str, hosts: Optional[Collection[str]] = None) -> bool:
    """Return True only for an exact hostname in *hosts* or the live registry."""
    hostname = normalize_hostname(url)
    intercept_hosts = INTERCEPT_HOSTS if hosts is None else hosts
    return bool(hostname) and hostname in {normalize_hostname(host) for host in intercept_hosts}


def _resolve_request_path(raw_path: str) -> str:
    """Resolve '.'/'..' segments before any path-scope decision is made.

    A scope or fixed-query decision made against the raw, unresolved path can
    be silently bypassed: the HTTP client that actually issues the outbound
    request normalizes dot-segments per RFC 3986 Sec 5.2.4 first, so
    '/v1/../admin/x' string-prefix-matches a '/v1' scope here while the
    request that is actually sent resolves to '/admin/x' -- a different,
    unscoped path, with the path-scoped credential still attached. Deciding
    scope against the resolved path closes that gap.
    """
    if not raw_path.startswith("/"):
        raw_path = "/" + raw_path
    resolved = posixpath.normpath(raw_path)
    if resolved == ".":
        resolved = "/"
    if not resolved.startswith("/"):
        # Unreachable for an absolute input under posixpath.normpath (excess
        # '..' clamps at root), kept as a defensive fail-closed backstop.
        raise ValueError(f"request path resolves outside the URL root: {raw_path!r}")
    return resolved


def _join_upstream_url(base_url: str, request_path: str) -> str:
    """Join a configured API base and reverse-proxy request path once.

    Fixed base-query fields win on conflicts; non-conflicting request fields
    are retained. Fragments are rejected because they are client-side URL
    material and must never be forwarded to an HTTP upstream.
    """
    base = urlsplit(base_url)
    request = urlsplit(request_path)
    if request.fragment:
        raise ValueError("request fragments are not valid upstream HTTP targets")
    base_path = base.path.rstrip("/")
    incoming_path = _resolve_request_path(request.path or "/")

    if not base_path:
        joined_path = incoming_path
    else:
        # Custom endpoints commonly end in /v1 while clients send a path that
        # also begins /v1.  Preserve any earlier gateway prefix but do not
        # duplicate the shared terminal API segment.
        terminal = "/" + base_path.rsplit("/", 1)[-1]
        if incoming_path == terminal or incoming_path.startswith(terminal + "/"):
            joined_path = base_path + incoming_path[len(terminal) :]
        elif incoming_path == base_path or incoming_path.startswith(base_path + "/"):
            joined_path = incoming_path
        else:
            joined_path = f"{base_path}/{incoming_path.lstrip('/')}"

    base_query = parse_qsl(base.query, keep_blank_values=True)
    request_query = parse_qsl(request.query, keep_blank_values=True)
    fixed_keys = {key for key, _value in base_query}
    merged_query = base_query + [pair for pair in request_query if pair[0] not in fixed_keys]
    return urlunsplit(
        (base.scheme, base.netloc, joined_path, urlencode(merged_query, doseq=True), "")
    )


@dataclass
class RouteResult:
    """Result of routing a request."""

    provider: str  # "anthropic", "openai", "openai-codex", "google", "unknown"
    base_url: str
    full_url: str
    should_intercept: bool  # Whether to apply compression/logging
    model: str
    auth_type: str = "apikey"  # "apikey" | "oauth" | "none"
    is_codex: bool = False  # True for Codex subscription models
    skip_cache_keying: bool = False  # True for OAuth (token may expire)


class ProviderRouter:
    """
    Routes requests to appropriate LLM providers.

    Detection priority:
    1. Explicit path patterns (/v1/messages → Anthropic, /v1/chat/completions → OpenAI)
    2. Header presence (x-api-key → Anthropic, Bearer → OpenAI)
    3. Request body model field
    """

    def __init__(
        self,
        custom_urls: Optional[Dict[str, str]] = None,
        custom_hosts: Optional[Dict[str, str]] = None,
    ):
        """
        Initialize router with optional custom provider URLs.

        Args:
            custom_urls: Override default provider URLs (e.g., for proxies)
        """
        self.provider_urls = {**PROVIDER_URLS}
        if custom_urls:
            self.provider_urls.update(custom_urls)
        self.custom_endpoints: dict[str, str] = {}
        authority_candidates: dict[tuple[str, int], set[str]] = {}
        host_candidates: dict[str, set[str]] = {}
        for raw_endpoint, provider in (custom_hosts or {}).items():
            if provider not in self.provider_urls:
                continue
            identity = _endpoint_identity(raw_endpoint)
            if not identity:
                # Backward-compatible constructor input: callers historically
                # supplied a bare hostname. Bind it to that provider's own
                # configured base URL so the route still gains scheme/port
                # identity instead of falling back to hostname-only matching.
                base_identity = _endpoint_identity(self.provider_urls[provider])
                if normalize_hostname(raw_endpoint) != normalize_hostname(
                    self.provider_urls[provider]
                ):
                    continue
                identity = base_identity
            parts = _endpoint_parts(identity)
            if not identity or parts is None:
                continue
            _scheme, hostname, port = parts
            self.custom_endpoints[identity] = provider
            authority_candidates.setdefault((hostname, port), set()).add(provider)
            host_candidates.setdefault(hostname, set()).add(provider)

        self._custom_authorities = {
            authority: next(iter(providers))
            for authority, providers in authority_candidates.items()
            if len(providers) == 1
        }
        self.custom_hosts = {
            hostname: next(iter(providers))
            for hostname, providers in host_candidates.items()
            if len(providers) == 1
        }

    def _custom_provider_for_request(self, path: str, headers: Mapping[str, str]) -> str | None:
        """Resolve a custom route without collapsing distinct endpoint ports."""
        if "://" in path:
            return self.custom_endpoints.get(_endpoint_identity(path))

        host_value = next(
            (str(value) for key, value in headers.items() if str(key).lower() == "host"),
            "",
        )
        host_parts = _host_header_parts(host_value)
        if host_parts is None:
            return None
        hostname, explicit_port = host_parts
        if explicit_port is not None:
            return self._custom_authorities.get((hostname, explicit_port))
        return self.custom_hosts.get(hostname)

    def route(
        self,
        path: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
    ) -> RouteResult:
        """
        Route a request to the appropriate provider.

        Args:
            path: Request path (may be full URL or just path)
            headers: Request headers
            body: Optional request body (for model detection)

        Returns:
            RouteResult with provider info and full URL

        Raises:
            ValueError: If Content-Length header doesn't match actual body size.
        """
        # Validate Content-Length before doing any routing work — only when body
        # is actually provided to this call (body=None means caller omitted it
        # for routing purposes; skip validation in that case).
        lower_headers = {k.lower(): v for k, v in headers.items()}
        content_length_str = lower_headers.get("content-length")
        if content_length_str is not None and body is not None:
            try:
                declared = int(content_length_str)
            except (ValueError, TypeError):
                raise ValueError(f"Invalid Content-Length header value: {content_length_str!r}")
            actual = len(body)
            if declared != actual:
                raise ValueError(
                    f"Content-Length mismatch: header says {declared}, body is {actual} bytes"
                )

        # Check if it's already a full URL
        if path.startswith("http"):
            parsed = urlparse(path)
            provider = self._custom_provider_for_request(
                path, headers
            ) or self._detect_provider_from_host(parsed.netloc)
            mismatch = credential_vendor_mismatch(headers, provider, target_url=path)
            if mismatch:
                raise ValueError(mismatch)
            model = self._request_model(path, body)
            from .oauth import analyze_request as _analyze_oauth

            _oauth_ctx = _analyze_oauth(parsed.path, headers, model)
            return RouteResult(
                provider=provider,
                base_url=f"{parsed.scheme}://{parsed.netloc}",
                full_url=path,
                should_intercept=should_intercept(path),
                model=model,
                auth_type=_oauth_ctx.auth_type,
                is_codex=_oauth_ctx.is_codex,
                skip_cache_keying=_oauth_ctx.skip_cache_keying,
            )

        # Reverse proxy mode - determine provider from headers/path
        provider = self._custom_provider_for_request(path, headers) or self._detect_provider(
            path, headers, body
        )
        mismatch = credential_vendor_mismatch(headers, provider, target_url=path)
        if mismatch:
            raise ValueError(mismatch)
        route_path = path.split("?", 1)[0]
        if provider == "openai":
            if "/v1/responses" in route_path and "openai-responses" in self.provider_urls:
                base_url = self.provider_urls["openai-responses"]
            elif "/chat/completions" in route_path and "openai-chat" in self.provider_urls:
                base_url = self.provider_urls["openai-chat"]
            else:
                base_url = self.provider_urls["openai"]
        else:
            base_url = self.provider_urls.get(provider, self.provider_urls["anthropic"])
        model = self._request_model(path, body)
        from .oauth import analyze_request as _analyze_oauth

        _oauth_ctx = _analyze_oauth(path, headers, model)
        upstream_path = path
        if provider == "openai-codex" and path.split("?", 1)[0] == "/v1/responses":
            suffix = "?" + path.split("?", 1)[1] if "?" in path else ""
            upstream_path = "/codex/responses" + suffix
        elif provider == "openai-codex" and path.split("?", 1)[0] == "/v1/models":
            suffix = "?" + path.split("?", 1)[1] if "?" in path else ""
            upstream_path = "/codex/models" + suffix
        full_url = (
            _join_upstream_url(base_url, upstream_path)
            if provider.startswith("custom-")
            else base_url + upstream_path
        )
        return RouteResult(
            provider=provider,
            base_url=base_url,
            full_url=full_url,
            should_intercept=True,  # Reverse proxy always intercepts
            model=model,
            auth_type=_oauth_ctx.auth_type,
            is_codex=_oauth_ctx.is_codex,
            skip_cache_keying=_oauth_ctx.skip_cache_keying,
        )

    def _detect_provider_from_host(self, host: str) -> str:
        """Detect provider from hostname."""
        host_lower = normalize_hostname(host)
        if host_lower == "anthropic.com" or host_lower.endswith(".anthropic.com"):
            return "anthropic"
        elif host_lower == "chatgpt.com" or host_lower.endswith(".chatgpt.com"):
            return "openai-codex"
        elif host_lower == "openai.com" or host_lower.endswith(".openai.com"):
            return "openai"
        elif (
            host_lower == "googleapis.com"
            or host_lower.endswith(".googleapis.com")
            or host_lower == "google.com"
            or host_lower.endswith(".google.com")
        ):
            return "google"
        return "unknown"

    def _detect_provider(
        self,
        path: str,
        headers: Dict[str, str],
        body: Optional[bytes] = None,
    ) -> str:
        """Detect provider from path, headers, and body.

        Detection priority:
        1. Path patterns (/v1beta/ → google, /v1/messages → anthropic,
           /v1/responses → openai-codex, a Gemini operation such as
           ``/models/<model>:countTokens`` → google).
           Every path pattern is read from the path, never from the query.
        2. Anthropic-specific headers (x-api-key, anthropic-version)
        3. Body model name (claude → anthropic, codex → openai-codex, gpt → openai)
        4. Bearer token presence (non-Google Bearer → openai)
        5. An x-goog-api-key header or a ``key`` parameter → google, so that
           they never override 1 to 4
        6. Default: anthropic
        """
        # Path-based detection (highest priority). The query is not the path:
        # text after ``?`` never selects a provider.
        route_path = path.split("?", 1)[0]
        if route_path.startswith(GOOGLE_PATHS):
            # Also ``/v1beta/openai/chat/completions``, Google's copy of the
            # OpenAI API: a Google key must never go to another provider.
            return "google"
        if "/v1/messages" in route_path:
            return "anthropic"
        if "/codex/responses" in route_path or "/v1/codex/responses" in route_path:
            # ChatGPT Codex backend path (OpenClaw's tokenpak-openai-codex
            # provider posts here). Proxy injects the JWT from
            # ~/.codex/auth.json and rewrites to chatgpt.com/backend-api.
            return "openai-codex"
        if "/v1/responses" in route_path:
            # The same Responses path is used by both OpenAI API-key clients
            # and Codex subscription clients.  Preserve API-key traffic on
            # api.openai.com; only an OAuth bearer selects the ChatGPT backend.
            return "openai-codex" if _is_codex_oauth_authorization(headers) else "openai"
        if "/chat/completions" in route_path:
            return "openai"
        if "/models/" in route_path and (
            "generateContent" in route_path or _gemini_operation(route_path) in _GEMINI_OPERATIONS
        ):
            return "google"

        # Anthropic-specific header detection
        lower_headers = {k.lower(): v for k, v in headers.items()}
        if lower_headers.get("x-api-key") or lower_headers.get("anthropic-version"):
            return "anthropic"

        # Body-based detection (model name patterns)
        if body:
            model = self._extract_model(body)
            if model.startswith("claude"):
                return "anthropic"
            if "codex" in model.lower():
                return "openai-codex"
            if model.startswith("gpt") or model.startswith("o1") or model.startswith("o3"):
                return "openai"
            if model.startswith("gemini"):
                return "google"

        # Header-based detection (lower priority than path/body)
        auth = lower_headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            vendor_hint = credential_vendor_hint(auth)
            if vendor_hint == "anthropic":
                return "anthropic"
            if vendor_hint == "google" or "google" in route_path.lower():
                return "google"
            if route_path == "/v1/models" and _is_codex_oauth_authorization(headers):
                # Model-catalog listing with a subscription OAuth bearer.
                # The API-platform models endpoint rejects subscription
                # scope, so list from the ChatGPT backend catalog instead.
                return "openai-codex"
            return "openai"

        # Google's key decides only when nothing above did.
        if lower_headers.get("x-goog-api-key") or has_google_key(path):
            return "google"

        # Default to Anthropic (most common reverse-proxy use case)
        return "anthropic"

    def _request_model(self, path: str, body: Optional[bytes]) -> str:
        """The model of the body, or the one that a Gemini URL names."""
        model = self._extract_model(body) if body else "unknown"
        return path_model(path) or model if model == "unknown" else model

    def _extract_model(self, body: bytes) -> str:
        """Extract model name from request body.

        Only a text ``model`` in a JSON object counts; any other body reads
        as ``"unknown"``.
        """
        try:
            data = shared_json.read(body)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return "unknown"
        model = data.get("model", "unknown") if isinstance(data, dict) else "unknown"
        return model if isinstance(model, str) else "unknown"


#: Gemini model operations, read after the last ``:`` of a ``/models/`` path.
#: ``generateContent`` and ``streamGenerateContent`` are also matched anywhere
#: in the path, as before.
_GEMINI_OPERATIONS = frozenset(
    {"streamGenerateContent", "countTokens", "embedContent", "batchEmbedContents"}
)


def _gemini_operation(route_path: str) -> str:
    """The operation of a ``/models/<model>:<operation>`` path, else ``""``."""
    segment = route_path.rsplit("/", 1)[-1]
    return segment.rsplit(":", 1)[1] if ":" in segment else ""


def path_model(url: str) -> str:
    """The model of a URL such as ``/v1beta/models/<model>:generateContent``, or ``""``."""
    found = re.search(r"/models/([^/:]+):\w+$", urlsplit(url).path)
    return unquote(found[1]) if found else ""


def get_model_tier(model: str) -> str:
    """
    Get the tier (pricing category) for a model.

    Returns: "premium", "standard", "economy", or "unknown"
    """
    model_lower = model.lower()

    if (
        any(x in model_lower for x in ["opus", "gpt-4-turbo", "gpt-4"])
        and "mini" not in model_lower
    ):
        return "premium"
    elif (
        any(x in model_lower for x in ["sonnet", "gpt-4o", "gemini-1.5-pro"])
        and "mini" not in model_lower
    ):
        return "standard"
    elif any(x in model_lower for x in ["haiku", "mini", "gpt-3.5", "gemini-pro"]):
        return "economy"

    return "unknown"


# ---------------------------------------------------------------------------
# Vault retrieval helpers — re-exported here for proxy-layer consumers
# ---------------------------------------------------------------------------
# These functions provide cache-stable BM25 retrieval injection used by the
# proxy to keep prompt structures byte-identical across repeated requests.

from tokenpak.vault.search import (  # noqa: E402
    DEFAULT_MAX_TOKENS,
    RETRIEVED_CONTEXT_HEADER,
    inject_retrieved_context,
    measure_injection_consistency,
    sort_retrieval_results,
)

__all__ = [
    "ProviderRouter",
    "RouteResult",
    "estimate_cost",
    "get_model_tier",
    "sort_retrieval_results",
    "inject_retrieved_context",
    "measure_injection_consistency",
    "RETRIEVED_CONTEXT_HEADER",
    "DEFAULT_MAX_TOKENS",
]
