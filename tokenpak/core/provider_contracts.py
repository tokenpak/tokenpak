# SPDX-License-Identifier: Apache-2.0
"""Unified provider registry contracts shared across core, routing, and proxy.

Single source of truth for built-in and ``config.yaml`` custom provider
metadata (canonical base URL, wire format, hostname, credential env var,
and subscription-backend classification). Never stores raw secret values.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional
from urllib.parse import urlsplit


def _extract_hostname(base_url: str) -> str:
    parsed = urlsplit(base_url.strip())
    return (parsed.hostname or "").lower().rstrip(".")


@dataclass(frozen=True)
class ProviderSpec:
    """Immutable metadata describing one upstream LLM provider."""

    name: str
    base_url: str
    wire_format: str
    api_key_env: str = ""
    is_custom: bool = False
    is_subscription_backend: bool = False
    aliases: tuple[str, ...] = ()
    extra: Mapping[str, object] = field(default_factory=dict)

    @property
    def hostname(self) -> str:
        """Normalized lowercase hostname parsed from ``base_url``."""
        return _extract_hostname(self.base_url)


BUILTIN_PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        name="anthropic",
        base_url="https://api.anthropic.com",
        wire_format="anthropic-messages",
        api_key_env="ANTHROPIC_API_KEY",
        is_custom=False,
        is_subscription_backend=False,
    ),
    ProviderSpec(
        name="openai",
        base_url="https://api.openai.com",
        wire_format="openai-chat",
        api_key_env="OPENAI_API_KEY",
        is_custom=False,
        is_subscription_backend=False,
    ),
    ProviderSpec(
        name="openai-codex",
        base_url="https://chatgpt.com/backend-api",
        wire_format="openai-responses",
        api_key_env="",
        is_custom=False,
        is_subscription_backend=True,
        aliases=("codex",),
    ),
    ProviderSpec(
        name="google",
        base_url="https://generativelanguage.googleapis.com",
        wire_format="google-generative-ai",
        api_key_env="GOOGLE_API_KEY",
        is_custom=False,
        is_subscription_backend=False,
        aliases=("gemini",),
    ),
)


_AMBIGUOUS_HOST = object()


class ProviderRegistry:
    """Unified lookup over built-in and user-configured custom providers."""

    def __init__(self, specs: Iterable[ProviderSpec] = BUILTIN_PROVIDER_SPECS) -> None:
        self._by_name: dict[str, ProviderSpec] = {}
        self._aliases: dict[str, str] = {}
        self._by_host: dict[str, object] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ProviderSpec, *, override: bool = False) -> None:
        """Register *spec* by canonical name, aliases, and hostname."""
        key = spec.name.strip().lower()
        if not key:
            raise ValueError("ProviderSpec.name must be non-empty")
        if not override and key in self._by_name:
            raise ValueError(f"Provider {key!r} is already registered")
        self._by_name[key] = spec
        if override:
            self._rebuild_indexes()
        else:
            for alias in spec.aliases:
                norm_alias = alias.strip().lower()
                if (
                    norm_alias
                    and norm_alias not in self._by_name
                    and norm_alias not in self._aliases
                ):
                    self._aliases[norm_alias] = key
            host = spec.hostname
            if host:
                existing = self._by_host.get(host)
                if existing is None:
                    self._by_host[host] = spec
                elif isinstance(existing, ProviderSpec) and existing.name.strip().lower() != key:
                    self._by_host[host] = _AMBIGUOUS_HOST

    def _rebuild_indexes(self) -> None:
        """Rebuild ``_aliases`` and ``_by_host`` from current ``_by_name`` specs."""
        rebuilt_aliases: dict[str, str] = {}
        rebuilt_hosts: dict[str, object] = {}
        for name, current in self._by_name.items():
            for alias in current.aliases:
                norm_alias = alias.strip().lower()
                if (
                    norm_alias
                    and norm_alias not in self._by_name
                    and norm_alias not in rebuilt_aliases
                ):
                    rebuilt_aliases[norm_alias] = name
            host = current.hostname
            if host:
                existing = rebuilt_hosts.get(host)
                if existing is None:
                    rebuilt_hosts[host] = current
                elif isinstance(existing, ProviderSpec) and existing.name.strip().lower() != name:
                    rebuilt_hosts[host] = _AMBIGUOUS_HOST
        self._aliases = rebuilt_aliases
        self._by_host = rebuilt_hosts

    def get(self, name: str) -> Optional[ProviderSpec]:
        """Look up a provider by canonical name or alias (case-insensitive)."""
        key = (name or "").strip().lower()
        if not key:
            return None
        if key in self._by_name:
            return self._by_name[key]
        canonical = self._aliases.get(key)
        return self._by_name.get(canonical) if canonical is not None else None

    def resolve_host(self, hostname: str) -> Optional[ProviderSpec]:
        """Look up a provider by exact normalized hostname; returns None if ambiguous."""
        host = (hostname or "").strip().lower().rstrip(".")
        if not host:
            return None
        found = self._by_host.get(host)
        return found if isinstance(found, ProviderSpec) else None

    def all_specs(self) -> tuple[ProviderSpec, ...]:
        """Return all registered provider specs in insertion order."""
        return tuple(self._by_name.values())

    def provider_urls(self) -> dict[str, str]:
        """Return ``{name: base_url}`` mapping for all registered providers."""
        return {name: spec.base_url for name, spec in self._by_name.items()}

    def intercept_hosts(self) -> set[str]:
        """Return the set of hostnames belonging to registered providers."""
        return {spec.hostname for spec in self._by_name.values() if spec.hostname}

    def with_overrides(self, url_overrides: Mapping[str, str]) -> "ProviderRegistry":
        """Return a new registry with explicit upstream base URL overrides applied."""
        reg = ProviderRegistry(self.all_specs())
        for name, base_url in url_overrides.items():
            existing = reg.get(name)
            if existing is None or not base_url:
                continue
            updated = ProviderSpec(
                name=existing.name,
                base_url=str(base_url).rstrip("/"),
                wire_format=existing.wire_format,
                api_key_env=existing.api_key_env,
                is_custom=existing.is_custom,
                is_subscription_backend=existing.is_subscription_backend,
                aliases=existing.aliases,
                extra=existing.extra,
            )
            reg.register(updated, override=True)
        return reg


def builtin_provider_urls() -> dict[str, str]:
    """Return canonical ``{provider_name: base_url}`` for built-in providers."""
    return {spec.name: spec.base_url for spec in BUILTIN_PROVIDER_SPECS}


def builtin_intercept_hosts() -> set[str]:
    """Return canonical hostnames intercepted for built-in providers."""
    return {spec.hostname for spec in BUILTIN_PROVIDER_SPECS if spec.hostname}


__all__ = [
    "BUILTIN_PROVIDER_SPECS",
    "ProviderRegistry",
    "ProviderSpec",
    "builtin_intercept_hosts",
    "builtin_provider_urls",
]
