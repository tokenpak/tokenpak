"""TokenPakMiddleware for LiteLLM Router.

Use ``wrap_kwargs()`` to compile TokenPak inputs into messages before calling
LiteLLM's ``Router.completion`` or ``Router.acompletion``.

Usage::

    from litellm import Router
    from tokenpak.sdk.integrations.litellm import TokenPakMiddleware

    router = Router(
        model_list=[
            {"model_name": "gpt-4", "litellm_params": {"model": "openai/gpt-4"}},
        ],
    )
    mw = TokenPakMiddleware()
    pack = {"blocks": [{"ref": "intro", "content": "TokenPak compiles context packs."}]}
    response = router.completion(
        **mw.wrap_kwargs(
            model="gpt-4",
            tokenpak=pack,
            messages=[{"role": "user", "content": "Summarize the context."}],
        )
    )

Also works as a standalone call wrapper via ``TokenPakMiddleware.wrap_kwargs()``
for use with plain ``litellm.completion()``::

    import litellm

    response = litellm.completion(
        **mw.wrap_kwargs(
            model="gpt-4",
            tokenpak=pack,
            messages=[{"role": "user", "content": "Summarize the context."}],
        )
    )
"""

from __future__ import annotations

import time
from typing import Any, Dict

from .formatter import _snapshot_blocks, compile_pack
from .parser import (
    _exact_budget,
    extract_budget_from_kwargs,
    extract_compaction_from_kwargs,
    parse_tokenpak_request,
)


