# SPDX-License-Identifier: Apache-2.0
"""The health answer shown in the Docker guide matches what the proxy answers."""

from __future__ import annotations

import re
from pathlib import Path

from tokenpak.proxy.server import ProxyServer

ROOT = Path(__file__).resolve().parents[2]


def test_health_example_uses_real_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    text = (ROOT / "docs/DOCKER.md").read_text(encoding="utf-8")
    section = text.split("### Health Check Response", 1)[1].split("###", 1)[0]
    example = section.split("{", 1)[1].split("}", 1)[0]
    fields = dict(re.findall(r'^\s*"(\w+)":\s*"?([^",\n]*)', example, re.M))

    real = ProxyServer(host="127.0.0.1", port=0).health()

    assert fields.keys() <= real.keys()
    assert fields["status"] in {"ok", "degraded", "shutting_down"}
