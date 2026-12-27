# SPDX-License-Identifier: Apache-2.0
"""The model gateway: one base URL, ``/gateway/v1``, for models of several providers.

It exists only when ``config.yaml`` has a list of models::

    gateway:
      models:
        - openai/gpt-4o
        - my-provider/llama-3.3-70b

A model has the name ``<provider>/<model>``. The part before the first slash
selects the provider, as the path of a named route does, and the provider gets
the rest as the name of its model. :class:`NamedRoutes` decides about the
provider and the credential. The gateway adds only the list, and the rule that
one client key does not go to a provider that it does not belong to.
"""

from __future__ import annotations

__all__: list[str] = []

import copy
import json
import logging
from collections.abc import MutableMapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from tokenpak.proxy._dashboard_access import is_from_web_page
from tokenpak.proxy._named_routes import NamedRoute, NamedRoutes, _Refused
from tokenpak.proxy._sdk_transforms import _items, _request
from tokenpak.proxy.passthrough import validate_auth
from tokenpak.proxy.provider_paths import _fitting_headers
from tokenpak.proxy.proxy_auth import _is_proxy_credential
from tokenpak.proxy.url_credentials import (
    BUILT_IN_VENDORS,
    CREDENTIAL_HEADERS,
    credential_vendor_hint,
)

if TYPE_CHECKING:
    from email.message import Message

    from tokenpak.proxy.custom_providers import CustomProvider
    from tokenpak.proxy.router import ProviderRouter

logger = logging.getLogger(__name__)

_ROOT = "/gateway"
_CATALOG = "/v1/models"
_INFERENCE = ("/v1/chat/completions", "/v1/responses")
_WIRE_FORMATS = frozenset({"openai-chat", "openai-responses"})


@dataclass(frozen=True)
class _Model:
    id: str
    provider: str  # As the owner wrote it in the list.
    name: str  # As the provider knows it.

    def target(self, path: str) -> str:
        return f"/p/{quote(self.provider, safe='')}{path}"


def configured_models() -> object:
    """``gateway.models`` of the configuration, not checked."""
    from tokenpak.core.config_loader import load_config

    config = load_config()
    section = config.get("gateway") if isinstance(config, dict) else None
    if section is None:
        return None
    if not isinstance(section, dict):
        logger.warning("gateway: the section is not a mapping. There is no model gateway.")
        return None
    return section.get("models")


def is_gateway(target: str) -> bool:
    path = target.partition("?")[0]
    return path == _ROOT or path.startswith(f"{_ROOT}/")


def path_below(target: str) -> str:
    """The path that the provider gets."""
    return target[len(_ROOT) :]


