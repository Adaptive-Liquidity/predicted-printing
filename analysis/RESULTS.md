# Phase 1 calibration gate — results

Generated 2026-08-08 03:44 UTC by `python3 -m analysis.run_calibration`.

**Question.** On real settled windows, does `model/fair_value.py` produce a better
probability of "Up" than the number already printed in the Polymarket order book?
If not, Lane B (taker) has no basis and Lane A (maker) has to earn its money from
spread, rebates and the liquidity-rewards programme rather than from out-forecasting
the book.

## Verdict

- **`btc-up-or-down-15m`: the model does NOT beat the market midpoint out of sample.** Held-out Brier 0.15729 vs 0.16169 — the point estimate favours the model by +0.00440 (+2.72% relative), but the 95% CI [-0.00081, +0.00953] includes zero, so the edge is **not established**, over 428 held-out windows (1284 points).
  - The best of 10 in-sample variants (`V03`, subsampled sigma over 3600s) also does not beat the book out of sample: +0.00337, CI [-0.00160, +0.00839]. **This is the uncontrolled comparison** — the fairness control was run only on the pre-registered primary, and every variant reads the same over-fresh spot, so the same artefact inflates all of them by roughly the same amount.
- **`btc-up-or-down-5m`: the raw comparison says the model beats the book — and that is an artefact.** Held-out Brier 0.16803 vs 0.18360, a difference of +0.01558 (+8.49%) with 95% CI [+0.01030, +0.02047] — an interval clear of zero, which taken at face value would clear this gate. It does not survive contact with the fairness control: give the model the same 1-minute-stale view of spot that the book's published quote has, and the difference reverses to -0.00495, CI [-0.00896, -0.00123], entirely below zero. On equal information the book is the better forecaster, significantly so. **The model does not beat the market on `btc-up-or-down-5m`.**
  - The best of 10 in-sample variants (`V03`, subsampled sigma over 3600s) also beats the book out of sample: +0.01722, CI [+0.01240, +0.02175]. **This is the uncontrolled comparison** — the fairness control was run only on the pre-registered primary, and every variant reads the same over-fresh spot, so the same artefact inflates all of them by roughly the same amount.

**Read this part before anything else.** On `btc-up-or-down-5m` the raw model-versus-midpoint comparison clears the gate with a confidence interval comfortably clear of zero. Reported on its own it would be a strong positive result and would authorise a taker lane. It is not real. The benchmark is read from `/prices-history`, which publishes about once a minute, so the model was being scored with up to 60 seconds more information than the forecaster it was beating — and on a 5-minute window 60 seconds is a fifth of the horizon, which is why the artefact is largest exactly where the raw result looks best. Equalise the information vintage and the sign flips. **This is the failure mode the gate exists to catch, and it was caught by a control, not by the headline number.** Any future comparison against a `/prices-history` benchmark carries the same defect and must run the same control.

**On the positive point estimate.** The raw held-out difference leans the model's way without reaching significance. Before reading anything into that, the obvious artefact was tested directly rather than argued about — on `btc-up-or-down-15m`, handicapping the model to the book's own 1-minute vintage **flips the sign** — the held-out difference goes from +0.00440 to -0.00429 with a 95% CI of [-0.00801, -0.00072], entirely below zero. Given the same information vintage the book is **significantly better** than the model. The whole apparent margin was freshness, and underneath it the model is the weaker forecaster. The headline number should therefore be read as the *upper* bound of what this model can do, obtained by giving it a 59-second information advantage over the forecaster it is being compared against.

**Gate outcome: Lane B (taker) is not authorised.** The model does not out-forecast the number already printed in the book, so there is no directional edge to trade into, and taker fees would be paid out of nothing. This is the outcome the gate was built to catch, and it matches the OpenMarket null result (arXiv 2607.26245) on these same markets. **Lane A (maker) survives, with one correction.** Quoting two-sided earns spread, fee rebates and a liquidity-rewards share without needing to out-forecast anything. But the fairness control above rules out the tempting next step: on equal-vintage information the model is a *worse* forecaster than the midpoint, so it must not be used as the centre of the quote. Anchor the centre on the book's own midpoint and use the model only for what it is actually good for — setting quote width from sigma, shaping inventory skew, and flagging when to stop quoting. Any design that quotes around `fair_value` instead of around the mid is, on this evidence, systematically leaning the wrong way.

## Data

### `btc-up-or-down-15m`

- Stored settled windows: **1440**
- Usable after bridging to Binance 1s spot: **1428** (4284 scored points at fractions [0.2, 0.5, 0.8])
- Span: 2026-07-24 02:30 → 2026-08-08 00:00 UTC
- Realised Up rate: 0.4874
- TWAP regime split: 96 windows with a Chainlink TWAP lookback (w = [60.0]), 1332 pre-2026-08-07 windows settling on a point snapshot (w = 0)
- In-sample: 1000 windows (2026-07-24 02:30 → 2026-08-03 13:00); held out: 428 windows (2026-08-03 13:00 → 2026-08-08 00:00)
- Skipped, by reason: `not downloaded` 10, `no midpoint history` 1, `first quote` 1

### `btc-up-or-down-5m`

- Stored settled windows: **4320**
- Usable after bridging to Binance 1s spot: **4276** (12828 scored points at fractions [0.2, 0.5, 0.8])
- Span: 2026-07-24 02:35 → 2026-08-08 00:00 UTC
- Realised Up rate: 0.4906
- TWAP regime split: 288 windows with a Chainlink TWAP lookback (w = [30.0]), 3988 pre-2026-08-07 windows settling on a point snapshot (w = 0)
- In-sample: 2993 windows (2026-07-24 02:35 → 2026-08-03 13:00); held out: 1283 windows (2026-08-03 13:00 → 2026-08-08 00:00)
- Skipped, by reason: `not downloaded` 32, `no midpoint history` 7, `first quote` 5

