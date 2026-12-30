# SPDX-License-Identifier: Apache-2.0
"""A published maximum input does not make the reservation of a request smaller."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenpak.core import config_loader
from tokenpak.proxy import monitor as monitor_module
from tokenpak.proxy.monitor import Monitor
from tokenpak.proxy.tokenpak_guard._context_window import get_model_max_context
from tokenpak.proxy.tokenpak_guard.request_accounting import RequestAccounting

from . import reservation_grid

FIXTURE = Path(__file__).parents[2] / "fixtures" / "guard_reservations_e0efae90.json"
# It got its own row after that commit; before, it had the lower price of an unknown model.
OWN_PRICE = "gpt-5.6-cyber"
LARGE = "gpt-6.3-astra"
# Decisions that differ on purpose: the fixed hard stop counted the output and encrypted
# reasoning. Now both ask, and the reservation counts them in full.
FIXED_STOP = "projected_tokens_exceed_hard_block"


@pytest.fixture(autouse=True)
def home(monkeypatch, tmp_path):
    path = tmp_path / "config.yaml"
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    for name in ("ENABLED", "RESERVATIONS_ENABLED"):
        monkeypatch.delenv(f"TOKENPAK_GUARD_{name}", raising=False)
        monkeypatch.delenv(f"TOKENPAK_SPEND_GUARD_{name}", raising=False)
    monkeypatch.setattr(config_loader, "_config", None)
    path.write_text("{}", encoding="utf-8")
    return tmp_path


@pytest.mark.timeout(600)
def test_each_reservation_is_that_of_the_last_commit_before():
    before = json.loads(FIXTURE.read_text(encoding="utf-8"))
    now = json.loads(json.dumps(reservation_grid.reservations()))
    assert now.keys() == before.keys()
    assert {name for name in now if get_model_max_context(name) == 922_000} >= {LARGE, "gpt-5.6"}
    new = {}
    for model, cases in before.items():
        assert now[model].keys() == cases.keys()
        for case, old in cases.items():
            if model == OWN_PRICE and isinstance(old, list):
                assert now[model][case][:2] == old[:2], (model, case)
                assert now[model][case][2] > old[2], (model, case)
            elif now[model][case] != old:
                assert old == FIXED_STOP, (model, case)
                new.setdefault(case, {})[model] = now[model][case]
    windows = {name for name in now if get_model_max_context(name) == 922_000}
    encrypted = "input 300,000 with 700,000 of encrypted reasoning, "
    assert {case for case in new if not case.startswith(encrypted)} == {
        "input 900,000, output 128000, answers 3",
        "input 921,000, output 128000, answers 3",
    }
    for case, found in new.items():
        assert found.keys() >= windows, case
        if not case.startswith(encrypted):
            assert found.keys() == windows, case
        output = 32_000 if "output None" in case else int(case.split("output ")[1].split(",")[0])
        answers = int(case[-1])
        for tokens_in, tokens_out, _ in found.values():
            assert tokens_out == output * answers, case
            assert tokens_in >= 900_000


@pytest.fixture
def monitor(home):
    assert monitor_module._stop_db_write_queue(timeout=3)
    found = Monitor(home / "monitor.db")
    yield found
    assert found.stop(timeout=3)
    with monitor_module._DB_LOCK:
        if monitor_module._DB_CONNECTION is not None:
            monitor_module._DB_CONNECTION.close()
        monitor_module._DB_CONNECTION = None
        monitor_module._DB_CONNECTION_PATH = None


@pytest.mark.parametrize(
    "cap, answers",
    [("max_tokens_total: 930000", 1), ("max_cost_usd: 37.5", 1), ("max_tokens_total: 1000000", 3)],
)
def test_a_cap_refuses_a_request_without_a_declared_output(home, monitor, cap, answers):
    """With the real store: 920,000 input tokens and 32,000 for each answer."""
    audit = json.dumps(str(home / "guard.db"))
    (home / "config.yaml").write_text(
        f"tokenpak_guard: {{reservations_enabled: true, audit_db_path: {audit}, "
        f"rolling_caps: {{per_fleet: {{{cap}}}}}}}\n",
        encoding="utf-8",
    )
    owner = SimpleNamespace(
        _guard_serving_basis=None, _guard_snapshot_owner_id="owner", monitor=monitor
    )

    def ask(**more):
        body = {"model": LARGE, "input": [{"role": "user", "content": "x" * 3_680_000}], **more}
        return RequestAccounting(owner, {}).admit(json.dumps(body).encode(), LARGE, "r", {})

    refused = ask(n=answers)
    assert refused is not None and refused.audit_event == "reservation_block"
    assert ask(max_output_tokens=100) is None  # A small declared output fits.
