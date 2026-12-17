# SPDX-License-Identifier: Apache-2.0
"""Resolve the proxy selected by the current CLI environment."""

from __future__ import annotations

import os


def proxy_base_url() -> str:
    """Prefer an explicit URL, then the selected port, then the local default."""
    explicit = os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    port = os.environ.get("TOKENPAK_PORT", "8766").strip() or "8766"
    return f"http://127.0.0.1:{port}"
