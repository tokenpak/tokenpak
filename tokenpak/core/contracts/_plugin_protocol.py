# SPDX-License-Identifier: Apache-2.0
"""How an installed package adds commands to ``tokenpak``.

``tokenpak.plugin_api`` has the public names and the description for plugin authors.
"""

from __future__ import annotations

import os
import re
from collections.abc import Container
from importlib import metadata
from typing import Protocol

__all__: list[str] = []

#: The version of the interface. It goes up when a plugin needs to know the difference.
API_VERSION = 1

_GROUP = "tokenpak.commands"
_PRO = "tokenpak-paid"

#: Built-in commands that do nothing without TokenPak Pro. Pro gives them their function.
#: No plugin replaces any other built-in command.
PRO_COMMANDS = frozenset({"compliance"})


class PluginCommand(Protocol):
    """A command of a plugin: a function, or a Click command or group."""

    def __call__(self, argv: list[str], /) -> int | None: ...


def supports(version: object) -> bool:
    """Whether this TokenPak has version *version* of the plugin interface."""
    return type(version) is int and 1 <= version <= API_VERSION


def _is_from_pro(entry: metadata.EntryPoint) -> bool:
    """Whether *entry* and the code that it names are of TokenPak Pro."""
    try:
        name = entry.dist.metadata["Name"]  # type: ignore[union-attr]
        return re.sub(r"[-_.]+", "-", name).lower() == _PRO and re.split("[.:]", entry.value)[
            0
        ] == _PRO.replace("-", "_")
    except Exception:  # A package with damaged metadata is not Pro.
        return False


def plugin_commands(built_in: Container[str]) -> dict[str, metadata.EntryPoint]:
    """The commands that installed plugins add, by name.

    A plugin replaces no command in *built_in*, with one exception: Pro replaces
    :data:`PRO_COMMANDS`. ``TOKENPAK_ENABLE_PLUGINS=0`` switches all plugins off. A broken
    package does not stop TokenPak: this function never raises.
    """
    setting = os.environ.get("TOKENPAK_ENABLE_PLUGINS", "").strip().lower()
    if setting in ("0", "false", "no", "off"):
        return {}
    found: dict[str, metadata.EntryPoint] = {}
    try:
        for entry in metadata.entry_points().select(group=_GROUP):
            if entry.name in found:
                continue
            if entry.name in PRO_COMMANDS:
                if _is_from_pro(entry):
                    found[entry.name] = entry
            elif entry.name not in built_in:
                found[entry.name] = entry
    except Exception:
        return {}
    return found
