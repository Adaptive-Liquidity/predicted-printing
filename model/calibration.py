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
    "Verdict",
    "default_sigma_estimator",
    "score_windows",
    "brier_score",
    "log_loss",
    "skill_score",
    "reliability_curve",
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
    """

    spec: WindowSpec
    timestamps: np.ndarray
    prices: np.ndarray
    market_mid: np.ndarray
    outcome: int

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


@dataclass(frozen=True)
class ScoredPoint:
    """One (window, evaluation time) pair with both competing probabilities."""

    window_index: int
    fraction: float
    t_eval: float
    spot: float
    sigma: float
    p_model: float
    p_market: float
    outcome: int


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


def _realized_twap(window: SettledWindow, t_eval: float) -> float | None:
    """Average signal price over the elapsed part of the settlement window.

    Returns None when the averaging window has not started. Note this averages
    the *signal* feed, not the settlement feed -- the same basis risk that
    WindowSpec.basis_sigma exists for applies here too.
    """
    w = window.spec.twap_lookback_s
    start = window.spec.t_close - w
    if w <= 0.0 or t_eval <= start:
        return None
    mask = (window.timestamps >= start) & (window.timestamps <= t_eval)
    if not np.any(mask):
        return None
    return float(np.mean(window.prices[mask]))


def score_windows(
    windows: Sequence[SettledWindow],
    sigma: float | Callable[[np.ndarray, np.ndarray], float] = default_sigma_estimator,
    fractions: Sequence[float] = (0.2, 0.5, 0.8),
) -> list[ScoredPoint]:
    """Evaluate model and market at fixed fractions of elapsed time per window.

    `sigma` is either a fixed per-sqrt-second value or a callable receiving the
    (timestamps, prices) seen *up to and including* the evaluation point.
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
            idx = _index_at_or_before(win.timestamps, t_eval)
            history_ts = win.timestamps[: idx + 1]
            history_px = win.prices[: idx + 1]
            sig = sigma(history_ts, history_px) if callable(sigma) else float(sigma)
            spot = float(history_px[-1])
            p_model = prob_up(
                win.spec,
                spot=spot,
                now=t_eval,
                sigma=sig,
                realized_avg_price=_realized_twap(win, t_eval),
            )
            points.append(
                ScoredPoint(
                    window_index=i,
                    fraction=frac,
                    t_eval=t_eval,
                    spot=spot,
                    sigma=float(sig),
                    p_model=p_model,
                    p_market=float(win.market_mid[idx]),
                    outcome=win.outcome,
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
    members = [np.flatnonzero(win_idx == u) for u in unique_windows]
    err_model = (p_model - y) ** 2
    err_market = (p_market - y) ** 2

    rng = np.random.default_rng(seed)
    diffs = np.empty(n_boot)
    for b in range(n_boot):
        picks = rng.integers(0, len(members), size=len(members))
        sel = np.concatenate([members[j] for j in picks])
        diffs[b] = float(np.mean(err_market[sel]) - np.mean(err_model[sel]))

    alpha = (1.0 - confidence) / 2.0
    ci_low, ci_high = (float(v) for v in np.quantile(diffs, [alpha, 1.0 - alpha]))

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
    )
