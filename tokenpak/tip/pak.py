# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.protocol.pak``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.tip.pak is deprecated; import from tokenpak.protocol.pak instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module("tokenpak.protocol.pak")
