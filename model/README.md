# model

Fair value, volatility, and the calibration harness that decides whether any of
it is worth trading.

Pure functions over numbers. Nothing here opens a socket, reads the recorder
archive, or touches a wallet.

```bash
python3 -m pytest tests/test_model.py -q
```

## What is actually being priced

Polymarket "Up or Down" windows are **cash-or-nothing digitals on terminal
value**. A window pays Up iff the settlement value at close is `>=` the price
at open, and **ties resolve Up**. The path in between is irrelevant, so
barrier / first-passage / "probability of touching" models are the wrong
instrument entirely and will overprice systematically.

Since 2026-08-07 the settlement value is a **Chainlink TWAP**, not a snapshot:

| Series | Settlement source | Lookback `w` |
|---|---|---|
| 5-minute | Chainlink TWAP | 30s |
| 15-minute, 4-hour | Chainlink TWAP | 60s |
| **hourly** | **Binance BTC/USDT candle close vs open** | **0s** |

The hourly markets look identical on the site and settle on a different oracle
with no averaging. `WindowSpec.twap_lookback_s = 0.0` covers them, and it is
the one case where `basis_sigma` should genuinely be zero.

The target is `P(TWAP_w(T_close) >= S_open)`, not `P(S(T_close) >= S_open)`.

## The model

With `X(t) = ln S(t)` a driftless Brownian motion of volatility `sigma` per
sqrt(second), and `Y` the log settlement TWAP:

```
p_up = Phi( (E[Y] - ln S_open) / sd[Y] )
```

Both moments are closed form because `Y` is a linear functional of `X`.

**Away from the endgame** (`tau >= w`) the averaging window is still entirely
ahead, `E[Y] = ln S_t`, and

```
tau_eff = tau - w + w/3  =  tau - 2w/3
```

Averaging a Brownian path over `w` seconds contributes `w/3` of variance rather
than the `w` its endpoint would.

**In the endgame** (`0 < tau < w`) part of the settlement TWAP is *already
realised* and contributes no variance at all. Only `tau` seconds of diffusion
remain, and they enter the average with weight `tau/w`:

```
E[Y]    = (1 - tau/w) * ln(realized_avg) + (tau/w) * ln(S_t)
tau_eff = tau^3 / (3 w^2)
```

The two branches agree in **value and slope** at `tau = w` (both give `w/3`,
both slope 1), so the price path is smooth through the handover. This is the
part that matters: letting `tau_eff` run negative blows up, and clamping it to
zero snaps the price to 0/1 in the last seconds — which is exactly the region
where the edge is. `tests/test_model.py` pins the continuity by checking the
gap shrinks linearly with the probe width, which distinguishes a real jump from
a merely non-zero slope.

`tau <= 0` falls out of the same formula: `tau_eff = 0`, `E[Y] = realized_avg`,
and the tie rule decides the boundary (`>=` gives 1.0).

## Worked example

BTC at 64,936 with the window open at 64,900, 90s remaining in a 300s window,
`w = 30`, `sigma = 1.0e-4` per sqrt(second) (~56% annualised):

```
tau_eff = 90 - 2*30/3        = 70.0 s      (vs 90 s with no TWAP correction)
ln(S_t/S_open)               = 0.00055455
sd = sigma * sqrt(tau_eff)   = 0.00083666
z                            = 0.662809
p_up                         = 0.746274
p_up ignoring the TWAP       = 0.720572
```

The TWAP correction is worth 2.6 probability points here — about 2.6 cents on a
$1 contract, at 90 seconds out. It grows as expiry approaches.

Same window with 10s left and the average two-thirds elapsed:

```
realized_avg = 64,930  ->  p_up = 1.000000
realized_avg = 64,890  ->  p_up = 0.911387
```

Two-thirds of settlement is already fixed, so the realized average dominates —
and with spot above the open the second case still leans Up, because the
remaining third carries the full weight of the current price.

Adding `basis_sigma = 5e-4` (Binance signal against Chainlink settlement) pulls
the 90-second price from 0.746 back to 0.715.

## Basis risk