## Up-token verification

The midpoint series is the price of one ERC1155 token id. Taking the Down token
instead would invert the benchmark and manufacture a spectacular fake result, so
the mapping is resolved once by position and then re-derived three independent ways.

**`btc-up-or-down-15m`** — mapping taken as `token_ids[outcomes.index("Up")]`, then checked:

1. **Trade tape.** 1346798/1346798 fills whose `asset` is one of the two tokens carry the `outcome` label that mapping predicts (100.00% agreement). `outcome` and `asset` are independent fields from a different service (data-api) than the one the mapping came from (Gamma).
2. **Complement identity.** Up and Down redeem to $1 together, so their quotes must sum to 1. Over 19472 matched timestamps the mean |sum − 1| is 0.001665 (p99 0.0300, max 0.3600) — confirming the series is a midpoint rather than a last-trade print. The tail comes from the two tokens' 1-minute samples being published a few seconds apart, so during a fast move they price different instants.
3. **Terminal convergence.** Over 1439 windows the chosen token's last quote averages **0.9821** when the window resolved Up and **0.0167** when it resolved Down. An inverted mapping would show these two numbers swapped, so this is the check that actually ties the price series to the realised outcome.

**`btc-up-or-down-5m`** — mapping taken as `token_ids[outcomes.index("Up")]`, then checked:

1. **Trade tape.** 8423828/8423828 fills whose `asset` is one of the two tokens carry the `outcome` label that mapping predicts (100.00% agreement). `outcome` and `asset` are independent fields from a different service (data-api) than the one the mapping came from (Gamma).
2. **Complement identity.** Up and Down redeem to $1 together, so their quotes must sum to 1. Over 29072 matched timestamps the mean |sum − 1| is 0.002535 (p99 0.0500, max 0.6950) — confirming the series is a midpoint rather than a last-trade print. The tail comes from the two tokens' 1-minute samples being published a few seconds apart, so during a fast move they price different instants.
3. **Terminal convergence.** Over 4313 windows the chosen token's last quote averages **0.9861** when the window resolved Up and **0.0177** when it resolved Down. An inverted mapping would show these two numbers swapped, so this is the check that actually ties the price series to the realised outcome.

## Method

- **Open reference.** Binance BTCUSDT 1s close of the bar `[T_open−1, T_open)`, i.e. the
  last spot print observable at the instant the window opens — not the first price in the
  window's own slice. The venue's true strike is a Chainlink value that is not
  retrievable historically; the residual basis is measured below.
- **TWAP lookback.** Read per window from `cryptoMarketConfig.twapLookbackSeconds`.
  Absent (every window before 2026-08-07) or null ⇒ `w = 0`, the point-settlement branch.
- **Spot path.** Binance 1s klines, close of each bar timestamped at `open_time + 1s`,
  which is when that close is observable. Windows with under 95% second coverage are
  skipped rather than interpolated.
- **Market midpoint.** `/prices-history` at 1-minute fidelity for the Up token, held
  forward onto the 1s grid. Every scored point sits at or after a real quote.
- **Sigma.** Estimated at each evaluation instant from a trailing window of 1s log
  returns ending at that instant, using only bars whose close is already observable.
  No window's own future, and no other window, enters its sigma.
- **Bootstrap.** 2000 resamples clustered by window (three points inside one window
  share a path and an outcome, so resampling points would shrink the interval by ~√3).
- **Split.** Chronological. The in-sample half is the earlier windows; the held-out half
  is the later ones. The variant grid was searched on the in-sample half only.

## Model variants tried

**10 variants**, fixed as a grid before any held-out data was scored.
`V01` is the pre-registered primary and has no fitted parameters. The rest exist to
bound how much a search over plausible modelling choices could buy; all of them were
scored **in-sample only**, and exactly one further configuration — the in-sample
winner — was then evaluated out-of-sample. That is 1 selection over 10 candidates, so
the in-sample winner's margin should be read as an upper bound inflated by selection.

Two caveats on that count, both against our own interest:

- `V04` and `V05` return numerically identical scores. That is a property of the
  estimator, not a bug: `ewma_sigma` with `lam = 0.97` has an effective memory of
  ~33 returns, so once the lookback exceeds a few hundred seconds the seed term has
  decayed to nothing and both lookbacks recurse over the same recent returns. The
  effective grid is therefore 9 distinct configurations, not 10. The grid was left
  as pre-registered rather than edited after the fact.
- The pipeline was smoke-tested on a 250-window subset of a still-running backfill
  before the full run, and that test printed one held-out number. The grid was not
  changed in response to it, and the final split point and sample differ, but it is
  disclosed here rather than described as a clean single look at the held-out data.
- The fairness control below is a **third** evaluation on the held-out half. It is not
  a candidate model and was not selected between — it re-scores the primary variant
  under a different information assumption — but it is another look at the same data
  and is counted here rather than presented as free. It was specified and run after
  the held-out numbers were seen, prompted by the size of the raw gap; had it favoured
  the model it would have been much weaker evidence than it is now that it does not.

### `btc-up-or-down-15m` — in-sample, 1000 windows

| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |
|---|---|---:|---:|---:|---|---:|---|
| V01 | subsampled sigma over 900s | 0.15525 | 0.16248 | +0.00723 | [+0.00332, +0.01091] | +0.0445 | **yes** |
| V02 | subsampled sigma over 300s | 0.15647 | 0.16248 | +0.00601 | [+0.00175, +0.01009] | +0.0370 | **yes** |
| V03 | subsampled sigma over 3600s | 0.15470 | 0.16248 | +0.00777 | [+0.00423, +0.01133] | +0.0479 | **yes** |
| V04 | ewma sigma over 900s | 0.16547 | 0.16248 | -0.00299 | [-0.00897, +0.00280] | -0.0184 | no |
| V05 | ewma sigma over 300s | 0.16547 | 0.16248 | -0.00299 | [-0.00897, +0.00280] | -0.0184 | no |
| V06 | subsampled sigma over 900s, x0.8 | 0.15666 | 0.16248 | +0.00581 | [+0.00131, +0.01013] | +0.0358 | **yes** |
| V07 | subsampled sigma over 900s, x1.25 | 0.15620 | 0.16248 | +0.00628 | [+0.00268, +0.00980] | +0.0386 | **yes** |
| V08 | subsampled sigma over 900s, basis_sigma 2e-05 | 0.15521 | 0.16248 | +0.00727 | [+0.00336, +0.01091] | +0.0448 | **yes** |
| V09 | subsampled sigma over 900s, basis_sigma 0.0001 | 0.15475 | 0.16248 | +0.00773 | [+0.00393, +0.01127] | +0.0476 | **yes** |
| V10 | subsampled sigma over 900s, basis_sigma 0.0003 | 0.15507 | 0.16248 | +0.00741 | [+0.00406, +0.01074] | +0.0456 | **yes** |

In-sample winner by pooled Brier: **V03** (subsampled sigma over 3600s).

### `btc-up-or-down-15m` — held out, 428 windows

| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |
|---|---|---:|---:|---:|---|---:|---|
| V01 (pre-registered primary) | subsampled sigma over 900s | 0.15729 | 0.16169 | +0.00440 | [-0.00081, +0.00953] | +0.0272 | no |
| V03 (in-sample winner) | subsampled sigma over 3600s | 0.15832 | 0.16169 | +0.00337 | [-0.00160, +0.00839] | +0.0208 | no |

Per evaluation fraction, held out (primary variant):

| fraction of window elapsed | Brier model | Brier market | diff |
|---|---:|---:|---:|
| 0.2 | 0.21094 | 0.22078 | +0.00984 |
| 0.5 | 0.16349 | 0.16084 | -0.00265 |
| 0.8 | 0.09745 | 0.10345 | +0.00600 |

Log loss, held out (primary): model 0.47710 nats vs market 0.48477 nats.

### `btc-up-or-down-15m` — fairness control: model handicapped to the book's own vintage

`/prices-history` publishes a midpoint about once a minute, so at an evaluation
instant the book's number can be 60s old while the model reads a 1-second-old spot.
On a 15-minute window that is up to 7% of the whole horizon, and a stale forecast of a
diffusing price is simply a worse forecast — so a model that is merely *fresher*
than the book beats it on Brier without knowing anything more. This control feeds
the model the spot as of the last instant the venue actually published a quote, so
both forecasters see the same vintage. Held-out half only.

| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |
|---|---:|---:|---:|---|---|
| 1s-fresh spot (headline) | 0.15729 | 0.16169 | +0.00440 | [-0.00081, +0.00953] | no |
| staled to the book's vintage | 0.16598 | 0.16169 | -0.00429 | [-0.00801, -0.00072] | no |

Staling the model does not merely erase its margin, it **reverses** it: +0.00440 → -0.00429, with a 95% CI of [-0.00801, -0.00072] that lies entirely below zero. On equal-vintage information the book is a significantly better forecaster than the model.

This is the single most important number in this report. The headline row is not
a measurement of forecasting skill — it is mostly a measurement of the 1-minute
publication interval of the endpoint the benchmark was read from.

### `btc-up-or-down-15m` — by settlement regime (primary variant, full sample)

Chainlink TWAP settlement began 2026-08-07; everything before it settled on a
point snapshot. The endgame blend in `model/fair_value.py` — the part of the
model most likely to hold an edge — only does anything when `w > 0`, so the two
regimes are scored apart. **These are subsamples of the full period, not a
second held-out test:** they re-use in-sample windows and are diagnosis only.

| regime | windows | Brier model | Brier market | diff (mkt−model) | 95% CI | skill |
|---|---:|---:|---:|---:|---|---:|
| TWAP settlement (w > 0) | 96 | 0.14902 | 0.15166 | +0.00264 | [-0.00991, +0.01525] | +0.0174 |
| point settlement (w = 0) | 1332 | 0.15635 | 0.16300 | +0.00665 | [+0.00364, +0.00965] | +0.0408 |

### `btc-up-or-down-5m` — in-sample, 2993 windows

| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |
|---|---|---:|---:|---:|---|---:|---|
| V01 | subsampled sigma over 900s | 0.17656 | 0.19138 | +0.01482 | [+0.01110, +0.01875] | +0.0774 | **yes** |
| V02 | subsampled sigma over 300s | 0.17833 | 0.19138 | +0.01305 | [+0.00880, +0.01734] | +0.0682 | **yes** |
| V03 | subsampled sigma over 3600s | 0.17502 | 0.19138 | +0.01636 | [+0.01276, +0.01993] | +0.0855 | **yes** |
| V04 | ewma sigma over 900s | 0.18710 | 0.19138 | +0.00427 | [-0.00082, +0.00956] | +0.0223 | no |
| V05 | ewma sigma over 300s | 0.18711 | 0.19138 | +0.00427 | [-0.00082, +0.00956] | +0.0223 | no |
| V06 | subsampled sigma over 900s, x0.8 | 0.17960 | 0.19138 | +0.01177 | [+0.00751, +0.01623] | +0.0615 | **yes** |
| V07 | subsampled sigma over 900s, x1.25 | 0.17553 | 0.19138 | +0.01585 | [+0.01245, +0.01932] | +0.0828 | **yes** |
| V08 | subsampled sigma over 900s, basis_sigma 2e-05 | 0.17648 | 0.19138 | +0.01490 | [+0.01118, +0.01882] | +0.0778 | **yes** |
| V09 | subsampled sigma over 900s, basis_sigma 0.0001 | 0.17548 | 0.19138 | +0.01590 | [+0.01238, +0.01964] | +0.0831 | **yes** |
| V10 | subsampled sigma over 900s, basis_sigma 0.0003 | 0.17530 | 0.19138 | +0.01607 | [+0.01309, +0.01910] | +0.0840 | **yes** |

In-sample winner by pooled Brier: **V03** (subsampled sigma over 3600s).

### `btc-up-or-down-5m` — held out, 1283 windows

| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |
|---|---|---:|---:|---:|---|---:|---|
| V01 (pre-registered primary) | subsampled sigma over 900s | 0.16803 | 0.18360 | +0.01558 | [+0.01030, +0.02047] | +0.0849 | **yes** |
| V03 (in-sample winner) | subsampled sigma over 3600s | 0.16638 | 0.18360 | +0.01722 | [+0.01240, +0.02175] | +0.0938 | **yes** |

Per evaluation fraction, held out (primary variant):

| fraction of window elapsed | Brier model | Brier market | diff |
|---|---:|---:|---:|
| 0.2 | 0.22146 | 0.24543 | +0.02397 |
| 0.5 | 0.16964 | 0.17652 | +0.00688 |
| 0.8 | 0.11298 | 0.12887 | +0.01589 |

Log loss, held out (primary): model 0.51573 nats vs market 0.53877 nats.

### `btc-up-or-down-5m` — fairness control: model handicapped to the book's own vintage

`/prices-history` publishes a midpoint about once a minute, so at an evaluation
instant the book's number can be 60s old while the model reads a 1-second-old spot.
On a 5-minute window that is up to 20% of the whole horizon, and a stale forecast of a
diffusing price is simply a worse forecast — so a model that is merely *fresher*
than the book beats it on Brier without knowing anything more. This control feeds
the model the spot as of the last instant the venue actually published a quote, so
both forecasters see the same vintage. Held-out half only.

| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |
|---|---:|---:|---:|---|---|
| 1s-fresh spot (headline) | 0.16803 | 0.18360 | +0.01558 | [+0.01030, +0.02047] | **yes** |
| staled to the book's vintage | 0.18856 | 0.18360 | -0.00495 | [-0.00896, -0.00123] | no |

Staling the model does not merely erase its margin, it **reverses** it: +0.01558 → -0.00495, with a 95% CI of [-0.00896, -0.00123] that lies entirely below zero. On equal-vintage information the book is a significantly better forecaster than the model.

This is the single most important number in this report. The headline row is not
a measurement of forecasting skill — it is mostly a measurement of the 1-minute
publication interval of the endpoint the benchmark was read from.

### `btc-up-or-down-5m` — by settlement regime (primary variant, full sample)

Chainlink TWAP settlement began 2026-08-07; everything before it settled on a
point snapshot. The endgame blend in `model/fair_value.py` — the part of the
model most likely to hold an edge — only does anything when `w > 0`, so the two
regimes are scored apart. **These are subsamples of the full period, not a
second held-out test:** they re-use in-sample windows and are diagnosis only.

| regime | windows | Brier model | Brier market | diff (mkt−model) | 95% CI | skill |
|---|---:|---:|---:|---:|---|---:|
| TWAP settlement (w > 0) | 288 | 0.17309 | 0.18180 | +0.00872 | [-0.00363, +0.02019] | +0.0479 |
| point settlement (w = 0) | 3988 | 0.17406 | 0.18957 | +0.01550 | [+0.01233, +0.01885] | +0.0818 |

## Market diagnostics

These stand regardless of the verdict: they describe the book itself.

### `btc-up-or-down-15m` — the book's own scores (all 4284 points, full sample)

- Market Brier **0.16224**, log loss **0.48506** nats.
  A constant forecast at the base rate would score 0.24984; the
  book's skill over that reference is +0.3506.
- Model Brier 0.15586, log loss 0.47352 nats (primary variant, full sample).

**Wrong side of 50c** — how often the quote points at the outcome that did not happen:

| fraction elapsed | n | market wrong-side | market Brier | model wrong-side | model Brier |
|---|---:|---:|---:|---:|---:|
| 0.2 | 1428 | 0.3683 | 0.22517 | 0.3298 | 0.21560 |
| 0.5 | 1428 | 0.2227 | 0.15759 | 0.2199 | 0.15808 |
| 0.8 | 1428 | 0.1471 | 0.10397 | 0.1303 | 0.09390 |
| **pooled** | 4284 | **0.2460** | 0.16224 | 0.2267 | 0.15586 |

(0.0002 of market points quote exactly 0.50 and are counted as neither side.)

**Bias by quoted level** — realised frequency minus quoted probability. Positive means
the book quoted too cheap for Up at that level. The SE is the binomial one under the
quoted probability and ignores the fact that three points share a window, so treat
the per-bucket flags as a screen and the clustered tail tests below as the answer.

