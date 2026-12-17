# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.cli.commands.protocol``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.cli.commands.tip is deprecated; import from tokenpak.cli.commands.protocol instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module("tokenpak.cli.commands.protocol")
