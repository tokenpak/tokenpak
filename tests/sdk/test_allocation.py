"""Allocation invariants for retrieval, history, tools and required context."""

import json
from copy import deepcopy

import pytest

from tokenpak import BudgetBlock, Budgeter, count_tokens
from tokenpak.compression.evidence_pack import EvidenceItem
from tokenpak.telemetry import budget_allocator, citation_tracker
from tokenpak.telemetry.budget_allocator import quadratic_allocate


@pytest.mark.parametrize("budget", [1, 35, 97])
def test_impossible_floor_never_creates_tokens(budget):
    blocks = [BudgetBlock(f"doc-{i}") for i in range(100)]
    allocation = quadratic_allocate(blocks, budget, floor_ratio=1)
    assert sum(allocation.values()) == budget
    assert list(allocation.values()) == [1] * budget + [0] * (100 - budget)


def test_zero_weight_work_is_bounded_by_block_count(monkeypatch):
    blocks = [BudgetBlock(str(i), utility_weight=0) for i in range(7)]

    def bounded(length):
        assert length <= len(blocks)
        return range(length)

    monkeypatch.setattr(budget_allocator, "range", bounded, raising=False)
    result = quadratic_allocate(blocks, 1_000_003)
    assert sum(result.values()) == 1_000_003
    assert max(result.values()) - min(result.values()) <= 1


def test_one_utility_snapshot_no_leakage_between_sessions(tmp_path, monkeypatch):
    store = tmp_path / "citations.json"
    store.write_text(json.dumps({"hot": {"score": 10}, "other": {"score": 5}}))
    blocks = [BudgetBlock(ref, slice_id=ref) for ref in ("hot", "other", "new")]
    calls = []
    load = citation_tracker._load_utility

    def counted(path):
        calls.append(path)
        return load(path)

    monkeypatch.setattr(citation_tracker, "_load_utility", counted)
    result = quadratic_allocate(blocks, 300, utility_path=str(store))
    assert result["hot"] > result["new"] == result["other"]
    assert calls == [str(store)]
    assert [b.utility_weight for b in blocks] == [1, 1, 1]
    assert set(quadratic_allocate(blocks, 300).values()) == {100}


def test_duplicate_refs_cannot_have_distinct_allocations():
    with pytest.raises(ValueError, match="ref"):
        quadratic_allocate([BudgetBlock("same"), BudgetBlock("same")], 10)


@pytest.mark.parametrize("field", ["ref", "slice_id"])
@pytest.mark.parametrize("bad", ["\ud800", True, [], {}])
def test_invalid_labels(field, bad):
    block = BudgetBlock("x")
    setattr(block, field, bad)
    with pytest.raises(ValueError, match=field):
        quadratic_allocate([block], 100)


INVALID = [None, True, float("inf"), float("nan"), 10**400, [], {}, "unknown"]


@pytest.mark.parametrize("bad", [*INVALID, -0.3, 1.2])
def test_invalid_importance_and_floor(bad):
    for field in ("relevance_score", "recency_score", "quality_score", "type_weight"):
        block = BudgetBlock("x")
        setattr(block, field, bad)
        with pytest.raises(ValueError, match=field):
            quadratic_allocate([block], 50)
    with pytest.raises(ValueError, match="floor_ratio"):
        quadratic_allocate([BudgetBlock("x")], 20, floor_ratio=bad)


@pytest.mark.parametrize("bad", [*INVALID, -1])
def test_invalid_utility_weight(bad):
    with pytest.raises(ValueError, match="utility_weight"):
        quadratic_allocate([BudgetBlock("x", utility_weight=bad)], 50)


@pytest.mark.parametrize("bad", [*INVALID, 1.5])
def test_invalid_allocation_and_component_budgets(bad):
    with pytest.raises(ValueError, match="total_budget"):
        quadratic_allocate([BudgetBlock("x")], bad)
    budgeter = Budgeter()
    budgeter.total_tokens = bad
    with pytest.raises(ValueError, match="total_tokens"):
        budgeter.allocate({"state": {"text": "Keep."}})


def test_budgeter_does_not_share_config():
    one = Budgeter()
    two = Budgeter()
    assert one.thresholds is not two.thresholds
    assert one.trim_order is not two.trim_order


def test_trimming_keeps_newest_turn_and_pinned_content_without_mutation():
    budgeter = Budgeter()
    components = {
        "state": {"text": "Do not run migrations."},
        "recent": {"text": "old " * 2000 + "\n\nFix the import."},
        "tools": {"text": "schema " * 60},
        "evidence": {"items": [{"text": "log " * 1000, "score": 0.2}]},
    }
    original = deepcopy(components)
    budgeter.total_tokens = count_tokens("Do not run migrations.") + count_tokens("Fix the import.")
    result = budgeter.allocate(components)
    assert components == original
    assert result["state"] == original["state"]
    assert result["recent"]["text"] == "Fix the import."
    assert budgeter.budget_report(result)["_total"]["tokens"] == budgeter.total_tokens


def test_protected_context_never_silently_truncated():
    budgeter = Budgeter()
    budgeter.total_tokens = 1
    for key in ("state", "recent", "tools", "evidence"):
        with pytest.raises(ValueError, match="required"):
            budgeter.allocate(
                {key: {"text": "Never modify generated files. " * 50, "priority": "critical"}}
            )


@pytest.mark.parametrize("objects", [True, False])
def test_budgeter_packs_multiple_excerpts_before_trimming_top_hit(objects):
    budgeter = Budgeter()
    budgeter.total_tokens = 6
    items = [
        EvidenceItem("file", f"r{i}", "L1", i / 10, "function add(a, b) { return a + b; }" * 100)
        for i in range(10)
    ]
    data = {"evidence": {"items": items if objects else [i.to_dict() for i in items]}}
    result = budgeter.allocate(data)
    kept = result["evidence"]["items"]
    top = kept[0]
    assert all((item.text if objects else item["text"]) for item in kept)
    assert (top.ref if objects else top["ref"]) == "r9"
    assert 0 < budgeter.budget_report(result)["_total"]["tokens"] <= budgeter.total_tokens
    assert len(items[-1].text) > 1000