| quoted band | n | mean quote | realised | bias | ±1.96 SE | biased? |
|---|---:|---:|---:|---:|---:|---|
| 0.00–0.02 | 154 | 0.0095 | 0.0000 | -0.0095 | ±0.0153 | no |
| 0.02–0.05 | 130 | 0.0344 | 0.0154 | -0.0190 | ±0.0313 | no |
| 0.05–0.10 | 212 | 0.0749 | 0.0660 | -0.0089 | ±0.0354 | no |
| 0.10–0.25 | 524 | 0.1771 | 0.1469 | -0.0301 | ±0.0327 | no |
| 0.25–0.40 | 705 | 0.3268 | 0.3475 | +0.0207 | ±0.0346 | no |
| 0.40–0.60 | 997 | 0.5003 | 0.4694 | -0.0309 | ±0.0310 | no |
| 0.60–0.75 | 579 | 0.6680 | 0.6908 | +0.0229 | ±0.0384 | no |
| 0.75–0.90 | 492 | 0.8220 | 0.8374 | +0.0154 | ±0.0338 | no |
| 0.90–0.95 | 185 | 0.9270 | 0.9351 | +0.0081 | ±0.0375 | no |
| 0.95–0.98 | 152 | 0.9650 | 0.9605 | -0.0044 | ±0.0292 | no |
| 0.98–1.00 | 154 | 0.9904 | 0.9805 | -0.0099 | ±0.0154 | no |

**Tail bias, clustered by window** — the favourite-longshot question asked once per
price region rather than eleven times per bucket, with a 2000-resample bootstrap that
resamples whole windows. Negative bias means the book quoted Up **too expensive** in
that region.

| forecaster | region | points | windows | mean quote | realised | bias | 95% CI | biased? |
|---|---|---:|---:|---:|---:|---:|---|---|
| market | deep longshots (<10c) | 496 | 392 | 0.0440 | 0.0323 | -0.0117 | [-0.0264, +0.0044] | no |
| market | longshots (<25c) | 1020 | 621 | 0.1123 | 0.0912 | -0.0212 | [-0.0408, -0.0001] | **yes** |
| market | favourites (>75c) | 983 | 593 | 0.8903 | 0.8973 | +0.0070 | [-0.0168, +0.0290] | no |
| market | strong favourites (>90c) | 491 | 353 | 0.9586 | 0.9572 | -0.0014 | [-0.0242, +0.0177] | no |
| model | deep longshots (<10c) | 643 | 461 | 0.0325 | 0.0591 | +0.0266 | [+0.0073, +0.0476] | **yes** |
| model | longshots (<25c) | 1189 | 692 | 0.0993 | 0.1262 | +0.0268 | [+0.0042, +0.0515] | **yes** |
| model | favourites (>75c) | 1078 | 627 | 0.9064 | 0.9017 | -0.0047 | [-0.0277, +0.0154] | no |
| model | strong favourites (>90c) | 608 | 432 | 0.9690 | 0.9589 | -0.0101 | [-0.0275, +0.0055] | no |

**Does the bias concentrate at a particular time to expiry?** The same regions, market midpoint only, split by how much of the window had elapsed:

| fraction elapsed | region | points | mean quote | realised | bias | 95% CI | biased? |
|---|---|---:|---:|---:|---:|---|---|
| 0.2 | longshots (<25c) | 89 | 0.2001 | 0.2022 | +0.0021 | [-0.0770, +0.0884] | no |
| 0.2 | favourites (>75c) | 111 | 0.8060 | 0.8018 | -0.0042 | [-0.0819, +0.0650] | no |
| 0.5 | deep longshots (<10c) | 120 | 0.0581 | 0.0583 | +0.0003 | [-0.0368, +0.0476] | no |
| 0.5 | longshots (<25c) | 372 | 0.1382 | 0.1022 | -0.0360 | [-0.0654, -0.0036] | **yes** |
| 0.5 | favourites (>75c) | 353 | 0.8771 | 0.8810 | +0.0039 | [-0.0315, +0.0368] | no |
| 0.5 | strong favourites (>90c) | 147 | 0.9436 | 0.9252 | -0.0184 | [-0.0663, +0.0211] | no |
| 0.8 | deep longshots (<10c) | 373 | 0.0391 | 0.0241 | -0.0150 | [-0.0288, +0.0018] | no |
| 0.8 | longshots (<25c) | 559 | 0.0812 | 0.0662 | -0.0150 | [-0.0342, +0.0057] | no |
| 0.8 | favourites (>75c) | 519 | 0.9172 | 0.9287 | +0.0115 | [-0.0113, +0.0309] | no |
| 0.8 | strong favourites (>90c) | 335 | 0.9664 | 0.9701 | +0.0037 | [-0.0156, +0.0212] | no |

What those two tables say:

- **The book quotes longshots (<25c) too expensive** by 2.12 cents (0.1123 quoted vs 0.0912 realised, CI [-0.0408, -0.0001], 1020 points in 621 windows). That is the classical favourite-longshot pattern and it is the direction that favours *selling* cheap Up rather than buying it — but see the fee note below before reading it as a trade.
- **The model's tails are too thin.** It quotes deep longshots (<10c) at 0.0325 where 0.0591 actually happen (bias +0.0266, CI [+0.0073, +0.0476]) — it is more confident than the book that a longshot will not come in, and it is wrong about that. This is the no-jumps, constant-sigma assumption in `model/fair_value.py` showing up exactly where its docstring says it will, and it is a reason to distrust the model's extreme quotes specifically.
- **Bias concentrates in time**: the significant market cells are longshots (<25c) at 50% elapsed.

