# SPDX-License-Identifier: Apache-2.0
"""Circuit output from the independent Doctor diagnostic."""

import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tokenpak.cli import cli_doctor


@pytest.fixture
def diagnose(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")
    (tmp_path / "index.json").write_text('{"blocks": [{}]}', encoding="utf-8")
    socket = Mock(side_effect=OSError("unexpected TCP fallback"))
    monkeypatch.setattr("socket.socket", socket)

    def run(health, errors=0):
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *_args, **_kwargs: io.BytesIO(json.dumps(health).encode("utf-8")),
        )
        if errors:
            with pytest.raises(SystemExit) as exc:
                cli_doctor.cmd_doctor(SimpleNamespace(fix=False))
            assert exc.value.code == 1
        else:
            assert cli_doctor.cmd_doctor(SimpleNamespace(fix=False)) is None
        socket.assert_not_called()
        output = capsys.readouterr().out
        assert "status=ok" in output
        assert output.count("Proxy reachable") == 1
        assert "health endpoint failed" not in output
        assert f"{errors} errors, 0 warnings." in output
        return [line for line in output.splitlines() if "Circuit breaker" in line]

    return run


def _health(providers):
    return {"status": "ok", "circuit_breakers": {"providers": providers}}


_VALID = {
    "custom-é": {"state": "closed"},
    "anthropic": {"state": "open"},
    "openai": {"state": "half_open"},
}
_EXPECTED = [
    cli_doctor.Colors.ok("Circuit breaker     custom-é — closed"),
    cli_doctor.Colors.fail("Circuit breaker     anthropic — OPEN"),
    cli_doctor.Colors.fail("Circuit breaker     openai — HALF_OPEN"),
]
_NON_OBJECTS = [
    None,
    [],
    ["closed"],
    "",
    "closed",
    False,
    True,
    -1,
    0.5,
    10**400,
    float("nan"),
    float("inf"),
    -float("inf"),
]


def test_valid_circuits(diagnose):
    assert diagnose(_health(_VALID), errors=2) == _EXPECTED


@pytest.mark.parametrize(
    "health",
    [
        {"status": "ok"},
        {"status": "ok", "circuit_breakers": {}},
        *({"status": "ok", "circuit_breakers": value} for value in _NON_OBJECTS),
        *(_health(value) for value in [{}, *_NON_OBJECTS]),
    ],
)
def test_unavailable_circuit_map_is_omitted(diagnose, health):
    assert diagnose(health) == []


@pytest.mark.parametrize(
    ("name", "record"),
    [
        ("", {"state": "closed"}),
        ("bad\ud800", {"state": "closed"}),
        *(("bad", value) for value in [{}, *_NON_OBJECTS]),
        *(
            ("bad", {"state": value})
            for value in [
                {},
                {"value": "closed"},
                "CLOSED",
                "unknown",
                "open ",
                "\ud800",
                *(item for item in _NON_OBJECTS if item != "closed"),
            ]
        ),
    ],
)
@pytest.mark.parametrize("valid", [False, True], ids=["only-invalid", "mixed"])
def test_invalid_provider_is_omitted(diagnose, name, record, valid):
    providers = {name: record}
    if valid:
        providers.update(_VALID)
    assert diagnose(_health(providers), errors=2 if valid else 0) == (_EXPECTED if valid else [])
