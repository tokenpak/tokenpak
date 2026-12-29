# SPDX-License-Identifier: Apache-2.0
"""Serialize JSON output with null in place of non-finite numbers."""

import json
import math
from typing import Any, TextIO


def finite_or_none(value: object) -> object:
    """Copy JSON containers, replacing non-finite float values with None.

    The copy does not recurse, so it accepts the nesting that the encoder accepts
    and leaves the report of a circular reference to the encoder.
    """
    pending: list[tuple[Any, Any]] = []
    copies: dict[int, tuple[Any, Any]] = {}

    def copy_value(item: Any) -> object:
        if isinstance(item, float) and not math.isfinite(item):
            return None
        if not isinstance(item, (dict, list, tuple)):
            return item
        key = id(item)
        if key not in copies:
            target: Any = {} if isinstance(item, dict) else []
            # Keep the source beside its copy, so that its id is not used again.
            copies[key] = (item, target)
            pending.append((item, target))
        return copies[key][1]

    result = copy_value(value)
    while pending:
        source, target = pending.pop()
        if isinstance(source, dict):
            for name, item in source.items():
                target[name] = copy_value(item)
        else:
            target.extend(copy_value(item) for item in source)
    return result


def dumps(value: object, **kwargs: Any) -> str:
    return json.dumps(finite_or_none(value), allow_nan=False, **kwargs)


def dump(value: object, fp: TextIO, **kwargs: Any) -> None:
    json.dump(finite_or_none(value), fp, allow_nan=False, **kwargs)