**Reliability curve, market midpoint (20 bins, full sample):**

| bin | n | mean quote | realised |
|---|---:|---:|---:|
| 0.00–0.05 | 284 | 0.0209 | 0.0070 |
| 0.05–0.10 | 212 | 0.0749 | 0.0660 |
| 0.10–0.15 | 165 | 0.1255 | 0.1273 |
| 0.15–0.20 | 176 | 0.1757 | 0.1136 |
| 0.20–0.25 | 183 | 0.2249 | 0.1967 |
| 0.25–0.30 | 220 | 0.2754 | 0.3136 |
| 0.30–0.35 | 242 | 0.3238 | 0.3843 |
| 0.35–0.40 | 243 | 0.3763 | 0.3416 |
| 0.40–0.45 | 248 | 0.4246 | 0.3508 |
| 0.45–0.50 | 241 | 0.4766 | 0.4606 |
| 0.50–0.55 | 268 | 0.5262 | 0.4664 |
| 0.55–0.60 | 241 | 0.5735 | 0.6058 |
| 0.60–0.65 | 241 | 0.6265 | 0.6515 |
| 0.65–0.70 | 175 | 0.6735 | 0.7429 |
| 0.70–0.75 | 162 | 0.7241 | 0.6914 |
| 0.75–0.80 | 184 | 0.7755 | 0.7880 |
| 0.80–0.85 | 154 | 0.8247 | 0.8247 |
| 0.85–0.90 | 154 | 0.8749 | 0.9091 |
| 0.90–0.95 | 188 | 0.9274 | 0.9309 |
| 0.95–1.00 | 303 | 0.9781 | 0.9736 |

**Reliability curve, model (primary variant, 20 bins, full sample):**

| bin | n | mean quote | realised |
|---|---:|---:|---:|
| 0.00–0.05 | 449 | 0.0144 | 0.0356 |
| 0.05–0.10 | 194 | 0.0745 | 0.1134 |
| 0.10–0.15 | 170 | 0.1245 | 0.1294 |
| 0.15–0.20 | 171 | 0.1752 | 0.2105 |
| 0.20–0.25 | 205 | 0.2247 | 0.2634 |
| 0.25–0.30 | 208 | 0.2764 | 0.2548 |
| 0.30–0.35 | 212 | 0.3239 | 0.3066 |
| 0.35–0.40 | 215 | 0.3768 | 0.3581 |
| 0.40–0.45 | 212 | 0.4266 | 0.3679 |
| 0.45–0.50 | 203 | 0.4758 | 0.4286 |
| 0.50–0.55 | 229 | 0.5237 | 0.5284 |
| 0.55–0.60 | 184 | 0.5753 | 0.5652 |
| 0.60–0.65 | 203 | 0.6276 | 0.6404 |
| 0.65–0.70 | 189 | 0.6742 | 0.6878 |
| 0.70–0.75 | 162 | 0.7222 | 0.7469 |
| 0.75–0.80 | 176 | 0.7754 | 0.8011 |
| 0.80–0.85 | 132 | 0.8291 | 0.8333 |
| 0.85–0.90 | 162 | 0.8766 | 0.8519 |
| 0.90–0.95 | 172 | 0.9265 | 0.9302 |
| 0.95–1.00 | 436 | 0.9858 | 0.9702 |

**Basis risk (Binance signal feed vs the Chainlink settlement feed).** Applying the
venue's own settlement rule to the Binance path instead of Chainlink reproduces the
realised outcome on **0.9748** of windows (36 of 1428 disagree). Those disagreements are
the irreducible floor on how confident any Binance-fed model may become, and they
concentrate in windows that settle close to the open.

| \|settlement proxy − open\| / open | n | Binance-implied outcome agrees |
|---|---:|---:|
| 0.00e+00 – 1.00e-05 | 10 | 0.5000 |
| 1.00e-05 – 5.00e-05 | 48 | 0.6250 |
| 5.00e-05 – 2.00e-04 | 191 | 0.9319 |
| 2.00e-04 – 1.00e-03 | 677 | 1.0000 |
| 1.00e-03 – ∞ | 502 | 1.0000 |

### `btc-up-or-down-5m` — the book's own scores (all 12828 points, full sample)

- Market Brier **0.18905**, log loss **0.55158** nats.
  A constant forecast at the base rate would score 0.24991; the
  book's skill over that reference is +0.2436.
- Model Brier 0.17400, log loss 0.53447 nats (primary variant, full sample).

**Wrong side of 50c** — how often the quote points at the outcome that did not happen:

| fraction elapsed | n | market wrong-side | market Brier | model wrong-side | model Brier |
|---|---:|---:|---:|---:|---:|
| 0.2 | 4276 | 0.4675 | 0.24555 | 0.3433 | 0.22367 |
| 0.5 | 4276 | 0.2776 | 0.18246 | 0.2474 | 0.17445 |
| 0.8 | 4276 | 0.1997 | 0.13913 | 0.1644 | 0.12387 |
| **pooled** | 12828 | **0.3149** | 0.18905 | 0.2517 | 0.17400 |

(0.0003 of market points quote exactly 0.50 and are counted as neither side.)

**Bias by quoted level** — realised frequency minus quoted probability. Positive means
the book quoted too cheap for Up at that level. The SE is the binomial one under the
quoted probability and ignores the fact that three points share a window, so treat
the per-bucket flags as a screen and the clustered tail tests below as the answer.

