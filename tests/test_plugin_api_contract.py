# SPDX-License-Identifier: Apache-2.0
"""``tokenpak.plugin_api`` stays small, light and stable, and so do the names that Pro uses."""

from __future__ import annotations

import ast
import importlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import tokenpak
from tokenpak import licensing, plugin_api
from tokenpak.core import config_loader

PACKAGE = Path(tokenpak.__file__).parent

#: What TokenPak Pro 0.7.2 uses from this package: a module and its names in each line.
#: A name leaves this list when no supported Pro version needs it.
PRO_IMPORTS = """
tokenpak _paths
tokenpak._paths ENV_VAR config_read_path license_file read_candidates resolve_existing under write_home write_under
tokenpak.agent.license.validator LicenseTier TIER_FEATURES
tokenpak.cli.commands pak pakplan
tokenpak.cli.commands.doctor run_doctor
tokenpak.cli.commands.index run_index_path
tokenpak.cli.commands.upgrade upgrade_cta_line
tokenpak.cli.exit_codes EXIT_ENTITLEMENT_REQUIRED EXIT_FAILURE
tokenpak.companion.recall.store LIST_LIMIT_MAX PakListFilters ReasonCodeEntry RecallStore RiskFlagEntry
tokenpak.compression.fingerprinting.generator FingerprintGenerator
tokenpak.compression.fingerprinting.privacy PrivacyLevel apply_privacy
tokenpak.compression.fingerprinting.sync FingerprintSync
tokenpak.core config_loader
tokenpak.core.config_loader _json _yaml
tokenpak.core.config get_metrics_enabled
tokenpak.core.contracts.session_economics CacheState DriftState GuardState NumericValue PriceFreshness RateProvenance SCHEMA_VERSION SessionEconomics SessionEconomicsContractError ValueState
tokenpak.core.debug DebugState
tokenpak.creds.model KIND_API_KEY
tokenpak.creds.providers discover_all resolve_secret
tokenpak.creds.router ROUTES_PATH RouteContext RouterError Rule _host_matches select tomllib
tokenpak.licensing public_edition
tokenpak.models ModelRegistry PricingContext PricingQuote PricingQuoteUnavailable RateBand quote_workload
tokenpak.models._pricing parse_pricing_timestamp select_rate_band
tokenpak.orchestration.handoff ContextRef HandoffManager HandoffStatus
tokenpak.orchestration.triggers.matcher match_event
tokenpak.orchestration.triggers.store DEFAULT_CONFIG TriggerStore
tokenpak.orchestration.workflow WORKFLOW_TEMPLATES WorkflowStatus WorkflowStep get_manager list_templates template_steps
tokenpak.proxy session_forecast_calibration
tokenpak.proxy.session_forecast_calibration HistorySession KMAX RECENT_WINDOW TARGET_50 TARGET_90 cell_readiness walk_forward_coverage
tokenpak.proxy.forecast_endpoint _build_session_economics_response
tokenpak.proxy.guard_snapshot_endpoint _effective_policy
tokenpak.proxy.spend_guard.policy SpendGuardConfig load_config validate_accounting_basis
tokenpak.proxy.spend_guard.request_pricing RequestPrice
tokenpak.proxy.spend_guard.request_tokens RequestTokenObservation
tokenpak.proxy.spend_guard.request_workload RequestWorkload
tokenpak.proxy.spend_guard.reservation ReservationStore
tokenpak.proxy.spend_guard.session_state _SESSION_LEDGER_COLUMNS _SessionLedgerRead _SessionLedgerRow _path
tokenpak.telemetry.anon_metrics get_store
tokenpak.telemetry.pricing_rates estimate_savings
tokenpak.telemetry.replay get_replay_store
tokenpak.telemetry.reporter sync_batch
tokenpak.tip.pak Pak PakAnchor PakAuthority PakConfidence PakPrivacy PakPrivacyClass PakRelationships PakRetention PakRetentionPolicy PakScope PakSource PakSourceType PakStatus PakSubtype
tokenpak.vault.ingest.api create_ingest_app
"""


