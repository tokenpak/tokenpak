# SPDX-License-Identifier: Apache-2.0
"""Unit tests for tokenpak.ica.fidelity (multi-arm paired bootstrap gates + privacy scanner)."""

from __future__ import annotations

from pathlib import Path

from tokenpak.ica.fidelity import ArmDecision, evaluate_multi_arm, scan_no_leak


def _make_dataset():
    ref, rep, good_cand, bad_cand = [], [], [], []
    cats = ["code_change", "qa_verdict", "ops_action"]
    for i in range(48):
        iid = f"item-{i:03d}"
        cl = f"proj-{i % 12}"
        label = cats[i % 3]
        other = cats[(i + 1) % 3]
        ref_probs = {label: 0.8, other: 0.2}
        ref.append(ArmDecision(iid, cl, "H1", label, ref_probs, tokens=2000))
        # Repeat agrees 87.5% (misses every 8th item)
        rep_top = other if i % 8 == 0 else label
        rep_probs = {rep_top: 0.8, (label if rep_top == other else other): 0.2}
        rep.append(ArmDecision(iid, cl, "H1", rep_top, rep_probs, tokens=2000))
        # Good candidate agrees 91.7% at 30% token cost
        g_top = other if i % 12 == 0 else label
        g_probs = {g_top: 0.75, (label if g_top == other else other): 0.25}
        good_cand.append(ArmDecision(iid, cl, "H1", g_top, g_probs, tokens=600))
        # Bad candidate always guesses constant "code_change"
        bad_cand.append(
            ArmDecision(
                iid, cl, "H1", "code_change", {"code_change": 0.9, "qa_verdict": 0.1}, tokens=400
            )
        )
    return ref, rep, good_cand, bad_cand


def test_multi_arm_fidelity_and_cost_gates() -> None:
    ref, rep, good_cand, bad_cand = _make_dataset()
    report = evaluate_multi_arm(
        reference=ref,
        repeat=rep,
        candidates={"hybrid_pack": good_cand, "constant_guess": bad_cand},
        draws=500,
        seed=57001,
        max_cost_ratio=0.5,
    )
    assert report["items"] == 48
    assert report["clusters"] == 12
    assert report["arms"]["hybrid_pack"]["verdicts"]["G1f"] is True
    assert report["arms"]["hybrid_pack"]["verdicts"]["G2"] is True
    assert report["arms"]["hybrid_pack"]["verdicts"]["pareto_pass"] is True
    assert report["arms"]["constant_guess"]["verdicts"]["G1f"] is False
    assert report["arms"]["constant_guess"]["verdicts"]["pareto_pass"] is False


def test_privacy_scan_detects_planted_leak_and_passes_clean(tmp_path: Path) -> None:
    secret_blob = b"TOP_SECRET_HANDOFF_PAYLOAD_0123456789_MIDDLE_WINDOW_ABCDEFGH"
    clean_file = tmp_path / "clean.txt"
    clean_file.write_text("public summary only\n", encoding="utf-8")
    res_clean = scan_no_leak([clean_file], [secret_blob])
    assert res_clean["pass"] is True

    leaked_file = tmp_path / "leaked.txt"
    leaked_file.write_bytes(b"header " + secret_blob + b" footer")
    res_leak = scan_no_leak([clean_file, leaked_file], [secret_blob])
    assert res_leak["pass"] is False
    assert len(res_leak["leaks"]) == 1
