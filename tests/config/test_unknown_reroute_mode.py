# SPDX-License-Identifier: Apache-2.0
"""An unknown ``reroute.mode`` or ``reroute.subagents`` gets its default, and the user is told."""

from __future__ import annotations

import json
import logging

import pytest

from tokenpak import _cli_core as cli
from tokenpak.config.check import check_file, check_variables
from tokenpak.core._reroute_mode import REROUTE_VARIABLE, SUBAGENT_VARIABLE
from tokenpak.proxy.reroute import load_reroute_config
from tokenpak.proxy.server import ProxyServer

TEXT = 'must be one of: off, advise, enforce. The unknown value "enforced" counts as advise.'


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "TOKENPAK_HOME"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in (REROUTE_VARIABLE, SUBAGENT_VARIABLE, "TOKENPAK_REROUTE_ENABLED", "TOKENPAK_CONFIG"):
        monkeypatch.delenv(key, raising=False)
    return tmp_path


def start_log(caplog):
    """The lines about the mode that one start of the proxy writes."""
    caplog.clear()
    server = ProxyServer(host="127.0.0.1", port=0)
    with caplog.at_level(logging.WARNING):
        server.start(blocking=False)
        server.stop()
    return [r.getMessage() for r in caplog.records if "must be one of: " in r.getMessage()]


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


SUBAGENTS = 'must be one of: enforce, advise. The unknown value "advice" counts as enforce.'


@pytest.mark.parametrize("name", ["reroute.subagents", SUBAGENT_VARIABLE])
def test_an_unknown_word_for_subagents(home, monkeypatch, caplog, capsys, name):
    """It keeps the pause: a wrong word must not take protection away."""
    if name == SUBAGENT_VARIABLE:
        (home / "config.yaml").write_text("reroute: {subagents: advise}\n")
        monkeypatch.setenv(name, "Advice")
    else:
        (home / "config.yaml").write_text("reroute: {subagents: Advice}\n")
    assert load_reroute_config().subagents == "enforce"
    assert start_log(caplog) == [f"tokenpak.reroute: {name}: {SUBAGENTS}"]
    assert json.dumps(doctor(capsys)).count(json.dumps(SUBAGENTS)[1:-1]) == 1


@pytest.mark.parametrize(
    "text, expected",
    [("Advise", "advise"), ("' enforce '", "enforce"), ("null", "enforce")],
)
def test_a_known_value_for_subagents(home, monkeypatch, caplog, text, expected):
    (home / "config.yaml").write_text(f"reroute: {{subagents: {text}}}\n")
    assert load_reroute_config().subagents == expected
    assert check_file(home / "config.yaml") == [] and start_log(caplog) == []
    monkeypatch.setenv(SUBAGENT_VARIABLE, "advise")
    assert load_reroute_config().subagents == "advise"
    assert check_variables({SUBAGENT_VARIABLE: "advise"}, names=True) == []


@pytest.mark.parametrize("value", ["off", "true", "5"])
def test_other_values_for_subagents_are_unknown(home, value):
    (home / "config.yaml").write_text(f"reroute: {{subagents: {value}}}\n")
    assert load_reroute_config().subagents == "enforce"
    (problem,) = check_file(home / "config.yaml")
    assert problem.name == "reroute.subagents" and "counts as enforce" in problem.text


def test_config_set_and_status_know_subagents(home, monkeypatch, capsys):
    monkeypatch.setenv("TOKENPAK_DB", str(home / "monitor.db"))
    for args in (["config", "set", "reroute.subagents", "advise"], ["reroute", "status"]):
        parsed = cli.build_parser().parse_args(args)
        assert not parsed.func(parsed)
    assert load_reroute_config().subagents == "advise"
    assert "Sub-agents" not in capsys.readouterr().out  # It counts only with `enforce`.
    monkeypatch.setenv(REROUTE_VARIABLE, "enforce")
    parsed = cli.build_parser().parse_args(["reroute", "status"])
    assert not parsed.func(parsed)
    assert "advise (recommendation only)" in capsys.readouterr().out