def test_the_interface_has_these_names_and_no_others():
    assert plugin_api.API_VERSION == 1
    assert sorted(plugin_api.__all__) == [
        "API_VERSION",
        "PluginCommand",
        "config_value",
        "edition",
        "home",
        "supports",
    ]
    assert all(getattr(plugin_api, name) is not None for name in plugin_api.__all__)


@pytest.mark.parametrize(
    ("version", "answer"),
    [(1, True), (2, False), (0, False), (-1, False), (True, False), ("1", False), (None, False)],
)
def test_a_plugin_can_ask_for_a_version(version, answer):
    assert plugin_api.supports(version) is answer


def test_the_interface_and_its_helpers_load_nothing_of_the_proxy(tmp_path):
    code = """
import sys
from tokenpak import plugin_api
plugin_api.home(), plugin_api.config_value("budget.daily_limit_usd"), plugin_api.edition()
print([name for name in sys.modules if name.startswith("tokenpak.proxy")])
"""
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(PACKAGE.parent)},
    )
    assert (done.returncode, done.stdout.strip()) == (0, "[]"), done.stderr
    assert list(tmp_path.iterdir()) == []


def test_tokenpak_itself_does_not_use_the_interface():
    """It is for others. So it can change its form without a change in TokenPak."""
    users = []
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "plugin_api" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [getattr(node, "module", None) or "", *(a.name for a in node.names)]
                if any(name.split(".")[-1] == "plugin_api" for name in names):
                    users.append(path)
    assert users == []


def test_home_is_the_folder_of_tokenpak_and_is_not_made(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path / "home"))
    assert plugin_api.home() == tmp_path / "home"
    assert not plugin_api.home().exists()


def test_a_setting_comes_from_the_file_and_cannot_change_it(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"budget": {"daily_limit_usd": 5}}), encoding="utf-8")
    monkeypatch.setenv("TOKENPAK_CONFIG", str(path))
    monkeypatch.setattr(config_loader, "_config", None)
    assert plugin_api.config_value("budget.daily_limit_usd") == 5
    assert plugin_api.config_value("budget.none") is None
    assert plugin_api.config_value("budget.none", 7) == 7
    lock = threading.Lock()  # It has no copy.
    assert plugin_api.config_value("budget.none", lock) is lock
    plugin_api.config_value("budget")["daily_limit_usd"] = 9
    assert plugin_api.config_value("budget") == {"daily_limit_usd": 5}


@pytest.mark.parametrize(
    ("more", "edition"),
    [
        (None, "TokenPak"),
        ({"tier": "free"}, "TokenPak"),
        ({"tier": "pro"}, "TokenPak Pro"),
        ({"tier": "team"}, "TokenPak Pro"),
        ({"tier": "pro", "expires_at": "2099-01-01"}, "TokenPak Pro"),
        ({"tier": "pro", "expires_at": "2020-01-01"}, "TokenPak"),
        ({"tier": "pro", "status": "revoked"}, "TokenPak"),
        ({"tier": "pro", "status": "pending_validation"}, "TokenPak"),
    ],
)
def test_the_edition_is_pro_only_with_a_valid_license(tmp_path, monkeypatch, more, edition):
    monkeypatch.setenv("TOKENPAK_HOME", str(tmp_path))
    if more is not None:
        licensing.save_license(licensing.License.from_dict({"key": "k", **more}))
    assert plugin_api.edition() == edition


@pytest.mark.parametrize("line", PRO_IMPORTS.split("\n")[1:-1])
def test_pro_finds_each_name_that_it_imports(line):
    module, *names = line.split()
    try:
        loaded = importlib.import_module(module)
    except ModuleNotFoundError as missing:
        if (missing.name or "tokenpak").startswith("tokenpak"):
            raise
        pytest.skip(f"needs the optional package {missing.name}")
    for name in names:
        if not hasattr(loaded, name):  # ``from package import module`` also loads a module.
            importlib.import_module(f"{module}.{name}")
