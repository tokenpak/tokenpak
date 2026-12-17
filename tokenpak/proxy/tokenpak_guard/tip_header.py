# SPDX-License-Identifier: Apache-2.0
"""Compatibility alias for ``tokenpak.proxy.tokenpak_guard.directive``."""

from __future__ import annotations

import importlib as _importlib
import sys as _sys

_sys.modules[__name__] = _importlib.import_module("tokenpak.proxy.tokenpak_guard.directive")
