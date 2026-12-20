"""The answer to a request that must go through a compliance provider.

Guides up to 1.36.1 said that ``TOKENPAK_COMPLIANCE_PROVIDER=bedrock`` and the
header ``X-TokenPak-Compliance: bedrock`` send requests to Amazon Bedrock. There
is no such route. The request would go to the provider of its address, which is
what the user wanted to prevent, so the proxy refuses it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

ERROR_TYPE = "compliance_route_unavailable"
_VARIABLE = "TOKENPAK_COMPLIANCE_PROVIDER"
_HEADER = "X-TokenPak-Compliance"
_NO_ROUTE_WANTED = {"", "0", "anthropic", "default", "direct", "false", "no", "none", "off"}


def refusal(headers: Mapping[str, str] | None) -> str | None:
    """Return the error text for a request with *headers*, or None to send it.

    The header of a request has priority over the variable.
    """
    what, wanted = _VARIABLE, [os.environ.get(_VARIABLE, "")]
    given = [str(v) for name, v in (headers or {}).items() if str(name).lower() == _HEADER.lower()]
    if given:
        what, wanted = _HEADER, given
    if all(value.strip().lower() in _NO_ROUTE_WANTED for value in wanted):
        return None
    return (
        "TokenPak did not send this request. It has no route through a compliance provider "
        "such as Amazon Bedrock. Connect the client directly to that provider, or remove "
        f"{what} to use the normal provider."
    )
