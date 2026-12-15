# SPDX-License-Identifier: Apache-2.0
"""Shared primitive checks for the standard-library TIP wire readers."""

from __future__ import annotations

from typing import Any, Mapping


def string_list(data: Mapping[str, Any], name: str) -> tuple[str, ...]:
    """Preserve complete references instead of treating a string as a sequence."""
    values = data.get(name, ())
    if not isinstance(values, (tuple, list)) or not all(isinstance(v, str) for v in values):
        raise ValueError(f"{name} must be a list of strings")
    return tuple(values)


def flag(data: Mapping[str, Any], name: str, default: bool) -> bool:
    value = data.get(name, default)
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def count(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2**53:
        raise ValueError(f"{name} must be a non-negative safe integer")
    return value
