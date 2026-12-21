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
        "_live_dict",
    }
)

_OBJ_GETATTR = object.__getattribute__
_OBJ_SETATTR = object.__setattr__
_OBJ_DELATTR = object.__delattr__


class _LiveNamespaceDict(dict):
    """Live dict view bridging ``vars(spend_guard)`` to ``tokenpak_guard.__dict__``.

    Mutations via ``monkeypatch.setitem(vars(spend_guard), ...)`` or
    ``unittest.mock.patch.dict(spend_guard.__dict__, ...)`` write directly into
    the canonical module's namespace while keeping shim-specific metadata
    (``__name__``, ``__path__``, ``__spec__``) isolated on the shim.
    """

    def __init__(self, own: dict, target_getter) -> None:
        super().__init__()
        self._own = own
        self._target_getter = target_getter
        self._refresh()

    def _target_dict(self) -> dict:
        return _OBJ_GETATTR(self._target_getter(), "__dict__")

    def _refresh(self) -> None:
        target_dict = self._target_dict()
        super().clear()
        for key, value in target_dict.items():
            if key not in _OWN_ATTRS:
                super().__setitem__(key, value)
        for key, value in self._own.items():
            if key in _OWN_ATTRS:
                super().__setitem__(key, value)

    def __getitem__(self, key):
        if key in _OWN_ATTRS:
            return self._own[key]
        return self._target_dict()[key]

    def get(self, key, default=None):
        if key in _OWN_ATTRS:
            return self._own.get(key, default)
        return self._target_dict().get(key, default)

    def __contains__(self, key) -> bool:
        if key in _OWN_ATTRS:
            return key in self._own
        return key in self._target_dict()

    def __setitem__(self, key, value) -> None:
        if key in _OWN_ATTRS:
            self._own[key] = value
        else:
            self._target_dict()[key] = value
        super().__setitem__(key, value)

    def __delitem__(self, key) -> None:
        if key in _OWN_ATTRS:
            del self._own[key]
        else:
            del self._target_dict()[key]
        super().pop(key, None)

    def pop(self, key, *args):
        if key in _OWN_ATTRS:
            result = self._own.pop(key, *args)
        else:
            result = self._target_dict().pop(key, *args)
        super().pop(key, None)
        return result

    def setdefault(self, key, default=None):
        if key in self:
            return self[key]
        self[key] = default
        return default

    def update(self, *args, **kwargs) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def clear(self) -> None:
        target_dict = self._target_dict()
        for key in list(target_dict.keys()):
            if key not in _OWN_ATTRS:
                target_dict.pop(key, None)
        self._refresh()

    def keys(self):
        self._refresh()
        return super().keys()

    def values(self):
        self._refresh()
        return super().values()

    def items(self):
        self._refresh()
        return super().items()

    def __iter__(self):
        self._refresh()
        return super().__iter__()

    def __len__(self) -> int:
        self._refresh()
        return super().__len__()


class _SpendGuardProxyModule(_types.ModuleType):
    """Module proxy forwarding attribute access to ``tokenpak.proxy.tokenpak_guard``."""

    def _target(self) -> _types.ModuleType:
        return _importlib.import_module("tokenpak.proxy.tokenpak_guard")

    def _live_dict(self) -> dict:
        own = _OBJ_GETATTR(self, "__dict__")
        cached = own.get("_live_dict_view")
        if cached is None:
            cached = _LiveNamespaceDict(own, lambda: _OBJ_GETATTR(self, "_target")())
            own["_live_dict_view"] = cached
        cached._refresh()
        return cached

    def __getattribute__(self, name: str):
        if name == "__dict__":
            return _OBJ_GETATTR(self, "_live_dict")()
        if name in _OWN_ATTRS:
            return _OBJ_GETATTR(self, name)
        return getattr(_OBJ_GETATTR(self, "_target")(), name)

    def __setattr__(self, name: str, value) -> None:
        if name in _OWN_ATTRS:
            _OBJ_SETATTR(self, name, value)
            return
        setattr(_OBJ_GETATTR(self, "_target")(), name, value)

    def __delattr__(self, name: str) -> None:
        if name in _OWN_ATTRS:
            _OBJ_DELATTR(self, name)
            return
        target = _OBJ_GETATTR(self, "_target")()
        if hasattr(target, name):
            delattr(target, name)

    def __dir__(self) -> list[str]:
        return sorted(set(_OBJ_GETATTR(self, "_live_dict")().keys()) | set(dir(self._target())))


_current = _sys.modules[__name__]
_proxy = _SpendGuardProxyModule(__name__, __doc__)
_proxy.__file__ = __file__
_proxy.__package__ = __package__
_proxy.__path__ = [str(_Path(__file__).resolve().parent)]
_proxy.__spec__ = getattr(_current, "__spec__", None)
_proxy.__loader__ = getattr(_current, "__loader__", None)
_sys.modules[__name__] = _proxy
