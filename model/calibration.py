"""Does the model beat the market? Scoring harness for settled windows.

This is the decision artifact for the whole modelling phase. The question it
answers is not "is the model good" but "is the model better than the number
already printed on the screen" -- the market midpoint is free, always
available, and produced by counterparties who are mostly other bots. A model
that is well calibrated in isolation and no better than the mid is worth
nothing, because there is no trade in it.

So the default posture here is that the model does **not** beat the market. The
verdict function only says otherwise when a bootstrap confidence interval on
the Brier difference sits strictly above zero, and it says so in plain language
either way. Anything softer than that reads a few lucky windows as edge, which
is exactly how the strategy this project is benchmarked against ended up
reporting 2.1x on paper and losses live.

Two details that quietly decide whether the numbers mean anything:

* **The bootstrap resamples windows, not evaluation points.** Three evaluation
  points inside one 5-minute window share a price path and an outcome; they are
  nearly the same observation. Resampling points independently would shrink the
  interval by roughly sqrt(3) and manufacture significance out of nothing.
* **Scores are reported per evaluation fraction as well as pooled.** Any edge
  from the TWAP endgame lives in the last 20% of the window and is diluted to
  invisibility when pooled with early-window points where the model and the mid
  agree.

Input is a plain dataclass so the backfill modules can construct it later; this
module deliberately imports nothing from `backfill/`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import numpy as np

from .fair_value import WindowSpec, prob_up
from .volatility import ewma_sigma

__all__ = [
    "SettledWindow",
    "ScoredPoint",
    "ReliabilityCurve",
    "PairedDiff",
    "Verdict",
    "default_sigma_estimator",
    "score_windows",
    "brier_score",
    "log_loss",
    "skill_score",
    "reliability_curve",
    "cluster_bootstrap",
    "paired_brier_diff",
    "compare",
]

# Log loss is unbounded at a confidently wrong 0 or 1. Clipping at 1e-6 caps a
# single such call at ~13.8 nats instead of infinity, which keeps one bad point
# from swamping the mean. The choice is arbitrary and it is reported alongside
# the Brier score for that reason -- Brier needs no such fudge.
_LOG_LOSS_CLIP = 1e-6


@dataclass(frozen=True)
class SettledWindow:
    """One resolved window with everything needed to re-score it after the fact.

    `timestamps`, `prices` and `market_mid` are parallel arrays sampled over
    the window: the signal-feed spot price and the market's own midpoint
    probability of "Up" at each timestamp. `outcome` is 1 if the window
    resolved Up and 0 otherwise.

    The market midpoint must be a *probability*, not a cent price -- 0.62, not
    62. Nothing here can detect the difference, and a scale error would make
    the benchmark look catastrophically bad and the model look brilliant.

    `as_of_times` is the optional **information-vintage grid**: the instants at
    which the forecaster being scored learns anything new. Leave it None and the
    forecaster is evaluated with everything observable at the evaluation instant
    itself, which is the headline configuration. Supply the instants at which
    the *benchmark* actually refreshed and the forecaster is handicapped to that
    same vintage -- see `score_windows` for exactly what "same vintage" means,
    because doing it by halves is worse than not doing it at all.
    """

    spec: WindowSpec
    timestamps: np.ndarray
    prices: np.ndarray
    market_mid: np.ndarray
    outcome: int
    as_of_times: np.ndarray | None = None

    def __post_init__(self) -> None:
        ts = np.asarray(self.timestamps, dtype=float)
        px = np.asarray(self.prices, dtype=float)
        mid = np.asarray(self.market_mid, dtype=float)
        if not (ts.shape == px.shape == mid.shape):
            raise ValueError(
                f"timestamps, prices and market_mid must align; got {ts.shape}, "
                f"{px.shape}, {mid.shape}"
            )
        if ts.size == 0:
            raise ValueError("window has no observations")
        if np.any(np.diff(ts) < 0.0):
            raise ValueError("timestamps must be non-decreasing")
        if np.any(px <= 0.0):
            raise ValueError("prices must be positive")
        if np.any(mid < 0.0) or np.any(mid > 1.0):
            raise ValueError("market_mid must be a probability in [0, 1], not a cent price")
        if self.outcome not in (0, 1):
            raise ValueError(f"outcome must be 0 or 1, got {self.outcome}")
        object.__setattr__(self, "timestamps", ts)
        object.__setattr__(self, "prices", px)
        object.__setattr__(self, "market_mid", mid)
        if self.as_of_times is not None:
            aot = np.asarray(self.as_of_times, dtype=float)
            if aot.ndim != 1 or aot.size == 0:
                raise ValueError(f"as_of_times must be a non-empty 1-D array, got {aot.shape}")
            if np.any(np.diff(aot) < 0.0):
                raise ValueError("as_of_times must be non-decreasing")
            object.__setattr__(self, "as_of_times", aot)


@dataclass(frozen=True)
class ScoredPoint:
    """One (window, evaluation time) pair with both competing probabilities.

    `t_eval` is when the two forecasts are compared; `as_of` is the vintage of
    the information the *model* was allowed to use to make its forecast. They
    are equal unless the window carries an `as_of_times` grid, and the gap
    between them is the handicap the fairness control applies.
    """

    window_index: int
    fraction: float
    t_eval: float
    spot: float
    sigma: float
    p_model: float
    p_market: float
    outcome: int
    as_of: float = float("nan")

    @property
    def staleness(self) -> float:
        """Seconds of information the model was denied at this point."""
        return self.t_eval - self.as_of


@dataclass(frozen=True)
class ReliabilityCurve:
    """Binned predicted probability against realised frequency.

    Bins with no observations carry count 0 and NaN for both means; they are
    kept rather than dropped so the caller can see *where* the model never
    predicts, which is itself diagnostic.
    """

    bin_edges: np.ndarray
    counts: np.ndarray
    mean_predicted: np.ndarray
    observed_frequency: np.ndarray


@dataclass(frozen=True)
class Verdict:
    """The out-of-sample answer, with the honest default baked in."""

    beats_market: bool
    brier_model: float
    brier_market: float
    brier_diff: float
    """Market Brier minus model Brier. Positive means the model is better."""
    ci_low: float
    ci_high: float
    skill: float
    log_loss_model: float
    log_loss_market: float
    n_windows: int
    n_points: int
    by_fraction: dict[float, tuple[float, float]] = field(default_factory=dict)
    """fraction -> (model Brier, market Brier) at that point in the window."""
    p_above_zero: float = float("nan")
    """Share of bootstrap resamples in which the model was at least as good.

    `beats_market` is a cliff edge; this says how far from the edge the result
    sits. A control whose interval clears zero by a hair and one that clears it
    by a mile both report `ci_high < 0`, and they do not mean the same thing.
    """
    mean_staleness: float = float("nan")
    """Mean seconds of information the model was denied, over all points.

    0.0 for the headline configuration; the measured publication lag of the
    benchmark under the fairness control.
    """

    def summary(self) -> str:
        verb = "beats" if self.beats_market else "does NOT beat"
        return (
            f"Model {verb} the market midpoint. "
            f"Brier {self.brier_model:.5f} vs {self.brier_market:.5f} "
            f"(diff {self.brier_diff:+.5f}, 95% CI "
            f"[{self.ci_low:+.5f}, {self.ci_high:+.5f}], skill {self.skill:+.4f}) "
            f"over {self.n_points} points in {self.n_windows} windows."
        )


def default_sigma_estimator(timestamps: np.ndarray, prices: np.ndarray) -> float:
    """Trailing EWMA volatility from the window's own history, per sqrt(second).

    Uses only data at or before the evaluation time, so scoring stays honest --
    a sigma fitted on the whole window would leak the outcome it is being
    scored against.

    `dt` is taken as the median observed spacing rather than assumed to be 1s,
    because recorded feeds are event-driven and drop samples.
    """
    if prices.size < 3:
        raise ValueError(
            f"need at least 3 observations to estimate sigma, got {prices.size}; "
            "filter short windows upstream or pass an explicit sigma"
        )
    dt = float(np.median(np.diff(timestamps)))
    if not dt > 0.0:
        raise ValueError("cannot infer sample spacing: timestamps are not strictly increasing")
    return ewma_sigma(prices, dt=dt)


def _index_at_or_before(timestamps: np.ndarray, t: float) -> int:
    idx = int(np.searchsorted(timestamps, t, side="right")) - 1
    if idx < 0:
        raise ValueError(
            f"no observation at or before t={t}; the window's first sample is "
            f"{timestamps[0]}. Filter windows with late-starting data upstream "
            "rather than scoring them from a guess."
        )
    return idx


def _realized_twap(window: SettledWindow, as_of: float) -> float | None:
    """Average signal price over the elapsed part of the settlement window.

    `as_of` is the forecaster's information instant, not necessarily the
    evaluation instant: a handicapped forecaster has seen less of the averaging
    window than has actually elapsed, and giving it the full elapsed average
    would hand back part of the freshness the control is trying to remove.

    Returns None when the averaging window has not started. Note this averages
    the *signal* feed, not the settlement feed -- the same basis risk that
    WindowSpec.basis_sigma exists for applies here too.
    """
    w = window.spec.twap_lookback_s
    start = window.spec.t_close - w
    if w <= 0.0 or as_of <= start:
        return None
    mask = (window.timestamps >= start) & (window.timestamps <= as_of)
    if not np.any(mask):
        return None
    return float(np.mean(window.prices[mask]))


def _as_of_for(win: SettledWindow, t_eval: float) -> float:
    """The instant whose information the model is allowed to use at `t_eval`.

    With no `as_of_times` grid this is `t_eval` itself. With one it is the last
    grid instant at or before `t_eval`, floored at the window's first
    observation: when the benchmark's last refresh predates every price we hold
    we cannot reach back to it, and the floor makes the handicap *smaller* than
    reality rather than inventing a price. That direction matters -- the control
    exists to stop the model being flattered, so where it is inexact it must err
    towards flattering the model, not towards convicting it.
    """
    if win.as_of_times is None:
        return t_eval
    j = int(np.searchsorted(win.as_of_times, t_eval, side="right")) - 1
    if j < 0:
        raise ValueError(
            f"no as-of instant at or before t={t_eval}; the first is "
            f"{win.as_of_times[0]}. Filter these windows upstream rather than "
            "silently scoring them at full freshness."
        )
    return max(float(win.as_of_times[j]), float(win.timestamps[0]))


def score_windows(
    windows: Sequence[SettledWindow],
    sigma: float | Callable[[np.ndarray, np.ndarray], float] = default_sigma_estimator,
    fractions: Sequence[float] = (0.2, 0.5, 0.8),
) -> list[ScoredPoint]:
    """Evaluate model and market at fixed fractions of elapsed time per window.

    `sigma` is either a fixed per-sqrt-second value or a callable receiving the
    (timestamps, prices) seen *up to and including* the model's as-of instant.

    **The model's forecast is made entirely as of one instant.** When the window
    carries an `as_of_times` grid that instant is earlier than `t_eval`, and
    *everything* the model reads moves back with it: the spot, the volatility
    history, how much of the settlement TWAP has already been realised, and --
    the one that is easy to miss -- the time to expiry, `tau = t_close - as_of`.

    Staling the spot while leaving `tau` at the evaluation instant produces a
    forecast that is not the correct conditional probability under *any*
    information set. The Brier score is strictly proper, so any such deviation
    raises expected Brier: a control built that way penalises the model even
    when the model is perfect, and a comparison drawn from it is biased against
    the model by an amount that has nothing to do with forecasting skill. It is
    a mistake with a sign, which is the dangerous kind.

    The benchmark is *not* handicapped: `p_market` is always read at `t_eval`,
    because the whole point is to score the book's own published number against
    a model restricted to the same vintage.
    """
    if not windows:
        raise ValueError("no windows to score")
    for f in fractions:
        if not 0.0 < f <= 1.0:
            raise ValueError(f"evaluation fractions must be in (0, 1], got {f}")

    points: list[ScoredPoint] = []
    for i, win in enumerate(windows):
        span = win.spec.t_close - win.spec.t_open
        for frac in fractions:
            t_eval = win.spec.t_open + frac * span
            market_idx = _index_at_or_before(win.timestamps, t_eval)
            as_of = _as_of_for(win, t_eval)
            idx = _index_at_or_before(win.timestamps, as_of)
            history_ts = win.timestamps[: idx + 1]
            history_px = win.prices[: idx + 1]
            sig = sigma(history_ts, history_px) if callable(sigma) else float(sigma)
            spot = float(history_px[-1])
            p_model = prob_up(
                win.spec,
                spot=spot,
                now=as_of,
                sigma=sig,
                realized_avg_price=_realized_twap(win, as_of),
            )
            points.append(
                ScoredPoint(
                    window_index=i,
                    fraction=frac,
                    t_eval=t_eval,
                    spot=spot,
                    sigma=float(sig),
                    p_model=p_model,
                    p_market=float(win.market_mid[market_idx]),
                    outcome=win.outcome,
                    as_of=as_of,
                )
            )
    return points


def brier_score(p: np.ndarray, y: np.ndarray) -> float:
    """Mean squared error of a probabilistic forecast. Lower is better."""
    return float(np.mean((np.asarray(p, dtype=float) - np.asarray(y, dtype=float)) ** 2))


def log_loss(p: np.ndarray, y: np.ndarray) -> float:
    """Mean negative log likelihood in nats, with probabilities clipped."""
    pc = np.clip(np.asarray(p, dtype=float), _LOG_LOSS_CLIP, 1.0 - _LOG_LOSS_CLIP)
    yc = np.asarray(y, dtype=float)
    return float(-np.mean(yc * np.log(pc) + (1.0 - yc) * np.log(1.0 - pc)))


def skill_score(brier_model: float, brier_market: float) -> float:
    """1 - BS_model/BS_market. Zero means indistinguishable, positive better.

    A market Brier of exactly 0 means the midpoint was perfect on every point,
    so no finite skill exists; that is reported as 0.0 skill rather than as an
    infinity, and the raw Brier scores in the Verdict make the situation
    obvious.
    """
    if brier_market == 0.0:
        return 0.0
    return 1.0 - brier_model / brier_market


def reliability_curve(p: np.ndarray, y: np.ndarray, n_bins: int = 10) -> ReliabilityCurve:
    """Binned calibration data: mean prediction vs realised frequency per bin."""
    if n_bins < 2:
        raise ValueError(f"n_bins must be >= 2, got {n_bins}")
    pa = np.asarray(p, dtype=float)
    ya = np.asarray(y, dtype=float)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    # side="right" then clip so that p == 1.0 lands in the last bin rather than
    # falling off the end.
    idx = np.clip(np.searchsorted(edges, pa, side="right") - 1, 0, n_bins - 1)

    counts = np.zeros(n_bins, dtype=int)
    mean_pred = np.full(n_bins, np.nan)
    observed = np.full(n_bins, np.nan)
    for b in range(n_bins):
        sel = idx == b
        counts[b] = int(np.sum(sel))
        if counts[b]:
            mean_pred[b] = float(np.mean(pa[sel]))
            observed[b] = float(np.mean(ya[sel]))
    return ReliabilityCurve(edges, counts, mean_pred, observed)


@dataclass(frozen=True)
class PairedDiff:
    """Two forecasters scored on the same points, differenced and bootstrapped.

    `diff` is `brier_benchmark - brier_competitor`, so positive means the
    competitor is the better forecaster -- the same orientation as
    `Verdict.brier_diff`, deliberately, so the two can be read side by side.
    """

    label: str
    brier_benchmark: float
    brier_competitor: float
    diff: float
    ci_low: float
    ci_high: float
    p_above_zero: float
    """Share of bootstrap resamples in which `diff >= 0`."""
    n_windows: int
    n_points: int


def cluster_bootstrap(
    values: np.ndarray,
    window_index: np.ndarray,
    n_boot: int = 2000,
    seed: int = 0,
    confidence: float = 0.95,
) -> tuple[float, float, float, float]:
    """Mean of `values` with a CI from resampling whole windows.

    Returns `(point_estimate, ci_low, ci_high, share_of_draws_at_or_above_zero)`.

    `values` is one number per scored point whose *mean* is the statistic of
    interest -- a Brier difference, a calibration gap, anything additive.
    Resampling is over windows rather than points because points inside one
    window share a price path and an outcome; resampling points independently
    shrinks the interval by roughly sqrt(points per window) and manufactures
    significance out of nothing.

    The trailing share is reported because "the interval excludes zero" is a
    cliff, and a result sitting just off that cliff should not read the same as
    one a long way from it.
    """
    values = np.asarray(values, dtype=float)
    window_index = np.asarray(window_index)
    if values.size == 0:
        raise ValueError("no values to bootstrap")
    if values.shape != window_index.shape:
        raise ValueError(
            f"values and window_index must align; got {values.shape} and {window_index.shape}"
        )
    if n_boot < 1:
        raise ValueError(f"n_boot must be >= 1, got {n_boot}")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")

    members = [np.flatnonzero(window_index == u) for u in np.unique(window_index)]
    rng = np.random.default_rng(seed)
    draws = np.empty(n_boot)
    for b in range(n_boot):
        picks = rng.integers(0, len(members), size=len(members))
        sel = np.concatenate([members[j] for j in picks])
        draws[b] = float(np.mean(values[sel]))

    alpha = (1.0 - confidence) / 2.0
    ci_low, ci_high = (float(v) for v in np.quantile(draws, [alpha, 1.0 - alpha]))
    return float(np.mean(values)), ci_low, ci_high, float(np.mean(draws >= 0.0))


def paired_brier_diff(
    p_benchmark: np.ndarray,
    p_competitor: np.ndarray,
    y: np.ndarray,
    window_index: np.ndarray,
    label: str = "",
    n_boot: int = 2000,
    seed: int = 0,
    confidence: float = 0.95,
) -> PairedDiff:
    """Brier difference between two forecasts of the same points.

    Exists so that comparisons other than model-versus-market -- most
    importantly the same forecaster against itself at two information vintages,
    which is how the freshness-only baseline is measured -- get the identical
    clustered bootstrap rather than a hand-rolled one.
    """
    pb = np.asarray(p_benchmark, dtype=float)
    pc = np.asarray(p_competitor, dtype=float)
    ya = np.asarray(y, dtype=float)
    err_b = (pb - ya) ** 2
    err_c = (pc - ya) ** 2
    diff, lo, hi, p_above = cluster_bootstrap(
        err_b - err_c, window_index, n_boot=n_boot, seed=seed, confidence=confidence
    )
    return PairedDiff(
        label=label,
        brier_benchmark=float(np.mean(err_b)),
        brier_competitor=float(np.mean(err_c)),
        diff=diff,
        ci_low=lo,
        ci_high=hi,
        p_above_zero=p_above,
        n_windows=int(np.unique(window_index).size),
        n_points=int(ya.size),
    )


def compare(
    points: Sequence[ScoredPoint],
    n_boot: int = 2000,
    seed: int = 0,
    confidence: float = 0.95,
) -> Verdict:
    """Model vs market with a window-clustered bootstrap on the Brier difference.

    `beats_market` is true only when the whole confidence interval on
    (market Brier - model Brier) lies above zero. An interval straddling zero
    means the comparison is inconclusive at this sample size, which is reported
    as "does not beat" -- not as a small positive edge.
    """
    if not points:
        raise ValueError("no scored points to compare")
    if n_boot < 1:
        raise ValueError(f"n_boot must be >= 1, got {n_boot}")
    if not 0.0 < confidence < 1.0:
        raise ValueError(f"confidence must be in (0, 1), got {confidence}")

    p_model = np.array([pt.p_model for pt in points])
    p_market = np.array([pt.p_market for pt in points])
    y = np.array([pt.outcome for pt in points], dtype=float)
    win_idx = np.array([pt.window_index for pt in points])

    bs_model = brier_score(p_model, y)
    bs_market = brier_score(p_market, y)

    # Cluster the bootstrap by window: points inside one window share a price
    # path and an outcome, so they are not independent draws.
    unique_windows = np.unique(win_idx)
    err_model = (p_model - y) ** 2
    err_market = (p_market - y) ** 2

    _, ci_low, ci_high, p_above = cluster_bootstrap(
        err_market - err_model, win_idx, n_boot=n_boot, seed=seed, confidence=confidence
    )

    by_fraction: dict[float, tuple[float, float]] = {}
    for frac in sorted({pt.fraction for pt in points}):
        sel = np.array([pt.fraction == frac for pt in points])
        by_fraction[frac] = (
            brier_score(p_model[sel], y[sel]),
            brier_score(p_market[sel], y[sel]),
        )

    return Verdict(
        beats_market=ci_low > 0.0,
        brier_model=bs_model,
        brier_market=bs_market,
        brier_diff=bs_market - bs_model,
        ci_low=ci_low,
        ci_high=ci_high,
        skill=skill_score(bs_model, bs_market),
        log_loss_model=log_loss(p_model, y),
        log_loss_market=log_loss(p_market, y),
        n_windows=len(unique_windows),
        n_points=len(points),
        by_fraction=by_fraction,
        p_above_zero=p_above,
        mean_staleness=float(np.mean([pt.staleness for pt in points])),
    )
