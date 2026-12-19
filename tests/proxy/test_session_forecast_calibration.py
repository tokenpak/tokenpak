# SPDX-License-Identifier: Apache-2.0
"""Calibration unit tests: honest bands, pooling, drift, price gating, guard risk.

The synthetic corpus has a KNOWN generating process, so every honesty claim
is checked against ground truth the production code never sees: measured
coverage must reflect reality (not the nominal label), cold cells must say
``learning``, stale rates must blank USD while token ranges survive, and the
block probability must follow the deterministic runway without ever
overriding a hard stop.
"""

from __future__ import annotations

import math
import random
import sqlite3
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tokenpak.core.contracts.session_economics import (
    BindingConstraint,
    DriftState,
    ForecastStatus,
    GuardState,
    Runway,
    RunwayStatus,
    ValueState,
)
from tokenpak.proxy import session_forecast_calibration as cal

NOW = datetime(2026, 9, 1, tzinfo=timezone.utc)
_HISTORY_END = NOW - timedelta(days=2)


def _mk_session(
    rng: random.Random,
    *,
    scale: float = 1.0,
    growth: float = 1.0,
    model: str = "model-a",
    effort: str = "unknown",
    ended_at: datetime,
) -> cal.HistorySession:
    turns = rng.randint(6, 16)
    costs = tuple(
        max(200.0, rng.lognormvariate(math.log(4000.0 * scale), 0.6)) * (growth**i)
        for i in range(turns)
    )
    return cal.HistorySession(model=model, effort=effort, ended_at=ended_at, turn_costs=costs)


def _corpus(
    n: int, *, seed: int = 7, scale: float = 1.0, growth: float = 1.0, model: str = "model-a"
) -> list:
    rng = random.Random(seed)
    return [
        _mk_session(
            rng,
            scale=scale,
            growth=growth,
            model=model,
            ended_at=_HISTORY_END - timedelta(hours=n - i),
        )
        for i in range(n)
    ]


def _long_corpus(n: int, *, seed: int = 7, shortest: int = 20, longest: int = 400) -> list:
    """Sessions of the same cost per turn, with lengths on a logarithmic scale."""
    rng = random.Random(seed)
    return [
        cal.HistorySession(
            model="model-a",
            effort="unknown",
            ended_at=_HISTORY_END - timedelta(hours=n - i),
            turn_costs=(1000.0,)
            * round(math.exp(rng.uniform(math.log(shortest), math.log(longest)))),
        )
        for i in range(n)
    ]


def _runway(
    turns: int | None = 14,
    status: RunwayStatus = RunwayStatus.AVAILABLE,
    guard: GuardState = GuardState.ALLOW,
) -> Runway:
    binding = (
        BindingConstraint.CONTEXT_SOFT
        if status is RunwayStatus.AVAILABLE
        else BindingConstraint.UNKNOWN
    )
    return Runway(
        status=status,
        turns=turns if status is RunwayStatus.AVAILABLE else None,
        binding_constraint=binding,
        guard_state=guard,
    )


def _forecast(cell, *, rate=None, runway=None, spent=25000.0, k=4, burn=6000.0, monkeypatch=None):
    assert monkeypatch is not None
    monkeypatch.setattr(cal, "read_history", lambda *a, **kw: list(cell))
    return cal.build_calibrated_forecast(
        monitor_db_path="ignored",
        now=NOW,
        session_id="active",
        model="model-a",
        effort="unknown",
        turn_index=k,
        spent_tokens=spent,
        runway=runway or _runway(),
        burn_tokens_per_turn=burn,
        session_blended_usd_rate=rate,
    )


# ---------------------------------------------------------------------------
# History reader
# ---------------------------------------------------------------------------


