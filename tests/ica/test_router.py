# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.ica.router (Platt calibration, signed-effect routing, causal budget)."""

from __future__ import annotations

from tokenpak.ica.router import CalibratedRouter, PlattCalibrator, apply_causal_budget


def test_platt_calibrator_fixes_miscalibrated_peer() -> None:
    # Peer scores separate positives (>=0.82) from negatives (0.55..0.70), but raw 0.50 threshold
    # predicts 100% positive (only 25% accuracy). Platt calibration + threshold tuning fixes it.
    raw_scores = [0.55, 0.60, 0.62, 0.65, 0.68, 0.70, 0.85, 0.90] * 10
    labels = [0, 0, 0, 0, 0, 0, 1, 1] * 10
    raw_acc = sum(int((s >= 0.5) == y) for s, y in zip(raw_scores, labels)) / len(labels)
    assert raw_acc == 0.25

    cal = PlattCalibrator.fit(raw_scores, labels)
    cal_acc = sum(int(cal.predict(s) == y) for s, y in zip(raw_scores, labels)) / len(labels)
    assert cal_acc == 1.0


def test_calibrated_router_learns_fix_vs_reversal_and_serializes() -> None:
    # Feature 0 high -> peer fixes local error; Feature 1 high -> peer reverses correct local answer.
    features = []
    local_ok = []
    peer_ok = []
    for _ in range(30):
        features.append([2.0, -2.0])
        local_ok.append(False)
        peer_ok.append(True)
        features.append([-2.0, 2.0])
        local_ok.append(True)
        peer_ok.append(False)
        features.append([-1.0, -1.0])
        local_ok.append(True)
        peer_ok.append(True)

    router = CalibratedRouter.fit(features, local_ok, peer_ok, call_cost=0.05)
    blob = router.serialize()
    restored = CalibratedRouter.deserialize(blob)

    asks, utils = restored.decide([[2.0, -2.0], [-2.0, 2.0], [-1.0, -1.0]])
    assert asks == [True, False, False]
    assert utils[0] > 0.0 and utils[1] < 0.0


def test_causal_budget_enforces_per_session_ratio() -> None:
    wants = [True] * 8
    sids = ["s1"] * 8
    allowed = apply_causal_budget(wants, sids, max_ratio=0.25)
    # floor(j * 0.25) hits 1 at j=4 and 2 at j=8 -> exactly 2 calls
    assert allowed == [False, False, False, True, False, False, False, True]
