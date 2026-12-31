# SPDX-License-Identifier: Apache-2.0
"""Which mode Session Reroute has, also for sub-agents, and what is wrong with a configured one."""

from __future__ import annotations

import re
from collections.abc import Mapping

REROUTE_MODES = ("off", "advise", "enforce")
REROUTE_VARIABLE = "TOKENPAK_REROUTE_MODE"
#: What ``enforce`` does with a request of a sub-agent, in which nobody can answer: pause it as
#: well, or only record the recommendation. The other modes pause nothing.
SUBAGENT_MODES = ("enforce", "advise")
SUBAGENT_VARIABLE = "TOKENPAK_REROUTE_SUBAGENTS"


def resolve_reroute_mode(saved: object, environ: Mapping[str, str]) -> tuple[str, str, str]:
    """The mode, the name of its setting, and the problem with its value or ``""``.

    The variable wins over the *saved* value. An unknown value counts as ``advise``.
    """
    return _resolve(REROUTE_MODES, "advise", "reroute.mode", saved, REROUTE_VARIABLE, environ)


def resolve_subagent_mode(saved: object, environ: Mapping[str, str]) -> tuple[str, str, str]:
    """The same for ``reroute.subagents``. An unknown value counts as ``enforce``, the default."""
    return _resolve(
        SUBAGENT_MODES, "enforce", "reroute.subagents", saved, SUBAGENT_VARIABLE, environ
    )


def _resolve(
    words: tuple[str, ...],
    default: str,
    name: str,
    saved: object,
    variable: str,
    environ: Mapping[str, str],
) -> tuple[str, str, str]:
    if variable in environ:
        name, value = variable, environ[variable]
    elif saved is None:
        return default, name, ""
    else:  # YAML reads `off` without quotes as false.
        value = "off" if saved is False else str(saved)
    word = value.strip().lower()
    if word in words:
        return word, name, ""
    # Only a short plain word is shown. Another value can be private text.
    shown = f'value "{word}"' if re.fullmatch(r"[a-z0-9_-]{1,16}", word) else "value"
    text = f"must be one of: {', '.join(words)}. The unknown {shown} counts as {default}."
    return default, name, text
