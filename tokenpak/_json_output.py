# SPDX-License-Identifier: Apache-2.0
"""Serialize JSON output with null in place of non-finite numbers."""

import json
import math


def finite_or_none(value):
    """Copy JSON containers without consuming the encoder's recursion budget."""
    pending = []
    copies = {}

    def copy_value(item):
        if isinstance(item, float) and not math.isfinite(item):
            return None
        if not isinstance(item, (dict, list, tuple)):
            return item

        key = id(item)
        if key not in copies:
            target = {} if isinstance(item, dict) else []
            # Retain the source alongside its copy so its id cannot be reused.
            # Copy back-references too, leaving cycle detection to the encoder.
            copies[key] = (item, target)
            pending.append((item, target))
        return copies[key][1]

    result = copy_value(value)
    while pending:
        source, target = pending.pop()
        if isinstance(source, dict):
            for key, item in source.items():
                target[key] = copy_value(item)
        else:
            for item in source:
                target.append(copy_value(item))
    return result


def _encoder(
    *,
    cls=None,
    skipkeys=False,
    ensure_ascii=True,
    check_circular=True,
    indent=None,
    separators=None,
    default=None,
    sort_keys=False,
    **kwargs,
):
    if cls is None:
        cls = json.JSONEncoder
    return cls(
        skipkeys=skipkeys,
        ensure_ascii=ensure_ascii,
        check_circular=check_circular,
        allow_nan=False,
        indent=indent,
        separators=separators,
        default=default,
        sort_keys=sort_keys,
        **kwargs,
    )


def dumps(value, **kwargs):
    # Call the encoder directly, with the same stack depth as json.dumps.
    return _encoder(**kwargs).encode(finite_or_none(value))


def dump(value, fp, **kwargs):
    for chunk in _encoder(**kwargs).iterencode(finite_or_none(value)):
        fp.write(chunk)
