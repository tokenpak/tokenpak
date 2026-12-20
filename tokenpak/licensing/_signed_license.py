# SPDX-License-Identifier: Apache-2.0
"""Check a signed license file as TokenPak Pro does.

The issuer signs the license without its ``signature`` entry, as JSON with sorted keys
and no spaces (Ed25519). TokenPak Pro writes its own notes into the installed file after
that, for example that the license server has withdrawn the license. Nobody signs these
notes. So they can only take access away, and never give it.
"""

from __future__ import annotations

import base64
import json
from typing import Any, Mapping, Optional

KEY_ID = "tokenpak-license-v2"
#: The public half of the issuer's key. It can only check a signature.
PUBLIC_KEY = "xphcquTSJqf73vsBMCxC4Ir3b-wmo8QsTR9341o4cSs"  # gitleaks:allow

#: Where TokenPak Pro keeps its notes. Older versions wrote them next to the license.
LOCAL_STATE = "local_state"
_OLDER_NOTES = frozenset(
    {
        "last_revalidated_at",
        "last_revalidation_status",
        "last_revalidation_attempt_at",
        "max_activations",
        "current_activations",
        "account_id",
        "revoked",
        "revoked_at",
    }
)
_NOT_VALID = frozenset(
    {"degraded", "expired", "offline-expired", "revoked", "suspended", "user-revoked"}
)

VERIFIED = "verified"


def _signature(data: Mapping[str, Any]) -> Optional[bytes]:
    envelope = data.get("signature")
    value = envelope.get("value") if isinstance(envelope, dict) else None
    try:
        return base64.urlsafe_b64decode(str(value or "") + "==")
    except ValueError:
        return None


def check(data: Mapping[str, Any]) -> tuple[Optional[dict[str, Any]], str]:
    """The license as the issuer signed it, and :data:`VERIFIED`. Else None and the reason."""
    envelope = data.get("signature")
    if not isinstance(envelope, dict):
        return None, "no_signature"
    if str(envelope.get("algorithm")).lower() != "ed25519":
        return None, "unsupported_alg"
    signature = _signature(data)
    if signature is None:
        return None, "bad_signature_b64"
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        return None, "crypto_unavailable"
    key = Ed25519PublicKey.from_public_bytes(base64.urlsafe_b64decode(PUBLIC_KEY + "=="))
    without_notes = {name: value for name, value in data.items() if name != LOCAL_STATE}
    without_older_notes = {
        name: value for name, value in without_notes.items() if name not in _OLDER_NOTES
    }
    # The file as it is comes first: a name of a note can also be a part of the license.
    for license_data in (dict(data), without_notes, without_older_notes):
        terms = {name: value for name, value in license_data.items() if name != "signature"}
        try:
            message = json.dumps(terms, sort_keys=True, separators=(",", ":")).encode()
            key.verify(signature, message)
        except InvalidSignature:
            continue
        except (RecursionError, ValueError):
            return None, "verifier_error"
        return license_data, VERIFIED
    other_key = envelope.get("key_id") not in (None, KEY_ID)
    return None, "unknown_key" if other_key else "signature_mismatch"


def same(data: Mapping[str, Any], terms: Mapping[str, Any]) -> bool:
    """Whether *data* is the license *terms*, also if somebody changed its file after that."""
    return bool(_signature(data)) and _signature(data) == _signature(terms)


def notes(data: Mapping[str, Any], terms: Mapping[str, Any]) -> dict[str, Any]:
    """The notes in the file *data* of the license *terms*, as one entry."""
    older = {
        name: data[name]
        for name in _OLDER_NOTES
        if name in data and (name not in terms or data[name] != terms[name])
    }
    local = data.get(LOCAL_STATE)
    local = local if isinstance(local, dict) else {}
    both = {**older, **local}
    if withdrawn({**older, LOCAL_STATE: local}):
        # One of two notes with the same name is enough to take the access away.
        both["revoked"] = True
    return both


def withdrawn(data: Mapping[str, Any]) -> str:
    """The status of a license that is not valid any more, or ``""``.

    The same rules as in TokenPak Pro, so that both say the same.
    """
    notes = data.get(LOCAL_STATE)
    if not isinstance(notes, dict):
        notes = {}
    if data.get("revoked") is True or notes.get("revoked") is True:
        return "revoked"
    if data.get("degraded") is True:
        return "degraded"
    for name in ("status", "activation_state"):
        status = str(data.get(name)).strip().lower()
        if status in _NOT_VALID:
            return status
    for source in (data, notes):
        answer = str(source.get("last_revalidation_status")).strip().lower()
        if answer.startswith(("downgraded-", "rejected-")):
            return "revoked"
    return ""
