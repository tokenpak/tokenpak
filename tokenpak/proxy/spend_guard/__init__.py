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
        "__class__",
        "_target_module",
        "_target",
        "_sync_dict",
    }
)

_OBJ_GETATTR = object.__getattribute__
_OBJ_SETATTR = object.__setattr__
_OBJ_DELATTR = object.__delattr__


class _SpendGuardProxyModule(_types.ModuleType):
    """Module proxy forwarding attribute access to ``tokenpak.proxy.tokenpak_guard``."""

    def _target(self) -> _types.ModuleType:
        return _importlib.import_module("tokenpak.proxy.tokenpak_guard")

    def _sync_dict(self) -> dict:
        own = _OBJ_GETATTR(self, "__dict__")
        target_dict = _OBJ_GETATTR(self._target(), "__dict__")
        for key in list(own.keys()):
            if key not in _OWN_ATTRS and key not in target_dict:
                own.pop(key, None)
        for key, value in target_dict.items():
            if key not in _OWN_ATTRS:
                own[key] = value
        return own

    def __getattribute__(self, name: str):
        if name == "__dict__":
            return _OBJ_GETATTR(self, "_sync_dict")()
        if name in _OWN_ATTRS:
            return _OBJ_GETATTR(self, name)
        return getattr(_OBJ_GETATTR(self, "_target")(), name)

    def __setattr__(self, name: str, value) -> None:
        if name in _OWN_ATTRS:
            _OBJ_SETATTR(self, name, value)
            return
        setattr(_OBJ_GETATTR(self, "_target")(), name, value)
        _OBJ_GETATTR(self, "__dict__")[name] = value

    def __delattr__(self, name: str) -> None:
        if name in _OWN_ATTRS:
            _OBJ_DELATTR(self, name)
            return
        target = _OBJ_GETATTR(self, "_target")()
        if hasattr(target, name):
            delattr(target, name)
        _OBJ_GETATTR(self, "__dict__").pop(name, None)

    def __dir__(self) -> list[str]:
        return sorted(set(_OBJ_GETATTR(self, "_sync_dict")().keys()) | set(dir(self._target())))


_current = _sys.modules[__name__]
_proxy = _SpendGuardProxyModule(__name__, __doc__)
_proxy.__file__ = __file__
_proxy.__package__ = __package__
_proxy.__path__ = [str(_Path(__file__).resolve().parent)]
_proxy.__spec__ = getattr(_current, "__spec__", None)
_proxy.__loader__ = getattr(_current, "__loader__", None)
_sys.modules[__name__] = _proxy
