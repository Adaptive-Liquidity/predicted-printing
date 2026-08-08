"""Tests for the fair-value, volatility and calibration layers.

Every case here has an answer known independently of the implementation --
either analytically (ATM is 0.5, tau_eff at tau=w is w/3) or by construction
(simulated GBM with a chosen sigma, a scored set where model and market are the
same array). Tests that only assert "the function returns what the function
returns" would pass through a sign error.
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pytest

# The package lives at the repo root, which pytest only puts on sys.path when
# invoked as `python -m pytest`. This keeps a bare `pytest` working too.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from model.calibration import (  # noqa: E402
    SettledWindow,
    brier_score,
    compare,
    log_loss,
    reliability_curve,
    score_windows,
    skill_score,
)
from model.fair_value import (  # noqa: E402
    WindowSpec,
    effective_tau,
    prob_up,
    settlement_moments,
)
from model.volatility import (  # noqa: E402
    ewma_sigma,
    parkinson_sigma,
    realized_sigma,
    subsampled_realized_sigma,
)

T0 = 1_786_153_800.0
OPEN = 64_900.0
SIGMA = 1.0e-4  # per sqrt(second); ~56% annualised, a plausible BTC level


def five_minute_window(**kwargs) -> WindowSpec:
    return WindowSpec(
        open_price=OPEN,
        t_open=T0,
        t_close=T0 + 300.0,
        twap_lookback_s=30.0,
        **kwargs,
    )


# --------------------------------------------------------------------------
# effective_tau
# --------------------------------------------------------------------------


def test_effective_tau_matches_closed_form_away_from_endgame():
    # tau - w + w/3 == tau - 2w/3
    assert effective_tau(90.0, 30.0) == pytest.approx(70.0)
    assert effective_tau(240.0, 60.0) == pytest.approx(200.0)


def test_effective_tau_reduces_variance_versus_no_twap():
    tau = 90.0
    assert effective_tau(tau, 0.0) == pytest.approx(tau)
    for w in (30.0, 60.0):
        assert effective_tau(tau, w) < effective_tau(tau, 0.0)


def test_effective_tau_is_smooth_where_the_averaging_window_starts():
    w = 30.0
    # Value and slope agree from both sides at tau = w -- no kink, no jump.
    assert effective_tau(w, w) == pytest.approx(w / 3.0)
    eps = 1e-6
    below = effective_tau(w - eps, w)
    above = effective_tau(w + eps, w)
    assert below == pytest.approx(above, abs=1e-5)
    slope_below = (effective_tau(w, w) - effective_tau(w - eps, w)) / eps
    slope_above = (effective_tau(w + eps, w) - effective_tau(w, w)) / eps
    assert slope_below == pytest.approx(slope_above, abs=1e-4)


def test_effective_tau_never_goes_negative_in_the_endgame():
    w = 30.0
    for tau in np.linspace(0.0, w, 61):
        assert effective_tau(float(tau), w) >= 0.0
    assert effective_tau(0.0, w) == 0.0
    assert effective_tau(-5.0, w) == 0.0


def test_effective_tau_is_increasing_in_time_remaining():
    w = 30.0
    values = [effective_tau(float(t), w) for t in np.linspace(0.0, 300.0, 400)]
    assert all(b >= a for a, b in zip(values, values[1:]))


# --------------------------------------------------------------------------
# prob_up: degenerate and limiting cases
# --------------------------------------------------------------------------


def test_at_the_money_with_time_remaining_is_a_coin_flip():
    spec = five_minute_window()
    assert prob_up(spec, spot=OPEN, now=T0 + 150.0, sigma=SIGMA) == pytest.approx(0.5)


def test_ties_resolving_up_lift_the_at_the_money_price_above_a_half():
    spec = five_minute_window(tie_mass=0.02)
    p = prob_up(spec, spot=OPEN, now=T0 + 150.0, sigma=SIGMA)
    assert p == pytest.approx(0.51)
    assert 0.5 < p < 0.55


def test_settled_window_is_decided_and_a_tie_resolves_up():
    spec = five_minute_window()
    after_close = T0 + 400.0
    assert prob_up(spec, spot=OPEN + 10.0, now=after_close, sigma=SIGMA) == 1.0
    assert prob_up(spec, spot=OPEN - 10.0, now=after_close, sigma=SIGMA) == 0.0
    assert prob_up(spec, spot=OPEN, now=after_close, sigma=SIGMA) == 1.0


def test_settled_window_uses_the_realized_twap_not_the_last_print():
    # Price ticked above the open on the final print, but the TWAP that
    # actually settles the window averaged below it.
    spec = five_minute_window()
    p = prob_up(
        spec,
        spot=OPEN + 5.0,
        now=T0 + 300.0,
        sigma=SIGMA,
        realized_avg_price=OPEN - 2.0,
    )
    assert p == 0.0


def test_deep_in_and_out_of_the_money_near_expiry_converge():
    spec = five_minute_window()
    late = T0 + 295.0  # 5s left, deep inside the 30s averaging window
    assert prob_up(spec, spot=OPEN * 1.02, now=late, sigma=SIGMA) > 0.999
    assert prob_up(spec, spot=OPEN * 0.98, now=late, sigma=SIGMA) < 0.001


def test_zero_lookback_hourly_market_reduces_to_the_plain_digital():
    # The hourly markets settle on the Binance candle with no averaging, so
    # tau_eff must be exactly tau and the model must be the textbook formula.
    spec = WindowSpec(
        open_price=OPEN, t_open=T0, t_close=T0 + 3600.0, twap_lookback_s=0.0
    )
    spot = OPEN * 1.001
    tau = 600.0
    expected = 0.5 * (
        1.0 + math.erf(math.log(spot / OPEN) / (SIGMA * math.sqrt(tau) * math.sqrt(2.0)))
    )
    assert prob_up(spec, spot=spot, now=spec.t_close - tau, sigma=SIGMA) == pytest.approx(
        expected
    )


# --------------------------------------------------------------------------
# prob_up: monotonicity
# --------------------------------------------------------------------------


def test_probability_is_increasing_in_spot():
    spec = five_minute_window()
    now = T0 + 150.0

    # Strictly increasing where the normal CDF has resolvable slope. At this
    # sigma a 1% move is an 8-sigma event, so the tails are flat to double
    # precision -- hence the wide sweep is only checked for non-decrease.
    near = [
        prob_up(spec, spot=float(s), now=now, sigma=SIGMA)
        for s in np.linspace(OPEN * 0.9985, OPEN * 1.0015, 50)
    ]
    assert all(b > a for a, b in zip(near, near[1:]))
    assert near[0] < 0.5 < near[-1]

    wide = [
        prob_up(spec, spot=float(s), now=now, sigma=SIGMA)
        for s in np.linspace(OPEN * 0.99, OPEN * 1.01, 50)
    ]
    assert all(b >= a for a, b in zip(wide, wide[1:]))
    assert wide[0] == 0.0 and wide[-1] == 1.0


def test_more_time_remaining_pulls_probability_back_toward_a_half():
    spec = five_minute_window()

    def path(spot: float, taus) -> list[float]:
        return [
            prob_up(spec, spot=spot, now=spec.t_close - float(t), sigma=SIGMA) for t in taus
        ]

    # Below ~40s remaining this window is already pinned to 1.0 in double
    # precision, so strict monotonicity is checked where it is observable and
    # weak monotonicity everywhere.
    resolvable = np.linspace(40.0, 290.0, 60)
    everything = np.linspace(1.0, 299.0, 200)

    above = path(OPEN * 1.0005, resolvable)
    assert all(b < a for a, b in zip(above, above[1:]))
    assert above[-1] > 0.5

    full = path(OPEN * 1.0005, everything)
    assert all(b <= a for a, b in zip(full, full[1:]))

    below = path(OPEN * 0.9995, resolvable)
    assert all(b > a for a, b in zip(below, below[1:]))
    assert below[-1] < 0.5


# --------------------------------------------------------------------------
# prob_up: the endgame blend
# --------------------------------------------------------------------------


def test_endgame_blend_is_continuous_as_the_averaging_window_starts_elapsing():
    spec = five_minute_window()
    start = spec.t_close - spec.twap_lookback_s
    spot = OPEN * 1.0003
    # At the moment the average starts, nothing is realised, so the blend must
    # hand over from the pre-endgame branch without a step. A genuine jump
    # would not shrink with the probe width; a merely non-zero slope does, so
    # halving eps must halve the gap.
    gaps = []
    for eps in (1e-4, 1e-5, 1e-6):
        before = prob_up(spec, spot=spot, now=start - eps, sigma=SIGMA, realized_avg_price=spot)
        after = prob_up(spec, spot=spot, now=start + eps, sigma=SIGMA, realized_avg_price=spot)
        gaps.append(abs(after - before))
    assert gaps[-1] < 1e-6
    assert gaps[0] / gaps[1] == pytest.approx(10.0, rel=0.05)
    assert gaps[1] / gaps[2] == pytest.approx(10.0, rel=0.05)


def test_endgame_probability_path_has_no_jumps():
    spec = five_minute_window()
    spot = OPEN * 1.0004
    times = np.linspace(spec.t_close - 60.0, spec.t_close - 0.01, 2000)
    probs = np.array(
        [prob_up(spec, spot=spot, now=float(t), sigma=SIGMA, realized_avg_price=spot) for t in times]
    )
    assert np.max(np.abs(np.diff(probs))) < 5e-3


def test_realized_average_anchors_the_endgame():
    # 10s left of a 30s average: two thirds of settlement is already fixed
    # below the open, so a spot above the open cannot rescue it outright.
    spec = five_minute_window()
    now = spec.t_close - 10.0
    anchored_low = prob_up(
        spec, spot=OPEN * 1.0005, now=now, sigma=SIGMA, realized_avg_price=OPEN * 0.999
    )
    no_path = prob_up(spec, spot=OPEN * 1.0005, now=now, sigma=SIGMA)
    assert anchored_low < no_path
    assert anchored_low < 0.5


def test_twap_correction_makes_the_model_more_confident_than_ignoring_it():
    # Same spot, same sigma: averaging cuts terminal variance, so a
    # non-zero-moneyness window must price further from 0.5 than the naive
    # point-settlement model would.
    spec_twap = five_minute_window()
    spec_none = WindowSpec(
        open_price=OPEN, t_open=T0, t_close=T0 + 300.0, twap_lookback_s=0.0
    )
    now = T0 + 210.0
    spot = OPEN * 1.0005
    assert prob_up(spec_twap, spot=spot, now=now, sigma=SIGMA) > prob_up(
        spec_none, spot=spot, now=now, sigma=SIGMA
    )


# --------------------------------------------------------------------------
# basis noise
# --------------------------------------------------------------------------


def test_basis_noise_widens_the_distribution_and_pulls_toward_a_half():
    now = T0 + 210.0
    spot = OPEN * 1.0005
    tight = prob_up(five_minute_window(), spot=spot, now=now, sigma=SIGMA)
    wide = prob_up(five_minute_window(basis_sigma=5e-4), spot=spot, now=now, sigma=SIGMA)
    assert 0.5 < wide < tight


def test_basis_noise_survives_expiry():
    # With a basis term the model is never certain, even after the window has
    # closed, because the settlement feed is not the feed being observed.
    spec = five_minute_window(basis_sigma=5e-4)
    p = prob_up(spec, spot=OPEN * 1.0002, now=spec.t_close, sigma=SIGMA)
    assert 0.5 < p < 0.9


# --------------------------------------------------------------------------
# validation
# --------------------------------------------------------------------------


def test_invalid_specs_are_rejected():
    with pytest.raises(ValueError, match="open_price"):
        WindowSpec(open_price=0.0, t_open=T0, t_close=T0 + 300.0, twap_lookback_s=30.0)
    with pytest.raises(ValueError, match="t_close"):
        WindowSpec(open_price=OPEN, t_open=T0, t_close=T0, twap_lookback_s=30.0)
    with pytest.raises(ValueError, match="exceeds the window length"):
        WindowSpec(open_price=OPEN, t_open=T0, t_close=T0 + 20.0, twap_lookback_s=30.0)
    with pytest.raises(ValueError, match="tie_mass"):
        WindowSpec(open_price=OPEN, t_open=T0, t_close=T0 + 300.0, twap_lookback_s=30.0, tie_mass=2.0)


def test_invalid_inputs_are_rejected():
    spec = five_minute_window()
    with pytest.raises(ValueError, match="spot"):
        settlement_moments(spec, spot=0.0, now=T0, sigma=SIGMA)
    with pytest.raises(ValueError, match="sigma"):
        settlement_moments(spec, spot=OPEN, now=T0, sigma=-1.0)


# --------------------------------------------------------------------------
# volatility: recover a known sigma from simulated GBM
# --------------------------------------------------------------------------


def simulate_gbm(sigma_per_sqrt_s: float, n: int, seed: int, noise_bp: float = 0.0):
    """1s-sampled GBM path, optionally with i.i.d. microstructure noise.

    `noise_bp` is the standard deviation of the multiplicative quote noise in
    basis points -- the bid-ask bounce that biases naive RV upward.
    """
    rng = np.random.default_rng(seed)
    steps = rng.normal(0.0, sigma_per_sqrt_s, size=n)
    efficient = 64_900.0 * np.exp(np.cumsum(np.concatenate([[0.0], steps])))
    if noise_bp == 0.0:
        return efficient
    noise = rng.normal(0.0, noise_bp * 1e-4, size=efficient.size)
    return efficient * np.exp(noise)


def test_realized_sigma_recovers_a_known_sigma_on_a_clean_path():
    prices = simulate_gbm(SIGMA, n=7200, seed=11)
    assert realized_sigma(prices, dt=1.0) == pytest.approx(SIGMA, rel=0.05)


def test_realized_sigma_is_biased_up_by_microstructure_noise():
    prices = simulate_gbm(SIGMA, n=7200, seed=12, noise_bp=0.5)
    naive = realized_sigma(prices, dt=1.0)
    assert naive > SIGMA * 1.2  # the bias this whole module exists to handle


def test_subsampled_sigma_recovers_a_known_sigma_despite_noise():
    prices = simulate_gbm(SIGMA, n=7200, seed=12, noise_bp=0.5)
    assert subsampled_realized_sigma(prices, dt=1.0, step=20) == pytest.approx(SIGMA, rel=0.12)


def test_subsampled_sigma_is_unbiased_on_a_clean_path():
    prices = simulate_gbm(SIGMA, n=7200, seed=13)
    assert subsampled_realized_sigma(prices, dt=1.0, step=10) == pytest.approx(SIGMA, rel=0.08)


def test_ewma_sigma_recovers_a_known_sigma_and_tracks_a_regime_change():
    quiet = simulate_gbm(SIGMA, n=4000, seed=21)
    assert ewma_sigma(quiet, dt=1.0, lam=0.99) == pytest.approx(SIGMA, rel=0.25)

    loud = simulate_gbm(SIGMA * 4.0, n=400, seed=22)
    combined = np.concatenate([quiet, quiet[-1] * loud / loud[0]])
    assert ewma_sigma(combined, dt=1.0, lam=0.97) > 2.0 * ewma_sigma(quiet, dt=1.0, lam=0.97)


def test_parkinson_sigma_recovers_a_known_sigma_from_bars():
    prices = simulate_gbm(SIGMA, n=36_000, seed=31)
    bar_seconds = 60
    bars = prices[1:].reshape(-1, bar_seconds)
    highs = bars.max(axis=1)
    lows = bars.min(axis=1)
    # Parkinson from discretely sampled bars is biased slightly low: the true
    # continuous extremes fall between samples. At 60 samples per bar that is
    # a few percent, so the tolerance is one-sided-ish and loose.
    assert parkinson_sigma(highs, lows, bar_seconds) == pytest.approx(SIGMA, rel=0.10)


def test_sigma_units_compose_with_the_fair_value_horizon():
    # The contract that makes the whole model work: sigma * sqrt(tau) is the
    # log-price sd over tau seconds.
    prices = simulate_gbm(SIGMA, n=20_000, seed=41)
    sig = realized_sigma(prices, dt=1.0)
    horizon = 300
    chunks = np.log(prices[horizon::horizon] / prices[:-horizon:horizon])
    assert float(np.std(chunks)) == pytest.approx(sig * math.sqrt(horizon), rel=0.12)


def test_volatility_estimators_reject_bad_input():
    with pytest.raises(ValueError, match="at least"):
        realized_sigma([64_900.0])
    with pytest.raises(ValueError, match="positive"):
        realized_sigma([64_900.0, -1.0])
    with pytest.raises(ValueError, match="dt"):
        realized_sigma([64_900.0, 64_901.0], dt=0.0)
    with pytest.raises(ValueError, match="step"):
        subsampled_realized_sigma(simulate_gbm(SIGMA, n=100, seed=1), step=1)
    with pytest.raises(ValueError, match="lam"):
        ewma_sigma([64_900.0, 64_901.0], lam=1.0)
    with pytest.raises(ValueError, match="high must be"):
        parkinson_sigma([64_900.0], [64_910.0], 60.0)


# --------------------------------------------------------------------------
# calibration harness
# --------------------------------------------------------------------------


def synth_windows(n_windows: int, seed: int) -> list[SettledWindow]:
    """Settled 5-minute windows with a full 1s path and a market mid column.

    The market mid is left as a placeholder here; each calibration test
    overwrites it with the forecast it wants to benchmark against.
    """
    rng = np.random.default_rng(seed)
    windows = []
    for i in range(n_windows):
        t_open = T0 + i * 300.0
        spec = WindowSpec(
            open_price=OPEN, t_open=t_open, t_close=t_open + 300.0, twap_lookback_s=30.0
        )
        path = simulate_gbm(SIGMA, n=300, seed=int(rng.integers(0, 2**31)))
        path = path * (OPEN / path[0])
        ts = t_open + np.arange(path.size, dtype=float)
        settle = float(np.mean(path[ts >= spec.t_close - 30.0]))
        windows.append(
            SettledWindow(
                spec=spec,
                timestamps=ts,
                prices=path,
                market_mid=np.full(path.size, 0.5),
                outcome=int(settle >= OPEN),
            )
        )
    return windows


def test_score_windows_produces_one_point_per_window_per_fraction():
    windows = synth_windows(12, seed=101)
    points = score_windows(windows, sigma=SIGMA, fractions=(0.2, 0.5, 0.8))
    assert len(points) == 36
    assert all(0.0 <= pt.p_model <= 1.0 for pt in points)
    assert {pt.fraction for pt in points} == {0.2, 0.5, 0.8}


def test_default_sigma_estimator_runs_off_the_windows_own_history():
    windows = synth_windows(6, seed=102)
    points = score_windows(windows, fractions=(0.5, 0.8))
    assert all(pt.sigma > 0.0 for pt in points)
    # Later evaluation points see more history, so they are not forced to
    # reuse an earlier estimate.
    assert len({pt.sigma for pt in points}) > 1


def test_skill_is_zero_when_the_model_is_the_market():
    windows = synth_windows(40, seed=103)
    points = score_windows(windows, sigma=SIGMA)
    identical = [
        type(pt)(**{**pt.__dict__, "p_market": pt.p_model}) for pt in points
    ]
    verdict = compare(identical, n_boot=200, seed=7)
    assert verdict.skill == pytest.approx(0.0)
    assert verdict.brier_diff == pytest.approx(0.0)
    assert verdict.ci_low == pytest.approx(0.0)
    assert verdict.ci_high == pytest.approx(0.0)
    assert not verdict.beats_market  # a tie is not a win
    assert "does NOT beat" in verdict.summary()


def test_a_deliberately_better_model_scores_positive_skill():
    windows = synth_windows(120, seed=104)
    points = score_windows(windows, sigma=SIGMA)
    # Market = uninformative 0.5 everywhere; model = a forecast that leans the
    # right way. Skill must be clearly positive and the CI strictly above zero.
    cheating = [
        type(pt)(
            **{
                **pt.__dict__,
                "p_model": 0.5 + 0.35 * (1 if pt.outcome else -1),
                "p_market": 0.5,
            }
        )
        for pt in points
    ]
    verdict = compare(cheating, n_boot=500, seed=7)
    assert verdict.skill > 0.5
    assert verdict.brier_diff > 0.0
    assert verdict.ci_low > 0.0
    assert verdict.beats_market
    assert "beats the market" in verdict.summary()


def test_a_worse_model_is_reported_as_not_beating_the_market():
    windows = synth_windows(120, seed=105)
    points = score_windows(windows, sigma=SIGMA)
    worse = [
        type(pt)(
            **{
                **pt.__dict__,
                "p_model": 0.5 - 0.35 * (1 if pt.outcome else -1),
                "p_market": 0.5,
            }
        )
        for pt in points
    ]
    verdict = compare(worse, n_boot=500, seed=7)
    assert verdict.skill < 0.0
    assert not verdict.beats_market


def test_bootstrap_clusters_by_window():
    # Duplicating every point inside its window must not tighten the interval;
    # if the bootstrap resampled points independently, it would.
    windows = synth_windows(30, seed=106)
    points = score_windows(windows, sigma=SIGMA)
    doubled = points + [type(pt)(**pt.__dict__) for pt in points]
    a = compare(points, n_boot=400, seed=3)
    b = compare(doubled, n_boot=400, seed=3)
    width_a = a.ci_high - a.ci_low
    width_b = b.ci_high - b.ci_low
    assert width_b == pytest.approx(width_a, rel=0.35)


def test_verdict_reports_per_fraction_breakdown():
    windows = synth_windows(30, seed=107)
    verdict = compare(score_windows(windows, sigma=SIGMA), n_boot=100, seed=1)
    assert set(verdict.by_fraction) == {0.2, 0.5, 0.8}
    assert all(len(v) == 2 for v in verdict.by_fraction.values())
    assert verdict.n_windows == 30
    assert verdict.n_points == 90


def test_brier_and_log_loss_have_the_values_they_should():
    p = np.array([1.0, 0.0, 0.5, 0.5])
    y = np.array([1.0, 0.0, 1.0, 0.0])
    assert brier_score(p, y) == pytest.approx(0.125)
    assert log_loss(np.full(4, 0.5), y) == pytest.approx(math.log(2.0))
    assert skill_score(0.2, 0.25) == pytest.approx(0.2)
    assert skill_score(0.1, 0.0) == 0.0


def test_reliability_curve_recovers_a_perfectly_calibrated_forecast():
    rng = np.random.default_rng(5)
    p = rng.uniform(0.0, 1.0, size=40_000)
    y = (rng.uniform(size=p.size) < p).astype(float)
    curve = reliability_curve(p, y, n_bins=10)
    assert int(curve.counts.sum()) == p.size
    finite = curve.counts > 0
    assert np.allclose(
        curve.mean_predicted[finite], curve.observed_frequency[finite], atol=0.02
    )


def test_reliability_curve_marks_empty_bins_rather_than_dropping_them():
    curve = reliability_curve(np.array([0.05, 0.06]), np.array([1.0, 0.0]), n_bins=10)
    assert curve.counts[0] == 2
    assert curve.counts[5] == 0
    assert math.isnan(curve.mean_predicted[5])


def test_calibration_inputs_are_validated():
    spec = five_minute_window()
    ts = T0 + np.arange(5.0)
    px = np.full(5, OPEN)
    with pytest.raises(ValueError, match="cent price"):
        SettledWindow(spec=spec, timestamps=ts, prices=px, market_mid=np.full(5, 62.0), outcome=1)
    with pytest.raises(ValueError, match="align"):
        SettledWindow(spec=spec, timestamps=ts, prices=px, market_mid=np.full(4, 0.5), outcome=1)
    with pytest.raises(ValueError, match="outcome"):
        SettledWindow(spec=spec, timestamps=ts, prices=px, market_mid=np.full(5, 0.5), outcome=2)


def test_scoring_refuses_a_window_with_no_data_before_the_evaluation_point():
    spec = five_minute_window()
    late_ts = spec.t_open + 280.0 + np.arange(5.0)
    win = SettledWindow(
        spec=spec,
        timestamps=late_ts,
        prices=np.full(5, OPEN),
        market_mid=np.full(5, 0.5),
        outcome=1,
    )
    with pytest.raises(ValueError, match="no observation at or before"):
        score_windows([win], sigma=SIGMA, fractions=(0.2,))
