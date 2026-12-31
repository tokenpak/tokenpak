"""Anthropic format adapter."""

from __future__ import annotations

import contextvars
import copy
import json
from typing import Any, Dict, Mapping, Optional

from tokenpak.proxy.tool_schema_registry import _not_json, _same_value

from .base import FormatAdapter
from .canonical import CanonicalRequest

#: Controls whether vault injection may add an ephemeral ``cache_control``
#: marker when the caller has supplied zero markers of their own. Bound by
#: ``stage_vault_injection``, ``server.py``, or ``vault_bridge`` from effective
#: route / SDK policy; ``None`` means unbound (direct adapter unit calls).
_VAULT_ALLOW_CACHE_MARKERS: contextvars.ContextVar[Optional[bool]] = contextvars.ContextVar(
    "_VAULT_ALLOW_CACHE_MARKERS", default=None
)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON object key")
    return obj


class AnthropicAdapter(FormatAdapter):
    source_format = "anthropic-messages"

    def detect(self, path: str, headers: Mapping[str, str], body: Optional[bytes]) -> bool:
        lower = {k.lower(): v for k, v in headers.items()}
        return "/v1/messages" in path or "x-api-key" in lower or "anthropic-version" in lower

    def normalize(self, body: bytes) -> CanonicalRequest:
        data = json.loads(body)

        consumed = {"model", "system", "messages", "tools", "stream"}
        generation: Dict[str, Any] = {}
        raw_extra: Dict[str, Any] = {}

        for key, value in data.items():
            if key in consumed:
                continue
            if key in {"max_tokens", "temperature", "top_p", "top_k", "stop_sequences", "metadata"}:
                generation[key] = value
            else:
                raw_extra[key] = value

        return CanonicalRequest(
            model=data.get("model", "unknown"),
            system=copy.deepcopy(data.get("system", "")),
            messages=copy.deepcopy(data.get("messages", [])),
            tools=copy.deepcopy(data.get("tools")),
            generation=generation,
            stream=bool(data.get("stream", False)),
            raw_extra=raw_extra,
            source_format=self.source_format,
        )

    def denormalize(self, canonical: CanonicalRequest) -> bytes:
        payload: Dict[str, Any] = {
            "model": canonical.model,
            "messages": copy.deepcopy(canonical.messages),
            "stream": canonical.stream,
        }
        if canonical.system not in (None, "", []):
            payload["system"] = copy.deepcopy(canonical.system)
        if canonical.tools is not None:
            payload["tools"] = copy.deepcopy(canonical.tools)

        payload.update(copy.deepcopy(canonical.generation))
        payload.update(copy.deepcopy(canonical.raw_extra))
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def inject_system_context(
        self,
        body: bytes,
        injection_text: str,
        *,
        allow_cache_markers: Optional[bool] = None,
    ) -> bytes:
        """
        Inject volatile content into the system prompt with conflict-safe cache policy.

        Cache boundary strategy (Anthropic prompt caching):
          - VOLATILE injection (retrieval/vault content) → NO cache_control
          - STABLE prefix (original system blocks) → gets ``cache_control: ephemeral``
            ONLY when cache marker injection is permitted by route policy
            (``allow_cache_markers``) AND the caller's request contains ZERO
            caller-supplied ``cache_control`` markers anywhere in ``system``,
            ``messages``, or ``tools`` (whether default ephemeral or explicit TTL).
        """
        if allow_cache_markers is None:
            bound = _VAULT_ALLOW_CACHE_MARKERS.get()
            can_mark = True if bound is None else bool(bound)
        else:
            can_mark = bool(allow_cache_markers)
        # Reject ambiguous duplicate JSON keys before normalization/injection
        # so an earlier duplicate `system` block carrying caller cache markers
        # can never be silently dropped or replaced. A number that would get
        # another value also leaves the request as it came.
        try:
            parsed_strict = json.loads(
                body,
                object_pairs_hook=_reject_duplicate_keys,
                parse_float=_same_value,
                parse_constant=_not_json,
            )
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError, RecursionError):
            return body
        if not isinstance(parsed_strict, dict):
            return body
        has_caller_markers = self._parsed_has_any_cache_control(parsed_strict)
        add_marker = can_mark and not has_caller_markers

        canonical = self.normalize(body)
        # Volatile injection block — intentionally NO cache_control
        volatile_block: dict[str, Any] = {"type": "text", "text": injection_text}

        if isinstance(canonical.system, str):
            if canonical.system:
                stable_block: dict[str, Any] = {"type": "text", "text": canonical.system}
                if add_marker:
                    stable_block["cache_control"] = {"type": "ephemeral"}
                canonical.system = [stable_block, volatile_block]
            else:
                canonical.system = injection_text
        elif isinstance(canonical.system, list):
            if canonical.system and add_marker:
                marked = list(canonical.system)
                for i in range(len(marked) - 1, -1, -1):
                    blk = marked[i]
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        if not blk.get("cache_control"):
                            marked[i] = dict(blk, cache_control={"type": "ephemeral"})
                        break
                canonical.system = marked
            elif canonical.system:
                canonical.system = list(canonical.system)
            canonical.system.append(volatile_block)
        else:
            canonical.system = injection_text
        return self.denormalize(canonical)

    @staticmethod
    def _parsed_has_any_cache_control(parsed: Any) -> bool:
        stack: list[Any] = [parsed]
        while stack:
            cur = stack.pop()
            if isinstance(cur, dict):
                if "cache_control" in cur:
                    return True
                stack.extend(cur.values())
            elif isinstance(cur, list):
                stack.extend(cur)
        return False

    @classmethod
    def _body_has_any_cache_control(cls, body: bytes) -> bool:
        """Return True if the raw JSON body contains ANY caller-supplied ``cache_control`` key
        (in system, messages, tools, or nested blocks — default ephemeral or explicit TTL)."""
        try:
            parsed = json.loads(body, object_pairs_hook=_reject_duplicate_keys)
        except Exception:
            return True  # fail closed on unparseable or duplicate-key body: do not inject markers
        return cls._parsed_has_any_cache_control(parsed)

    def get_default_upstream(self) -> str:
        return "https://api.anthropic.com"

    def get_sse_format(self) -> str:
        return "anthropic-sse"
