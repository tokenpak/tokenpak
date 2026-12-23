# SPDX-License-Identifier: Apache-2.0
"""Where a held request was going, and whether an approval goes to the same place.

An approval sends the stored body of the held request. Its price was
calculated for one destination, so the same body must not go to another one:
some providers name the model in the URL, not in the body.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, MutableMapping
from contextlib import suppress
from urllib.parse import urlsplit

from tokenpak.proxy.circuit_breaker import provider_from_url
from tokenpak.proxy.tokenpak_guard.contracts import GuardOutcome, PendingRequest
from tokenpak.proxy.tokenpak_guard.pending import PendingStore
from tokenpak.proxy.url_credentials import (
    CREDENTIAL_HEADERS,
    credential_kinds,
    without_credentials,
)


def describe(sent_url: str, target_url: str, headers: Mapping[str, str]) -> str:
    """What to store with a hold: the address, and the name and kind of each credential.

    The address is the one that the client sent and the one that the router made
    of it, without credentials. Only the provider knows whether another spelling
    is the same place.
    """
    addresses = [without_credentials(url) for url in (sent_url, target_url)]
    return json.dumps([*addresses, credential_kinds(headers, target_url)])


def keep_held_credentials(headers: MutableMapping[str, str], held: PendingRequest) -> None:
    """Remove each credential header of an approval that the held request did not have."""
    names = json.loads(held.held_route)[2]
    for name in CREDENTIAL_HEADERS.difference(names):
        if name in headers:
            del headers[name]


def _place(destination: str) -> str:
    """The provider and host. A path can name a project or a private endpoint."""
    host = urlsplit(destination).hostname or "an unknown host"
    provider = provider_from_url(destination)
    return host if provider in (host, "unknown") else f"{provider} ({host})"


def refuse_other_route(held: PendingRequest, route: str, audit_db_path: str) -> GuardOutcome | None:
    """Refuse a replay that would not go where the held request was going.

    A hold of an earlier version has no route and is never sent. It is dropped,
    so that the original request can get a new hold.
    """
    stored, current = json.loads(held.held_route or "[]"), json.loads(route)
    if stored and stored[:2] == current[:2] and stored[2].items() <= current[2].items():
        return None
    waits = "The held request still waits and no approval was used."
    if not stored:
        reason = "The request was held by an earlier version of TokenPak."
        waits = "It could not be dropped now, and no approval was used."
        remedy = "Approve it again to drop it. After that, send the original request again."
        with suppress(Exception):
            PendingStore(audit_db_path).retire(held.pending_id)
            waits = "It was dropped and no approval was used."
            remedy = "Send the original request again to get a new hold and approve that one."
    elif stored[:2] != current[:2]:
        there, here = _place(stored[1]), _place(current[1])
        reason = (
            f"The held request goes to another endpoint of {there} than this approval."
            if there == here
            else f"The held request goes to {there}, but this approval goes to {here}."
        )
        remedy = (
            "Approve it with the same model, provider and endpoint as the held request, "
            "or send [TPK: cancel] to drop it."
        )
    else:
        reason = "This approval does not have the same credentials as the held request."
        remedy = (
            "Approve it with the same credential headers and the same kind of credential, "
            "or send [TPK: cancel] to drop it."
        )
    error = {
        "type": "tokenpak_guard_replay_route_mismatch",
        "message": f"TokenPakGuard sent nothing. {reason} {waits} {remedy}",
        "pending_id": held.pending_id,
        "retryable": False,
    }
    return GuardOutcome(
        kind="block",
        response_body=json.dumps({"error": error}).encode("utf-8"),
        http_status=402,
        pending_id=held.pending_id,
    )
