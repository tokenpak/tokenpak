"""Unit tests for Autonomous Broker (Phase 3.2)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

from tokenpak.routing import broker as routing_broker

try:
    from tokenpak.broker import (
        DOWNGRADE_COOLDOWN,
        Broker,
        cheaper_models,
        get_tier,
        more_capable_models,
    )
    from tokenpak.routing_ledger import RoutingLedger
except ImportError:
    _HAS_LEGACY_BROKER = False
else:
    _HAS_LEGACY_BROKER = True

# The classes that use ``tokenpak.broker`` skip as the whole module used to.
legacy_broker = pytest.mark.skipif(
    not _HAS_LEGACY_BROKER, reason="module not available in current build"
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_TIERS = {
    "cheap-model": 1,
    "mid-model": 2,
    "premium-model": 3,
}

_TIERS_PATH = None  # Will be set in setup


def _make_broker(tmpdir, tiers=None, min_samples=5):
    """Create a Broker with a temp ledger/elo, optional custom tiers."""
    tiers = tiers or _TIERS
    # Write tiers to a temp file
    import json

    tiers_path = os.path.join(tmpdir, "model_tiers.json")
    with open(tiers_path, "w") as f:
        json.dump(tiers, f)

    broker = Broker(
        ledger_path=os.path.join(tmpdir, "ledger.db"),
        elo_path=os.path.join(tmpdir, "elo.json"),
        tiers_path=tiers_path,
        min_samples=min_samples,
    )
    return broker


def _flood_ledger(
    ledger: RoutingLedger, model: str, task_type: str, n_accepted: int, n_rejected: int = 0
):
    """Log N accepted + M rejected transactions for a (model, task_type)."""
    # Query that produces the right task_type
    query_map = {
        "CODING": "write a function to sort a list",
        "REASONING": "analyze the tradeoffs between approaches",
        "QA": "what is the capital of France",
        "SUMMARIZATION": "summarize this document",
        "CREATIVE": "write a blog post about AI",
        "UNKNOWN": "something",
    }
    query = query_map.get(task_type, "generic query")
    for _ in range(n_accepted):
        txn_id = ledger.log_transaction(model, query, [], "response")
        ledger.record_outcome(txn_id, accepted=True)
    for _ in range(n_rejected):
        txn_id = ledger.log_transaction(model, query, [], "response")
        ledger.record_outcome(txn_id, accepted=False)


# ---------------------------------------------------------------------------
# Model tier helpers
# ---------------------------------------------------------------------------


@legacy_broker
class TestModelTiers:
    def test_get_tier_known_model(self):
        assert get_tier("cheap-model", _TIERS) == 1
        assert get_tier("mid-model", _TIERS) == 2
        assert get_tier("premium-model", _TIERS) == 3

    def test_get_tier_unknown_defaults_to_2(self):
        assert get_tier("unknown-model", _TIERS) == 2

    def test_get_tier_strips_provider_prefix(self):
        tiers = {"claude-sonnet": 2}
        assert get_tier("anthropic/claude-sonnet", tiers) == 2

    def test_cheaper_models_sorted(self):
        cheap = cheaper_models("premium-model", _TIERS)
        assert "cheap-model" in cheap
        assert "mid-model" in cheap
        assert "premium-model" not in cheap

    def test_cheaper_models_empty_for_cheapest(self):
        cheap = cheaper_models("cheap-model", _TIERS)
        assert cheap == []

    def test_more_capable_models(self):
        caps = more_capable_models("cheap-model", _TIERS)
        assert "mid-model" in caps or "premium-model" in caps
        assert "cheap-model" not in caps

    def test_more_capable_empty_for_top(self):
        assert more_capable_models("premium-model", _TIERS) == []


# ---------------------------------------------------------------------------
# Confidence gate
# ---------------------------------------------------------------------------


@legacy_broker
class TestConfidenceGate:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_passthrough_below_threshold(self):
        # 0 samples → passthrough
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert decision.action == "passthrough"
        assert "0/5 samples" in decision.reason

    def test_is_confident_false_below_threshold(self):
        assert not self.broker.is_confident("mid-model", "CODING")

    def test_is_confident_true_at_threshold(self):
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        assert self.broker.is_confident("mid-model", "CODING")

    def test_passthrough_when_not_confident(self):
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=3)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert decision.action == "passthrough"


# ---------------------------------------------------------------------------
# Downgrade logic
# ---------------------------------------------------------------------------


@legacy_broker
class TestDowngrade:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_downgrade_triggers_on_high_acceptance(self):
        # cheap-model has >95% acceptance on CODING
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        # mid-model has enough samples to be confident about itself
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)

        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert decision.action == "downgrade"
        assert decision.selected_model == "cheap-model"

    def test_no_downgrade_below_threshold(self):
        # cheap-model only 80% acceptance (< 95%)
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=8, n_rejected=2)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert decision.action != "downgrade"

    def test_downgrade_badge_contains_model_name(self):
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        if decision.action == "downgrade":
            assert "cheap-model" in decision.badge
            assert "🟢" in decision.badge

    def test_downgrade_logs_routing_action(self):
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        # Decision carries the action
        if decision.action == "downgrade":
            assert decision.selected_model == "cheap-model"
            assert decision.original_model == "mid-model"

    def test_no_downgrade_when_cheap_has_insufficient_samples(self):
        # cheap-model only 3 samples (< min_samples=5) — not enough data
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=3)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert decision.action != "downgrade"


# ---------------------------------------------------------------------------
# Upgrade logic
# ---------------------------------------------------------------------------


@legacy_broker
class TestUpgrade:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_upgrade_triggers_on_complex_low_acceptance(self):
        # mid-model: 40% acceptance on REASONING (< 50%)
        _flood_ledger(self.broker._ledger, "mid-model", "REASONING", n_accepted=2, n_rejected=3)
        # complexity > 7.0 → should upgrade to premium-model
        decision = self.broker.route("mid-model", "REASONING", complexity_score=8.0)
        assert decision.action == "upgrade"
        assert decision.selected_model == "premium-model"

    def test_no_upgrade_below_complexity_threshold(self):
        # mid-model: 40% acceptance but complexity is low
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=2, n_rejected=3)
        decision = self.broker.route("mid-model", "CODING", complexity_score=5.0)
        assert decision.action != "upgrade"

    def test_no_upgrade_when_acceptance_adequate(self):
        # mid-model: 70% acceptance (> 50%) even though complexity is high
        _flood_ledger(self.broker._ledger, "mid-model", "REASONING", n_accepted=7, n_rejected=3)
        decision = self.broker.route("mid-model", "REASONING", complexity_score=9.0)
        assert decision.action != "upgrade"

    def test_upgrade_badge_present(self):
        _flood_ledger(self.broker._ledger, "mid-model", "REASONING", n_accepted=2, n_rejected=3)
        decision = self.broker.route("mid-model", "REASONING", complexity_score=8.0)
        if decision.action == "upgrade":
            assert "🔵" in decision.badge
            assert "premium-model" in decision.badge

    def test_no_upgrade_from_top_tier(self):
        # premium-model: 40% acceptance, but nothing above it
        _flood_ledger(self.broker._ledger, "premium-model", "REASONING", n_accepted=2, n_rejected=3)
        decision = self.broker.route("premium-model", "REASONING", complexity_score=9.0)
        assert decision.action != "upgrade"


# ---------------------------------------------------------------------------
# force_model bypass
# ---------------------------------------------------------------------------


@legacy_broker
class TestForceModel:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_force_model_bypasses_all_routing(self):
        # Even with sufficient data, force_model skips everything
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        decision = self.broker.route("mid-model", "CODING", complexity_score=3.0, force_model=True)
        assert decision.action == "passthrough"
        assert decision.selected_model == "mid-model"
        assert "force_model" in decision.reason

    def test_force_model_no_badge(self):
        decision = self.broker.route("mid-model", "CODING", 3.0, force_model=True)
        assert decision.badge == ""


# ---------------------------------------------------------------------------
# Cooldown after rejected downgrade
# ---------------------------------------------------------------------------


@legacy_broker
class TestCooldown:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_cooldown_after_rejected_downgrade(self):
        # Set up a downgrade scenario
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)

        # First route → should downgrade
        d1 = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert d1.action == "downgrade"

        # Log the downgrade transaction explicitly with routing_action=downgrade
        txn_id = self.broker._ledger.log_transaction(
            "cheap-model",
            "write code",
            [],
            "response",
            routing_action="downgrade",
        )
        # Record rejection → triggers cooldown
        self.broker.record_outcome(txn_id, accepted=False, reason="bad output")

        # Next route should not downgrade (in cooldown)
        d2 = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert d2.action != "downgrade"

    def test_cooldown_expires_after_n_calls(self):
        # Use 50 accepts so 1 rejection still leaves rate > 95% (50/51 ≈ 98%)
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=50)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)

        txn_id = self.broker._ledger.log_transaction(
            "cheap-model", "write code", [], "", routing_action="downgrade"
        )
        self.broker.record_outcome(txn_id, accepted=False)

        # Exhaust cooldown via DOWNGRADE_COOLDOWN passthroughs
        for _ in range(DOWNGRADE_COOLDOWN):
            self.broker.route("mid-model", "CODING", complexity_score=3.0)

        # After cooldown expires, downgrade should be possible again
        d = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert d.action == "downgrade"


# ---------------------------------------------------------------------------
# record_outcome + Elo integration
# ---------------------------------------------------------------------------


@legacy_broker
class TestRecordOutcome:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_record_outcome_accepted_updates_elo(self):
        txn_id = self.broker._ledger.log_transaction("mid-model", "q", [], "r")
        txn = self.broker._ledger.get_transaction(txn_id)
        task_type = txn["task_type"]
        before = self.broker._elo.get_elo("mid-model", task_type)
        self.broker.record_outcome(txn_id, accepted=True)
        after = self.broker._elo.get_elo("mid-model", task_type)
        assert after > before

    def test_record_outcome_rejected_updates_elo(self):
        txn_id = self.broker._ledger.log_transaction("mid-model", "q", [], "r")
        txn = self.broker._ledger.get_transaction(txn_id)
        task_type = txn["task_type"]
        before = self.broker._elo.get_elo("mid-model", task_type)
        self.broker.record_outcome(txn_id, accepted=False)
        after = self.broker._elo.get_elo("mid-model", task_type)
        assert after < before

    def test_record_outcome_returns_true_on_success(self):
        txn_id = self.broker._ledger.log_transaction("mid-model", "q", [], "r")
        result = self.broker.record_outcome(txn_id, accepted=True)
        assert result is True

    def test_record_outcome_returns_false_for_missing_txn(self):
        result = self.broker.record_outcome(99999, accepted=True)
        assert result is False


# ---------------------------------------------------------------------------
# RoutingDecision fields
# ---------------------------------------------------------------------------


@legacy_broker
class TestRoutingDecision:
    def setup_method(self):
        self.tmpdir = tempfile.mkdtemp()
        self.broker = _make_broker(self.tmpdir, min_samples=5)

    def test_passthrough_fields(self):
        d = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        assert d.original_model == "mid-model"
        assert d.selected_model == "mid-model"
        assert isinstance(d.confidence, float) and 0.0 <= d.confidence <= 1.0
        assert isinstance(d.reason, str) and d.reason

    def test_downgrade_fields_populated(self):
        _flood_ledger(self.broker._ledger, "cheap-model", "CODING", n_accepted=10)
        _flood_ledger(self.broker._ledger, "mid-model", "CODING", n_accepted=5)
        d = self.broker.route("mid-model", "CODING", complexity_score=3.0)
        if d.action == "downgrade":
            assert d.original_model != d.selected_model
            assert d.badge != ""
            assert d.confidence > 0.0


# ---------------------------------------------------------------------------
# tokenpak.routing.broker: a listed tier from 1 (cheapest) to 4 ranks, a
# model that is not listed ranks as tier 2, and a model listed without a
# valid tier never ranks
# ---------------------------------------------------------------------------

_MODEL_TIERS = {"claude-haiku-3-5": 1, "claude-sonnet-4-5": 2, "claude-opus-4-5": 3}
_TASK_SUMMARIZE = "SUMMARIZATION"
_TASK_CODING = "CODING"
_INVALID_TIERS = [
    None,
    "2",
    "",
    [],
    [2],
    {},
    {"tier": 2},
    1.0,
    2.0,
    2.5,
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    0,
    -1,
    5,
    10**18,
    10**400,
]
_INVALID_TIER_IDS = [
    "null",
    "text",
    "empty-text",
    "empty-list",
    "list",
    "empty-object",
    "object",
    "float-1",
    "float-2",
    "fraction",
    "nan",
    "inf",
    "-inf",
    "true",
    "false",
    "zero",
    "negative",
    "above-frontier",
    "oversized",
    "oversized-float-overflow",
]


# The tier helpers of tokenpak/routing/broker.py at 90c7b68647f97386c41b7188a76df8e9b6b84dea,
# before this change. For a map whose tiers are all valid, the rankings must stay equal.
def _base_get_tier(model, tiers):
    if model in tiers:
        return tiers[model]
    short = model.split("/")[-1]
    return tiers.get(short, 2)


def _base_cheaper_models(model, tiers):
    current_tier = _base_get_tier(model, tiers)
    candidates = [(m, t) for m, t in tiers.items() if not m.startswith("_") and t < current_tier]
    return [m for m, _ in sorted(candidates, key=lambda x: x[1])]


def _base_more_capable_models(model, tiers):
    current_tier = _base_get_tier(model, tiers)
    candidates = [(m, t) for m, t in tiers.items() if not m.startswith("_") and t > current_tier]
    return [m for m, _ in sorted(candidates, key=lambda x: x[1], reverse=True)]


_VALID_MAP = {
    "_comment": "tiers",
    "cheap-1": 1,
    "mid-1": 2,
    "prem-1": 3,
    "top-1": 4,
    "pref-1": 1,
    "anthropic/pref-1": 3,
    "dated-1": 3,
    "exact-1-20250929": 1,
    "exact-1": 4,
}
_VALID_TIER_1 = ["cheap-1", "pref-1", "exact-1-20250929"]
_VALID_TIER_3_AND_4 = ["top-1", "exact-1", "prem-1", "anthropic/pref-1", "dated-1"]


@pytest.mark.parametrize(
    ("requested", "tier"),
    [
        # Not listed: unknown, provider-prefixed, nested prefix.
        ("unknown-1", 2),
        ("openai/unknown-1", 2),
        ("a/b/unknown-1", 2),
        # The exact name decides before the name without a provider prefix.
        ("pref-1", 1),
        ("anthropic/pref-1", 3),
        ("openai/pref-1", 1),
        ("a/b/pref-1", 1),
        # A dated name has no dateless match: it is not listed unless written as is.
        ("dated-1-20250929", 2),
        ("anthropic/dated-1-20250929", 2),
        ("exact-1-20250929", 1),
        ("anthropic/exact-1-20250929", 1),
        ("exact-1", 4),
        ("top-1", 4),
    ],
)
def test_valid_map_ranks_as_before(requested, tier):
    assert routing_broker.get_tier(requested, _VALID_MAP) == tier
    assert routing_broker.get_tier(requested, _VALID_MAP) == _base_get_tier(requested, _VALID_MAP)
    cheaper = routing_broker.cheaper_models(requested, _VALID_MAP)
    capable = routing_broker.more_capable_models(requested, _VALID_MAP)
    assert cheaper == _base_cheaper_models(requested, _VALID_MAP)
    assert capable == _base_more_capable_models(requested, _VALID_MAP)
    assert all(_VALID_MAP[m] < tier for m in cheaper)
    assert all(_VALID_MAP[m] > tier for m in capable)
    if tier == 2:
        assert cheaper == _VALID_TIER_1
        assert capable == _VALID_TIER_3_AND_4


@pytest.mark.parametrize(
    "requested",
    ["unlisted-1", "anthropic/unlisted-1", "x/y/unlisted-1", "listed-1-20250929", "alias-1"],
)
@pytest.mark.parametrize("tier", [*_INVALID_TIERS, 2], ids=[*_INVALID_TIER_IDS, "valid-2"])
def test_unlisted_source_ranks_as_tier_2(requested, tier):
    # Only "listed-1" is listed, so its dated name and an alias are not.
    tiers = {"listed-1": 3, "cheap-1": 1, "bad-1": tier, "mid-1": 2, "prem-1": 3, "top-1": 4}
    assert routing_broker.get_tier(requested, tiers) == 2
    # A tier-2 source has no tier-2 candidates, so "bad-1" never shows here.
    assert routing_broker.cheaper_models(requested, tiers) == ["cheap-1"]
    assert routing_broker.more_capable_models(requested, tiers) == ["top-1", "listed-1", "prem-1"]
    valid = type(tier) is int and tier == 2
    expected = ["cheap-1", "bad-1", "mid-1"] if valid else ["cheap-1", "mid-1"]
    assert routing_broker.cheaper_models("listed-1", tiers) == expected


@pytest.mark.parametrize("tier", _INVALID_TIERS, ids=_INVALID_TIER_IDS)
@pytest.mark.parametrize("requested", ["source-1", "anthropic/source-1", "x/y/source-1"])
def test_source_listed_with_an_invalid_tier_has_no_ranking(tier, requested):
    tiers = {"source-1": tier, "cheap-1": 1, "mid-1": 2, "top-1": 4}
    assert routing_broker.cheaper_models(requested, tiers) == []
    assert routing_broker.more_capable_models(requested, tiers) == []
    # get_tier keeps its default for readers that show a tier.
    assert routing_broker.get_tier(requested, tiers) == 2
    # The dated name is not listed, so it ranks as tier 2, as before.
    assert routing_broker.cheaper_models("source-1-20250929", tiers) == ["cheap-1"]
    assert routing_broker.more_capable_models("source-1-20250929", tiers) == ["top-1"]
    # Valid neighbours keep their rankings and never list the invalid entry.
    assert routing_broker.cheaper_models("top-1", tiers) == ["cheap-1", "mid-1"]
    assert routing_broker.more_capable_models("cheap-1", tiers) == ["top-1", "mid-1"]


@pytest.mark.parametrize("tier", _INVALID_TIERS, ids=_INVALID_TIER_IDS)
def test_exact_listed_name_decides_before_the_bare_name(tier):
    # An invalid exact entry is not replaced by a valid bare one, and the reverse.
    tiers = {"anthropic/source-1": tier, "source-1": 3, "cheap-1": 1, "top-1": 4}
    assert routing_broker.cheaper_models("anthropic/source-1", tiers) == []
    assert routing_broker.more_capable_models("anthropic/source-1", tiers) == []
    assert routing_broker.cheaper_models("source-1", tiers) == ["cheap-1"]
    assert routing_broker.cheaper_models("openai/source-1", tiers) == ["cheap-1"]
    tiers = {"anthropic/source-1": 3, "source-1": tier, "cheap-1": 1, "top-1": 4}
    assert routing_broker.cheaper_models("anthropic/source-1", tiers) == ["cheap-1"]
    assert routing_broker.more_capable_models("anthropic/source-1", tiers) == ["top-1"]
    assert routing_broker.cheaper_models("openai/source-1", tiers) == []
    assert routing_broker.more_capable_models("source-1", tiers) == []
    # A dated entry written as is decides for that name only.
    tiers = {"source-1-20250929": tier, "source-1": 3, "cheap-1": 1, "top-1": 4}
    assert routing_broker.cheaper_models("source-1-20250929", tiers) == []
    assert routing_broker.cheaper_models("source-1", tiers) == ["cheap-1"]


@pytest.mark.parametrize("tier", _INVALID_TIERS, ids=_INVALID_TIER_IDS)
def test_candidate_with_an_invalid_tier_is_never_ranked(tier):
    tiers = {"source-1": 3, "tested-1": tier, "cheap-1": 1, "mid-1": 2, "top-1": 4}
    assert routing_broker.cheaper_models("source-1", tiers) == ["cheap-1", "mid-1"]
    assert routing_broker.more_capable_models("source-1", tiers) == ["top-1"]
    assert routing_broker.cheaper_models("top-1", tiers) == ["cheap-1", "mid-1", "source-1"]
    assert routing_broker.more_capable_models("cheap-1", tiers) == ["top-1", "source-1", "mid-1"]
    # Nor for a source that is not listed.
    assert routing_broker.cheaper_models("unlisted-1", tiers) == ["cheap-1"]
    assert routing_broker.more_capable_models("unlisted-1", tiers) == ["top-1", "source-1"]


@pytest.mark.parametrize(
    ("tier", "cheaper", "more_capable"),
    [
        (1, ["tested-1", "cheap-1", "mid-1"], ["top-1"]),
        (2, ["cheap-1", "tested-1", "mid-1"], ["top-1"]),
        (3, ["cheap-1", "mid-1"], ["top-1"]),
        (4, ["cheap-1", "mid-1"], ["tested-1", "top-1"]),
    ],
)
def test_valid_tiers_keep_their_rank_order(tier, cheaper, more_capable):
    tiers = {"source-1": 3, "tested-1": tier, "cheap-1": 1, "mid-1": 2, "top-1": 4}
    assert routing_broker.cheaper_models("source-1", tiers) == cheaper
    assert routing_broker.more_capable_models("source-1", tiers) == more_capable
    assert routing_broker.cheaper_models("source-1", tiers) == _base_cheaper_models(
        "source-1", tiers
    )
    assert routing_broker.more_capable_models("source-1", tiers) == _base_more_capable_models(
        "source-1", tiers
    )
    for name in ("tested-1", "anthropic/tested-1", "x/y/tested-1"):
        assert routing_broker.get_tier(name, tiers) == tier
    for name in ("tested-1-20250929", "x/tested-1-20250929"):
        assert routing_broker.get_tier(name, tiers) == 2


def test_rankings_skip_keys_that_are_not_model_names():
    tiers = {"source-1": 3, 1: 1, None: 2, ("cheap",): 1, "cheap-1": 1, "top-1": 4}
    assert routing_broker.cheaper_models("source-1", tiers) == ["cheap-1"]
    assert routing_broker.more_capable_models("source-1", tiers) == ["top-1"]


def test_private_keys_are_never_ranked():
    tiers = {"_comment": 1, "_meta": "tiers", "source-1": 3, "top-1": 4}
    assert routing_broker.cheaper_models("source-1", tiers) == []
    assert routing_broker.more_capable_models("source-1", tiers) == ["top-1"]


@pytest.fixture
def without_registry(monkeypatch):
    """Make ``tokenpak.models`` unimportable, as when the broker reads its legacy map."""
    monkeypatch.setitem(sys.modules, "tokenpak.models", None)


@pytest.mark.parametrize("text", ["null", "[1, 2]", "5", "1.5", "true", '"tiers"'])
def test_legacy_map_that_is_not_an_object_has_no_tiers(tmp_path, without_registry, text):
    path = tmp_path / "model_tiers.json"
    path.write_text(text)
    tiers = routing_broker._load_tiers(str(path))
    assert tiers == {}
    assert routing_broker.cheaper_models("source-1", tiers) == []
    assert routing_broker.more_capable_models("source-1", tiers) == []
    assert routing_broker.get_tier("source-1", tiers) == 2


@pytest.mark.parametrize("tier", _INVALID_TIERS, ids=_INVALID_TIER_IDS)
def test_legacy_map_with_invalid_tiers_keeps_valid_rankings(tmp_path, without_registry, tier):
    path = tmp_path / "model_tiers.json"
    path.write_text(json.dumps({"_comment": "tiers", **_MODEL_TIERS, "bad-1": tier}))
    tiers = routing_broker._load_tiers(str(path))
    # The invalid entry stays listed, so it is told apart from an unlisted name.
    assert "bad-1" in tiers
    assert routing_broker.cheaper_models("claude-opus-4-5", tiers) == [
        "claude-haiku-3-5",
        "claude-sonnet-4-5",
    ]
    assert routing_broker.more_capable_models("claude-haiku-3-5", tiers) == [
        "claude-opus-4-5",
        "claude-sonnet-4-5",
    ]
    for name in ("bad-1", "anthropic/bad-1"):
        assert routing_broker.cheaper_models(name, tiers) == []
        assert routing_broker.more_capable_models(name, tiers) == []
        assert routing_broker.get_tier(name, tiers) == 2
    for name in ("unlisted-1", "anthropic/unlisted-1", "bad-1-20250929"):
        assert routing_broker.cheaper_models(name, tiers) == ["claude-haiku-3-5"]
        assert routing_broker.more_capable_models(name, tiers) == ["claude-opus-4-5"]


def test_bundled_legacy_map_still_ranks(without_registry):
    path = routing_broker.DEFAULT_TIERS_PATH
    tiers = routing_broker._load_tiers(path)
    raw = json.loads(Path(path).read_text())
    assert tiers == raw
    names = [
        *(m for m in raw if not m.startswith("_")),
        "claude-sonnet-4-6-20250929",
        "openrouter/claude-sonnet-4-6",
        "claude-unknown-9",
        "gpt-4o-2024-08-06",
    ]
    for name in names:
        assert routing_broker.get_tier(name, tiers) == _base_get_tier(name, raw)
        assert routing_broker.cheaper_models(name, tiers) == _base_cheaper_models(name, raw)
        assert routing_broker.more_capable_models(name, tiers) == _base_more_capable_models(
            name, raw
        )
    cheaper = routing_broker.cheaper_models("claude-opus-4-6", tiers)
    assert cheaper == sorted((m for m, t in raw.items() if t in (1, 2, 3)), key=raw.get)
    capable = routing_broker.more_capable_models("claude-haiku-4-5", tiers)
    assert capable == sorted(
        (m for m, t in raw.items() if t in (2, 3, 4)), key=raw.get, reverse=True
    )


def _new_broker(tmp_path):
    # The ledger is replaced by _Outcomes below, so it needs no file on disk.
    return routing_broker.Broker(
        ledger_path=":memory:",
        elo_path=str(tmp_path / "elo.json"),
        tiers_path=str(tmp_path / "model_tiers.json"),
        min_samples=1,
    )


class _Outcomes:
    """Reviewed outcomes held in memory, so route tests make no ledger writes."""

    def __init__(self, outcomes):
        self._outcomes = outcomes

    def sample_count(self, model, task_type):
        return len(self._outcomes.get((model, task_type), []))

    def acceptance_rate(self, model, task_type):
        results = self._outcomes.get((model, task_type), [])
        return sum(results) / len(results) if results else 0.0


def _routes(broker, tested):
    """Route the reference models and *tested* through *broker*."""
    # The cheap model is always accepted on summaries and every requested model is confident.
    broker._ledger = _Outcomes(
        {
            ("claude-haiku-3-5", _TASK_SUMMARIZE): [True],
            ("claude-opus-4-5", _TASK_SUMMARIZE): [True],
            ("claude-haiku-3-5", _TASK_CODING): [False],
            (tested, _TASK_SUMMARIZE): [False],
        }
    )
    downgrade = broker.route("claude-opus-4-5", _TASK_SUMMARIZE, complexity_score=3.0)
    upgrade = broker.route("claude-haiku-3-5", _TASK_CODING, complexity_score=9.0)
    assert (downgrade.action, downgrade.selected_model) == ("downgrade", "claude-haiku-3-5")
    assert (upgrade.action, upgrade.selected_model) == ("upgrade", "claude-opus-4-5")
    decision = broker.route(tested, _TASK_SUMMARIZE, complexity_score=9.0)
    return decision.action, decision.selected_model


def _upgrades(broker, tested):
    """Route *tested* where no cheaper model is accepted, so only an upgrade can apply."""
    broker._ledger = _Outcomes({(tested, _TASK_CODING): [False]})
    decision = broker.route(tested, _TASK_CODING, complexity_score=9.0)
    return decision.action, decision.selected_model


# Names that the tier map does not list: an unknown id, its provider-prefixed
# form, a dated name of a listed model and (on the registry path) an alias.
_UNLISTED_NAMES = ("claude-unlisted-1", "anthropic/claude-unlisted-1", "claude-sonnet-4-5-20250929")


@pytest.mark.parametrize(
    "tier",
    [*_INVALID_TIERS, 2],
    ids=[*_INVALID_TIER_IDS, "2"],
)
def test_broker_routes_with_the_legacy_map(tmp_path, monkeypatch, tier):
    tiers = {"_comment": "tiers", **_MODEL_TIERS, "claude-sonnet-4-5": tier}
    (tmp_path / "model_tiers.json").write_text(json.dumps(tiers))
    with monkeypatch.context() as patched:
        patched.setitem(sys.modules, "tokenpak.models", None)
        broker = _new_broker(tmp_path)
    assert set(broker._tiers) == set(tiers)
    ranked = type(tier) is int and tier == 2
    for tested in ("claude-sonnet-4-5", "anthropic/claude-sonnet-4-5", "x/y/claude-sonnet-4-5"):
        expected = ("downgrade", "claude-haiku-3-5") if ranked else ("passthrough", tested)
        assert _routes(broker, tested) == expected
        expected = ("upgrade", "claude-opus-4-5") if ranked else ("passthrough", tested)
        assert _upgrades(broker, tested) == expected
    # A name that is not listed ranks as tier 2, as before this change.
    for tested in _UNLISTED_NAMES:
        assert _routes(broker, tested) == ("downgrade", "claude-haiku-3-5")
        assert _upgrades(broker, tested) == ("upgrade", "claude-opus-4-5")


def _registry_catalog(tmp_path, monkeypatch, sonnet):
    from tokenpak.models import _registry

    models = {
        "claude-haiku-3-5": {"provider": "anthropic", "tier": 1, "input": 1, "output": 5},
        "claude-sonnet-4-5": sonnet,
        "claude-opus-4-5": {
            "provider": "anthropic",
            "tier": 3,
            "input": 5,
            "output": 25,
            "aliases": ["opus-alias"],
        },
    }
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"models": models}), encoding="utf-8")
    monkeypatch.setattr(_registry, "_SEED_CATALOG_PATH", catalog)
    registry = _registry.ModelRegistry()
    monkeypatch.setattr(_registry, "_instance", registry)
    return registry


@pytest.mark.parametrize(
    "tier",
    ["missing", *_INVALID_TIERS, 2],
    ids=["missing", *_INVALID_TIER_IDS, "2"],
)
def test_broker_routes_with_registry_tiers(tmp_path, monkeypatch, tier):
    sonnet = {"provider": "anthropic", "tier": tier, "input": 3, "output": 15}
    sonnet["aliases"] = ["sonnet-alias"]
    if tier == "missing":
        del sonnet["tier"]
    registry = _registry_catalog(tmp_path, monkeypatch, sonnet)
    broker = _new_broker(tmp_path)
    ranked = type(tier) is int and tier == 2
    # The row stays listed, so it is told apart from an unlisted name. Its alias
    # names the same row, so it is listed as unranked too; other aliases are not listed.
    assert broker._tiers["claude-sonnet-4-5"] == (2 if ranked else None)
    assert broker._tiers["anthropic/claude-sonnet-4-5"] == (2 if ranked else None)
    assert broker._tiers["claude-opus-4-5"] == broker._tiers["anthropic/claude-opus-4-5"] == 3
    unranked_aliases = set() if ranked else {"sonnet-alias"}
    assert set(broker._tiers) == set(registry.get_all_tiers()) | unranked_aliases
    assert "opus-alias" not in broker._tiers
    # Readers that show a tier keep the default 2.
    assert registry.get_all_tiers()["claude-sonnet-4-5"] == 2
    assert routing_broker.get_tier("claude-sonnet-4-5", broker._tiers) == 2
    for tested in ("claude-sonnet-4-5", "anthropic/claude-sonnet-4-5", "openai/claude-sonnet-4-5"):
        expected = ("downgrade", "claude-haiku-3-5") if ranked else ("passthrough", tested)
        assert _routes(broker, tested) == expected
        expected = ("upgrade", "claude-opus-4-5") if ranked else ("passthrough", tested)
        assert _upgrades(broker, tested) == expected
    # An alias of the row ranks only when the row does.
    for tested in ("sonnet-alias", "anthropic/sonnet-alias"):
        expected = ("downgrade", "claude-haiku-3-5") if ranked else ("passthrough", tested)
        assert _routes(broker, tested) == expected
        expected = ("upgrade", "claude-opus-4-5") if ranked else ("passthrough", tested)
        assert _upgrades(broker, tested) == expected
    # Dated names and other aliases are not listed: they rank as tier 2, as before.
    for tested in (*_UNLISTED_NAMES, "opus-alias", "anthropic/opus-alias"):
        assert _routes(broker, tested) == ("downgrade", "claude-haiku-3-5")
        assert _upgrades(broker, tested) == ("upgrade", "claude-opus-4-5")


@pytest.mark.parametrize(
    "row",
    [None, 5, "row", [], [{"tier": 2}], True, 1.5],
    ids=["null", "number", "text", "empty-list", "list", "true", "float"],
)
@pytest.mark.parametrize("registered", [False, True], ids=["catalog", "discovered-later"])
def test_broker_never_ranks_an_unreadable_registry_row(tmp_path, monkeypatch, row, registered):
    registry = _registry_catalog(tmp_path, monkeypatch, row)
    if registered:
        # Discovery registers what resolve() infers for an id without a readable row.
        registry.register(registry.resolve("claude-sonnet-4-5"))
        assert registry.get_all_tiers()["anthropic/claude-sonnet-4-5"] == 2
    broker = _new_broker(tmp_path)
    assert broker._tiers["claude-sonnet-4-5"] is None
    assert broker._tiers.get("anthropic/claude-sonnet-4-5") is None
    for tested in ("claude-sonnet-4-5", "anthropic/claude-sonnet-4-5"):
        assert _routes(broker, tested) == ("passthrough", tested)
        assert _upgrades(broker, tested) == ("passthrough", tested)
        assert tested not in routing_broker.cheaper_models("claude-opus-4-5", broker._tiers)
    assert routing_broker.cheaper_models("claude-opus-4-5", broker._tiers) == [
        "claude-haiku-3-5",
        "anthropic/claude-haiku-3-5",
    ]
    for tested in _UNLISTED_NAMES:
        assert _routes(broker, tested) == ("downgrade", "claude-haiku-3-5")


@pytest.mark.parametrize("model", ["dall-e-3-unlisted", "my-finetune-x", "claude-sonnet-unlisted"])
def test_registered_discovered_model_ranks_as_before(tmp_path, monkeypatch, model):
    registry = _registry_catalog(
        tmp_path,
        monkeypatch,
        {"provider": "anthropic", "tier": 2, "input": 3, "output": 15},
    )
    # Discovery registers what resolve() infers for a model the catalog does not list.
    info = registry.resolve(model)
    registry.register(info)
    broker = _new_broker(tmp_path)
    # As before this change, it ranks with the tier that resolve() gave it.
    assert broker._tiers[model] == registry.get_all_tiers()[model] == info.tier == 2
    assert model in routing_broker.cheaper_models("claude-opus-4-5", broker._tiers)
    assert _routes(broker, model) == ("downgrade", "claude-haiku-3-5")