def _seed_history_db(path, sessions, *, active_rows=0):
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE requests (id INTEGER PRIMARY KEY, session_id TEXT, model TEXT,"
        " reasoning_effort TEXT, timestamp TEXT, status_code INTEGER,"
        " input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,"
        " cache_creation_tokens INTEGER, provider_input_tokens INTEGER,"
        " provider_output_tokens INTEGER, provider_cache_read_tokens INTEGER,"
        " provider_cache_creation_tokens INTEGER)"
    )
    for si, s in enumerate(sessions):
        start = s.ended_at - timedelta(minutes=len(s.turn_costs))
        for ti, cost in enumerate(s.turn_costs):
            conn.execute(
                "INSERT INTO requests (session_id, model, reasoning_effort, timestamp,"
                " status_code, input_tokens, output_tokens, cache_read_tokens,"
                " cache_creation_tokens) VALUES (?,?,?,?,200,?,?,0,0)",
                (
                    f"hist-{si}",
                    s.model,
                    s.effort,
                    (start + timedelta(minutes=ti)).isoformat(),
                    int(cost * 0.8),
                    int(cost * 0.2),
                ),
            )
    for ti in range(active_rows):
        conn.execute(
            "INSERT INTO requests (session_id, model, reasoning_effort, timestamp,"
            " status_code, input_tokens, output_tokens, cache_read_tokens,"
            " cache_creation_tokens) VALUES ('active','model-a','unknown',?,200,4000,1000,0,0)",
            ((NOW - timedelta(minutes=active_rows - ti)).isoformat(),),
        )
    conn.commit()
    conn.close()


@pytest.mark.parametrize(
    ("provider", "expected"),
    [("openai-codex", 110), ("openai", 110), ("anthropic", 155), (None, 155), ("other", 155)],
)
def test_calibration_counts_inclusive_cache_once(tmp_path, provider, expected):
    db = tmp_path / "monitor.db"
    _seed_history_db(db, _corpus(1))
    conn = sqlite3.connect(str(db))
    try:
        if provider is not None:
            conn.execute("ALTER TABLE requests ADD COLUMN provider_usage_provider TEXT")
            conn.execute("UPDATE requests SET provider_usage_provider = ?", (provider,))
        conn.execute(
            "UPDATE requests SET provider_input_tokens=100, provider_output_tokens=10,"
            " provider_cache_read_tokens=40, provider_cache_creation_tokens=5"
        )
        conn.commit()
    finally:
        conn.close()
    history = cal.read_history(str(db), now=NOW)
    assert len(history) == 1
    assert set(history[0].turn_costs) == {expected}


def test_read_history_groups_and_gates(tmp_path):
    db = tmp_path / "monitor.db"
    sessions = _corpus(6)
    # one too-short session and one still-active session must be excluded
    short = cal.HistorySession("model-a", "unknown", _HISTORY_END, (500.0, 600.0))
    recent = cal.HistorySession("model-a", "unknown", NOW - timedelta(minutes=30), (500.0,) * 6)
    _seed_history_db(db, sessions + [short, recent], active_rows=3)
    out = cal.read_history(str(db), now=NOW, exclude_session="active")
    ids = {(s.model, s.turns) for s in out}
    assert len(out) == 6, ids
    assert all(s.turns >= cal.MIN_TURNS for s in out)
    assert all(s.ended_at <= NOW - timedelta(seconds=cal.COMPLETION_IDLE_SECONDS) for s in out)


@pytest.mark.parametrize(
    ("has_source", "has_raw", "expected_effort"),
    [
        (False, False, "unknown"),
        (False, True, None),
        (True, False, None),
        (True, True, "high"),
    ],
)
def test_read_history_supports_every_optional_effort_provenance_schema(
    tmp_path, has_source, has_raw, expected_effort
):
    db = tmp_path / "monitor.db"
    _seed_history_db(db, _corpus(1))
    conn = sqlite3.connect(str(db))
    try:
        if has_source:
            conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_source TEXT")
        if has_raw:
            conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_raw TEXT")
        if has_source and has_raw:
            conn.execute(
                "UPDATE requests SET reasoning_effort = 'high', "
                "reasoning_effort_source = 'request_body', reasoning_effort_raw = 'high'"
            )
        elif has_source:
            conn.execute(
                "UPDATE requests SET reasoning_effort_source = 'request_body_unrecognized'"
            )
        elif has_raw:
            conn.execute("UPDATE requests SET reasoning_effort_raw = 'xhigh'")
        conn.commit()
    finally:
        conn.close()

    out = cal.read_history(str(db), now=NOW)

    if expected_effort is None:
        assert out == []
    else:
        assert len(out) == 1
        assert out[0].effort == expected_effort


