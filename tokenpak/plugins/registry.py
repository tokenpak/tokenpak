"""Plugin registry — discovery, registration, and ordered retrieval."""

import importlib
import json
import logging
import os
import warnings
from pathlib import Path
from typing import List, Type

from tokenpak.plugins.base import CompressorPlugin

logger = logging.getLogger(__name__)

_DEPRECATION_MSG = (
    "tokenpak.plugins.registry.PluginRegistry is deprecated and scheduled for "
    "removal in a future major release; third-party proxy plugins are no longer "
    "loaded at proxy startup. Migrate client integrations to tokenpak.harnesses."
)

#: Largest legacy ``tokenpak.config.json`` read to decide whether to warn.
_LEGACY_CONFIG_MAX_BYTES = 1_048_576


def _warn_ignored_legacy_plugins(legacy_path: Path) -> None:
    """Warn when a working-directory ``tokenpak.config.json`` lists plugins.

    The file is only read to decide whether to warn: nothing in it is
    imported. Any read or parse failure is silent, because the file is not
    used.
    """
    try:
        if not legacy_path.is_file() or legacy_path.stat().st_size > _LEGACY_CONFIG_MAX_BYTES:
            return
        data = json.loads(legacy_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return
    plugin_list = data.get("plugins") if isinstance(data, dict) else None
    if isinstance(plugin_list, list) and plugin_list:
        logger.warning(
            "Ignoring the plugins list in %s: plugins are no longer loaded from a "
            "tokenpak.config.json in the working directory. Move the list to "
            "config.yaml under 'plugins.enabled' or set TOKENPAK_PLUGINS.",
            legacy_path,
        )


class PluginRegistry:
    """Registry for CompressorPlugin subclasses."""

    def __init__(self) -> None:
        self._plugins: List[CompressorPlugin] = []
        self._names: set[str] = set()

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(self, plugin_cls: Type[CompressorPlugin]) -> None:
        """Register a plugin class (instantiates it immediately).

        .. deprecated:: 1.38.0
            Scheduled for removal in a future major release.

        Raises:
            ValueError: if a plugin with the same ``name`` is already registered.
        """
        warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
        instance = plugin_cls()
        pname = instance.name or plugin_cls.__name__
        if pname in self._names:
            raise ValueError(f"Plugin name collision: '{pname}' is already registered")
        self._names.add(pname)
        self._plugins.append(instance)
        logger.debug("Plugin registered: %s (priority=%d)", pname, instance.priority())

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------

    def discover(self) -> None:
        """Load plugins from env var and config file.

        .. deprecated:: 1.38.0
            Scheduled for removal in a future major release.
        """
        warnings.warn(_DEPRECATION_MSG, DeprecationWarning, stacklevel=2)
        self._discover_from_env()
        self._discover_from_config()

    def _load_plugin_path(self, dotted_path: str) -> None:
        """Import *dotted_path* (``module.ClassName``) and register it."""
        if not isinstance(dotted_path, str):
            logger.debug("Ignoring non-string plugin path: %r", dotted_path)
            return
        dotted_path = dotted_path.strip()
        if not dotted_path:
            return
        if "." not in dotted_path:
            logger.debug(
                "Ignoring malformed plugin path '%s' (expected 'module.ClassName')", dotted_path
            )
            return
        try:
            module_path, cls_name = dotted_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            plugin_cls = getattr(module, cls_name)
            if not (isinstance(plugin_cls, type) and issubclass(plugin_cls, CompressorPlugin)):
                logger.warning(
                    "Plugin path '%s' does not point to a CompressorPlugin subclass — skipping",
                    dotted_path,
                )
                return
            self.register(plugin_cls)
        except (ImportError, ModuleNotFoundError, AttributeError, ValueError) as exc:
            logger.warning("Could not load plugin '%s': %s — skipping", dotted_path, exc)

    def _discover_from_env(self) -> None:
        """Load plugins listed in ``TOKENPAK_PLUGINS`` (comma-separated)."""
        raw = os.environ.get("TOKENPAK_PLUGINS", "").strip()
        if not raw:
            return
        for path in raw.split(","):
            self._load_plugin_path(path)

    def _discover_from_config(self) -> None:
        """Load plugins from config.yaml ``plugins.enabled``.

        A ``tokenpak.config.json`` in the current working directory is never
        used to import plugins. Importing a module runs its code, and the
        working directory of a process that imports ``tokenpak.proxy.config``
        can be any checkout, so a file there must not choose code to run. When
        such a file still lists plugins, a warning says where to move them.
        """
        from tokenpak.core.config_loader import get as config_get

        # 1. Canonical: config.yaml
        try:
            configured_plugins: object = config_get("plugins.enabled", [])
            if isinstance(configured_plugins, list) and configured_plugins:
                for path in configured_plugins:
                    if not isinstance(path, str):
                        logger.warning("Ignoring non-string plugin path: %r", path)
                        continue
                    self._load_plugin_path(path)
                return
        except Exception as exc:
            logger.debug("Could not read plugins.enabled from config.yaml: %s", exc)

        # 2. A legacy tokenpak.config.json in the working directory is ignored.
        _warn_ignored_legacy_plugins(Path("tokenpak.config.json"))

    # ------------------------------------------------------------------
    # Retrieval
    # ------------------------------------------------------------------

    def get_plugins(self) -> List[CompressorPlugin]:
        """Return plugins sorted by priority, highest first."""
        return sorted(self._plugins, key=lambda p: p.priority(), reverse=True)
