# SPDX-License-Identifier: Apache-2.0
"""Which handoff preference applies to a held request, and why."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional

HANDOFF_MODES = ("advise", "confirm", "auto")
HANDOFF_VARIABLE = "TOKENPAK_REROUTE_HANDOFF_MODE"


@dataclass(frozen=True)
class HandoffMode:
    """``effective`` is ``off``, ``not_set``, ``advise`` or ``confirm``, and never ``auto``."""

    effective: str = "not_set"
    configured: Optional[str] = None  # Only a known word. A wrong value can be private text.
    source: str = "default"
    reason: str = "not set, as before"
    valid: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "effective": self.effective,
            "source": self.source,
            "reason": self.reason,
            "auto_available": False,
        }


def resolve_handoff_mode(
    section: Mapping[str, Any], environ: Mapping[str, str], *, reroute_on: bool = True
) -> HandoffMode:
    """The preference in the ``reroute`` *section* or its variable, which wins."""
    source, value = HANDOFF_VARIABLE, environ.get(HANDOFF_VARIABLE)
    if not value:
        source, value = "reroute.handoff_mode", section.get("handoff_mode")
    if value is None:
        found = HandoffMode()
    else:
        word = value.strip().lower() if isinstance(value, str) else ""
        if word == "auto":
            reason = "auto is not available in this version, so confirm applies"
            found = HandoffMode("confirm", "auto", source, reason)
        elif word in HANDOFF_MODES:
            found = HandoffMode(word, word, source, f"set in {source}")
        else:
            reason = f"{source} is not one of {', '.join(HANDOFF_MODES)}, so advise applies"
            found = HandoffMode("advise", None, source, reason, valid=False)
    if reroute_on:
        return found
    reason = "Session Reroute is off, and that wins over the handoff preference"
    return HandoffMode("off", found.configured, found.source, reason, found.valid)