A Binance-derived `S_t` is **not** the Chainlink settlement variable. Measured
on settled windows, roughly 15% of near-the-money windows land on the opposite
side of the strike from what the Binance path implied. `basis_sigma` is a
log-price standard deviation added in quadrature, so it acts as a floor on how
confident the model can ever get — including after the window has closed, which
is correct: observing the Binance close does not tell you the Chainlink TWAP.

Its value must be **measured** from the recorder's parallel Chainlink and
Binance streams, not guessed. It defaults to 0.0.

## Volatility (`volatility.py`)

Everything returns **sigma per sqrt(second)**, so `sigma * sqrt(tau_seconds)`
is directly the log-price standard deviation over `tau` seconds. A units error
here raises nothing and looks like nothing; it just misprices everything.

| Function | Use |
|---|---|
| `realized_sigma` | Reference point. Biased **up** at 1s sampling by the bid-ask bounce. |
| `subsampled_realized_sigma` | The one to price with. Two-scale estimator: RV on `step` interleaved coarse grids, averaged, then noise-bias corrected and rescaled. |
| `ewma_sigma` | Responsive live estimate, ~`1/(1-lam)` seconds of memory. Best used as a *ratio* to the subsampled level, where the shared microstructure bias cancels. |
| `parkinson_sigma` | Independent cross-check from high-low ranges. Disagreement beyond ~30% points at the data (gaps, stale quotes), not the market. |

`subsampled_realized_sigma` **raises** rather than returning a NaN or a clamped
floor when the noise correction drives variance non-positive. That is a real
"this estimate does not exist"; silently substituting a plausible number is how
a fake sigma reaches the pricer.

**Not implemented: intraday seasonality.** BTC volatility has a strong, stable
time-of-day shape — the CME and equity opens, the 00:00 UTC funding boundary,
and US macro release times all lift it; 04:00–07:00 UTC is reliably quiet. Any
trailing estimator lags every one of those transitions, so these numbers are
biased low going into a busy hour and high coming out of one. The fix is a
multiplicative time-of-day profile fitted on history, which needs the backfill
archive first.

## Calibration (`calibration.py`)

The decision artifact. The question is not "is the model calibrated" but "is it
better than the number already on the screen", because the midpoint is free.

Feed it `SettledWindow`s — a `WindowSpec`, parallel `timestamps`/`prices`/
`market_mid` arrays, and the binary `outcome` — and it scores both forecasts at
fractions of elapsed time (20%, 50%, 80% by default):

```python
points  = score_windows(windows, fractions=(0.2, 0.5, 0.8))
verdict = compare(points, n_boot=2000, seed=0)
print(verdict.summary())
```

`market_mid` must be a **probability**, not a cent price. 0.62, not 62. This is
validated, because a scale error would make the benchmark look catastrophic and
the model look brilliant.

Two things that decide whether the numbers mean anything:

- **The bootstrap resamples windows, not evaluation points.** Three points
  inside one 5-minute window share a price path and an outcome. Resampling
  points independently would shrink the interval by ~sqrt(3) and manufacture
  significance out of nothing.
- **`Verdict.by_fraction` breaks the score out per evaluation point.** Any edge
  from the TWAP endgame lives in the last 20% of the window and is diluted to
  invisibility when pooled with early points where model and mid agree.

`beats_market` is **true only when the whole confidence interval on the Brier
difference sits strictly above zero.** An interval straddling zero is reported
as "does not beat" — not as a small positive edge. That is the honest default,
and it is the difference between the 2.1x-on-paper result this project is
benchmarked against and a strategy that survives contact with fees.

The default `sigma` estimator runs off each window's own history up to the
evaluation point only, so scoring cannot leak the outcome it is scoring.

## Layout

| File | Contents |
|---|---|
| `volatility.py` | sigma per sqrt(second), four estimators. No internal dependencies. |
| `fair_value.py` | `WindowSpec`, `effective_tau`, `settlement_moments`, `prob_up`. |
| `calibration.py` | `SettledWindow`, `score_windows`, `compare`, Brier / log loss / reliability / skill. |

`calibration.py` imports nothing from `backfill/`; its input is a plain
dataclass so the backfill modules can construct it once they exist.
