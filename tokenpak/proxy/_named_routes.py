# SPDX-License-Identifier: Apache-2.0
"""Named provider routes: ``/p/<provider>/<path>`` goes to that configured provider.

The name selects a provider of :class:`ProviderRegistry`. It selects nothing
else: the router builds the address, and the request then takes the same plan,
guard and admission path as any other. The name is no approval, and it says
nothing about whether a person waits for the answer.
"""

from __future__ import annotations

__all__: list[str] = []

import hashlib
import json
import re
from collections import Counter
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, unquote_plus, urlsplit

from tokenpak.core.provider_contracts import BUILTIN_PROVIDER_SPECS, ProviderRegistry
from tokenpak.proxy.proxy_auth import _is_proxy_credential
from tokenpak.proxy.url_credentials import (
    CREDENTIAL_HEADERS,
    CREDENTIAL_QUERY_KEYS,
    _name,
    _strip_bearer,
    has_duplicate_auth_headers,
    is_placeholder_credential,
)

if TYPE_CHECKING:
    from tokenpak.proxy.custom_providers import CustomProvider
    from tokenpak.proxy.router import ProviderRouter

_PREFIX = "/p/"
#: Before the prefix in :attr:`NamedRoute.sent`, for a request to the model gateway.
_GATEWAY = "/gateway"
#: Endpoints of the proxy itself, below a path of Anthropic. No provider has them.
_LOCAL_TOOLS = frozenset(
    f"/v1/messages/{name}" for name in ("forecast", "reroute", "session-economics")
)


class _Refused(Exception):
    """The route is not one configured provider with one credential."""

    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__(message)
        self.status, self.kind = status, kind


@dataclass(frozen=True)
class NamedRoute:
    """The provider that the client named, and the path below the name."""

    provider: str  # As the router and the receipts name it, such as ``custom-west``.
    path: str
    subscription: bool
    wire_format: str
    gateway: bool = False  # The client named the provider in the model, not in the path.

    @property
    def sent(self) -> str:
        """The address for a hold: two spellings of one name are one route."""
        way = _GATEWAY if self.gateway else ""
        return f"{way}{_PREFIX}{quote(self.provider, safe='')}{self.path}"


def _one_slash(target: str) -> str:
    """*target* as ``http.server`` gives it to the worker, with one slash at its start."""
    return "/" + target.lstrip("/") if target.startswith("//") else target


def is_named(path: str) -> bool:
    return path.startswith(_PREFIX) or path.partition("?")[0] == "/p"


def _split(target: str) -> tuple[str, str]:
    """The provider name and the path below it, with its query."""
    raw, mark, query = target.partition("?")
    slug, _, rest = raw[len(_PREFIX) :].partition("/")
    return slug, f"/{rest}{mark}{query}"


def path_below(path: str) -> str:
    """The path that the provider gets, for a named route and for any other."""
    return _split(path)[1] if is_named(path) else path


def is_messages(path: str) -> bool:
    """Whether the listener counts *path* as a request to the Messages API.

    The configured address of a named provider can hold a part of the endpoint
    path, such as ``/v1``, so the client can leave that part out.
    """
    path = _one_slash(path)
    if not is_named(path):
        return path.startswith("/v1/messages")
    from tokenpak.proxy.router import normal_path

    return "/messages" in normal_path(path_below(path).partition("?")[0])


def scope(sent: str, upstream: str = "") -> str:
    """A mark for the route in :attr:`NamedRoute.sent` and its address, or ``""``.

    The address counts whole: a parameter such as ``?team=blue`` can select where
    the request goes, and nothing here can tell whose parameter it was.
    It is a digest, so that it can stay with a hold whose address is removed.
    The mark of a mark is the mark itself: no provider name starts with ``#``.
    A request to the model gateway keeps its prefix, so its marks are its own.
    """
    if sent.startswith(_GATEWAY + _PREFIX):
        return _GATEWAY + scope(sent[len(_GATEWAY) :], upstream)
    if not sent.startswith(_PREFIX):
        return ""
    if sent.startswith(_PREFIX + "#"):
        return sent
    route = json.dumps([sent, upstream])
    return f"{_PREFIX}#{hashlib.sha256(route.encode()).hexdigest()}"


