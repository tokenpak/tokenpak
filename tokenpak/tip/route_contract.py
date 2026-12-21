# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.protocol.route_contract``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.tip.route_contract is deprecated; import from tokenpak.protocol.route_contract instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module("tokenpak.protocol.route_contract")
