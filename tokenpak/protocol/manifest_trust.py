"""Optional detached signature profile for independently provisioned receivers."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
from typing import Any

from tokenpak.protocol.handoff_evidence import _utc
from tokenpak.services.optimization.verified_context import parse_json


def _issuer_key(entry: Any, data: dict[str, Any]) -> str:
    """Accept a legacy public key or a receiver's exact workspace and recipient grants."""
    if isinstance(entry, str):
        return entry
    if not isinstance(entry, dict) or set(entry) != {"key", "grants", "max_lifetime_seconds"}:
        raise ValueError("invalid issuer policy")
    lifetime = entry["max_lifetime_seconds"]
    if (
        type(lifetime) is not int
        or lifetime <= 0
        or (_utc(data["expires"]) - _utc(data["issued"])).total_seconds() > lifetime
    ):
        raise ValueError("invalid lifetime")
    grants = entry["grants"]
    if not isinstance(grants, list) or not all(
        isinstance(g, dict)
        and set(g) == {"workspace", "recipient"}
        and all(isinstance(s, str) and s and s == s.strip() and s != "*" for s in g.values())
        for g in grants
    ):
        raise ValueError("invalid grants")
    if {"workspace": data["workspace"], "recipient": data["recipient"]} not in grants:
        raise ValueError("issuer outside scope")
    return entry["key"]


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
    key = _issuer_key(trust["issuers"][data["issuer"]], data)
    verifier = Ed25519PublicKey.from_public_bytes(base64.b64decode(key, validate=True))
    try:
        verifier.verify(base64.b64decode(signature.strip(), validate=True), wire.encode())
    except InvalidSignature as exc:
        raise ValueError("untrusted receipt") from exc
    return data
