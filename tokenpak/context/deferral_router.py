# SPDX-License-Identifier: Apache-2.0
"""Calibrated signed-effect deferral and model-tier router (stdlib-only).

Implements a signed-effect referral policy (`effect = I(heavy == y) - I(cheap == y)`)
for arbitrary numeric feature vectors and LLM model tiering:
- Built-in Platt probability calibration + threshold sweep fixes miscalibrated LLM peers
  (e.g. high-AUC peers whose default 0.5 threshold over-predicts failures).
- Cost-weighted expected utility balances fix gain, reversal penalty, and peer token cost.
- Causal per-session budget cap enforces maximum escalation ratio without lookahead.
- Compact zlib-compressed JSON serialization for zero-dependency deployment.
"""

from __future__ import annotations

import json
import math
import zlib
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from .codec import HandoffCodecError


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + ez)
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _fit_binary_logreg(
    xs: Sequence[Sequence[float]],
    ys: Sequence[int],
    *,
    l2: float = 1.0,
    lr: float = 0.2,
    steps: int = 400,
) -> Tuple[List[float], float]:
    """Deterministic L2-regularized binary logistic regression via batch gradient descent."""
    if not xs or len(xs) != len(ys):
        raise HandoffCodecError(
            "invalid_training_data", "xs and ys must be non-empty and equal length"
        )
    dim = len(xs[0])
    w = [0.0] * dim
    b = 0.0
    n = float(len(xs))
    for _ in range(steps):
        gw = [0.0] * dim
        gb = 0.0
        for x, y in zip(xs, ys):
            p = _sigmoid(_dot(w, x) + b)
            err = p - float(y)
            gb += err
            for j in range(dim):
                gw[j] += err * x[j]
        for j in range(dim):
            w[j] -= lr * ((gw[j] / n) + (l2 * w[j] / n))
        b -= lr * (gb / n)
    return w, b


@dataclass(frozen=True)
class PlattCalibrator:
    """Calibrates raw peer probabilities or scores via logistic scaling + tuned threshold."""

    slope: float = 1.0
    intercept: float = 0.0
    threshold: float = 0.5

    def probability(self, raw_score: float) -> float:
        return _sigmoid(self.slope * float(raw_score) + self.intercept)

    def predict(self, raw_score: float) -> int:
        return 1 if self.probability(raw_score) >= self.threshold else 0

    @classmethod
    def fit(
        cls,
        raw_scores: Sequence[float],
        labels: Sequence[int],
        *,
        fn_cost: float = 1.0,
        fp_cost: float = 1.0,
    ) -> "PlattCalibrator":
        """Fit Platt scaling parameters and pick the cost-optimal probability threshold."""
        if not raw_scores or len(raw_scores) != len(labels):
            raise HandoffCodecError(
                "invalid_calibration_data",
                "raw_scores and labels must be non-empty and equal length",
            )
        xs = [[float(s)] for s in raw_scores]
        w, b = _fit_binary_logreg(xs, [int(bool(y)) for y in labels], l2=0.1, lr=0.5, steps=600)
        slope, intercept = w[0], b
        cal_probs = [_sigmoid(slope * float(s) + intercept) for s in raw_scores]
        best_t = 0.5
        best_loss = float("inf")
        candidates = sorted(set([0.05 * k for k in range(1, 20)] + cal_probs))
        for cand_t in candidates:
            loss = 0.0
            for p, y in zip(cal_probs, labels):
                pred = 1 if p >= cand_t else 0
                if pred == 1 and not y:
                    loss += fp_cost
                elif pred == 0 and y:
                    loss += fn_cost
            if loss < best_loss:
                best_loss = loss
                best_t = cand_t
        return cls(slope=slope, intercept=intercept, threshold=best_t)

    def to_dict(self) -> Dict[str, float]:
        return {"slope": self.slope, "intercept": self.intercept, "threshold": self.threshold}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PlattCalibrator":
        return cls(
            slope=float(data["slope"]),
            intercept=float(data["intercept"]),
            threshold=float(data["threshold"]),
        )


def apply_causal_budget(
    wants: Sequence[bool],
    session_ids: Sequence[str],
    *,
    max_ratio: float = 0.25,
) -> List[bool]:
    """Causal per-session budget cap: allows escalation only while spent < floor(j * max_ratio)."""
    if len(wants) != len(session_ids):
        raise HandoffCodecError("length_mismatch", "wants and session_ids must have equal length")
    if max_ratio <= 0.0 or max_ratio > 1.0:
        raise HandoffCodecError("invalid_budget_ratio", "max_ratio must be in (0, 1]")
    seen_in_session: Dict[str, int] = {}
    spent_in_session: Dict[str, int] = {}
    out: List[bool] = []
    for want, sid in zip(wants, session_ids):
        j = seen_in_session.get(sid, 0) + 1
        seen_in_session[sid] = j
        spent = spent_in_session.get(sid, 0)
        allowance = int(math.floor(j * max_ratio + 1e-12))
        if want and spent < allowance:
            out.append(True)
            spent_in_session[sid] = spent + 1
        else:
            out.append(False)
    return out


