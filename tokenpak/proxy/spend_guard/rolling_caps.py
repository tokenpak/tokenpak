# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.proxy.tokenpak_guard.rolling_caps``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.proxy.spend_guard.rolling_caps is deprecated; import from "
    "tokenpak.proxy.tokenpak_guard.rolling_caps instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module("tokenpak.proxy.tokenpak_guard.rolling_caps")
