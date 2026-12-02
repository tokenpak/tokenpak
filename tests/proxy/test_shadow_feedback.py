"""Regression tests for shadow feedback persistence and Elo updates."""

from pathlib import Path

import pytest

from tokenpak.proxy.shadow_hook import ShadowHook
from tokenpak.telemetry import elo


@pytest.fixture
def shadow_transaction(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(elo, "_default_elo", None)
    hook = ShadowHook(str(tmp_path / "routing.db"))
    key = hook.record_request("test-model", "write a function", 100)
    transaction = hook.record_response(key, "response", 50)
    return hook, transaction


def test_feedback_persists_outcome_and_updates_rating(shadow_transaction):
    hook, transaction = shadow_transaction
    row = hook._ledger.get_transaction(transaction)
    assert hook.record_feedback(transaction, accepted=True)
    assert hook._ledger.get_transaction(transaction)["accepted"] == 1
    ratings = elo.EloRatings()
    assert ratings.get_elo(row["model_used"], row["task_type"]) > elo.INITIAL_RATING


def test_feedback_persists_outcome_when_elo_write_fails(shadow_transaction, capsys):
    hook, transaction = shadow_transaction
    ratings_path = Path(elo.DEFAULT_ELO_PATH)
    # A directory at the file path blocks writes on Windows and POSIX.
    ratings_path.mkdir(parents=True)

    assert hook.record_feedback(transaction, accepted=False, reason="retry")
    row = hook._ledger.get_transaction(transaction)
    assert row["accepted"] == 0
    assert row["rejection_reason"] == "retry"
    assert "Elo update error" in capsys.readouterr().err
