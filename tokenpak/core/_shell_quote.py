# SPDX-License-Identifier: Apache-2.0
"""Quote a value for a command that TokenPak shows and a person runs."""

from __future__ import annotations

import os
import re
import shlex

_SAFE_CLI_TOKEN = re.compile(r"^[A-Za-z0-9_./:\\@+-]+$")


def _quote_cli(value: str) -> str:
    """Quote a CLI argument value safely without shell/PowerShell variable expansion."""
    if _SAFE_CLI_TOKEN.fullmatch(value) and (os.name == "nt" or "\\" not in value):
        return value
    if os.name == "nt":
        # PowerShell also ends a text at a typographic single quote.
        return "'" + re.sub("(['\u2018-\u201b])", r"\1\1", value) + "'"
    return shlex.quote(value)
