# SPDX-License-Identifier: Apache-2.0
"""Command-line values that are not valid text or safe counts are refused by name."""

import io
import sys

import pytest

from tokenpak.sdk.__main__ import _main


def _refused(monkeypatch, capsysbinary, *arguments):
    monkeypatch.setattr(sys, "argv", ["tokenpak.sdk", *arguments])
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x"), encoding="utf-8"))
    with pytest.raises(SystemExit) as error:
        _main()
    assert error.value.code == 2
    out, err = capsysbinary.readouterr()
    assert not out
    return err


@pytest.mark.parametrize(
    ("args", "message"),
    [
        # An undecodable argument arrives as a lone surrogate.
        (["--task", "fix \udcff"], b"--task must be valid UTF-8"),
        (["--task", "fix", "--keep", "bad\udcff.py"], b"file name must be valid UTF-8"),
        (["--task", "fix", "--include", "bad\udcff.py"], b"file name must be valid UTF-8"),
        (["--task", "fix", "--log", "bad\udcff.log"], b"file name must be valid UTF-8"),
        (
            ["--task", "fix", "--budget", str(10**400)],
            b"budget must be a non-negative safe integer",
        ),
        (["--task", "fix", "--budget", str(2**53)], b"budget must be a non-negative safe integer"),
        (["--task", "fix", "--budget", "-5"], b"budget must be a non-negative safe integer"),
        (["--task", "fix", "--budget", "0", "--reserve", "0"], b"positive prompt"),
        (
            ["--task", "fix", "--reserve", str(10**400)],
            b"reserve must be a non-negative safe integer",
        ),
    ],
)
def test_invalid_values_are_refused_by_name(monkeypatch, capsysbinary, tmp_path, args, message):
    monkeypatch.chdir(tmp_path)
    err = _refused(monkeypatch, capsysbinary, *args)
    assert message in err
    assert b"Traceback" not in err


@pytest.mark.parametrize("value", ["1.5", "nan", "inf", "true", ""])
def test_non_integer_budget_is_refused_by_the_parser(monkeypatch, capsysbinary, value):
    err = _refused(monkeypatch, capsysbinary, "--task", "fix", "--budget", value)
    assert b"--budget" in err
