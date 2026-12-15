"""Optional detached signature profile for independently provisioned receivers."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from typing import Any

from tokenpak.services.optimization.verified_context import parse_json
from tokenpak.tip.handoff_evidence import _utc


def authenticated_manifest(
    wire: str, *, signature: str, trust: dict[str, Any], recipient: str
) -> dict[str, Any]:
    """Only a receiver-supplied registry can name a trusted signing key."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    data = parse_json(wire)
    if (
        data["profile"] != "tokenpak.local.handoff.v1"
        or not recipient.strip()
        or recipient == "*"
        or data["recipient"] != recipient
        or not isinstance(trust["revoked"], list)
        or data["sha256"] in trust["revoked"]
        or not data["issuer"].strip()
        or not _utc(data["issued"]) <= datetime.now(timezone.utc) < _utc(data["expires"])
    ):
        raise ValueError("invalid receipt")
    key = trust["issuers"][data["issuer"]]
    verifier = Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True))
    try:
        verifier.verify(base64.b64decode(signature.strip(), validate=True), wire.encode())
    except InvalidSignature as exc:
        raise ValueError("untrusted receipt") from exc
    return data
