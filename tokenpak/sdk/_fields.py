# SPDX-License-Identifier: Apache-2.0
"""Parse optional response fields without masking a typed transport or policy error."""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal

from tokenpak.sdk.base import TokenPakConfigError


def finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        result = float(value)
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def count(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        number = int(value)
    except (ValueError, OverflowError):
        return None
    return number if 0 <= number <= 2**63 - 1 else None


def optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def reasons(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, (list, tuple)):
        return tuple(item for item in value if isinstance(item, str))
    return ()


def retryable(error: Mapping[str, object], hard: bool) -> bool:
    if hard:
        return False
    value = error.get("retryable", True)
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return value is True or (type(value) is int and value == 1)


def cost_text(value: float) -> str:
    """Keep sub-cent ceilings intact instead of rounding them to a different limit."""
    amount = finite_number(value)
    if amount is None or amount < 0:
        raise TokenPakConfigError("Expected a finite, nonnegative cost ceiling.")
    decimal = Decimal(str(amount))
    if decimal.as_tuple().exponent in (0, -1, -2):
        return format(decimal, ".2f")
    return format(decimal, "f")


def token_ceiling(value: int) -> str:
    # The TIP parser accepts suffixes via a floating-point conversion. Keep
    # bare integral values inside the exact integer range of that conversion.
    result = count(value)
    if result is None or result > (1 << 53) - 1:
        raise TokenPakConfigError("Expected a nonnegative integer token ceiling up to 2**53 - 1.")
    return str(result)
