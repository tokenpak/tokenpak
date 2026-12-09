# SPDX-License-Identifier: Apache-2.0
"""Strict JSON readers for output assertions."""

import json


def _reject_constant(constant):
    raise AssertionError(f"Invalid JSON constant: {constant}")


def loads_strict(text):
    return json.loads(text, parse_constant=_reject_constant)


def loads_strict_lines(text):
    return [loads_strict(line) for line in text.splitlines() if line.strip()]
