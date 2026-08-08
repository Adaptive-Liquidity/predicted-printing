"""Fair value for Polymarket "Up or Down" windows.

These are **cash-or-nothing digital options on terminal value**, not barrier
options. A window pays "Up" iff the settlement value at close is >= the window
open price. Nothing about the path in between matters, so first-passage /
touch probabilities are the wrong tool and will systematically overprice.

Since 2026-08-07 the 5m/15m/4h markets settle on a **Chainlink TWAP** rather
than a point snapshot: the average over the last `w` seconds of the window
(w=30 for 5m, w=60 for 15m and 4h). The hourly markets are different animals --
they settle on the Binance BTC/USDT 1-hour candle close vs open, with no
averaging at all (w=0). The target is therefore

    P( TWAP_w(T_close) >= S_open )

and not P( S(T_close) >= S_open ). Averaging cuts terminal variance, so a model
that ignores it is too wide, and the error grows exactly where the money is:
close to expiry.

Model
-----
Log price X(t) = ln S(t) is driftless Brownian motion with volatility `sigma`
per sqrt(second). The settlement variable in log space is

    Y = (1/w) * integral over [T_close-w, T_close] of X(u) du

Both `Y` and the "Up" condition are then linear in X, which is what makes the
whole thing a single normal CDF in every regime including the endgame.

Assumptions, stated plainly because each one is a way this can be wrong:

* **Driftless.** Over 5-900 seconds the drift term is several orders of
  magnitude below the diffusion term, so it is dropped. This stops being safe
  for the 4-hour markets in a strongly trending session.
* **Constant sigma over the remaining window.** BTC volatility is neither
  constant nor unpredictable (see model/volatility.py); a single number for the
  rest of the window is a real simplification, not a formality.
* **No jumps.** A liquidation cascade or a scheduled macro print breaks the
  Gaussian tail badly. Near-the-money this barely matters; far from the money
  it is the entire error.
* **log-average vs average-of-logs.** The venue averages *prices*; this model
  averages *log prices*. The gap is second order in sigma*sqrt(w) -- around
  1e-8 in probability terms at these horizons -- and it buys an exactly normal
  settlement distribution, so it is taken deliberately.
* **Basis risk.** A Binance-derived S_t is *not* the Chainlink settlement
  variable. The two feeds disagree by a small, drifting spread; measured on
  settled windows, roughly 15% of near-the-money windows land on the opposite
  side of the strike from what the Binance path implied. `WindowSpec.basis_sigma`
  widens the distribution to account for that; it defaults to 0.0, which is
  correct only for the Binance-settled hourly markets and for a signal feed
  taken from the Chainlink stream itself.

The open reference `S_open` is a constant here regardless of how the venue
derives it: by the time a window is tradeable its open is already fixed and
observable, so no uncertainty about it belongs in the distribution.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

__all__ = ["WindowSpec", "effective_tau", "settlement_moments", "prob_up"]


def _norm_cdf(z: float) -> float:
    # math.erf rather than scipy: this runs on every book update for every live
    # window, and it is a scalar call, so the array machinery is pure overhead.
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


@dataclass(frozen=True)
class WindowSpec:
    """One "Up or Down" window, as the model needs to see it.

    `twap_lookback_s` is 0.0 for the Binance-candle hourly markets, 30.0 for
    the 5-minute Chainlink markets and 60.0 for 15-minute and 4-hour.

    `basis_sigma` is a log-price standard deviation (not per sqrt-second): the
    uncertainty in where the *settlement* feed sits relative to the *signal*
    feed at close. It is added in quadrature to the diffusion term, so it acts
    as a floor on how confident the model can ever get. Leave it at 0.0 when
    signal source and settlement source are the same feed.

    `tie_mass` is the probability that settlement lands exactly on the open.
    Ties resolve **Up**, so this mass goes entirely to the Up side. Under a
    continuous diffusion it is exactly zero, which is why it defaults to 0.0;
    it exists because a real TWAP over a quantised feed in a dead-flat market
    genuinely can tie, and that is measurable from settled windows rather than
    guessable.
    """

    open_price: float
    t_open: float
    t_close: float
    twap_lookback_s: float
    basis_sigma: float = 0.0
    tie_mass: float = 0.0

    def __post_init__(self) -> None:
        if not self.open_price > 0.0:
            raise ValueError(f"open_price must be positive, got {self.open_price}")
        if not self.t_close > self.t_open:
            raise ValueError(f"t_close {self.t_close} must be after t_open {self.t_open}")
        if self.twap_lookback_s < 0.0:
            raise ValueError(f"twap_lookback_s must be >= 0, got {self.twap_lookback_s}")
        if self.twap_lookback_s > self.t_close - self.t_open:
            raise ValueError(
                f"twap_lookback_s {self.twap_lookback_s} exceeds the window length "
                f"{self.t_close - self.t_open}; the averaging window would start "
                "before the window opens"
            )
        if self.basis_sigma < 0.0:
            raise ValueError(f"basis_sigma must be >= 0, got {self.basis_sigma}")
        if not 0.0 <= self.tie_mass <= 1.0:
            raise ValueError(f"tie_mass must be in [0, 1], got {self.tie_mass}")


def effective_tau(tau: float, twap_lookback_s: float) -> float:
    """Variance-equivalent time to settlement, in seconds.

    Defined so that Var[Y] = sigma^2 * effective_tau(tau, w) in *every* regime,
    where Y is the log settlement TWAP and `tau` is the seconds remaining.

    Away from the endgame (tau >= w) the averaging window is still entirely in
    the future, and

        tau_eff = tau - w + w/3  =  tau - 2w/3

    -- the diffusion up to the start of the average, plus w/3 rather than w for
    the averaged part, because averaging a Brownian path over a window of
    length w contributes only a third of the variance of its endpoint.

    In the endgame (0 < tau < w) part of the average is already realised and
    contributes no variance at all. Only the remaining `tau` seconds diffuse,
    and they enter the average with weight tau/w, giving

        tau_eff = tau^3 / (3 w^2)

    The two branches agree in both value and first derivative at tau = w
    (both give w/3 and slope 1), so effective_tau is smooth across the moment
    the averaging window starts elapsing. That continuity is the whole point:
    the naive alternative -- letting tau_eff run negative or clamping it to
    zero -- produces a probability that either explodes or snaps to 0/1 in the
    last seconds, which is precisely the region being traded.

    tau <= 0 gives 0.0: settlement is fully determined.
    """
    if tau <= 0.0:
        return 0.0
    if tau >= twap_lookback_s:
        return tau - 2.0 * twap_lookback_s / 3.0
    # twap_lookback_s > tau > 0 here, so the division is safe.
    return tau**3 / (3.0 * twap_lookback_s**2)


def settlement_moments(
    spec: WindowSpec,
    spot: float,
    now: float,
    sigma: float,
    realized_avg_price: float | None = None,
) -> tuple[float, float]:
    """Mean and standard deviation of the log settlement TWAP.

    `sigma` is per sqrt(second) (see model/volatility.py -- a units error here
    is silent and fatal). `spot` is the current signal-feed price.

    `realized_avg_price` is the average price observed so far *within the
    averaging window* [T_close - w, now]. It is only consulted once the
    averaging window has started elapsing. Supplying it is what makes the
    endgame correct: at that point settlement is a known constant blended with
    a shrinking amount of remaining diffusion,

        E[Y] = (1 - tau/w) * ln(realized_avg) + (tau/w) * ln(spot)

    When it is omitted the fallback is `realized_avg = spot`, i.e. "the window
    has averaged to wherever we are now". That is the best guess available with
    no path, but it is a real approximation and it is biased whenever the price
    has moved during the averaging window -- which is the only case where the
    endgame blend matters at all. Live callers have the path; pass it.
    """
    if not spot > 0.0:
        raise ValueError(f"spot must be positive, got {spot}")
    if sigma < 0.0:
        raise ValueError(f"sigma must be >= 0, got {sigma}")
    if realized_avg_price is not None and not realized_avg_price > 0.0:
        raise ValueError(f"realized_avg_price must be positive, got {realized_avg_price}")

    w = spec.twap_lookback_s
    tau = max(0.0, spec.t_close - now)
    x_spot = math.log(spot)

    if tau >= w:
        # Averaging window still entirely ahead; nothing is realised yet.
        mean = x_spot
    else:
        realized = spot if realized_avg_price is None else realized_avg_price
        weight_future = tau / w
        mean = (1.0 - weight_future) * math.log(realized) + weight_future * x_spot

    var = sigma**2 * effective_tau(tau, w) + spec.basis_sigma**2
    return mean, math.sqrt(var)


def prob_up(
    spec: WindowSpec,
    spot: float,
    now: float,
    sigma: float,
    realized_avg_price: float | None = None,
) -> float:
    """Probability the window resolves "Up".

    p = tie_mass + (1 - tie_mass) * Phi( (E[Y] - ln S_open) / sd[Y] )

    Degenerate cases:

    * **Exactly at the open** with time left: the numerator is zero and the
      answer is 0.5, plus half the tie mass -- a continuous distribution puts
      no mass on the boundary, so the "ties resolve Up" rule only nudges the
      price above a coin flip to the extent that exact ties are actually
      possible.
    * **Zero remaining variance** (tau <= 0, or sigma = 0 with no basis noise):
      the outcome is determined, and the tie rule decides the boundary, so
      settlement >= open gives 1.0 and anything else 0.0.
    """
    mean, sd = settlement_moments(spec, spot, now, sigma, realized_avg_price)
    strike = math.log(spec.open_price)

    if sd == 0.0:
        # Ties resolve Up, hence >= rather than >.
        return 1.0 if mean >= strike else 0.0

    p_continuous = _norm_cdf((mean - strike) / sd)
    return spec.tie_mass + (1.0 - spec.tie_mass) * p_continuous
