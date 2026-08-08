"""Volatility estimation for 1-5 minute horizons from 1-second data.

**Units.** Every estimator here returns sigma **per sqrt(second)**, so that
`sigma * sqrt(tau_seconds)` is directly the log-price standard deviation over
`tau` seconds and drops straight into model.fair_value with no conversion. This
is stated on every function because a units error in volatility is silent --
nothing raises, nothing looks wrong, and every probability is confidently
mispriced. For reference, sigma = 1e-4 per sqrt(second) is about 56% annualised
and is a typical quiet-hours BTC level; a 2% move in a minute is ~2.6e-3.

**Why three estimators.** They fail differently, which is the only reason to
have more than one:

* Realized variance is the unbiased workhorse *if* the observed price were the
  efficient price. It is not -- the bid-ask bounce makes consecutive 1s returns
  negatively autocorrelated, which inflates naive RV, and the inflation grows
  as sampling gets finer. At 1s on Polymarket-relevant BTC feeds this bias is
  large enough to matter, so `subsampled_realized_sigma` is the one to trust.
* EWMA is the responsive live estimate: it reacts within seconds to a regime
  change, at the cost of being noisy. It inherits the same microstructure bias
  as naive RV, so treat it as a *change detector* on top of a subsampled level
  rather than as a level itself.
* Parkinson uses only the high-low range, so it is driven by different
  information than the return-based estimators and is a genuine cross-check:
  when it disagrees with subsampled RV by more than ~30%, something is wrong
  with the data (gaps, stale quotes, a feed outage inside the window) rather
  than with the market.

**Seasonality, not implemented here.** BTC volatility has a strong and stable
intraday shape -- CME and equity opens, the 00:00 UTC funding boundary, and the
US macro release times all lift it, while 04:00-07:00 UTC is reliably quiet. A
trailing-window estimator lags every one of those transitions. The right fix is
a multiplicative time-of-day profile fitted on history and applied to the
trailing estimate, which needs the backfill archive to exist first; until then,
be aware that these numbers are biased low going into a known-busy hour and
high coming out of one.
"""

from __future__ import annotations

import math

import numpy as np

__all__ = [
    "log_returns",
    "realized_sigma",
    "subsampled_realized_sigma",
    "ewma_sigma",
    "parkinson_sigma",
]


def _as_price_array(prices: np.ndarray | list[float], min_points: int) -> np.ndarray:
    arr = np.asarray(prices, dtype=float)
    if arr.ndim != 1:
        raise ValueError(f"prices must be one-dimensional, got shape {arr.shape}")
    if arr.size < min_points:
        raise ValueError(f"need at least {min_points} prices, got {arr.size}")
    if not np.all(np.isfinite(arr)) or np.any(arr <= 0.0):
        raise ValueError("prices must be finite and positive")
    return arr


def log_returns(prices: np.ndarray | list[float]) -> np.ndarray:
    """Consecutive log returns. Length is len(prices) - 1."""
    return np.diff(np.log(_as_price_array(prices, 2)))


def realized_sigma(prices: np.ndarray | list[float], dt: float = 1.0) -> float:
    """Naive realized volatility, sigma per sqrt(second).

    `dt` is the spacing between consecutive prices in seconds. Present as the
    reference point the other estimators are judged against, and as the input
    to the subsampled estimator's bias correction -- it is **not** the one to
    price with at 1s sampling, because microstructure noise biases it upward.
    """
    if dt <= 0.0:
        raise ValueError(f"dt must be positive, got {dt}")
    r = log_returns(prices)
    return math.sqrt(float(np.sum(r**2)) / (r.size * dt))


