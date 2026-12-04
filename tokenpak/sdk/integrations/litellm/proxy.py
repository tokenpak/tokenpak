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
- ``tokenpak_budget`` and ``tokenpak.policies.budget``: a non-negative whole
  number, or text holding one. Missing, null, ``""`` or a numeric ``0``
  falls back to the next source: ``tokenpak_budget``, then
  ``tokenpak.policies.budget``, then the handler's ``budget``. Text that
  holds zero, such as ``"0"``, sets a zero budget, as it did before.
- ``tokenpak_compaction`` and ``tokenpak.policies.compaction``: ``"none"``,
  ``"balanced"`` or ``"aggressive"``, with the same fallback for missing,
  null or ``""``.

An HTTP request body must give ``tokenpak`` as an object; a JSON list, even
an empty one, gets a 400. In-process callers that pass a plain dict to
``handle()`` may also give ``tokenpak`` as a list of
``tokenpak.core.registry.Block`` objects or as an object with a callable
``all_blocks()``. Other objects, and lists with any other entry, get a 400.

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

_BUDGET_SHAPE = (
    "a non-negative whole number of tokens or text holding one;"
    " a numeric 0, null or '' uses the next budget source"
)
_COMPACTION_SHAPE = "one of " + ", ".join(f"'{name}'" for name in _COMPACTION_STRATEGIES)
_JSON_PACK_SHAPE = "an object with a 'blocks' list"
_IN_PROCESS_PACK_SHAPE = (
    "an object with a 'blocks' list, a list of Block objects,"
    " or an object with an all_blocks() method"
)
_PACK_ENTRY_SHAPE = "a Block object; send JSON packs as an object with a 'blocks' list"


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
            return await self._process(request)

        raw = await request.body()
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            return _json_error(400, f"Invalid JSON: {exc}")
        except UnicodeDecodeError:
            # The decoder's message quotes the offending byte; leave it out.
            return _json_error(400, "Invalid JSON: the body is not UTF-8, UTF-16 or UTF-32 text.")

        return await self._process(body, json_body=True)

    async def _process(self, body: Dict[str, Any], *, json_body: bool = False) -> Any:
        """Core processing logic.

        ``json_body`` is true when ``body`` was parsed from an HTTP request.
        Such a body can only hold JSON values, so its pack must be an object.
        """
        # Validate the whole request before importing litellm or compiling.
        if not isinstance(body, dict):
            return _json_error(400, "Invalid request body: expected a JSON object.")
        if body.get("tokenpak") is None:
            return _json_error(400, "Missing required field: 'tokenpak'")
        try:
            pack_data, model, extra_messages, budget, compaction = self._read_request(
                body, json_body=json_body
            )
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

    def _read_request(
        self, body: Dict[str, Any], *, json_body: bool = False
    ) -> Tuple[Any, Any, List[Any], Any, Any]:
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
        elif json_body:
            # A JSON body holds only JSON values, so a list here can never
            # hold Block objects. An empty list is rejected too.
            raise _InvalidField("tokenpak", _JSON_PACK_SHAPE)
        else:
            _validate_in_process_pack(pack_data)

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
        # _read_budget returns None for each value that falls back, including
        # a numeric 0, so the first value it keeps wins, including "0".
        budget = next(
            (value for value in (request_budget, policy_budget) if value is not None), self.budget
        )
        compaction = request_compaction or policy_compaction or self.compaction
        return pack_data, model, messages, budget, compaction


def _validate_in_process_pack(pack: Any) -> None:
    """Check a pack that an in-process caller passed instead of a JSON object.

    ``compile_pack`` reads a list as ``Block`` objects and calls
    ``all_blocks()`` on any other object. A list may hold only ``Block``
    objects (an empty list compiles an empty pack, as before). Any other
    object needs a callable ``all_blocks``.
    """
    if isinstance(pack, list):
        from tokenpak.core.registry import Block

        for index, block in enumerate(pack):
            if not isinstance(block, Block):
                raise _InvalidField(f"tokenpak[{index}]", _PACK_ENTRY_SHAPE)
        return
    if not callable(getattr(pack, "all_blocks", None)):
        raise _InvalidField("tokenpak", _IN_PROCESS_PACK_SHAPE)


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
    """Return ``value`` if it sets the budget, or ``None`` to fall back.

    Missing, null, ``""`` and a numeric zero fall back to the next budget
    source, as they did before. Whole-number text is accepted because the
    handler has always converted the budget with ``int()``. Text is never
    empty here, so text that holds zero (``"0"``, ``"-0"``, ``" 0 "``) is
    kept and sets a zero budget, as it did when the sources were chained
    with ``or``.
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
    if number == 0 and not isinstance(value, str):
        return None
    return value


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
