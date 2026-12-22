"""TokenPak extensions registry — adapter discovery and registration.

Registry adapters (e.g., Claude Code, OpenClaw) register themselves here
so the proxy and CLI can discover and use them by name.

Usage::

    from tokenpak import extensions

    # Register an adapter
    extensions.register("claude-code", my_adapter_instance)

    # Check / retrieve
    if extensions.is_loaded("claude-code"):
        adapter = extensions.get("claude-code")

    # Discover all installed adapters (via entry points)
    extensions.discover()
"""

from __future__ import annotations

import logging
import warnings
from typing import Any, Dict, Optional

_log = logging.getLogger(__name__)

_DEPRECATION_MSG = (
    "tokenpak.core.extensions (entry point group 'tokenpak.sdk') is deprecated "
    "and scheduled for removal in a future major release; migrate to "
    "tokenpak.harnesses (HarnessAdapter SPI)."
)

# Internal registry — maps adapter name → adapter instance
_EXTENSIONS: Dict[str, Any] = {}


def register(name: str, adapter: Any) -> None:
    """Register an adapter instance under *name*.

    .. deprecated:: 1.38.0
        Use ``tokenpak.harnesses`` (``HarnessAdapter`` SPI) instead.
        Scheduled for removal in a future major release.
    """
    warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
    if name in _EXTENSIONS:
        _log.warning("extensions.register: overwriting existing adapter %r", name)
    _EXTENSIONS[name] = adapter
    _log.info("extensions.register: registered adapter %r", name)


def get(name: str) -> Optional[Any]:
    """Retrieve a registered adapter by name, or None if not found."""
    return _EXTENSIONS.get(name)


def is_loaded(name: str) -> bool:
    """Return True if an adapter is registered under *name*."""
    return name in _EXTENSIONS


def list_adapters() -> Dict[str, Any]:
    """Return a copy of the registry."""
    return dict(_EXTENSIONS)


def discover() -> int:
    """Discover and load adapters from installed entry points.

    .. deprecated:: 1.38.0
        Use ``tokenpak.harnesses`` (``HarnessAdapter`` SPI) instead.
        Scheduled for removal in a future major release.
    """
    warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
    loaded = 0
    try:
        from importlib.metadata import entry_points

        # TokenPak requires Python 3.10+, whose entry_points API supports
        # selecting a group directly without the deprecated dict interface.
        adapter_eps = entry_points(group="tokenpak.sdk")

        for ep in adapter_eps:
            try:
                mod = ep.load()
                if hasattr(mod, "register"):
                    mod.register()
                    loaded += 1
                    _log.info("extensions.discover: loaded %s from entry point", ep.name)
            except Exception as exc:
                _log.warning("extensions.discover: failed to load %s: %s", ep.name, exc)
    except ImportError:
        _log.debug("extensions.discover: importlib.metadata not available")

    return loaded
