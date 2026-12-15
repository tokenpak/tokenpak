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
- ``messages``: a list of message objects, which may be empty. Each
  ``content`` is a string, a list of content-part objects (the list may be
  empty; part types are left to LiteLLM) or null; each ``role`` is a string
  or null.
- ``tokenpak``: an object. ``tokenpak.blocks`` is a list of objects, which
  may be empty. Content, effective reference (``ref`` or legacy ``path``),
  type and slice ID are UTF-8 text. Missing, null or empty slice IDs request
  generation. Quality is a finite number. Token counts are finite
  non-negative numbers. Missing, null or zero counts are estimated from
  content. The exact sum of effective counts may be at most the largest
  float, 1.7976931348623157e+308.
  ``tokenpak.policies`` is an object.
- ``tokenpak_budget`` and ``tokenpak.policies.budget``: a non-negative whole
  Python real number (excluding booleans) or integer text accepted by
  ``int()``. The inclusive range is 0 through ``int(1.7976931348623157e+308)``,
  and in-process callers' values must be exactly whole in their original
  numeric representation. Missing, null, ``""`` or a numeric ``0`` falls
  back to the next source:
  ``tokenpak_budget``, then ``tokenpak.policies.budget``, then the
  handler's ``budget``. Text that holds zero, such as ``"0"``, sets a zero
  budget. The same exact range and types apply to the configured budget,
  where numeric zero sets a zero budget.
- ``tokenpak_compaction`` and ``tokenpak.policies.compaction``: ``"none"``,
  ``"balanced"`` or ``"aggressive"``, with the same fallback for missing,
  null or ``""``.

A body that the JSON decoder cannot read because an integer has more digits
than Python's integer limit (4300 by default) or because arrays and objects
nest past the decoder's depth limit also gets a 400. Its message names the
field that holds the number or the deep value when the body is an object.

An HTTP request body must give ``tokenpak`` as an object; a JSON list, even
an empty one, gets a 400. In-process callers that pass a plain dict to
``handle()`` may also give ``tokenpak`` as a list of
``tokenpak.core.registry.Block`` objects (an empty list compiles an empty
pack) or as an object with a callable ``all_blocks()`` or ``list_blocks()``,
such as ``tokenpak.core.registry.BlockRegistry``. Other objects, and lists
with any other entry, get a 400.

Usage with Starlette::

    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from tokenpak.sdk.integrations.litellm import ProxyHandler

    handler = ProxyHandler(default_model="gpt-4", budget=8000)

    async def tokenpak_endpoint(request):
        result = await handler.handle(request)
        if isinstance(result, dict):
            return JSONResponse(result, status_code=result["error"]["status"])
        payload = result.model_dump(mode="json")
        payload["tokenpak_stats"] = result.tokenpak_stats
        return JSONResponse(payload)

    app = Starlette(routes=[
        Route("/tokenpak", tokenpak_endpoint, methods=["POST"]),
    ])
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

from .formatter import (
    _COMPACTION_STRATEGIES,
    _InvalidField,
    _validate_pack_blocks,
    _validate_text,
    compile_pack,
)
from .parser import _exact_budget, _read_budget

logger = logging.getLogger(__name__)

_COMPACTION_SHAPE = "one of " + ", ".join(f"'{name}'" for name in _COMPACTION_STRATEGIES)
_JSON_PACK_SHAPE = "an object with a 'blocks' list"
_IN_PROCESS_PACK_SHAPE = (
    "an object with a 'blocks' list, a list of Block objects,"
    " or an object with an all_blocks() or list_blocks() method"
)
_NESTING_SHAPE = "fewer nested arrays and objects; the JSON decoder stopped at its depth limit"
# JSON whitespace, as the standard decoder skips it.
_JSON_SPACE = re.compile(r"[ \t\n\r]*")
_PACK_ENTRY_SHAPE = "a Block object; send JSON packs as an object with a 'blocks' list"


