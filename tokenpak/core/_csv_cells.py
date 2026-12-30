# SPDX-License-Identifier: Apache-2.0
"""Keep text in a CSV export text when a spreadsheet program opens the file.

Names of models, agents, providers and sessions come from requests. The browser has the
same rule in ``csvCell`` of ``telemetry/dashboard/static/js/charts/chart-factory.js``.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

# Spaces, control characters and invisible characters before the sign do not hide it.
_FORMULA = re.compile(
    r" *[\t\r]|[\s\x00-\x1f\x7f-\x9f\u200b-\u200f\u2060\ufeff]*[=+\-@\uff1d\uff0b\uff0d\uff20]"
)
_NUMBER = re.compile(r" *[+-]?(?:[0-9][0-9,]*(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?%? *")


def _csv_cell(value: Any) -> Any:
    """*value*, with an apostrophe before a text that could start as a formula.

    A number stays a number, also when it is stored as text. Redact secrets first.
    """
    if isinstance(value, str) and _FORMULA.match(value) and not _NUMBER.fullmatch(value):
        return "'" + value
    return value


def _csv_row(values: Iterable[Any]) -> list[Any]:
    """The cells of one CSV row."""
    return [_csv_cell(value) for value in values]