class ModelGateway:
    """The models that this proxy process serves. A later config change adds none."""

    def __init__(
        self,
        models: object,
        named: NamedRoutes,
        router: ProviderRouter,
        custom: Sequence[CustomProvider],
    ) -> None:
        self._named, self._router = named, router
        self._custom = {f"custom-{provider.name}": provider for provider in custom}
        self.models: dict[str, _Model] = {}
        if models is not None and not isinstance(models, list):
            logger.warning("gateway: 'models' is not a list. There is no model gateway.")
            return
        for number, value in enumerate(models or [], start=1):
            try:
                model = self._read(value)
            except (_Refused, ValueError) as exc:
                logger.warning("gateway: model %d is left out: %s", number, exc)
                continue
            self.models[model.id] = model

    def _read(self, value: object) -> _Model:
        provider, _, name = value.partition("/") if isinstance(value, str) else ("", "", "")
        if not provider or not name or not value.isprintable() or value != value.strip():
            raise ValueError("Write it as <provider>/<model>.")
        model = _Model(value, provider, name)
        for path in _INFERENCE:
            # The rules of a request, so that the list has no model that they refuse.
            route = self._named.resolve(model.target(path), {})
            if route.subscription or route.wire_format not in _WIRE_FORMATS:
                raise ValueError("The provider has no OpenAI API with an API key.")
            url = self._router._route_to(route.provider, path, {}).full_url
            self._named.check_address(route, url)
        return model

    def method_of(self, target: str) -> str:
        """``GET`` for the list of models and ``POST`` for inference, or :class:`_Refused`."""
        path, _, query = path_below(target).partition("?")
        if path == _CATALOG:
            return "GET"
        if path not in _INFERENCE:
            raise _Refused(404, "unsupported_path", "The model gateway has no such endpoint.")
        if query:
            # It could have a second credential, and the OpenAI API has no query here.
            raise _Refused(
                400, "unsupported_query", "An inference request to the model gateway has no query."
            )
        return "POST"

    def catalog(self, headers: Message) -> dict[str, object]:
        """The models that a request with these *headers* can use."""
        data = []
        for model in self.models.values():
            if any(self._can_use(model, path, headers) for path in _INFERENCE):
                data.append(
                    {"id": model.id, "object": "model", "created": 0, "owned_by": model.provider}
                )
        return {"object": "list", "data": data}

    def _can_use(self, model: _Model, path: str, headers: Message) -> bool:
        try:
            self._resolve(model, path, copy.copy(headers))
        except _Refused:
            return False
        return True

    def route(
        self, target: str, headers: MutableMapping[str, str], body: bytes
    ) -> tuple[NamedRoute, bytes]:
        """The route for *body*, and the body with the model name of the provider."""
        try:
            text, data, start = _request(body)
        except (ValueError, RecursionError):
            raise _Refused(
                400, "invalid_request_body", "The body is not one JSON object with unique names."
            ) from None
        requested = data.get("model")
        model = self.models.get(requested) if isinstance(requested, str) else None
        if model is None:
            raise _Refused(
                404,
                "model_not_found",
                "The body does not name a model of the gateway. "
                f"GET {_ROOT}{_CATALOG} lists the ones that you can use.",
            )
        route = self._resolve(model, path_below(target), headers)
        first, end = next((a, b) for key, a, b, _ in _items(text, start) if key == "model")
        # Only the provider goes, as it does from the path of a named route.
        name = json.dumps(model.name, ensure_ascii=False)
        return route, (text[:first] + name + text[end:]).encode()

    def _resolve(self, model: _Model, path: str, headers: MutableMapping[str, str]) -> NamedRoute:
        route = self._named.resolve(model.target(path), headers)
        self._check_credential(route, headers)
        return replace(route, gateway=True)

    def _check_credential(self, route: NamedRoute, headers: MutableMapping[str, str]) -> None:
        """Refuse a key of another vendor, and a request that would go without a needed key."""
        provider = self._custom.get(route.provider)
        own = {
            name: value
            for name, value in headers.items()
            if name.lower() in CREDENTIAL_HEADERS and not _is_proxy_credential(value)
        }
        vendors = {credential_vendor_hint(value) for value in own.values()}
        if vendors:
            owner = route.provider
            if provider is not None:
                owner = self._router._detect_provider_from_host(urlsplit(provider.endpoint).netloc)
                vendors &= BUILT_IN_VENDORS
            if vendors - {"", owner}:
                raise _Refused(
                    400,
                    "credential_vendor_mismatch",
                    "The key is one of another provider than the model.",
                )
            url = self._router._route_to(route.provider, route.path, {}).full_url
            # The rule of the forwarder, which comes only after the guard.
            if not validate_auth(_fitting_headers(own, url, provider))[0]:
                raise _Refused(
                    401,
                    "credential_required",
                    "The provider of this model does not read a key in this header. "
                    "Send it as Authorization: Bearer <key>.",
                )
        elif (
            provider is None
            or is_from_web_page(headers)
            or (provider.api_key_env and not provider.has_api_key)
        ):
            raise _Refused(
                401,
                "credential_required",
                "The provider of this model needs a key, and the gateway has none for this "
                "request. Send one key of that provider.",
            )
