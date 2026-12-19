# SPDX-License-Identifier: Apache-2.0
"""Resolve the proxy selected by the current CLI environment."""

from __future__ import annotations

import os


def proxy_base_url() -> str:
    """Prefer an explicit URL, then the port that `tokenpak start` selects."""
    explicit = os.environ.get("TOKENPAK_PROXY_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    from tokenpak.core.runtime._proxy_port import selected_port

    return f"http://127.0.0.1:{selected_port(strict=False)}"