def test_read_history_excludes_homogeneous_unsupported_explicit_effort(tmp_path):
    db = tmp_path / "monitor.db"
    costs = (5000.0,) * cal.MIN_TURNS
    control = cal.HistorySession("model-a", "", _HISTORY_END, costs)
    unsupported = cal.HistorySession("model-b", "", _HISTORY_END, costs)
    _seed_history_db(db, [control, unsupported])
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_source TEXT")
        conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_raw TEXT")
        conn.execute(
            "UPDATE requests SET reasoning_effort_source = 'request_body_unrecognized', "
            "reasoning_effort_raw = 'future-effort' WHERE session_id = 'hist-1'"
        )
        conn.commit()
    finally:
        conn.close()

    out = cal.read_history(str(db), now=NOW)

    assert [(s.model, s.effort) for s in out] == [("model-a", "unknown")]


def test_read_history_excludes_mixed_model_and_effort_sessions_from_every_cell(tmp_path):
    db = tmp_path / "monitor.db"
    _seed_history_db(db, _corpus(4))
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_source TEXT")
        conn.execute("ALTER TABLE requests ADD COLUMN reasoning_effort_raw TEXT")
        conn.execute(
            "UPDATE requests SET model = 'model-b' "
            "WHERE id = (SELECT id FROM requests WHERE session_id = 'hist-1' ORDER BY id LIMIT 1)"
        )
        conn.execute(
            "UPDATE requests SET reasoning_effort = 'high' "
            "WHERE id = (SELECT id FROM requests WHERE session_id = 'hist-2' ORDER BY id LIMIT 1)"
        )
        explicit_rows = conn.execute(
            "SELECT id FROM requests WHERE session_id = 'hist-3' ORDER BY id"
        ).fetchall()
        raw_values = ("xhigh", "ultra", "")
        for (row_id,), raw in zip(explicit_rows, raw_values, strict=False):
            conn.execute(
                "UPDATE requests SET reasoning_effort = '', reasoning_effort_raw = ?, "
                "reasoning_effort_source = ? WHERE id = ?",
                (raw, "request_body_unrecognized" if raw else "", row_id),
            )
        conn.commit()
    finally:
        conn.close()

    out = cal.read_history(str(db), now=NOW)

    assert len(out) == 1
    assert out[0].model == "model-a"
    assert out[0].effort == "unknown"


def test_read_history_missing_db_is_empty():
    assert cal.read_history(None, now=NOW) == []
    assert cal.read_history("/nonexistent/monitor.db", now=NOW) == []


# ---------------------------------------------------------------------------
# Cold / warm gating
# ---------------------------------------------------------------------------


