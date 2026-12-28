# SPDX-License-Identifier: Apache-2.0
"""An unknown ``reroute.mode`` stays ``advise``, and the user is told."""

from __future__ import annotations

import json
import logging

import pytest

from tokenpak import _cli_core as cli
from tokenpak.config.check import check_file, check_variables
from tokenpak.core._reroute_mode import REROUTE_VARIABLE
from tokenpak.proxy.reroute import load_reroute_config
from tokenpak.proxy.server import ProxyServer

TEXT = 'must be one of: off, advise, enforce. The unknown value "enforced" counts as advise.'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (REROUTE_VARIABLE, "TOKENPAK_REROUTE_ENABLED", "TOKENPAK_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def start_log(caplog):
    """The lines about the mode that one start of the proxy writes."""
    caplog.clear()
    server = ProxyServer(host="127.0.0.1", port=0)
    with caplog.at_level(logging.WARNING):
        server.start(blocking=False)
        server.stop()
    return [r.getMessage() for r in caplog.records if "must be one of: off" in r.getMessage()]


def doctor(capsys):
    from tokenpak.cli.commands.doctor import run_doctor

    capsys.readouterr()
    run_doctor(output_json=True)
    return json.loads(capsys.readouterr().out)


def test_an_unknown_word_in_the_file(home, caplog, capsys):
    (home / "config.yaml").write_text("reroute: {mode: Enforced}\n")
    assert load_reroute_config().mode == "advise"
    assert start_log(caplog) == [f"tokenpak.reroute: reroute.mode: {TEXT}"]
    assert json.dumps(doctor(capsys)).count(json.dumps(TEXT)[1:-1]) == 1


def test_an_unknown_word_in_the_variable(home, monkeypatch, caplog, capsys):
    (home / "config.yaml").write_text("reroute: {mode: enforce}\n")
    monkeypatch.setenv(REROUTE_VARIABLE, "enforced")
    assert load_reroute_config().mode == "advise"
    assert start_log(caplog) == [f"tokenpak.reroute: {REROUTE_VARIABLE}: {TEXT}"]
    assert json.dumps(doctor(capsys)).count(json.dumps(TEXT)[1:-1]) == 1
    cli._print_config_problems()
    assert capsys.readouterr().err.count(TEXT) == 1


@pytest.mark.parametrize(
    "text, mode",
    [
        ("off", "off"),
        ("'off'", "off"),
        ("no", "off"),
        ("Advise", "advise"),
        ("' enforce '", "enforce"),
        ("null", "advise"),
    ],
)
def test_a_known_value_in_the_file_gives_no_warning(home, caplog, text, mode):
    (home / "config.yaml").write_text(f"reroute: {{mode: {text}}}\n")
    assert load_reroute_config().mode == mode
    assert check_file(home / "config.yaml") == [] and start_log(caplog) == []


@pytest.mark.parametrize("word", ["off", "ADVISE", " enforce "])
def test_a_known_value_in_the_variable_wins_without_a_warning(home, monkeypatch, caplog, word):
    (home / "config.yaml").write_text("reroute: {mode: enforced}\n")
    monkeypatch.setenv(REROUTE_VARIABLE, word)
    assert load_reroute_config().mode == word.strip().lower()
    assert check_variables({REROUTE_VARIABLE: word}, names=False) == []
    assert start_log(caplog) == []


@pytest.mark.parametrize("value", ["on", "'false'", "5"])
def test_other_types_are_unknown_too(home, value):
    (home / "config.yaml").write_text(f"reroute: {{mode: {value}}}\n")
    assert load_reroute_config().mode == "advise"
    (problem,) = check_file(home / "config.yaml")
    assert problem.name == "reroute.mode" and "counts as advise" in problem.text


@pytest.mark.parametrize("value", ["", "two words", "k" * 17, "a\x1b[2J"])
def test_a_value_that_is_not_a_plain_word_is_not_shown(value):
    (problem,) = check_variables({REROUTE_VARIABLE: value}, names=False)
    assert problem.text.endswith("enforce. The unknown value counts as advise.")
