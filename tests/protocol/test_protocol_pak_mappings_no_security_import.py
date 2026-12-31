# SPDX-License-Identifier: Apache-2.0
"""Importing ``tokenpak.protocol.pak_mappings`` must not load ``tokenpak.security``.

It imports ``tokenpak.context``, whose checks load the security rules at their first use. An
import of these rules at the top of a context module would load them for each user of the
protocol. The import contracts look at direct imports of a layer, so they do not see this.
"""

from __future__ import annotations

import json
import subprocess
import sys

_LOADED = """
import json, sys
import tokenpak.protocol.pak_mappings
print(json.dumps([m for m in sys.modules if m.startswith("tokenpak.")]))
"""

#: As if ``_store_validation`` imported a security module at its top.
_WITH_AN_IMPORT_AT_THE_TOP = (
    """
import importlib, importlib.abc, sys

class Hoisted(importlib.abc.MetaPathFinder):
    done = False

    def find_spec(self, fullname, path, target=None):
        if fullname == "tokenpak.context._store_validation" and not self.done:
            self.done = True
            importlib.import_module("tokenpak.security.retention_policy")

sys.meta_path.insert(0, Hoisted())
"""
    + _LOADED
)


def loaded(code: str) -> set[str]:
    """The modules of TokenPak in a new process that ran *code*."""
    done = subprocess.run(
        [sys.executable, "-B", "-c", code], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    return set(json.loads(done.stdout))


def security(modules: set[str]) -> set[str]:
    return {m for m in modules if m == "tokenpak.security" or m.startswith("tokenpak.security.")}


def test_importing_pak_mappings_does_not_load_security() -> None:
    modules = loaded(_LOADED)
    assert {"tokenpak.protocol.pak_mappings", "tokenpak.context._store_validation"} <= modules
    assert security(modules) == set()


def test_negative_control_hoisted_security_import_is_detected() -> None:
    modules = loaded(_WITH_AN_IMPORT_AT_THE_TOP)
    assert {"tokenpak.security", "tokenpak.security.retention_policy"} <= security(modules)