| quoted band | n | mean quote | realised | bias | ±1.96 SE | biased? |
|---|---:|---:|---:|---:|---:|---|
| 0.00–0.02 | 106 | 0.0104 | 0.0000 | -0.0104 | ±0.0193 | no |
| 0.02–0.05 | 254 | 0.0355 | 0.0315 | -0.0040 | ±0.0228 | no |
| 0.05–0.10 | 476 | 0.0750 | 0.0525 | -0.0224 | ±0.0237 | no |
| 0.10–0.25 | 1378 | 0.1739 | 0.1691 | -0.0049 | ±0.0200 | no |
| 0.25–0.40 | 1493 | 0.3276 | 0.2867 | -0.0410 | ±0.0238 | **yes** |
| 0.40–0.60 | 5560 | 0.4990 | 0.4950 | -0.0040 | ±0.0131 | no |
| 0.60–0.75 | 1400 | 0.6738 | 0.6743 | +0.0005 | ±0.0246 | no |
| 0.75–0.90 | 1256 | 0.8242 | 0.8288 | +0.0046 | ±0.0211 | no |
| 0.90–0.95 | 472 | 0.9259 | 0.9301 | +0.0042 | ±0.0236 | no |
| 0.95–0.98 | 265 | 0.9642 | 0.9698 | +0.0057 | ±0.0224 | no |
| 0.98–1.00 | 168 | 0.9899 | 0.9940 | +0.0042 | ±0.0152 | no |

**Tail bias, clustered by window** — the favourite-longshot question asked once per
price region rather than eleven times per bucket, with a 2000-resample bootstrap that
resamples whole windows. Negative bias means the book quoted Up **too expensive** in
that region.

| forecaster | region | points | windows | mean quote | realised | bias | 95% CI | biased? |
|---|---|---:|---:|---:|---:|---:|---|---|
| market | deep longshots (<10c) | 836 | 657 | 0.0548 | 0.0395 | -0.0153 | [-0.0285, -0.0002] | **yes** |
| market | longshots (<25c) | 2214 | 1476 | 0.1290 | 0.1201 | -0.0088 | [-0.0243, +0.0069] | no |
| market | favourites (>75c) | 2161 | 1415 | 0.8765 | 0.8811 | +0.0046 | [-0.0122, +0.0208] | no |
| market | strong favourites (>90c) | 905 | 679 | 0.9490 | 0.9536 | +0.0046 | [-0.0107, +0.0193] | no |
| model | deep longshots (<10c) | 1874 | 1319 | 0.0305 | 0.0854 | +0.0549 | [+0.0403, +0.0698] | **yes** |
| model | longshots (<25c) | 3345 | 1913 | 0.0949 | 0.1414 | +0.0465 | [+0.0310, +0.0622] | **yes** |
| model | favourites (>75c) | 3024 | 1740 | 0.9106 | 0.8700 | -0.0406 | [-0.0553, -0.0263] | **yes** |
| model | strong favourites (>90c) | 1776 | 1193 | 0.9709 | 0.9296 | -0.0413 | [-0.0561, -0.0274] | **yes** |

**Does the bias concentrate at a particular time to expiry?** The same regions, market midpoint only, split by how much of the window had elapsed:

| fraction elapsed | region | points | mean quote | realised | bias | 95% CI | biased? |
|---|---|---:|---:|---:|---:|---|---|
| 0.5 | deep longshots (<10c) | 218 | 0.0666 | 0.0642 | -0.0024 | [-0.0340, +0.0322] | no |
| 0.5 | longshots (<25c) | 898 | 0.1514 | 0.1370 | -0.0144 | [-0.0351, +0.0086] | no |
| 0.5 | favourites (>75c) | 899 | 0.8562 | 0.8554 | -0.0008 | [-0.0234, +0.0216] | no |
| 0.5 | strong favourites (>90c) | 261 | 0.9379 | 0.9425 | +0.0047 | [-0.0246, +0.0310] | no |
| 0.8 | deep longshots (<10c) | 618 | 0.0506 | 0.0307 | -0.0199 | [-0.0327, -0.0061] | **yes** |
| 0.8 | longshots (<25c) | 1313 | 0.1134 | 0.1081 | -0.0053 | [-0.0217, +0.0113] | no |
| 0.8 | favourites (>75c) | 1251 | 0.8918 | 0.9025 | +0.0106 | [-0.0047, +0.0259] | no |
| 0.8 | strong favourites (>90c) | 644 | 0.9535 | 0.9581 | +0.0046 | [-0.0111, +0.0186] | no |

What those two tables say:

- **The book quotes deep longshots (<10c) too expensive** by 1.53 cents (0.0548 quoted vs 0.0395 realised, CI [-0.0285, -0.0002], 836 points in 657 windows). That is the classical favourite-longshot pattern and it is the direction that favours *selling* cheap Up rather than buying it — but see the fee note below before reading it as a trade.
- **The model's tails are too thin.** It quotes deep longshots (<10c) at 0.0305 where 0.0854 actually happen (bias +0.0549, CI [+0.0403, +0.0698]) — it is more confident than the book that a longshot will not come in, and it is wrong about that. This is the no-jumps, constant-sigma assumption in `model/fair_value.py` showing up exactly where its docstring says it will, and it is a reason to distrust the model's extreme quotes specifically.
- **Bias concentrates in time**: the significant market cells are deep longshots (<10c) at 80% elapsed.
- Neither tail is individually decisive, which is the honest summary: this book is close to calibrated everywhere anyone would want to trade it.

**Reliability curve, market midpoint (20 bins, full sample):**