def test_cold_cell_learns_and_names_the_prior(monkeypatch):
    forecast = _forecast(_corpus(5), monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.LEARNING
    assert cal.PRIOR_VERSION in forecast.reason
    assert "inactivity is not verified task completion" in forecast.reason
    assert forecast.remaining_tokens_likely_50.state is ValueState.UNAVAILABLE


def test_warm_cell_is_available_and_contract_ordered(monkeypatch):
    forecast = _forecast(_corpus(80), monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.AVAILABLE
    iv = forecast.remaining_tokens_likely_50
    ceil = forecast.remaining_tokens_ceiling_90
    assert iv.state is ValueState.ESTIMATED and ceil.state is ValueState.ESTIMATED
    assert 0 <= iv.low <= iv.high <= ceil.value
    assert forecast.expected_turns.state is ValueState.ESTIMATED
    assert forecast.coverage.method
    assert forecast.coverage.history_n == 80
    assert forecast.coverage.observed is not None


def test_no_spend_is_unavailable(monkeypatch):
    forecast = _forecast(_corpus(80), spent=0.0, monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.UNAVAILABLE


# ---------------------------------------------------------------------------
# Coverage honesty
# ---------------------------------------------------------------------------


def test_observed_coverage_is_the_measured_number(monkeypatch):
    cell = _corpus(80)
    forecast = _forecast(cell, monkeypatch=monkeypatch)
    measured, scored = cal.walk_forward_coverage(cell, [], cal.TARGET_50)
    assert scored >= cal.MIN_SCORED_POINTS
    assert forecast.coverage.observed == round(min(measured, 100.0) / 100.0, 4)


def test_measured_coverage_is_plausible_for_stationary_corpus():
    cell = _corpus(120, seed=11)
    measured, scored = cal.walk_forward_coverage(cell, [], cal.TARGET_50)
    assert scored > 100
    # A conformal 50% central band on a stationary corpus must sit in a
    # broad honesty window around its label — never wildly off, never pinned
    # to 100 by construction.
    assert 30.0 <= measured <= 85.0, measured


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


def test_distribution_shift_flags_drifting():
    stable = _corpus(70, seed=3)
    # Shape shift, not scale shift: the log-remaining-multiplier target is
    # scale-invariant, so a pure cost rescale is NOT drift. Steep per-turn
    # growth changes the multiplier distribution at every depth.
    shifted = _corpus(60, seed=4, growth=1.8)
    for i, s in enumerate(shifted):
        shifted[i] = cal.HistorySession(
            s.model,
            s.effort,
            _HISTORY_END - timedelta(minutes=60 - i),
            s.turn_costs,
        )
    readiness = cal.cell_readiness(stable + shifted, [])
    assert readiness.drift_state is DriftState.DRIFTING


def test_stationary_corpus_is_stable():
    readiness = cal.cell_readiness(_corpus(120, seed=11), [])
    assert readiness.drift_state is DriftState.STABLE
    assert readiness.sessions == 120


# ---------------------------------------------------------------------------
# Price gating
# ---------------------------------------------------------------------------


def test_stale_rate_blanks_usd_but_keeps_tokens(monkeypatch):
    forecast = _forecast(_corpus(80), rate=None, monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.AVAILABLE
    assert forecast.remaining_tokens_likely_50.state is ValueState.ESTIMATED
    assert forecast.remaining_cost_usd_likely_50.state is ValueState.UNAVAILABLE
    assert forecast.remaining_cost_usd_ceiling_90.state is ValueState.UNAVAILABLE
    assert "stale or unknown" in forecast.remaining_cost_usd_likely_50.reason


def test_fresh_rate_scales_token_band(monkeypatch):
    rate = 1e-5
    forecast = _forecast(_corpus(80), rate=rate, monkeypatch=monkeypatch)
    iv, usd = forecast.remaining_tokens_likely_50, forecast.remaining_cost_usd_likely_50
    assert usd.state is ValueState.ESTIMATED
    assert usd.low == pytest.approx(iv.low * rate, rel=1e-3, abs=1e-3)
    assert usd.high == pytest.approx(iv.high * rate, rel=1e-3, abs=1e-3)


# ---------------------------------------------------------------------------
# Predicted block probability vs the deterministic guard
# ---------------------------------------------------------------------------


def test_block_probability_tracks_limit_distance(monkeypatch):
    cell = _corpus(80)
    near = _forecast(cell, runway=_runway(turns=1), burn=500.0, monkeypatch=monkeypatch)
    far = _forecast(cell, runway=_runway(turns=500), burn=50000.0, monkeypatch=monkeypatch)
    p_near = near.predicted_block_probability
    p_far = far.predicted_block_probability
    assert p_near.state is ValueState.ESTIMATED and p_far.state is ValueState.ESTIMATED
    assert p_near.value > p_far.value
    assert p_near.value >= 0.5
    assert p_far.value <= 0.1


def test_hard_stop_is_never_overridden(monkeypatch):
    forecast = _forecast(
        _corpus(80),
        runway=Runway(
            status=RunwayStatus.AVAILABLE,
            turns=0,
            binding_constraint=BindingConstraint.ROLLING_CAP,
            guard_state=GuardState.HARD_STOP,
        ),
        monkeypatch=monkeypatch,
    )
    prob = forecast.predicted_block_probability
    assert prob.state is ValueState.UNAVAILABLE
    assert "hard stop" in prob.reason


def test_unavailable_runway_blanks_probability(monkeypatch):
    forecast = _forecast(
        _corpus(80),
        runway=_runway(status=RunwayStatus.UNAVAILABLE),
        monkeypatch=monkeypatch,
    )
    assert forecast.predicted_block_probability.state is ValueState.UNAVAILABLE


# ---------------------------------------------------------------------------
# Performance and cache honesty (QA finding F-1)
# ---------------------------------------------------------------------------


def test_capacity_corpus_stays_inside_surface_budget(tmp_path, monkeypatch):
    """At the module's own MAX_SESSIONS cap the forecast must stay far below
    the 5s client timeout of the default-on surfaces, and a repeat evaluation
    must be near-free via the fingerprint cache while returning identical
    values."""
    import time as _time

    db = tmp_path / "monitor.db"
    _seed_history_db(db, _corpus(cal.MAX_SESSIONS, seed=41))
    kwargs = dict(
        monitor_db_path=str(db),
        now=NOW,
        session_id="active",
        model="model-a",
        effort="unknown",
        turn_index=4,
        spent_tokens=25000.0,
        runway=_runway(),
        burn_tokens_per_turn=6000.0,
        session_blended_usd_rate=None,
    )
    t0 = _time.monotonic()
    first = cal.build_calibrated_forecast(**kwargs)
    cold = _time.monotonic() - t0
    t0 = _time.monotonic()
    second = cal.build_calibrated_forecast(**kwargs)
    warm = _time.monotonic() - t0
    assert first.status is ForecastStatus.AVAILABLE
    assert second.to_dict() == first.to_dict()  # cache returns identical values
    assert cold < 5.0, f"cold evaluation took {cold:.2f}s"
    assert warm < 0.5, f"cached evaluation took {warm:.2f}s"


def test_cache_invalidates_on_ledger_append(tmp_path):
    db = tmp_path / "monitor.db"
    _seed_history_db(db, _corpus(30, seed=43))
    h1 = cal.read_history(str(db), now=NOW)
    _seed_history_db_append_one(db)
    h2 = cal.read_history(str(db), now=NOW)
    assert len(h2) == len(h1) + 1  # fingerprint change forced a fresh parse


def _seed_history_db_append_one(path):
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(str(path))
    base = _HISTORY_END - timedelta(days=1)
    for ti in range(6):
        conn.execute(
            "INSERT INTO requests (session_id, model, reasoning_effort, timestamp,"
            " status_code, input_tokens, output_tokens, cache_read_tokens,"
            " cache_creation_tokens) VALUES ('hist-extra','model-a','unknown',?,200,4000,1000,0,0)",
            ((base + timedelta(minutes=ti)).isoformat(),),
        )
    conn.commit()
    conn.close()


def test_read_history_never_creates_a_database(tmp_path):
    missing = tmp_path / "definitely-absent.db"
    assert cal.read_history(str(missing), now=NOW) == []
    assert not missing.exists()  # read-only open must not create the file


def test_drift_refit_shifts_the_emitted_band(monkeypatch):
    """Pin the adaptive-refit behavior end-to-end: once drifting, the emitted
    band must reflect the recent regime, not the stale accumulated fit."""
    stable = _corpus(70, seed=3)
    shifted = _corpus(60, seed=4, growth=1.8)
    for i, s in enumerate(shifted):
        shifted[i] = cal.HistorySession(
            s.model, s.effort, _HISTORY_END - timedelta(minutes=60 - i), s.turn_costs
        )
    drifted_cell = stable + shifted
    forecast = _forecast(drifted_cell, monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.AVAILABLE
    assert forecast.coverage.drift_state.value == "drifting"
    # The all-history band, for contrast:
    full_band = cal._band_for(drifted_cell, [], 4, cal.TARGET_50)
    recent_band = cal._band_for(drifted_cell[-cal.RECENT_WINDOW :], [], 4, cal.TARGET_50)
    assert full_band is not None and recent_band is not None
    # Growth-shifted regime has larger remaining multipliers: the refit band's
    # upper edge must sit above the stale full-history one, and the emitted
    # interval must match the refit fit, not the stale one.
    assert recent_band.hi_y > full_band.hi_y
    emitted_hi = forecast.remaining_tokens_likely_50.high
    assert emitted_hi == round(25000.0 * (math.exp(recent_band.hi_y) - 1.0))


def test_replay_bands_equal_the_deployed_path_on_pooled_corpora():
    """QA equivalence pin: the one-pass replay's band table must produce
    exactly the bands the live per-query path produces — on POOLED corpora,
    where the order-sensitive pooling borrow can silently diverge."""
    cell = _long_corpus(30, seed=53) + _corpus(60, seed=51)
    pool = _corpus(100, seed=52, model="model-b") + _long_corpus(40, seed=54)
    pool_near = cal._pool_near_table(pool)
    compared = 0
    diverged = 0
    for i in range(max(cal.MIN_CELL_SESSIONS // 2, 6), len(cell), cal.WF_BLOCK):
        step = cal._StepBands(cell[:i], pool_near)
        for k in (*range(1, 40), 60, 100, 250, 9_999, 10**6):
            for target, one_sided in ((cal.TARGET_50, False), (cal.TARGET_90, True)):
                fast = step.band(k, target, one_sided=one_sided)
                live = cal._band_for(cell[:i], pool, k, target, one_sided=one_sided)
                compared += 1
                if (fast is None) != (live is None):
                    diverged += 1
                elif fast is not None and (fast.lo_y != live.lo_y or fast.hi_y != live.hi_y):
                    diverged += 1
    assert compared > 200
    assert diverged == 0, f"{diverged}/{compared} band queries diverge from the live path"


# ---------------------------------------------------------------------------
# Long sessions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("k", [16, 40, 100, 200])
def test_a_long_session_is_compared_with_long_sessions(monkeypatch, k):
    """With the samples of turn 15, the range at turn 100 was many times too high."""
    cell = _long_corpus(200)
    forecast = _forecast(cell, spent=k * 1000.0, k=k, burn=1000.0, monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.AVAILABLE
    remaining = sorted(s.total - k * 1000.0 for s in cell if s.turns > k)
    middle = remaining[len(remaining) // 2]
    likely = forecast.remaining_tokens_likely_50
    assert likely.low <= middle <= likely.high
    assert likely.high < 2.5 * middle
    assert forecast.remaining_tokens_ceiling_90.value < 1.5 * remaining[-1]


def test_the_block_probability_follows_the_depth(monkeypatch):
    """At turn 200 of at most 400, no session of the history has 300 turns left."""
    cell = _long_corpus(200)
    for turns, expected in ((300, 0.0), (1, 1.0)):
        forecast = _forecast(
            cell,
            spent=200_000.0,
            k=200,
            burn=1000.0,
            runway=_runway(turns),
            monkeypatch=monkeypatch,
        )
        assert forecast.predicted_block_probability.value == pytest.approx(expected, abs=0.1)


def test_early_and_late_turns_are_scored_separately(monkeypatch):
    """One number for both hid a drift of the early turns behind good late ones."""
    cell = _long_corpus(100)
    early, late = (cal.cell_readiness(cell, [], deep=deep) for deep in (False, True))
    scored = cell[max(cal.MIN_CELL_SESSIONS // 2, 6) :]
    assert early.scored_points == cal.KMAX * len(scored)
    assert early.scored_points != late.scored_points
    assert 5 * len(scored) < late.scored_points < cal.BUCKET_SAMPLES * 15 * len(scored)
    for readiness in (early, late):
        assert 40.0 <= readiness.observed_coverage_50 <= 80.0
    for k, readiness in ((cal.KMAX, early), (cal.KMAX + 1, late)):
        forecast = _forecast(cell, spent=k * 1000.0, k=k, burn=1000.0, monkeypatch=monkeypatch)
        assert forecast.coverage.observed == round(readiness.observed_coverage_50 / 100, 4)


def _sessions(*groups, model="model-a"):
    """Groups of (sessions, turns), the oldest first. Each turn has 1,000 tokens."""
    lengths = [turns for count, turns in groups for _ in range(count)]
    return [
        cal.HistorySession(
            model, "unknown", _HISTORY_END - timedelta(hours=len(lengths) - i), (1000.0,) * turns
        )
        for i, turns in enumerate(lengths)
    ]


@pytest.mark.parametrize(
    "groups, k, known",
    [
        # Eight training sessions went beyond the turn, or only seven.
        (((8, 1_000), (60, 60)), 900, True),
        (((7, 1_000), (60, 60)), 900, False),
        # The last turn of a session has nothing left to forecast.
        (((8, 100), (64, 30)), 99, True),
        (((8, 100), (64, 30)), 100, False),
        (((8, 100), (64, 30)), 110, False),
        # The newest quarter only widens the range. It does not set it.
        (((60, 20), (8, 200)), 100, False),
    ],
)
def test_there_is_no_forecast_beyond_the_sessions_of_the_cell(monkeypatch, groups, k, known):
    """The samples of shorter sessions, or of other models, gave a range with confidence."""
    history = [*_sessions(*groups), *_sessions((40, 2_000), model="model-b")]
    forecast = _forecast(history, spent=k * 1000.0, k=k, burn=1000.0, monkeypatch=monkeypatch)
    if known:
        assert forecast.status is ForecastStatus.AVAILABLE
    else:
        assert forecast.status is ForecastStatus.LEARNING
        assert forecast.remaining_tokens_ceiling_90.value is None


def test_the_reason_names_the_depth_and_not_the_number_of_sessions(monkeypatch):
    """60 sessions are enough, but the reason said that 20 are needed."""
    for groups, k in ((((60, 20),), 500), (((60, 5),), cal.KMAX + 1)):
        forecast = _forecast(
            _sessions(*groups), spent=1e6, k=k, burn=1000.0, monkeypatch=monkeypatch
        )
        assert "insufficient samples at this turn depth" in forecast.reason
    few = _forecast(_sessions((5, 60)), spent=2e4, k=20, burn=1000.0, monkeypatch=monkeypatch)
    assert few.reason.startswith("learning: 5 session histories")


def test_a_drift_of_the_early_turns_counts_until_the_late_ones_are_measured(monkeypatch):
    """Four late points of recent short sessions gave the flag "stable" and a wide range."""
    cell = _sessions(
        *[(1, 20 + i * 37 % 281) for i in range(120)], *[(1, 4 + i % 14) for i in range(60)]
    )
    assert cal._replay(cell, [], deep=True).pts50_tail < cal.MIN_SCORED_POINTS // 2
    for deep in (False, True):
        assert cal.cell_readiness(cell, [], deep=deep).drift_state is DriftState.DRIFTING
    forecast = _forecast(cell, spent=16_000.0, k=16, burn=1000.0, monkeypatch=monkeypatch)
    assert forecast.status is ForecastStatus.LEARNING


def test_the_late_turns_have_their_own_drift():
    """The early turns of the recent sessions cost the same. The late ones cost more each time."""
    steady = _sessions((180, 120))
    cell = [
        replace(s, turn_costs=s.turn_costs[:30] + (1000.0 * 1.1 ** max(0, i - 120),) * 90)
        for i, s in enumerate(steady)
    ]
    assert cal.cell_readiness(cell, [], deep=True).drift_state is DriftState.DRIFTING
    # Here only the first turns changed, and they are a small part of the late totals.
    cell = [
        replace(s, turn_costs=(10.0 * 0.8 ** max(0, i - 120),) * 15 + s.turn_costs[15:])
        for i, s in enumerate(steady)
    ]
    for deep, state in ((False, DriftState.DRIFTING), (True, DriftState.STABLE)):
        assert cal.cell_readiness(cell, [], deep=deep).drift_state is state
    assert cal.cell_readiness(steady, [], deep=True).drift_state is DriftState.STABLE


def test_one_long_session_does_not_hide_a_drift():
    """It gives twenty late points."""
    groups = [(1, 20 + i * 37 % 281) for i in range(120)] + [(1, 4 + i % 14) for i in range(59)]
    cell = _sessions(*groups, (1, 40))
    for deep in (False, True):
        assert cal.cell_readiness(cell, [], deep=deep).drift_state is DriftState.DRIFTING


@pytest.mark.parametrize("long, state", [(7, DriftState.STABLE), (8, DriftState.DRIFTING)])
def test_eight_long_sessions_show_their_own_drift(long, state):
    old = [(1, 20 + i * 37 % 281) for i in range(120)]
    cell = _sessions(*old, *[(1, 4 + i % 10) for i in range(60 - long)], (long, 60))
    assert cal.cell_readiness(cell, []).drift_state is DriftState.STABLE
    assert cal.cell_readiness(cell, [], deep=True).drift_state is state


def test_eight_late_points_are_too_few_for_a_drift(monkeypatch):
    """The recent sessions do the same work in 16 turns. Eight have one turn more."""
    cell = _sessions((120, 60), (52, 16), (8, 17))
    for i, session in enumerate(cell[120:], 120):
        work = (1000.0,) * 15 + (45_000.0,) + (10.0,) * (session.turns - 16)
        cell[i] = replace(session, turn_costs=work)
    asked = []
    replay = cal._replay
    monkeypatch.setattr(cal, "_replay", lambda *a, **kw: asked.append(a[1]) or replay(*a, **kw))
    others = _sessions((40, 60), model="model-b")
    assert cal.cell_readiness(cell, others, deep=True).drift_state is DriftState.STABLE
    assert asked == [others, others]


@pytest.mark.parametrize("k, same", [(15, False), (16, True), (60, True)])
def test_other_models_do_not_change_the_range_of_a_long_session(k, same):
    cell = _sessions((8, 100), (64, 30))
    others = _sessions((40, 1000), model="model-b")
    bands = [cal._band_for(cell, pool, k, 0.9) for pool in ([], others)]
    assert (bands[0] == bands[1]) is same
    for pool, band in zip(([], others), bands):
        assert cal._StepBands(cell, cal._pool_near_table(pool)).band(k, 0.9) == band


def test_the_expected_turns_of_a_long_session_are_its_own():
    cell = _sessions((8, 100), (64, 30))
    others = _sessions((40, 1000), model="model-b")
    assert cal._expected_turns(cell, others, 60) == (40, 40)
    assert cal._expected_turns(cell, others, 16) == (14, 14)
    assert cal._expected_turns(_sessions((8, 100)), others, 16) == (84, 84)
    assert cal._expected_turns(cell, others, 15) == (15, 15)
    assert cal._expected_turns(_sessions((8, 5)), others, 15) == (985, 985)


def test_one_very_long_session_does_not_set_the_range_of_the_others():
    short = _long_corpus(40, longest=60)
    giant = cal.HistorySession("model-a", "unknown", _HISTORY_END, (1000.0,) * 12_000)
    counts = Counter(bucket for bucket, _ in giant.samples)
    assert max(counts.values()) == cal.BUCKET_SAMPLES
    assert all(counts[turn] == 1 for turn in range(1, cal.KMAX))
    assert cal._last_turn([giant, *short]) < 60
    assert cal._last_turn([giant] * cal.MIN_BUCKET_SESSIONS) == 11_999


def test_each_early_turn_has_its_own_bucket():
    assert [cal._bucket(k) for k in range(1, 26)] == [*range(1, 16), *[16] * 4, *[17] * 5, 18]
    assert all(cal._bucket(turn) == bucket for turn, bucket in cal._SAMPLED_TURNS.items())
    assert cal._bucket(500) < cal._bucket(2_000) < cal._bucket(8_000)


def test_the_samples_of_a_bucket_are_spread_over_it():
    session = cal.HistorySession("m", "e", _HISTORY_END, (1.0,) * 5_000)
    turns = [round(session.total / math.exp(y)) for _, y in session.samples]
    assert turns == sorted(set(turns))
    for turn, following in zip(turns[cal.KMAX :], turns[cal.KMAX + 1 :]):
        assert following - turn <= max(2, 0.08 * turn)


def test_a_cell_of_short_sessions_keeps_a_bucket_for_each_early_turn():
    short = [cal.HistorySession("m", "e", _HISTORY_END, (1.0,) * 5)] * 30
    for cell in ([], short[: cal.MIN_BUCKET_SESSIONS - 1], short):
        assert cal._last_turn(cell) == cal.KMAX


def test_the_block_probability_borrows_at_the_same_depth(monkeypatch):
    """The sessions of this cell end at turn 210. Those of other models go on."""
    cell = [
        cal.HistorySession("model-a", "unknown", _HISTORY_END, (1000.0,) * turns)
        for turns in [210] * cal.MIN_BUCKET_SESSIONS + [30] * 20
    ]
    # These models have no turn at the depth, and their early turns count for nothing.
    other = [cal.HistorySession("model-c", "unknown", _HISTORY_END, (1.0,) * 19 + (1e6,))] * 30
    pool = [cal.HistorySession("model-b", "unknown", _HISTORY_END, (1000.0,) * 9_000)] * 30
    for history, crossing in ((cell, False), (cell + other, False), (cell + pool, True)):
        forecast = _forecast(
            history,
            spent=200_000.0,
            k=200,
            burn=1000.0,
            runway=_runway(300),
            monkeypatch=monkeypatch,
        )
        assert (forecast.predicted_block_probability.value > 0) is crossing


def test_sessions_of_any_length_have_samples():
    for turns in (0, 1, 2, cal.KMAX, cal.KMAX + 1, cal.KMAX + 2, 20_000):
        session = cal.HistorySession("m", "e", _HISTORY_END, (1.0,) * turns)
        assert len(session.samples) >= min(max(0, turns - 1), cal.KMAX)
    zero = cal.HistorySession("m", "e", _HISTORY_END, (0.0, 0.0, 5.0, 5.0))
    assert [bucket for bucket, _ in zero.samples] == [3]