class ProxyHandler:
    """Request handler for the ``/tokenpak`` proxy endpoint.

    Args:
        default_model: Fallback model if request doesn't specify one.
        budget: Default token budget.
        compaction: Default compaction strategy.
        strict: Count wire text, existing instructions and turns. Fit whole
            source blocks, returning a 400 if required text exceeds the budget.
            This mode requires text messages with a role.
        litellm_kwargs: Extra kwargs forwarded to every ``litellm.completion`` call.
    """

    def __init__(
        self,
        default_model: str = "gpt-4",
        budget: int = 8000,
        compaction: str = "balanced",
        *,
        strict: bool = False,
        **litellm_kwargs: Any,
    ) -> None:
        self.default_model = default_model
        self.budget = budget
        self.compaction = compaction
        self.strict = strict
        self.litellm_kwargs = litellm_kwargs

    async def handle(self, request: Any) -> Any:
        """Return a LiteLLM response object or an error dict for a Starlette request.

        Wrap the result in an HTTP response when mounting a route. The input can
        also be a plain dict::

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
        except (ValueError, RecursionError) as exc:
            # The decoder raises ValueError for an integer with more digits
            # than int() accepts, and RecursionError for arrays and objects
            # nested past its depth limit. Neither names a position.
            return _json_error(400, _decode_limit_message(raw, exc))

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
            pack_data, model, extra_messages, budget, stats_budget, compaction = self._read_request(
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
        try:
            messages = compile_pack(
                pack_data,
                budget=budget,
                compaction=str(compaction),
                existing_messages=extra_messages,
                strict=self.strict,
            )
        except _InvalidField as exc:
            return _json_error(400, str(exc))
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
            from tokenpak.core.tokens import count_tokens

            usage = (
                response.get("usage")
                if isinstance(response, dict)
                else getattr(response, "usage", None)
            )
            stats = {
                "compile_ms": compile_ms,
                "budget": stats_budget,
                "compaction": compaction,
                "system_tokens": count_tokens(messages[0]["content"]),
                "prompt_tokens": usage.get("prompt_tokens")
                if isinstance(usage, dict)
                else getattr(usage, "prompt_tokens", None),
            }
            if isinstance(response, dict):
                response["tokenpak_stats"] = stats
            else:
                response.tokenpak_stats = stats
        except Exception as exc:
            logger.debug("Could not attach TokenPak stats (%s)", type(exc).__name__)

        return response

    def _read_request(
        self, body: Dict[str, Any], *, json_body: bool = False
    ) -> Tuple[Any, Any, List[Any], int, Any, Any]:
        """Check the request fields and resolve defaults.

        Returns ``(pack, model, messages, budget, stats_budget, compaction)``. Budget and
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
        if not isinstance(model, str):
            raise _InvalidField("model", "a model name string")
        _validate_text("model", model)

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
        if request_budget is not None:
            budget, stats_budget = request_budget, body["tokenpak_budget"]
        elif policy_budget is not None:
            budget, stats_budget = policy_budget, policies["budget"]
        else:
            budget, stats_budget = _exact_budget(self.budget, "budget"), self.budget
        compaction = request_compaction or policy_compaction or self.compaction
        return pack_data, model, messages, budget, stats_budget, compaction


def _validate_in_process_pack(pack: Any) -> None:
    """Check a pack that an in-process caller passed instead of a JSON object.

    ``compile_pack`` reads a list as ``Block`` objects and reads any other
    object through ``all_blocks()``, or ``list_blocks()`` when
    ``all_blocks`` is not callable. A list may hold only ``Block`` objects
    (an empty list compiles an empty pack, as before). Any other object
    needs a callable ``all_blocks`` or ``list_blocks``, as
    ``tokenpak.core.registry.BlockRegistry`` has.
    """
    if isinstance(pack, list):
        from tokenpak.core.registry import Block

        for index, block in enumerate(pack):
            if not isinstance(block, Block):
                raise _InvalidField(f"tokenpak[{index}]", _PACK_ENTRY_SHAPE)
        return
    if not (
        callable(getattr(pack, "all_blocks", None)) or callable(getattr(pack, "list_blocks", None))
    ):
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
        _validate_text(f"messages[{index}].role", role, nullable=True)
        content = message.get("content")
        if content is None or isinstance(content, str):
            _validate_text(f"messages[{index}].content", content, nullable=True)
            continue
        if not isinstance(content, list) or not all(isinstance(p, dict) for p in content):
            raise _InvalidField(
                f"messages[{index}].content", "a string, a list of content-part objects, or null"
            )
        for part_index, part in enumerate(content):
            if isinstance(part.get("text"), str):
                _validate_text(f"messages[{index}].content[{part_index}].text", part["text"])