| bin | n | mean quote | realised |
|---|---:|---:|---:|
| 0.00–0.05 | 360 | 0.0281 | 0.0222 |
| 0.05–0.10 | 476 | 0.0750 | 0.0525 |
| 0.10–0.15 | 470 | 0.1241 | 0.1170 |
| 0.15–0.20 | 460 | 0.1749 | 0.1674 |
| 0.20–0.25 | 448 | 0.2253 | 0.2254 |
| 0.25–0.30 | 470 | 0.2742 | 0.2468 |
| 0.30–0.35 | 472 | 0.3254 | 0.2669 |
| 0.35–0.40 | 551 | 0.3752 | 0.3376 |
| 0.40–0.45 | 789 | 0.4260 | 0.4233 |
| 0.45–0.50 | 1927 | 0.4794 | 0.4862 |
| 0.50–0.55 | 2088 | 0.5177 | 0.4986 |
| 0.55–0.60 | 757 | 0.5734 | 0.5812 |
| 0.60–0.65 | 496 | 0.6240 | 0.6270 |
| 0.65–0.70 | 448 | 0.6764 | 0.6674 |
| 0.70–0.75 | 455 | 0.7257 | 0.7341 |
| 0.75–0.80 | 447 | 0.7761 | 0.7673 |
| 0.80–0.85 | 400 | 0.8253 | 0.8275 |
| 0.85–0.90 | 409 | 0.8757 | 0.8973 |
| 0.90–0.95 | 473 | 0.9259 | 0.9302 |
| 0.95–1.00 | 432 | 0.9742 | 0.9792 |

**Reliability curve, model (primary variant, 20 bins, full sample):**

| bin | n | mean quote | realised |
|---|---:|---:|---:|
| 0.00–0.05 | 1348 | 0.0137 | 0.0608 |
| 0.05–0.10 | 526 | 0.0734 | 0.1483 |
| 0.10–0.15 | 464 | 0.1240 | 0.2112 |
| 0.15–0.20 | 484 | 0.1751 | 0.2128 |
| 0.20–0.25 | 523 | 0.2255 | 0.2141 |
| 0.25–0.30 | 536 | 0.2755 | 0.2761 |
| 0.30–0.35 | 568 | 0.3255 | 0.3345 |
| 0.35–0.40 | 623 | 0.3755 | 0.3644 |
| 0.40–0.45 | 590 | 0.4250 | 0.3915 |
| 0.45–0.50 | 767 | 0.4791 | 0.4811 |
| 0.50–0.55 | 1045 | 0.5135 | 0.5244 |
| 0.55–0.60 | 632 | 0.5750 | 0.5775 |
| 0.60–0.65 | 626 | 0.6251 | 0.6214 |
| 0.65–0.70 | 560 | 0.6745 | 0.6821 |
| 0.70–0.75 | 512 | 0.7240 | 0.6660 |
| 0.75–0.80 | 424 | 0.7762 | 0.7382 |
| 0.80–0.85 | 398 | 0.8244 | 0.7839 |
| 0.85–0.90 | 426 | 0.8738 | 0.8333 |
| 0.90–0.95 | 476 | 0.9257 | 0.8782 |
| 0.95–1.00 | 1300 | 0.9875 | 0.9485 |

**Basis risk (Binance signal feed vs the Chainlink settlement feed).** Applying the
venue's own settlement rule to the Binance path instead of Chainlink reproduces the
realised outcome on **0.9546** of windows (194 of 4276 disagree). Those disagreements are
the irreducible floor on how confident any Binance-fed model may become, and they
concentrate in windows that settle close to the open.

| \|settlement proxy − open\| / open | n | Binance-implied outcome agrees |
|---|---:|---:|
| 0.00e+00 – 1.00e-05 | 85 | 0.5176 |
| 1.00e-05 – 5.00e-05 | 283 | 0.6749 |
| 5.00e-05 – 2.00e-04 | 955 | 0.9393 |
| 2.00e-04 – 1.00e-03 | 2231 | 0.9987 |
| 1.00e-03 – ∞ | 722 | 1.0000 |

## Threats to this result

- **Regime.** Chainlink TWAP settlement started 2026-08-07. Most of this sample
  predates it and settles on a point snapshot (`w = 0`), so the endgame-blend branch
  of the model — the part most likely to hold an edge — is exercised on only the
  most recent slice. The TWAP-regime subsample is reported separately above and is
  too small to carry a verdict on its own.
- **1-minute midpoints.** `/prices-history` publishes at 1-minute fidelity, so the
  market's quote at an evaluation instant is up to 60s stale while our spot is 1s
  fresh. This is the largest single threat and it runs *in the model's favour*, so
  the headline comparison flatters the model. It is quantified rather than left as a
  caveat — see the fairness control above, which is the number to quote when asked
  whether the model forecasts better than the book. Removing this threat properly
  needs the recorder's 1-second book capture replayed against the same windows.
- **Thin model tails.** The model's longshot quotes are measurably overconfident:
  it under-predicts sub-25c outcomes that then happen. That is the no-jump,
  constant-sigma assumption in `model/fair_value.py` behaving exactly as its own
  docstring predicts, and it argues against trusting the model anywhere near the
  tails — including the p ≥ 0.85 tail-entry idea in Lane B, which is precisely the
  region where the model is worst.
- **Basis.** The strike and the settlement variable are both Chainlink values proxied
  by Binance. The measured disagreement rate above bounds this.
- **Midpoint ≠ tradable.** Even a real Brier edge over the midpoint is not a P&L edge:
  the taker fee is `0.07·p(1−p)` per share, ~3.5% of notional at 50c per side, plus
  half the spread. Nothing in this file models cost.