def subsampled_realized_sigma(
    prices: np.ndarray | list[float],
    dt: float = 1.0,
    step: int = 10,
) -> float:
    """Two-scale (subsampled and averaged) realized volatility, per sqrt(second).

    Computes realized variance on `step` interleaved coarse grids -- every
    `step`-th price, at each of the `step` possible offsets -- and averages
    them. Sampling coarsely dilutes the bid-ask bounce; averaging over all
    offsets recovers the data that coarse sampling would otherwise throw away.

    The average still carries a residual noise bias proportional to the naive
    fine-grid RV, so that component is subtracted and the result rescaled
    (Zhang-Mykland-Ait-Sahalia two-scale estimator). Without the rescaling the
    estimator is biased *low* by a factor (1 - nbar/n), which at step=10 on an
    hour of data is a 10% underestimate of variance -- small enough to look
    plausible and large enough to matter.

    Raises if the noise correction drives the variance estimate non-positive.
    That happens when the sample is too short or the series is dominated by
    quote noise, and it is a genuine "this estimate does not exist" -- returning
    a NaN or a clamped floor here would quietly feed a fake sigma into pricing.
    """
    if dt <= 0.0:
        raise ValueError(f"dt must be positive, got {dt}")
    if step < 2:
        raise ValueError(f"step must be >= 2 for subsampling to do anything, got {step}")

    logp = np.log(_as_price_array(prices, 2 * step + 1))
    n = logp.size - 1

    grid_rvs = []
    grid_counts = []
    for offset in range(step):
        coarse = logp[offset::step]
        if coarse.size < 2:
            continue
        r = np.diff(coarse)
        grid_rvs.append(float(np.sum(r**2)))
        grid_counts.append(r.size)

    rv_avg = float(np.mean(grid_rvs))
    nbar = float(np.mean(grid_counts))
    rv_all = float(np.sum(np.diff(logp) ** 2))

    ratio = nbar / n
    variance = (rv_avg - ratio * rv_all) / (1.0 - ratio)
    if variance <= 0.0:
        raise ValueError(
            "two-scale variance estimate is non-positive "
            f"({variance:.3e}); the sample is too short or too noise-dominated "
            f"for step={step} over {n} returns"
        )
    return math.sqrt(variance / (n * dt))


def ewma_sigma(
    prices: np.ndarray | list[float],
    dt: float = 1.0,
    lam: float = 0.97,
    warmup: int = 30,
) -> float:
    """EWMA of squared returns, sigma per sqrt(second), as of the last price.

    `lam` sets the memory: the effective window is about 1/(1-lam) returns, so
    the 0.97 default is ~33 seconds at 1s sampling -- responsive enough to
    catch a burst inside a 5-minute window, slow enough not to be pure noise.
    Lower it for the 5-minute markets and raise it for the 4-hour ones.

    Seeded with the mean squared return over the first `warmup` returns rather
    than with the first return alone, which would leave the estimate dominated
    by a single tick for the first several seconds.

    Carries the same upward microstructure bias as naive RV. The intended use
    is ratio-to-baseline -- ewma_sigma / subsampled_realized_sigma over the
    same span as a regime indicator -- where the shared bias largely cancels.
    """
    if dt <= 0.0:
        raise ValueError(f"dt must be positive, got {dt}")
    if not 0.0 < lam < 1.0:
        raise ValueError(f"lam must be in (0, 1), got {lam}")
    if warmup < 1:
        raise ValueError(f"warmup must be >= 1, got {warmup}")

    sq = log_returns(prices) ** 2
    seed_len = min(warmup, sq.size)
    var = float(np.mean(sq[:seed_len]))
    for r2 in sq[seed_len:]:
        var = lam * var + (1.0 - lam) * float(r2)
    return math.sqrt(var / dt)


def parkinson_sigma(
    highs: np.ndarray | list[float],
    lows: np.ndarray | list[float],
    bar_seconds: float,
) -> float:
    """Parkinson high-low range estimator, sigma per sqrt(second).

    sigma^2 per bar = mean( ln(H/L)^2 ) / (4 ln 2), divided by `bar_seconds` to
    get per-second units.

    Uses the extremes of each bar rather than its endpoints, so it extracts
    roughly five times more information per bar than close-to-close and is far
    less sensitive to where a bar happens to be cut. Its blind spots are the
    reason it is a cross-check and not the primary: it assumes continuous
    observation (a sparse or gappy feed understates the true range, biasing it
    low) and it assumes no drift or gaps between bars (a jump between bars is
    invisible to it entirely).
    """
    if bar_seconds <= 0.0:
        raise ValueError(f"bar_seconds must be positive, got {bar_seconds}")
    h = _as_price_array(highs, 1)
    lo = _as_price_array(lows, 1)
    if h.shape != lo.shape:
        raise ValueError(f"highs and lows must be the same length, got {h.size} and {lo.size}")
    if np.any(h < lo):
        raise ValueError("every high must be >= its low")

    var_per_bar = float(np.mean(np.log(h / lo) ** 2)) / (4.0 * math.log(2.0))
    return math.sqrt(var_per_bar / bar_seconds)
