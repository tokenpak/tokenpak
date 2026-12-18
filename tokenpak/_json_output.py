# SPDX-License-Identifier: Apache-2.0
"""Serialize JSON output with null in place of non-finite numbers."""

import json
import math
from typing import Any, TextIO


def finite_or_none(value: object) -> object:
    """Copy JSON containers, replacing non-finite float values with None."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: finite_or_none(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [finite_or_none(item) for item in value]
    return value


def dumps(value: object, **kwargs: Any) -> str:
    return json.dumps(finite_or_none(value), allow_nan=False, **kwargs)


def dump(value: object, fp: TextIO, **kwargs: Any) -> None:
    json.dump(finite_or_none(value), fp, allow_nan=False, **kwargs)
