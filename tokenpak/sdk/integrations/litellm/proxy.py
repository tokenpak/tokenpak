"""ASGI proxy endpoint handler for ``/tokenpak``.

Adds a ``/tokenpak`` endpoint to any Starlette/FastAPI app that accepts
a TokenPak JSON body and forwards a compiled prompt to the configured LLM.

Wire format accepted::

    POST /tokenpak
    {
        "model": "gpt-4",
        "tokenpak": {
            "version": "1.0",
            "blocks": [
                {"ref": "docs", "type": "text", "content": "...", "tokens": 200}
            ],
            "policies": {"compaction": "balanced", "budget": 8000}
        },
        "messages": [  // optional extra messages appended after system block
            {"role": "user", "content": "Summarize the docs."}
        ]
    }

Response is the raw LiteLLM response JSON, with an additional
``tokenpak_stats`` field.

The handler checks the request before it compiles the pack or calls
LiteLLM. An invalid field returns a 400 error dict whose message names the
field (for example ``tokenpak.blocks[0].tokens``) and the expected shape:

- ``model``: a model name string. Missing, null or ``""`` uses the
  handler's ``default_model``.
- ``messages``: a list of message objects. Each ``content`` is a string, a
  list of content-part objects or null; each ``role`` is a string or null.
- ``tokenpak``: an object. ``tokenpak.blocks`` is a list of objects whose
  ``content`` is a string, ``tokens`` a non-negative number and
  ``quality`` a finite number. ``tokenpak.policies`` is an object.
- ``tokenpak_budget`` and ``tokenpak.policies.budget``: a positive whole
  number, or text holding one. Missing, null, ``0`` or ``""`` falls back to
  the next source: ``tokenpak_budget``, then ``tokenpak.policies.budget``,
  then the handler's ``budget``.
- ``tokenpak_compaction`` and ``tokenpak.policies.compaction``: ``"none"``,
  ``"balanced"`` or ``"aggressive"``, with the same fallback for missing,
  null or ``""``.

In-process callers that pass a plain dict may still give ``tokenpak`` as a
list of ``Block`` objects or as an object with ``all_blocks()``.

Usage with Starlette::

    from starlette.applications import Starlette
    from starlette.routing import Route
    from tokenpak.sdk.integrations.litellm import ProxyHandler

    handler = ProxyHandler(default_model="gpt-4", budget=8000)

    app = Starlette(routes=[
        Route("/tokenpak", handler.handle, methods=["POST"]),
    ])
"""

from __future__ import annotations

import json
import logging
import math
import time
from numbers import Integral, Real
from typing import Any, Dict, List, Optional, Tuple

from .formatter import (
    _COMPACTION_STRATEGIES,
    _InvalidField,
    _validate_pack_blocks,
    compile_pack,
)

logger = logging.getLogger(__name__)

_BUDGET_SHAPE = "a positive whole number of tokens, or 0 or null to use the next budget source"
_COMPACTION_SHAPE = "one of " + ", ".join(f"'{name}'" for name in _COMPACTION_STRATEGIES)
# JSON values that cannot be a pack, or an entry of a list-form pack.
_JSON_VALUE_TYPES = (dict, list, tuple, str, bytes, Real, type(None))


