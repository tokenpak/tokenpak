# SPDX-License-Identifier: Apache-2.0
"""``tokenpak doctor`` names the handoff preference while it is absent, and warns of nothing."""

from __future__ import annotations

import json

import pytest

from tokenpak.cli.commands.doctor import run_doctor
from tokenpak.core._handoff_mode import HANDOFF_VARIABLE

COMMAND = "tokenpak config set reroute.handoff_mode confirm"


@pytest.fixture
def doctor(tmp_path, monkeypatch, capsys):
    for name in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(name, str(tmp_path))
    for name in ("TOKENPAK_CONFIG", HANDOFF_VARIABLE, "TOKENPAK_REROUTE_MODE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOKENPAK_PORT", "9")  # No proxy of the user answers there.

    def run(settings):
        if settings is not None:
            (tmp_path / "config.yaml").write_text(settings, encoding="utf-8")
        capsys.readouterr()
        code = run_doctor(output_json=True)
        out = capsys.readouterr().out
        checks = json.loads(out[out.index("{") :])["checks"]
        return code, [c for c in checks if c["check"] == "handoff_mode"], checks

    return run


ABSENT = [
    None,
    "proxy:\n  port: 8899\n",
    "reroute:\n  handoff_mode:\n",
]


@pytest.mark.parametrize("settings", ABSENT)
def test_an_absent_setting_gets_one_line(doctor, capsys, settings):
    code, rows, checks = doctor(settings)
    (row,) = rows
    assert row["status"] == "pass" and row["message"].endswith(COMMAND)
    assert "\n" not in row["message"] and not row["detail"]
    # The line itself changes no exit code: the others decide it as before.
    others = {c["status"] for c in checks if c is not row}
    assert code == (2 if "fail" in others else 1 if "warn" in others else 0)
    if settings is None:
        run_doctor()
        assert capsys.readouterr().out.count(COMMAND) == 1


@pytest.mark.parametrize(
    "settings",
    [
        *(f"reroute:\n  handoff_mode: {value}\n" for value in ("confirm", "x")),
        "reroute:\n  mode: off\n",
        "reroute: [\n",  # A file that cannot be read has its own line.
    ],
)
def test_another_state_gets_no_line(doctor, settings):
    assert doctor(settings)[1] == []


def test_the_variable_counts_as_set(doctor, monkeypatch):
    monkeypatch.setenv(HANDOFF_VARIABLE, "confirm")
    assert doctor(None)[1] == []
