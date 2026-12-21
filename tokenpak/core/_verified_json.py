# SPDX-License-Identifier: Apache-2.0
"""Strict UTF-8 JSON parsing and SHA-256 digest helpers.

Shared pure-stdlib primitives used by both ``tokenpak.tip`` (future
``tokenpak.protocol``) and ``tokenpak.services.optimization.verified_context``.
Kept in ``tokenpak.core`` so protocol contracts never import upward into
``tokenpak.services``.
"""

from __future__ import annotations

__all__: list[str] = []

import hashlib
import json
import math
from typing import Any


def digest(text: str) -> str:
    """Return the hex SHA-256 digest of *text* encoded as UTF-8."""
    return hashlib.sha256(text.encode()).hexdigest()


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate property")
    return data


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("invalid number")
    return number


def parse_json(text: str) -> Any:
    """Parse *text* rejecting duplicate keys and non-finite numbers."""
    return json.loads(text, object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
