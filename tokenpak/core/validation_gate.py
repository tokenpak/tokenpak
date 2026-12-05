from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction
from math import isfinite
from typing import Any, Dict, List, Mapping, Optional


def _exact_integer(value: object, field_name: str, *, nonnegative: bool = False) -> int:
    """Accept integers, integer text, and finite whole numeric values."""
    requirement = "a nonnegative integer" if nonnegative else "an integer"
    error = f"{field_name} must be {requirement}"
    if isinstance(value, bool):
        raise ValueError(error)
    if isinstance(value, int):
        value = int.__int__(value)
    elif isinstance(value, str):
        try:
            value = int(str.__str__(value))
        except ValueError:
            raise ValueError(error) from None
    elif isinstance(value, float):
        value = float.__float__(value)
        if not isfinite(value) or not value.is_integer():
            raise ValueError(error)
    elif type(value) is Decimal:
        if not value.is_finite() or value != value.to_integral_value():
            raise ValueError(error)
    elif type(value) is Fraction:
        if value.denominator != 1:
            raise ValueError(error)
    else:
        raise ValueError(error)
    if nonnegative and value < 0:
        raise ValueError(error)
    return int(value)


def _configured_validation_gate_cap(value: object) -> int:
    return _exact_integer(value, "budget.validation_gate_cap", nonnegative=True)


def _usage_count(value: object, field_name: str) -> int:
    return 0 if value is None else _exact_integer(value, field_name, nonnegative=True)


@dataclass
class ValidationResult:
    valid: bool
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    budget_used: int = 0
    budget_limit: int = 0
    fingerprint: str = ""
    dry_run: bool = False
    plan: Dict[str, Any] = field(default_factory=dict)