class NamedRoutes:
    """The names that this proxy process accepts. A later config change adds none."""

    def __init__(self, custom: Sequence[CustomProvider], router: ProviderRouter) -> None:
        from tokenpak.proxy.custom_providers import build_provider_registry

        self._router = router
        bare = Counter(provider.name.strip().lower() for provider in custom)
        specs = [provider.to_provider_spec() for provider in custom]
        # Each name counts once per provider that has it, also as an alias.
        claims = Counter(
            name
            for spec in (*BUILTIN_PROVIDER_SPECS, *specs)
            for name in {spec.name.lower(), *(alias.lower() for alias in spec.aliases)}
        )
        self._ambiguous = {name for name, count in claims.items() if count > 1}
        # The registry refuses two providers that differ only in upper and lower case.
        self._registry: ProviderRegistry = build_provider_registry(
            [provider for provider in custom if bare[provider.name.strip().lower()] == 1]
        )
        self._router_names = {
            spec.name: f"custom-{provider.name}" for spec, provider in zip(specs, custom)
        }

    def resolve(self, target: str, headers: MutableMapping[str, str]) -> NamedRoute:
        """The route of *target*, or :class:`_Refused`.

        Placeholder credentials leave *headers*, so that the configured
        credential of the named provider applies, or none does.
        """
        slug, path = _split(target)
        name = unquote(slug).lower()
        if name in self._ambiguous:
            raise _Refused(
                400,
                "ambiguous_provider_route",
                f"More than one provider has the name '{name}'. Rename the configured one. "
                f"If the other one is built in, '/p/custom-{name}/' also names yours.",
            )
        spec = self._registry.get(name) if name == name.strip() else None
        if spec is None:
            raise _Refused(
                404,
                "unknown_provider",
                "No provider with this name was configured when the proxy started.",
            )
        provider = self._router_names.get(spec.name, spec.name)
        if "%" in path.partition("?")[0]:
            # The router and the provider could read two endpoints in it, and the
            # path of a supported client has no character that needs it.
            raise _Refused(
                404,
                "unsupported_path",
                "The path below the provider name has a percent-encoded character.",
            )
        if path.partition("?")[0] in _LOCAL_TOOLS:
            raise _Refused(
                404,
                "unsupported_path",
                "This path is a tool of the proxy. Send it without the provider name.",
            )
        self._check_host(provider, headers)
        self._check_credentials(path, headers)
        return NamedRoute(provider, path, spec.is_subscription_backend, spec.wire_format)

    def check_address(self, route: NamedRoute, url: str) -> None:
        """Refuse when the address of the route belongs to another configured provider.

        The credential and the receipt follow the address. A custom provider can
        have the address of a built-in one, for example for a second account.
        """
        owner = self._router._custom_provider_for_request(url, {}) or ""
        if owner.startswith("custom-") and owner != route.provider:
            raise _Refused(
                400,
                "ambiguous_provider_route",
                f"The address of '{route.provider}' is also the one of '{owner}'. "
                "Use the name of that provider, or remove it from the configuration.",
            )

    def _check_host(self, provider: str, headers: MutableMapping[str, str]) -> None:
        owner = self._router._custom_provider_for_request("/", headers)
        if owner and owner != provider:
            raise _Refused(
                400,
                "ambiguous_provider_route",
                f"The path names '{provider}', but the Host header names '{owner}'.",
            )

    @staticmethod
    def _check_credentials(path: str, headers: MutableMapping[str, str]) -> None:
        duplicate = has_duplicate_auth_headers(headers)
        if duplicate:  # Before the removal below, which takes every line of a name.
            raise _Refused(
                400,
                "duplicate_credential_header",
                f"Duplicate authentication header {duplicate!r} is not allowed.",
            )
        found: set[str] = set()
        for name, value in list(headers.items()):
            if name.lower() not in CREDENTIAL_HEADERS or _is_proxy_credential(str(value)):
                continue
            if is_placeholder_credential(value):
                if name in headers:
                    del headers[name]
            else:
                found.add(_strip_bearer(value))
        for part in re.split(r"[&;]", urlsplit(path).query):
            if _name(part) in CREDENTIAL_QUERY_KEYS:
                found.add(unquote_plus(part.partition("=")[2]).strip())
        if len(found) > 1 or any(map(is_placeholder_credential, found)):
            raise _Refused(
                400,
                "ambiguous_credential",
                "The request has more than one credential, or a placeholder in its URL. "
                "Send one credential, or none to use the configured key.",
            )