def _read_compaction(value: Any, field: str) -> Optional[str]:
    """Return a supported strategy, or ``None`` for missing, null or ``""``."""
    if value is None or value == "":
        return None
    if isinstance(value, str) and value in _COMPACTION_STRATEGIES:
        return value
    raise _InvalidField(field, _COMPACTION_SHAPE)


class _TooManyDigits:
    """Stands in for an integer that has more digits than ``int()`` accepts."""


_TOO_MANY_DIGITS = _TooManyDigits()


def _parse_int_or_mark(text: str) -> Any:
    try:
        return int(text)
    except ValueError:
        return _TOO_MANY_DIGITS


def _decode_limit_message(raw: Any, exc: BaseException) -> str:
    """Describe a decoder range or depth error, naming the field if possible."""
    nesting = isinstance(exc, RecursionError)
    get_limit = getattr(sys, "get_int_max_str_digits", None)
    limit = get_limit() if get_limit is not None else 0
    digits = f"a number with at most {limit} digits" if limit else "a number with fewer digits"
    field = _decode_limit_field(raw, nesting)
    if field is not None:
        return str(_InvalidField(field, _NESTING_SHAPE if nesting else digits))
    if nesting:
        return (
            "Invalid JSON: arrays and objects are nested past the JSON decoder's depth limit;"
            " send fewer nested levels."
        )
    return f"Invalid JSON: expected {digits}."


def _decode_limit_field(raw: Any, nesting: bool) -> Optional[str]:
    """Return the field the decoder failed on, or ``None`` if it is unclear.

    Decodes each member of the top-level object in turn with the same
    decoder, so the first member that fails is the one that stopped
    ``json.loads``. For a number with too many digits, the member is decoded
    again with such numbers marked, and the path to the first mark is
    returned. Runs only after ``json.loads`` has failed.
    """
    # The same text json.loads() decoded before it failed.
    if isinstance(raw, str):
        text = raw
    else:
        text = bytes(raw).decode(json.detect_encoding(raw), "surrogatepass")
    decoder = json.JSONDecoder()
    index = _skip_space(text, 0)
    if not text.startswith("{", index):
        return None
    index = _skip_space(text, index + 1)
    while True:
        try:
            key, index = decoder.raw_decode(text, index)
        except (ValueError, RecursionError):
            return None
        if not isinstance(key, str):
            return None
        index = _skip_space(text, index)
        if not text.startswith(":", index):
            return None
        start = _skip_space(text, index + 1)
        try:
            _, index = decoder.raw_decode(text, start)
        except RecursionError:
            return key if nesting else None
        except json.JSONDecodeError:
            return None
        except ValueError:
            if nesting:
                return None
            return _marked_number_path(text, start, key)
        index = _skip_space(text, index)
        if not text.startswith(",", index):
            return None
        index = _skip_space(text, index + 1)


def _skip_space(text: str, index: int) -> int:
    """Return the index of the first non-whitespace character from ``index``."""
    match = _JSON_SPACE.match(text, index)
    return match.end() if match else index


def _marked_number_path(text: str, start: int, key: str) -> str:
    """Return the path to the first over-long integer in the value at ``start``."""
    marking = json.JSONDecoder(parse_int=_parse_int_or_mark)
    try:
        value, _ = marking.raw_decode(text, start)
    except (ValueError, RecursionError):
        return key
    # Depth-first in document order, with an explicit stack: the value may
    # nest close to the decoder's depth limit. Each entry links to its
    # parent, so only the path that is returned is built.
    stack: List[Tuple[Any, Any]] = [(value, (None, key))]
    while stack:
        item, node = stack.pop()
        if item is _TOO_MANY_DIGITS:
            parts = []
            while node is not None:
                node, part = node
                parts.append(part)
            return "".join(reversed(parts))
        if isinstance(item, dict):
            stack.extend((child, (node, f".{name}")) for name, child in reversed(item.items()))
        elif isinstance(item, list):
            stack.extend(
                (child, (node, f"[{position}]"))
                for position, child in reversed(list(enumerate(item)))
            )
    return key


def _json_error(status: int, message: str) -> Dict:
    """Return a simple error dict (caller is responsible for HTTP wrapping)."""
    return {"error": {"status": status, "message": message}}
