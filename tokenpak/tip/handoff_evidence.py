# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.protocol.handoff_evidence``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import warnings as _warnings

_warnings.warn(
    "tokenpak.tip.handoff_evidence is deprecated; import from tokenpak.protocol.handoff_evidence instead.",
    DeprecationWarning,
    stacklevel=2,
)

_sys.modules[__name__] = _importlib.import_module("tokenpak.protocol.handoff_evidence")
