"""Lazy-singleton init-failure handling in the request pipeline.

When a guardrail singleton (BudgetController / RouteEngine / PreconditionGates)
fails to construct, the proxy degrades gracefully (keeps serving) — but the
failure must be LOGGED exactly once at WARNING and must NOT be retried on every
subsequent request (which would both spam logs and silently keep spend/budget
enforcement disabled without any signal).
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest

import tokenpak.proxy.request_pipeline as rp
import tokenpak.telemetry.budget_controller as bc_mod


@pytest.mark.parametrize(
    ("yaml_cap", "env_cap", "expected"),
    [
        (None, None, 120000),
        ("null", None, 120000),
        ("0", None, 0),
        ("8.0", None, 8),
        ('" 8 "', None, 8),
        (str(10**400), None, 10**400),
        ("false", " 0 ", 0),
        ("8", str(10**400), 10**400),
        *(
            (value, None, None)
            for value in ("false", "-1", "1.5", ".nan", ".inf", '""', "[]", "{}", "bad")
        ),
        *(("8", value, None) for value in ("", "false", "-1", "1.5", "nan", "inf", "[]", "bad")),
    ],
)
def test_validation_gate_initializes_from_runtime_config(tmp_path, yaml_cap, env_cap, expected):
    config_path = tmp_path / "config.yaml"
    if yaml_cap is not None:
        config_path.write_text(f"budget:\n  validation_gate_cap: {yaml_cap}\n", encoding="utf-8")
    env = os.environ.copy()
    env["TOKENPAK_HOME"] = str(tmp_path)
    env["TOKENPAK_CONFIG"] = str(config_path)
    env["TOKENPAK_VALIDATION_GATE"] = "true"
    env.pop("TOKENPAK_VALIDATION_GATE_BUDGET_CAP", None)
    if env_cap is not None:
        env["TOKENPAK_VALIDATION_GATE_BUDGET_CAP"] = env_cap
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from tokenpak.proxy.request_pipeline import _get_validation_gate; "
            "cap = _get_validation_gate().token_budget_cap; "
            "assert type(cap) is int; print(cap)",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if expected is None:
        assert result.returncode == 1
        assert (
            "ValueError: budget.validation_gate_cap must be a nonnegative integer" in result.stderr
        )
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == str(expected)


def test_budget_controller_init_failure_logged_once_and_not_retried(monkeypatch, caplog):
    # Start from a clean slot regardless of prior tests.
    monkeypatch.setattr(rp, "_BUDGET_CTRL_INSTANCE", None)

    calls = {"n": 0}

    class _Boom:
        def __init__(self, *args, **kwargs):
            calls["n"] += 1
            raise RuntimeError("simulated BudgetController init failure")

    monkeypatch.setattr(bc_mod, "BudgetController", _Boom)

    with caplog.at_level(logging.WARNING, logger="tokenpak.proxy.request_pipeline"):
        first = rp._get_budget_controller()
        second = rp._get_budget_controller()
        third = rp._get_budget_controller()

    # Graceful degrade: callers get None, not an exception.
    assert first is None
    assert second is None
    assert third is None

    # Construction attempted exactly once — the failure sentinel prevents
    # per-request retries.
    assert calls["n"] == 1
    assert rp._BUDGET_CTRL_INSTANCE is rp._INIT_FAILED

    # Logged exactly once at WARNING (with traceback context via exc_info).
    warnings = [
        r
        for r in caplog.records
        if r.levelno == logging.WARNING and "BudgetController init failed" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert warnings[0].exc_info is not None
