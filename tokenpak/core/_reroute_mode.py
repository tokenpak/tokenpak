# SPDX-License-Identifier: Apache-2.0
"""Which mode Session Reroute has, and what is wrong with the configured one."""

from __future__ import annotations

import re
from collections.abc import Mapping

REROUTE_MODES = ("off", "advise", "enforce")
REROUTE_VARIABLE = "TOKENPAK_REROUTE_MODE"


def resolve_reroute_mode(saved: object, environ: Mapping[str, str]) -> tuple[str, str, str]:
    """The mode, the name of its setting, and the problem with its value or ``""``.

    The variable wins over the *saved* value. An unknown value counts as ``advise``.
    """
    if REROUTE_VARIABLE in environ:
        name, value = REROUTE_VARIABLE, environ[REROUTE_VARIABLE]
    elif saved is None:
        return "advise", "reroute.mode", ""
    else:  # YAML reads `mode: off` as false.
        name, value = "reroute.mode", "off" if saved is False else str(saved)
    word = value.strip().lower()
    if word in REROUTE_MODES:
        return word, name, ""
    # Only a short plain word is shown. Another value can be private text.
    shown = f'value "{word}"' if re.fullmatch(r"[a-z0-9_-]{1,16}", word) else "value"
    words = ", ".join(REROUTE_MODES)
    return "advise", name, f"must be one of: {words}. The unknown {shown} counts as advise."
