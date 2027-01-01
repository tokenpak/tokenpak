# SPDX-License-Identifier: Apache-2.0
"""The access token of the web dashboard, for ``dashboard.require_token``.

The page itself has no data, and a browser cannot send a header when it opens a page.
So everybody can open it, and it sends the token with each request for data. A program
on this computer that is no browser needs no token. It can read the same numbers in the
files of TokenPak.
"""

from __future__ import annotations

import contextlib
import hmac
import os
from collections.abc import Mapping
from email.message import Message
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from tokenpak.proxy import config

TOKEN_HEADER = "X-TokenPak-Dashboard-Token"

_DATA = frozenset(
    {
        "/api/goals",
        "/cache-stats",
        "/circuit-breakers",
        "/degradation",
        "/inflight",
        "/metrics",
        "/metrics/dashboard",
        "/recent",
        "/savings",
        "/stats",
        "/stats/last",
        "/stats/session",
        "/status",
        "/traces",
        "/vault",
    }
)
_DATA_BELOW = (
    "/trace/",
    "/v1/cache-audit",
    "/v1/dashboard/",
    "/v1/export/",
    "/v1/guard/",
    # These three answer from the ledger. No provider gets them.
    "/v1/messages/forecast",
    "/v1/messages/reroute",
    "/v1/messages/session-economics",
    "/v1/paks/",
    "/v1/reroute/",
    "/v1/sessions",
    "/v1/spend-guard/",
)
#: The API for local programs has sessions, journals and costs. ``TOKENPAK_PROXY_KEY`` is
#: its own key. Without one the token protects it from a browser.
_LOCAL_API = ("/pak/v1/", "/tpk/v1/")
#: A server in front of this one adds one of these, or a name with ``x-forwarded-``. Then
#: the client can be on another computer.
_FORWARDED = frozenset({"cf-connecting-ip", "forwarded", "via", "x-real-ip"})


class Refusal(NamedTuple):
    status: int
    code: str
    message: str


def is_from_web_page(headers: Mapping[str, str]) -> bool:
    """Whether a browser sent the request for a web page.

    A browser adds ``Origin`` or ``Sec-Fetch-Site``, and other clients do not. It
    can leave both out for a simple GET, so its ``User-Agent`` decides too.
    PowerShell uses the same form, with its own name in it.
    """
    for name, value in headers.items():
        name, value = str(name).lower(), str(value).lower()
        if name in ("origin", "sec-fetch-site"):
            return True
        if name == "user-agent" and value.startswith("mozilla/") and "powershell/" not in value:
            return True
    return False


def _is_data(path: str) -> bool:
    # These routes also answer a request with the whole address in its first line.
    with contextlib.suppress(ValueError):
        if urlsplit(path).path.startswith(_LOCAL_API):
            return not os.environ.get("TOKENPAK_PROXY_KEY", "").strip()
    return path in _DATA or path.startswith(_DATA_BELOW)


def refusal(target: str, headers: Mapping[str, str]) -> Refusal | None:
    """Why a request for the data of the dashboard must be refused, or None."""
    path, _, query = target.partition("?")
    if not config.DASHBOARD_AUTH_ENABLED or not _is_data(path):
        return None
    if "token" in parse_qs(query, keep_blank_values=True):
        # An address is stored in the history of a browser and in log files.
        return Refusal(401, "token_in_address", f"Send the token in the header {TOKEN_HEADER}.")
    given = _given(headers)
    if not given:
        names = [name.lower() for name in headers.keys()]
        forwarded = any(n in _FORWARDED or n.startswith("x-forwarded-") for n in names)
        if not forwarded and not is_from_web_page(headers):
            return None
    return _token_refusal(given)


def has_token(headers: Mapping[str, str] | Message[str, str]) -> bool:
    """Whether the request has the token of a dashboard that needs one."""
    given = _given(headers)
    return bool(config.DASHBOARD_AUTH_ENABLED and given) and _token_refusal(given) is None


def _given(headers: Mapping[str, str] | Message[str, str]) -> list[str]:
    return [value for name, value in headers.items() if name.lower() == TOKEN_HEADER.lower()]


def _token_refusal(given: list[str]) -> Refusal | None:
    """Why the values *given* of the header are not the token, or None."""
    try:
        from tokenpak.telemetry.token_manager import load_or_create_token

        expected = load_or_create_token().encode()
    except (OSError, ValueError):
        expected = b""
    if not expected:
        return Refusal(503, "token_not_readable", "The file with the token cannot be read.")
    if len(given) == 1 and hmac.compare_digest(
        given[0].strip().encode("utf-8", "replace"), expected
    ):
        return None
    return Refusal(
        401,
        "dashboard_token_required",
        "The dashboard needs its access token. `tokenpak dashboard --show-token` shows it.",
    )