class ProxyHandler:
    """ASGI-compatible handler for the ``/tokenpak`` proxy endpoint.

    Args:
        default_model: Fallback model if request doesn't specify one.
        budget: Default token budget.
        compaction: Default compaction strategy.
        litellm_kwargs: Extra kwargs forwarded to every ``litellm.completion`` call.
    """

    def __init__(
        self,
        default_model: str = "gpt-4",
        budget: int = 8000,
        compaction: str = "balanced",
        **litellm_kwargs: Any,
    ) -> None:
        self.default_model = default_model
        self.budget = budget
        self.compaction = compaction
        self.litellm_kwargs = litellm_kwargs

    async def handle(self, request: Any) -> Any:
        """Starlette-compatible request handler.

        Can also be called with a plain dict for testing::

            response = await handler.handle({"model": "gpt-4", "tokenpak": {...}})
        """
        # Support both Starlette Request and plain dict (for testing)
        if isinstance(request, dict):
            body = request
        else:
            raw = await request.body()
            try:
                body = json.loads(raw)
            except json.JSONDecodeError as exc:
                return _json_error(400, f"Invalid JSON: {exc}")
            except UnicodeDecodeError:
                # The decoder's message quotes the offending byte; leave it out.
                return _json_error(
                    400, "Invalid JSON: the body is not UTF-8, UTF-16 or UTF-32 text."
                )

        return await self._process(body)

    async def _process(self, body: Dict[str, Any]) -> Any:
        """Core processing logic."""
        # Validate the whole request before importing litellm or compiling.
        if not isinstance(body, dict):
            return _json_error(400, "Invalid request body: expected a JSON object.")
        if body.get("tokenpak") is None:
            return _json_error(400, "Missing required field: 'tokenpak'")
        try:
            pack_data, model, extra_messages, budget, compaction = self._read_request(body)
        except _InvalidField as exc:
            return _json_error(400, str(exc))

        try:
            import litellm
        except ImportError as exc:
            if isinstance(exc, ModuleNotFoundError) and exc.name == "litellm":
                return _json_error(
                    500,
                    "litellm is not installed. Run: pip install tokenpak[integrations-litellm]",
                )
            logger.warning("LiteLLM import failed (%s)", type(exc).__name__)
            return _json_error(500, "LiteLLM is installed but failed to import.")

        # Compile pack → messages
        t0 = time.perf_counter()
        messages = compile_pack(
            pack_data,
            budget=int(budget),
            compaction=str(compaction),
            existing_messages=extra_messages,
        )
        compile_ms = round((time.perf_counter() - t0) * 1000, 1)

        # Forward to litellm
        call_kwargs = {**self.litellm_kwargs, "model": model, "messages": messages}
        # Remove any extra unknown keys that may have been passed
        for k in ("tokenpak", "tokenpak_budget", "tokenpak_compaction", "policies"):
            call_kwargs.pop(k, None)

        try:
            response = await litellm.acompletion(**call_kwargs)
        except Exception as exc:
            return _json_error(502, f"LiteLLM error: {exc}")

        # Attach stats
        try:
            usage = getattr(response, "usage", None)
            system_tokens = sum(
                len(m.get("content", "")) // 4 for m in messages if m.get("role") == "system"
            )
            response.tokenpak_stats = {
                "compile_ms": compile_ms,
                "budget": budget,
                "compaction": compaction,
                "system_tokens": system_tokens,
                "prompt_tokens": getattr(usage, "prompt_tokens", None),
            }
        except Exception:
            pass

        return response

    def _read_request(self, body: Dict[str, Any]) -> Tuple[Any, Any, List[Any], Any, Any]:
        """Check the request fields and resolve defaults.

        Returns ``(pack, model, messages, budget, compaction)``. Budget and
        compaction keep the earlier precedence: ``tokenpak_*`` first, then
        ``tokenpak.policies``, then the handler default.

        Raises:
            _InvalidField: naming the first invalid field.
        """
        pack_data = body["tokenpak"]
        policies: Dict[str, Any] = {}
        if isinstance(pack_data, dict):
            _validate_pack_blocks(pack_data)
            policies = pack_data.get("policies", {})
            if not isinstance(policies, dict):
                raise _InvalidField(
                    "tokenpak.policies",
                    'an object such as {"budget": 8000, "compaction": "balanced"}',
                )
        elif isinstance(pack_data, list):
            for index, block in enumerate(pack_data):
                if isinstance(block, _JSON_VALUE_TYPES):
                    raise _InvalidField(
                        f"tokenpak[{index}]",
                        "a Block object; send JSON packs as an object with a 'blocks' list",
                    )
        elif isinstance(pack_data, _JSON_VALUE_TYPES):
            raise _InvalidField("tokenpak", "an object with a 'blocks' list")

        model = body.get("model")
        if model is None or model == "":
            model = self.default_model
        elif not isinstance(model, str):
            raise _InvalidField("model", "a model name string")

        messages = body.get("messages")
        if messages is None:
            messages = []
        _validate_messages(messages)

        # Read every source first so an invalid one is reported even when an
        # earlier source would win.
        request_budget = _read_budget(body.get("tokenpak_budget"), "tokenpak_budget")
        policy_budget = _read_budget(policies.get("budget"), "tokenpak.policies.budget")
        request_compaction = _read_compaction(
            body.get("tokenpak_compaction"), "tokenpak_compaction"
        )
        policy_compaction = _read_compaction(
            policies.get("compaction"), "tokenpak.policies.compaction"
        )
        budget = request_budget or policy_budget or self.budget
        compaction = request_compaction or policy_compaction or self.compaction
        return pack_data, model, messages, budget, compaction


def _validate_messages(messages: Any) -> None:
    """Check the shape of the extra ``messages`` sent with the pack.

    Content parts inside a list are left to LiteLLM, which owns the list of
    content types each version supports.
    """
    if not isinstance(messages, (list, tuple)):
        raise _InvalidField("messages", "a list of message objects")
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise _InvalidField(f"messages[{index}]", "an object with 'role' and 'content'")
        role = message.get("role")
        if role is not None and not isinstance(role, str):
            raise _InvalidField(f"messages[{index}].role", "a string")
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list) or not all(isinstance(p, dict) for p in content):
            raise _InvalidField(
                f"messages[{index}].content", "a string, a list of content-part objects, or null"
            )


def _read_budget(value: Any, field: str) -> Optional[Any]:
    """Return ``value`` if it is a usable budget, or ``None`` to fall back.

    Missing, null, ``""`` and zero fall back to the next budget source, as
    they did before. Whole-number text is accepted because the handler has
    always converted the budget with ``int()``.
    """
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise _InvalidField(field, _BUDGET_SHAPE)
    if isinstance(value, Integral):
        number = int(value)
    elif isinstance(value, Real):
        try:
            as_float = float(value)
        except OverflowError:
            raise _InvalidField(field, _BUDGET_SHAPE) from None
        if not (math.isfinite(as_float) and as_float.is_integer()):
            raise _InvalidField(field, _BUDGET_SHAPE)
        number = int(as_float)
    elif isinstance(value, str):
        try:
            number = int(value)
        except ValueError:
            raise _InvalidField(field, _BUDGET_SHAPE) from None
    else:
        raise _InvalidField(field, _BUDGET_SHAPE)
    if number < 0:
        raise _InvalidField(field, _BUDGET_SHAPE)
    return value if number else None


def _read_compaction(value: Any, field: str) -> Optional[str]:
    """Return a supported strategy, or ``None`` for missing, null or ``""``."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value in _COMPACTION_STRATEGIES:
        return value
    raise _InvalidField(field, _COMPACTION_SHAPE)


def _json_error(status: int, message: str) -> Dict:
    """Return a simple error dict (caller is responsible for HTTP wrapping)."""
    return {"error": {"status": status, "message": message}}
