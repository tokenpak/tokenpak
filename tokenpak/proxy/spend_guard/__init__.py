# SPDX-License-Identifier: Apache-2.0
"""Deprecated compatibility shim for ``tokenpak.proxy.tokenpak_guard``.

All TokenPakGuard implementation modules now live in
:mod:`tokenpak.proxy.tokenpak_guard`. This package forwards attribute reads,
writes, and submodule imports transparently to the canonical package so
existing imports, ``isinstance`` checks, ``monkeypatch``, and
``unittest.mock.patch`` calls continue to work without modification.
"""

from __future__ import annotations

import importlib as _importlib
import sys as _sys
import types as _types
import warnings as _warnings
from pathlib import Path as _Path

_warnings.warn(
    "tokenpak.proxy.spend_guard is deprecated; import from tokenpak.proxy.tokenpak_guard instead.",
    DeprecationWarning,
    stacklevel=2,
)

_OWN_ATTRS = frozenset(
    {
        "__name__",
        "__doc__",
        "__package__",
        "__loader__",
        "__spec__",
        "__file__",
        "__path__",
        "__cached__",
        "__dict__",
        "__class__",
        "_target_module",
    }
)


class _SpendGuardProxyModule(_types.ModuleType):
    """Module proxy forwarding attribute access to ``tokenpak.proxy.tokenpak_guard``."""

    def _target(self) -> _types.ModuleType:
        return _importlib.import_module("tokenpak.proxy.tokenpak_guard")

    def __getattr__(self, name: str):
        return getattr(self._target(), name)

    def __setattr__(self, name: str, value) -> None:
        if name in _OWN_ATTRS:
            super().__setattr__(name, value)
            return
        setattr(self._target(), name, value)

    def __delattr__(self, name: str) -> None:
        if name in _OWN_ATTRS:
            super().__delattr__(name)
            return
        delattr(self._target(), name)

    def __dir__(self) -> list[str]:
        return sorted(set(super().__dir__()) | set(dir(self._target())))


_current = _sys.modules[__name__]
_proxy = _SpendGuardProxyModule(__name__, __doc__)
_proxy.__file__ = __file__
_proxy.__package__ = __package__
_proxy.__path__ = [str(_Path(__file__).resolve().parent)]
_proxy.__spec__ = getattr(_current, "__spec__", None)
_proxy.__loader__ = getattr(_current, "__loader__", None)
_sys.modules[__name__] = _proxy