class TokenPakMiddleware:
    """Compile TokenPak packs before sending LiteLLM requests.

    Args:
        compaction: Default compaction strategy for all calls.
            ``"none"`` — no compaction (raw blocks concatenated)
            ``"balanced"`` — heuristic compaction (default)
            ``"aggressive"`` — hard-truncate to fit budget
        budget: Configured token budget used when the parser returns zero
            from integer text. The parser otherwise checks ``tokenpak_budget``,
            then ``max_tokens``, then 8000. Budgets use the exact range and
            types documented by the LiteLLM proxy.
        telemetry: Enable stats when calling the pre- and post-call hooks directly.
        strict: Include existing text turns and wire headers in the cap and
            preserve system instructions. Use the configured budget unless
            explicitly overridden by tokenpak_budget.
    """

    def __init__(
        self,
        compaction: str = "balanced",
        budget: int = 8000,
        telemetry: bool = True,
        *,
        strict: bool = False,
    ) -> None:
        if compaction not in ("none", "balanced", "aggressive"):
            raise ValueError(f"Invalid compaction strategy: {compaction!r}")
        if not isinstance(strict, bool):
            raise ValueError("strict must be a boolean.")
        self.strict = strict
        self.compaction = compaction
        self.budget = budget
        self.telemetry = telemetry

    # ------------------------------------------------------------------
    # LiteLLM Router middleware interface
    # ------------------------------------------------------------------

    def pre_call_hook(
        self,
        user_api_key_dict: Any,
        cache: Any,
        data: Dict[str, Any],
        call_type: str,
    ) -> Dict[str, Any]:
        """Compile any TokenPak in ``data`` and prepare metadata for the success hook."""
        pack, cleaned = parse_tokenpak_request(data)
        if pack is None:
            return cleaned

        budget = self._resolve_budget(cleaned)
        compaction = (
            extract_compaction_from_kwargs(cleaned)
            if "tokenpak_compaction" in cleaned
            else self.compaction
        )

        existing = cleaned.get("messages", [])
        t0 = time.perf_counter()
        snapshot = pack if isinstance(pack, dict) else _snapshot_blocks(pack)
        messages = compile_pack(
            snapshot,
            budget=budget,
            compaction=compaction,
            existing_messages=existing,
            **({"strict": True} if self.strict else {}),
        )
        compile_ms = round((time.perf_counter() - t0) * 1000, 1)

        cleaned["messages"] = messages

        # Stash stats for post_call_hook
        if self.telemetry:
            from tokenpak.core.tokens import count_tokens

            # Compare the raw source and delivered context on the same
            # tokenizer. Unrelated user turns cannot create a saving.
            source = [m["content"] for m in existing or [] if self.strict and m["role"] == "system"]
            if isinstance(snapshot, dict):
                source.extend(b.get("content", "") for b in snapshot.get("blocks", []))
            else:
                source.extend(
                    getattr(b, "compressed_content", None) or getattr(b, "content", "")
                    for b in snapshot
                )
            cleaned["_tokenpak_meta"] = {
                "compile_ms": compile_ms,
                "budget": budget,
                "compaction": compaction,
                "system_tokens": count_tokens(messages[0]["content"]),
                "source_tokens": count_tokens("\n\n".join(source)),
            }

        return cleaned

    def post_call_success_hook(
        self,
        data: Dict[str, Any],
        user_api_key_dict: Any,
        response: Any,
    ) -> Any:
        """Attach ``tokenpak_stats`` to the response object if telemetry is on."""
        if not self.telemetry:
            return response

        meta = data.pop("_tokenpak_meta", {})
        if meta:
            usage = (
                response.get("usage")
                if isinstance(response, dict)
                else getattr(response, "usage", None)
            )
            prompt_tokens = (
                usage.get("prompt_tokens")
                if isinstance(usage, dict)
                else getattr(usage, "prompt_tokens", None)
            )
            source = meta.get("source_tokens")
            delivered = meta.get("system_tokens")
            savings = None
            if (
                type(source) is int
                and 0 < source < 2**53
                and type(delivered) is int
                and 0 <= delivered < 2**53
            ):
                savings = round(max(0, source - delivered) / source * 100, 1)
            stats = {
                "compile_ms": meta["compile_ms"],
                "budget": meta["budget"],
                "compaction": meta["compaction"],
                "source_tokens": source,
                "system_tokens": delivered,
                "prompt_tokens": prompt_tokens,
                "savings_pct": savings,
            }
            try:
                if isinstance(response, dict):
                    response["tokenpak_stats"] = stats
                else:
                    response.tokenpak_stats = stats
            except Exception:
                pass  # Some response types may be immutable

        return response

    # ------------------------------------------------------------------
    # Standalone wrapper (for plain litellm.completion)
    # ------------------------------------------------------------------

    def wrap_kwargs(self, **kwargs: Any) -> Dict[str, Any]:
        """Pre-process completion kwargs for LiteLLM or a Router.

        Compiles any ``tokenpak=`` kwarg into ``messages``.  Drops
        middleware-internal keys so litellm never sees them.

        Example::

            mw = TokenPakMiddleware()
            response = litellm.completion(**mw.wrap_kwargs(
                model="gpt-4",
                tokenpak=pack,
            ))
        """
        pack, cleaned = parse_tokenpak_request(kwargs)
        if pack is None:
            return cleaned

        budget = self._resolve_budget(cleaned)
        compaction = (
            extract_compaction_from_kwargs(cleaned)
            if "tokenpak_compaction" in cleaned
            else self.compaction
        )
        existing = cleaned.pop("messages", [])

        cleaned["messages"] = compile_pack(
            pack,
            budget=budget,
            compaction=compaction,
            existing_messages=existing,
            strict=self.strict,
        )

        # Remove internal keys litellm doesn't understand
        for key in ("tokenpak_budget", "tokenpak_compaction", "_raw_body", "_tokenpak_meta"):
            cleaned.pop(key, None)

        return cleaned

    def _resolve_budget(self, kwargs: Dict[str, Any]) -> int:
        if self.strict:
            if "tokenpak_budget" in kwargs:
                return _exact_budget(kwargs["tokenpak_budget"], "tokenpak_budget")
            return _exact_budget(self.budget, "budget")
        budget = extract_budget_from_kwargs(kwargs)
        return budget or _exact_budget(self.budget, "budget")
