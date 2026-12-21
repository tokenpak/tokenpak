# SPDX-License-Identifier: Apache-2.0
"""The interface for packages that add commands to ``tokenpak``.

A plugin names its command in the entry point group ``tokenpak.commands``::

    [project.entry-points."tokenpak.commands"]
    hello = "my_package.hello:hello"

TokenPak calls it with the words after the command's name. The number that it returns is
the exit code, and ``None`` is 0::

    def hello(argv: list[str]) -> int:
        print(f"My files are in {plugin_api.home()}")
        return 0

    hello.plugin_api_version = 1

``plugin_api_version`` is the version of this interface that the command needs. Without it
the version is 1. TokenPak does not start a command that needs a later version than
:data:`API_VERSION`, and says that an update is necessary. For this answer TokenPak must
load the module of the command, so import the names of a later version in the function and
not at the top of the module.

A built-in command wins over a plugin's command of the same name. Only TokenPak Pro
replaces a built-in command that does nothing without it.

Only the names in ``__all__`` are stable. They load nothing of the proxy, and each helper
only reads. TokenPak itself does not import this module.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from tokenpak.core.contracts._plugin_protocol import API_VERSION, PluginCommand, supports

__all__ = ["API_VERSION", "PluginCommand", "config_value", "edition", "home", "supports"]


def home() -> Path:
    """The folder from which TokenPak reads its files. It can be missing."""
    from tokenpak import _paths

    return _paths.home()


def config_value(name: str, default: object = None) -> object:
    """A setting of the configuration file, such as ``"compression.threshold_tokens"``.

    *default* is the answer if the setting is missing or has no value, or if the file
    cannot be read. Environment variables do not count. A change to the answer does not
    change the configuration.
    """
    from tokenpak.core import config_loader

    missing = object()
    found: object = config_loader.get(name, missing)
    return default if found is missing else deepcopy(found)


def edition() -> str:
    """``"TokenPak Pro"`` while a valid Pro license is installed, else ``"TokenPak"``.

    This is for texts. A plugin that sells a feature checks its license itself.
    """
    from tokenpak import licensing

    license = licensing.summary_for_cli()
    return str(license["tier_label"]) if license["status"] == "active" else licensing.EDITION_BASE
