# SPDX-License-Identifier: Apache-2.0
"""Sign licenses with a key for tests. Use ``trust`` so that TokenPak accepts it."""

from __future__ import annotations

import base64
import json
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tokenpak.licensing import _signed_license

_KEY = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))


def sign(license_data: dict[str, Any]) -> dict[str, Any]:
    message = json.dumps(license_data, sort_keys=True, separators=(",", ":")).encode()
    value = base64.urlsafe_b64encode(_KEY.sign(message)).decode()
    envelope = {"algorithm": "ed25519", "key_id": _signed_license.KEY_ID, "value": value}
    return {**license_data, "signature": envelope}


def trust(monkeypatch) -> None:
    public = base64.urlsafe_b64encode(_KEY.public_key().public_bytes_raw()).decode()
    monkeypatch.setattr(_signed_license, "PUBLIC_KEY", public)
