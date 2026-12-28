# SPDX-License-Identifier: Apache-2.0
"""Built-in harness adapter registration (Owner Decision D7 — Codex first slice)."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from tokenpak.core.harness import HarnessAdapter, HarnessRegistry
from tokenpak.harnesses.codex import CodexHarnessAdapter


def build_builtin_adapters(
    *,
    env: Mapping[str, str] | None = None,
    tokenpak_home: Path | None = None,
) -> tuple[HarnessAdapter, ...]:
    """Instantiate built-in client harness adapters (Codex first per D7)."""
    return (CodexHarnessAdapter(env=env, tokenpak_home=tokenpak_home),)


def register_builtin_harnesses(
    registry: HarnessRegistry,
    *,
    env: Mapping[str, str] | None = None,
    tokenpak_home: Path | None = None,
) -> HarnessRegistry:
    """Register all built-in client adapters on *registry* and return it."""
    for adapter in build_builtin_adapters(env=env, tokenpak_home=tokenpak_home):
        registry.register_builtin(adapter)
    return registry


# `tokenpak.harnesses.get_default_registry` calls these; excluded from the frozen public API snapshot.
__all__: list[str] = []