@dataclass(frozen=True)
class CalibratedRouter:
    """Signed-effect router estimating P(fix) and P(reversal) to decide escalation."""

    fix_weights: Tuple[float, ...]
    fix_bias: float
    rev_weights: Tuple[float, ...]
    rev_bias: float
    threshold: float = 0.0
    fix_reward: float = 1.0
    reversal_penalty: float = 1.0
    call_cost: float = 0.0
    peer_calibrator: PlattCalibrator = PlattCalibrator()

    @classmethod
    def fit(
        cls,
        features: Sequence[Sequence[float]],
        local_correct: Sequence[bool],
        peer_correct: Sequence[bool],
        *,
        l2: float = 1.0,
        fix_reward: float = 1.0,
        reversal_penalty: float = 1.0,
        call_cost: float = 0.0,
        peer_calibrator: PlattCalibrator | None = None,
    ) -> "CalibratedRouter":
        """Train separate fix (+1) and reversal (-1) heads on signed peer effect."""
        n = len(features)
        if n == 0 or len(local_correct) != n or len(peer_correct) != n:
            raise HandoffCodecError(
                "invalid_router_data", "features, local_correct, and peer_correct must match"
            )
        y_fix = [1 if (not lc and pc) else 0 for lc, pc in zip(local_correct, peer_correct)]
        y_rev = [1 if (lc and not pc) else 0 for lc, pc in zip(local_correct, peer_correct)]
        w_fix, b_fix = _fit_binary_logreg(features, y_fix, l2=l2)
        w_rev, b_rev = _fit_binary_logreg(features, y_rev, l2=l2)
        return cls(
            fix_weights=tuple(w_fix),
            fix_bias=b_fix,
            rev_weights=tuple(w_rev),
            rev_bias=b_rev,
            threshold=0.0,
            fix_reward=fix_reward,
            reversal_penalty=reversal_penalty,
            call_cost=call_cost,
            peer_calibrator=peer_calibrator or PlattCalibrator(),
        )

    def expected_utility(self, x: Sequence[float]) -> float:
        """Return E[utility] = fix_reward * P(fix) - reversal_penalty * P(reversal) - call_cost."""
        p_fix = _sigmoid(_dot(self.fix_weights, x) + self.fix_bias)
        p_rev = _sigmoid(_dot(self.rev_weights, x) + self.rev_bias)
        return (self.fix_reward * p_fix) - (self.reversal_penalty * p_rev) - self.call_cost

    def decide(
        self,
        features: Sequence[Sequence[float]],
        *,
        session_ids: Sequence[str] | None = None,
        max_ratio: float = 1.0,
    ) -> Tuple[List[bool], List[float]]:
        """Score features and return `(escalate_flags, expected_utilities)`."""
        utils = [self.expected_utility(x) for x in features]
        wants = [u > self.threshold for u in utils]
        if session_ids is not None and max_ratio < 1.0:
            wants = apply_causal_budget(wants, session_ids, max_ratio=max_ratio)
        return wants, utils

    def serialize(self) -> bytes:
        payload = {
            "version": 1,
            "fix_weights": [round(v, 6) for v in self.fix_weights],
            "fix_bias": round(self.fix_bias, 6),
            "rev_weights": [round(v, 6) for v in self.rev_weights],
            "rev_bias": round(self.rev_bias, 6),
            "threshold": self.threshold,
            "fix_reward": self.fix_reward,
            "reversal_penalty": self.reversal_penalty,
            "call_cost": self.call_cost,
            "peer_calibrator": self.peer_calibrator.to_dict(),
        }
        return zlib.compress(json.dumps(payload, separators=(",", ":")).encode("utf-8"), level=9)

    @classmethod
    def deserialize(cls, blob: bytes) -> "CalibratedRouter":
        data = json.loads(zlib.decompress(blob).decode("utf-8"))
        return cls(
            fix_weights=tuple(float(v) for v in data["fix_weights"]),
            fix_bias=float(data["fix_bias"]),
            rev_weights=tuple(float(v) for v in data["rev_weights"]),
            rev_bias=float(data["rev_bias"]),
            threshold=float(data["threshold"]),
            fix_reward=float(data["fix_reward"]),
            reversal_penalty=float(data["reversal_penalty"]),
            call_cost=float(data["call_cost"]),
            peer_calibrator=PlattCalibrator.from_dict(data["peer_calibrator"]),
        )