class ValidationGate:
    """Final pre-forward guardrail checks for deterministic routing paths."""

    def __init__(self, enabled: bool = True, token_budget_cap: object = 120000):
        self.enabled = bool(enabled)
        self.token_budget_cap = _exact_integer(token_budget_cap, "token_budget_cap")

    def _budget_errors(self, budget_used: int) -> List[str]:
        if self.token_budget_cap <= 0 or budget_used <= self.token_budget_cap:
            return []
        try:
            return [f"token budget exceeded: {budget_used} > {self.token_budget_cap}"]
        except ValueError:
            # The integer comparison still works beyond Python's digit limit for display.
            return ["token budget exceeded"]

    def validate(self, capsule: Any, dry_run: bool = False) -> ValidationResult:
        """Compatibility entry point used by telemetry capsule endpoint."""
        if not self.enabled:
            return ValidationResult(valid=True)

        try:
            primary_count = getattr(capsule, "token_count", None)
            budget_used = _usage_count(primary_count, "token_count")
            # Explicit integer text takes precedence even when it represents zero.
            if budget_used == 0 and not isinstance(primary_count, str):
                budget_used = _usage_count(getattr(capsule, "tokens", None), "tokens")
        except ValueError as exc:
            return ValidationResult(
                valid=False,
                errors=[str(exc)],
                budget_limit=self.token_budget_cap,
                dry_run=bool(dry_run),
            )
        errors = self._budget_errors(budget_used)

        return ValidationResult(
            valid=not errors,
            errors=errors,
            budget_used=budget_used,
            budget_limit=self.token_budget_cap,
            dry_run=bool(dry_run),
        )

    def validate_request(
        self,
        request_body: bytes,
        model: str,
        input_tokens: object,
        router_meta: Optional[Mapping[str, Any]] = None,
    ) -> ValidationResult:
        if not self.enabled:
            return ValidationResult(valid=True)

        errors: List[str] = []
        warnings: List[str] = []
        router_meta = dict(router_meta or {})
        budget_used = 0
        try:
            budget_used = _usage_count(input_tokens, "input_tokens")
        except ValueError as exc:
            errors.append(str(exc))

        try:
            payload = json.loads(request_body)
        except Exception as exc:
            errors.append(f"invalid JSON payload: {exc}")
        if errors:
            return ValidationResult(
                valid=False,
                errors=errors,
                budget_used=budget_used,
                budget_limit=self.token_budget_cap,
            )

        errors = self._budget_errors(budget_used)

        dry_run = self._extract_dry_run(payload)
        deterministic_requested = self._is_deterministic(payload, router_meta)
        explicitly_deterministic = self._is_explicitly_deterministic(payload)

        # Hard-error only when the caller *explicitly* set tokenpak.deterministic=True
        # but forgot to supply a context_block.  Intent-driven routing paths often lack
        # a context_block legitimately (health checks, heartbeat probes, utility calls);
        # flagging those as errors produced false-positive soft-blocks.  Demote that
        # case to an advisory warning so the proxy forwards without noise.
        if explicitly_deterministic and not self._has_context_block(payload):
            errors.append("deterministic request missing required context block")
        elif (
            deterministic_requested
            and not explicitly_deterministic
            and not self._has_context_block(payload)
        ):
            warnings.append(
                "intent-driven deterministic request has no context_block (advisory — forwarding)"
            )

        fingerprint = self._compute_fingerprint(router_meta, payload)

        plan = {
            "model": model,
            "input_tokens": budget_used,
            "budget_limit": self.token_budget_cap,
            "deterministic": deterministic_requested,
            "intent": router_meta.get("intent") or "query",
            "recipe": router_meta.get("recipe_used") or "pipeline-v1",
            "forward": not dry_run,
        }

        if not deterministic_requested:
            warnings.append("deterministic metadata absent; fingerprint based on fallback fields")

        return ValidationResult(
            valid=not errors,
            errors=errors,
            warnings=warnings,
            budget_used=budget_used,
            budget_limit=self.token_budget_cap,
            fingerprint=fingerprint,
            dry_run=dry_run,
            plan=plan,
        )

    @staticmethod
    def _extract_dry_run(payload: Mapping[str, Any]) -> bool:
        if bool(payload.get("dry_run", False)):
            return True
        tokenpak = payload.get("tokenpak")
        if isinstance(tokenpak, Mapping) and bool(tokenpak.get("dry_run", False)):
            return True
        metadata = payload.get("metadata")
        if isinstance(metadata, Mapping) and bool(metadata.get("dry_run", False)):
            return True
        return False

    @staticmethod
    def _is_deterministic(payload: Mapping[str, Any], router_meta: Mapping[str, Any]) -> bool:
        """Return True for any deterministic path: explicit flag OR intent-driven routing."""
        if router_meta.get("intent") and not router_meta.get("fallback", False):
            return True
        tokenpak = payload.get("tokenpak")
        return isinstance(tokenpak, Mapping) and bool(tokenpak.get("deterministic", False))

    @staticmethod
    def _is_explicitly_deterministic(payload: Mapping[str, Any]) -> bool:
        """Return True only when the caller explicitly set tokenpak.deterministic=True.

        Intent-driven routing (router_meta.intent) is *not* considered explicit.
        This distinction controls whether a missing context_block is a hard error
        (explicit) or an advisory warning (intent-driven).
        """
        tokenpak = payload.get("tokenpak")
        return isinstance(tokenpak, Mapping) and bool(tokenpak.get("deterministic", False))

    @staticmethod
    def _has_context_block(payload: Mapping[str, Any]) -> bool:
        tokenpak = payload.get("tokenpak")
        if isinstance(tokenpak, Mapping):
            ctx = tokenpak.get("context_block")
            if isinstance(ctx, str) and ctx.strip():
                return True
            if isinstance(ctx, Mapping) and len(ctx) > 0:
                return True
        context = payload.get("context")
        if isinstance(context, str) and context.strip():
            return True
        if isinstance(context, Mapping) and len(context) > 0:
            return True
        return False

    @staticmethod
    def _compute_fingerprint(router_meta: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
        intent = str(router_meta.get("intent") or "query")
        recipe = str(router_meta.get("recipe_used") or "pipeline-v1")
        slots = router_meta.get("slots") or {}
        if not isinstance(slots, Mapping):
            slots = {}
        recipe_hash = hashlib.sha256(recipe.encode("utf-8")).hexdigest()[:12]
        blob = json.dumps(
            {"intent": intent, "slots": slots, "recipe_hash": recipe_hash},
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:24]
