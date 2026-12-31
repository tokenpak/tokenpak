# SPDX-License-Identifier: Apache-2.0
"""The mark for each test that needs a private Codex home (``workspace``, ``isolated``)."""

from __future__ import annotations

import os

import pytest

# test_codex_private_homes_on_windows.py proves that Windows refuses them and changes no file.
needs_private_homes = pytest.mark.skipif(
    os.name == "nt", reason="TokenPak refuses private Codex homes on native Windows"
)
PRIVATE_MODES = [
    pytest.param(mode, marks=needs_private_homes) for mode in ("workspace", "isolated")
]
