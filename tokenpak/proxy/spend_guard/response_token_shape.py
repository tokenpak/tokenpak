# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.proxy.tokenpak_guard.response_token_shape``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.proxy.spend_guard.response_token_shape is deprecated; import from "
    "tokenpak.proxy.tokenpak_guard.response_token_shape instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module(
    "tokenpak.proxy.tokenpak_guard.response_token_shape"
)
