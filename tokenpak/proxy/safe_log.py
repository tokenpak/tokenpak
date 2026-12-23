# SPDX-License-Identifier: Apache-2.0
"""Log lines that cannot change what happens to a request."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def log_safely(write: Callable[..., Any], *args: Any, **kwargs: Any) -> None:
    """Call ``write``. A log handler that raises must not change the answer.

    Call this outside an ``except`` block. A log handler that fails prints the
    error that is being handled too, and its text can quote the request.
    """
    try:
        write(*args, **kwargs)
    except Exception:
        pass
