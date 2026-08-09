# Phase 1 calibration gate — results

Generated 2026-08-09 20:00 UTC by:

```
python3 -m analysis.run_calibration --series btc-up-or-down-15m --series btc-up-or-down-5m --days 15 --split 0.7 --n-boot 2000 --n-sims 8
```

Every number below is produced by that command. Nothing in this file is written by hand,
including the prose: the findings sections read the numbers back out, so a claim that no
longer matches the data cannot survive a re-run.

**Question.** On real settled windows, does `model/fair_value.py` produce a better
probability of "Up" than the number already printed in the Polymarket order book?
If not, Lane B (taker) has no basis and Lane A (maker) has to earn its money from
spread, rebates and the liquidity-rewards programme rather than from out-forecasting
the book.

## Verdict

- **`btc-up-or-down-15m`: the model does NOT beat the market midpoint out of sample.** Held-out Brier 0.15729 vs 0.16169 — the point estimate favours the model by +0.00440 (+2.72% relative), but the 95% CI [-0.00081, +0.00953] includes zero, so the edge is **not established**, over 428 held-out windows (1284 points).
  - The best of 10 in-sample variants (`V03`, subsampled sigma over 3600s) also does not beat the book out of sample: +0.00337, CI [-0.00160, +0.00839]. **This is the uncontrolled comparison** — the fairness control was run only on the pre-registered primary, and every variant reads the same over-fresh spot, so the same artefact inflates all of them by roughly the same amount.
- **`btc-up-or-down-5m`: the raw comparison says the model beats the book — and that is an artefact of information vintage.** Held-out Brier 0.16803 vs 0.18360, a difference of +0.01558 (+8.49%) with 95% CI [+0.01030, +0.02047] — an interval clear of zero, which taken at face value would clear this gate. It does not survive contact with the fairness control: make the model's whole forecast as of the book's last published quote — spot, volatility, horizon and all — and the difference reverses to -0.00429, CI [-0.00785, -0.00091]. On equal information the book is the better forecaster — but read that as **the direction of the evidence, not a decisive result**. The bootstrap is clean enough (0.4% of resamples put the model at or above the book), yet the interval's near end sits only 0.00091 from zero, which is less than the 0.00122 that correcting a single defect in this very control already moved the answer. One more methodological error of a size we have demonstrably made once would erase it. **The model does not beat the market on `btc-up-or-down-5m`.**
  - The best of 10 in-sample variants (`V03`, subsampled sigma over 3600s) also beats the book out of sample: +0.01722, CI [+0.01240, +0.02175]. **This is the uncontrolled comparison** — the fairness control was run only on the pre-registered primary, and every variant reads the same over-fresh spot, so the same artefact inflates all of them by roughly the same amount.

**Read this part before anything else.** On `btc-up-or-down-5m` the raw model-versus-midpoint comparison clears the gate with a confidence interval comfortably clear of zero. Reported on its own it would be a strong positive result and would authorise a taker lane. It is not real. The benchmark is read from `/prices-history`, which publishes about once a minute, so the model was being scored with a mean of 40 seconds more information than the forecaster it was beating — and on a 5-minute window that is a large share of the horizon, which is why the artefact is largest exactly where the raw result looks best.

**How large an artefact?** Simulate a forecaster that is *exactly right* and give it the same freshness advantage over the same windows: vintage alone is worth +0.02724 Brier to it (CI [+0.02587, +0.02852]). The real model's headline gap is +0.01558. So the model came in **0.01166 below** what freshness alone would have bought a perfect forecaster. Handed a free head start, it converted less than all of it: on equal information there is nothing left over, and the honest reading of the headline is that it measures the publication schedule of the endpoint the benchmark came from.

**And at what confidence?** Equalising the vintage moves the held-out difference from +0.01558 to -0.00429, CI [-0.00785, -0.00091]. That interval lies below zero, so the model is the *worse* forecaster on equal information — 0.4% of bootstrap resamples put it at or above the book. But the deficit is small in absolute terms and its near bound is only 0.00091, which is less than the 0.00122 that fixing one defect in this control already moved the answer. **Marginal, not decisive.** Two claims must be kept apart. That the +8.5% headline is a freshness artefact is **settled** — it follows from how the benchmark is published and is reproduced by a simulation that predicts its size. That the model is actually *worse* than the midpoint is a much weaker claim resting on a small residual, and it should be stated as the direction of the evidence rather than as a measured deficit.

**This is the failure mode the gate exists to catch, and it was caught by a control, not by the headline number.** Any future comparison against a `/prices-history` benchmark carries the same defect and must run the same control — built as an *as-of* forecast, with the horizon moved back along with the spot. A control that stales only the spot is itself biased against the model, because Brier is strictly proper and a forecast built from two different instants is the correct answer to no question. That defect was present in an earlier version of this report and is now measured directly in the perfect-forecaster section.

**On the positive point estimate.** The raw held-out difference leans the model's way without reaching significance. Before reading anything into that, the obvious artefact was tested directly rather than argued about — on `btc-up-or-down-15m`, making the model's forecast as of the book's own vintage **flips the sign** — the held-out difference goes from +0.00440 to -0.00438 with a 95% CI of [-0.00790, -0.00092], below zero. Given the same information vintage the book is the better forecaster (0.3% of resamples say otherwise), though the deficit is small — the interval's near end is 0.00092, about 0.6% of the book's own Brier — so the direction is established and the magnitude is not. Set against a perfect forecaster handed the same freshness advantage (worth +0.00872 on these windows), the model came in 0.00433 short — which is the comparison worth quoting, because the raw margin measures the benchmark's publication schedule more than it measures the model. The headline number should therefore be read as the *upper* bound of what this model can do, obtained by handing it a mean information advantage of 40s on `btc-up-or-down-15m` over the forecaster it is being compared against.

**Gate outcome: Lane B (taker) is not authorised.** The model does not out-forecast the number already printed in the book on equal information, so there is no directional edge to trade into, and taker fees would be paid out of nothing. This is the outcome the gate was built to catch, and it matches the OpenMarket null result (arXiv 2607.26245) on these same markets. **Lane A (maker) survives, with one correction.** Quoting two-sided earns spread, fee rebates and a liquidity-rewards share without needing to out-forecast anything. But the fairness control above rules out the tempting next step: on equal-vintage information the model is not better than the midpoint, and the evidence leans towards it being worse — marginally rather than decisively, but the lean is not in a direction that helps. Either way it must not be used as the centre of the quote. Anchor the centre on the book's own midpoint and use the model only for what it is actually good for — setting quote width from sigma, shaping inventory skew, and flagging when to stop quoting. Any design that quotes around `fair_value` instead of around the mid is, on this evidence, systematically leaning the wrong way. **This recommendation does not depend on the marginal part.** It follows from the absence of an established edge, not from a measured deficit, and it would be the same if the controlled difference were exactly zero.

**Two limits on what any of this covers, both of which the body of the
report measures and the verdict previously left out:**

- **The TWAP endgame is untested.** Only a minority of windows settle on a Chainlink TWAP at all (`btc-up-or-down-15m` 96 of 1428; `btc-up-or-down-5m` 288 of 4276), and at the evaluation fractions [0.2, 0.5, 0.8] the time remaining always exceeds the lookback — so the endgame blend in `model/fair_value.py`, the branch built for the last seconds and the one most likely to hold an edge, is **never exercised by any number in this report**. Where `w > 0` it changes only the variance horizon. Nothing here argues either way about the part of the model that was written for the endgame.
- **Binance is not the settlement feed.** Applying the venue's own settlement rule to the Binance path reproduces the realised outcome on `btc-up-or-down-15m` 97.5% overall, 50.0% on the 10 windows settling within 1e-05 of their open; `btc-up-or-down-5m` 95.5% overall, 51.8% on the 85 windows settling within 1e-05 of their open — barely better than a coin flip exactly where the money is. This noise degrades the model and leaves the market benchmark untouched, because the book is not reading Binance. So it does not undermine the comparison; it reinforces the conclusion, and specifically it is a further argument against a **Binance-fed** taker lane. Fixing it would mean sourcing the Chainlink feed itself, not tuning anything in `model/`.


## Data

### `btc-up-or-down-15m`

- Stored settled windows: **1440**
- Usable after bridging to Binance 1s spot: **1428** (4284 scored points at fractions [0.2, 0.5, 0.8])
- Span: 2026-07-24 02:30 → 2026-08-08 00:00 UTC
- Realised Up rate: 0.4874
- TWAP regime split: 96 windows with a Chainlink TWAP lookback (w = [60.0]), 1332 pre-2026-08-07 windows settling on a point snapshot (w = 0)
- In-sample: 1000 windows (2026-07-24 02:30 → 2026-08-03 13:00); held out: 428 windows (2026-08-03 13:00 → 2026-08-08 00:00)
- Skipped, by reason: `stale` 9, `no midpoint history` 1, `first quote` 1, `not downloaded` 1

### `btc-up-or-down-5m`

- Stored settled windows: **4320**
- Usable after bridging to Binance 1s spot: **4276** (12828 scored points at fractions [0.2, 0.5, 0.8])
- Span: 2026-07-24 02:35 → 2026-08-08 00:00 UTC
- Realised Up rate: 0.4906
- TWAP regime split: 288 windows with a Chainlink TWAP lookback (w = [30.0]), 3988 pre-2026-08-07 windows settling on a point snapshot (w = 0)
- In-sample: 2993 windows (2026-07-24 02:35 → 2026-08-03 13:00); held out: 1283 windows (2026-08-03 13:00 → 2026-08-08 00:00)
- Skipped, by reason: `stale` 31, `no midpoint history` 7, `first quote` 5, `not downloaded` 1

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

Caveats on that count, all against our own interest:

- On `btc-up-or-down-15m` some of the grid is redundant. Pairs scoring within 1e-4 of Brier of
  each other in sample — more than an order of magnitude below the differences this
  report is trying to detect:
  - `V01` and `V08` (redundant by construction): differ by 4.3e-05 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. They differ only in `basis_sigma`, and the larger of the two (2e-05) is added in quadrature to a diffusion term far bigger than it over these horizons, so it moves almost no probability.
  - `V03` and `V09` (coincidence): differ by 4.3e-05 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. These are genuinely different configurations that happen to score alike on this sample — a coincidence in the data, not a redundancy in the grid, so it is reported but not counted against the grid's size.
  - `V04` and `V05` (redundant by construction): differ by 1.2e-07 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. `ewma_sigma` with `lam = 0.97` has an effective memory of ~33 returns, so once the lookback exceeds a few hundred seconds the seed term has decayed to almost nothing and both lookbacks recurse over very nearly the same recent returns.
  Counting only the structurally redundant pairs, the search was over 8 effective configurations rather than 10.
  The grid was left as pre-registered rather than edited after the fact.
- On `btc-up-or-down-5m` some of the grid is redundant. Pairs scoring within 1e-4 of Brier of
  each other in sample — more than an order of magnitude below the differences this
  report is trying to detect:
  - `V01` and `V08` (redundant by construction): differ by 7.9e-05 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. They differ only in `basis_sigma`, and the larger of the two (2e-05) is added in quadrature to a diffusion term far bigger than it over these horizons, so it moves almost no probability.
  - `V04` and `V05` (redundant by construction): differ by 6.6e-07 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. `ewma_sigma` with `lam = 0.97` has an effective memory of ~33 returns, so once the lookback exceeds a few hundred seconds the seed term has decayed to almost nothing and both lookbacks recurse over very nearly the same recent returns.
  - `V07` and `V09` (coincidence): differ by 5.4e-05 — *not* zero, and the
    report does not claim otherwise, but far below anything actionable. These are genuinely different configurations that happen to score alike on this sample — a coincidence in the data, not a redundancy in the grid, so it is reported but not counted against the grid's size.
  Counting only the structurally redundant pairs, the search was over 8 effective configurations rather than 10.
  The grid was left as pre-registered rather than edited after the fact.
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
- The perfect-forecaster baseline below is **not** a further look at the held-out
  outcomes. It scores a simulated forecaster against simulated outcomes; the only
  things it takes from the real data are each window's estimated volatility and the
  venue's publication instants. No realised outcome enters it.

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
than the book beats it on Brier without knowing anything more. This control moves
the model's whole forecast back to the last instant the venue actually published a
quote, so both forecasters see the same vintage. Held-out half only.

**What "same vintage" has to mean.** The model's forecast is made *as of* the
book's last publication: stale spot, stale volatility history, stale TWAP progress,
and a time to expiry measured from that instant rather than from the evaluation
instant. Staling the spot alone — which is what an earlier version of this control
did — produces a forecast that is not the correct conditional probability under any
information set at all. Brier is strictly proper, so that mismatch raises expected
Brier on its own and the control convicts a model that could be *perfect*. The size
of that construction artefact is measured directly below rather than argued about.
Mean handicap actually applied: **40.0s** per scored point.

| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |
|---|---:|---:|---:|---|---|
| 1s-fresh spot and horizon (headline) | 0.15729 | 0.16169 | +0.00440 | [-0.00081, +0.00953] | no |
| as-of the book's vintage (control) | 0.16607 | 0.16169 | -0.00438 | [-0.00790, -0.00092] | no |
| _(discarded)_ stale spot, fresh horizon and sigma | 0.16598 | 0.16169 | -0.00429 | [-0.00801, -0.00072] | no |

The third row is the control this report used to run, kept so the correction is a
number rather than an assertion: it moved the reported difference by -0.00008. Two effects are folded into that. Fixing the
horizon *helps* the model — the simulated size of that piece is in the next section
and it is a pure construction artefact. Moving the volatility estimate back to the
as-of instant *hurts* it, and is not an artefact at all: a forecaster restricted to
the book's vintage does not get to re-estimate sigma at the evaluation instant. Both
belong in an as-of control; only the first was ever a bug.

Staling the model does not merely erase its margin, it **reverses** it: +0.00440 → -0.00438, with a 95% CI of [-0.00790, -0.00092] that lies below zero — though 0.3% of bootstrap resamples still put the model at or above the book, so read the direction as established and the magnitude as loosely pinned.

The headline row is not a measurement of forecasting skill. It is substantially a
measurement of the 1-minute publication interval of the endpoint the benchmark was
read from — which is exactly what the next section quantifies.

### `btc-up-or-down-15m` — what freshness alone is worth: the perfect-forecaster baseline

The control above answers "does the margin survive equalising the vintage?". It does
not answer the more useful question: **how big would the margin be if the model were
perfect and the only thing it had going for it was freshness?** Until that number
exists, a positive headline has nothing to be compared against.

So it is simulated. A driftless Brownian world is generated at each held-out window's
own estimated volatility, settling by the venue's own rule, and a forecaster that
knows the true conditional probability exactly is scored twice on it: once with the
evaluation instant's information, once restricted to that window's real publication
instants. The forecaster is identical in both arms, so the gap between them is
vintage and nothing else. No realised outcome is used.

**What this baseline assumes, and where it could be wrong.** The simulated world obeys
`model/fair_value.py`'s own assumptions — driftless, constant sigma over the window,
no jumps — because that is the only way to have a forecaster that is provably perfect.
Real BTC has fatter tails than that, and a jump inside the staleness gap is worth more
to a fresh forecaster than a diffusion of the same variance would be. So this number
is more likely to *understate* what freshness is worth than to overstate it, which
means the model's shortfall against it is if anything a lower bound. It is not a
measurement of the real freshness premium; it is a like-for-like reference point.

8 replicates × 428 held-out windows (10272 simulated points), mean handicap 40.0s.

| quantity | value | 95% CI |
|---|---:|---|
| **Freshness alone, perfect forecaster** (Brier gain from being fresh) | +0.00872 | [+0.00714, +0.01034] |
| Observed headline gap (model vs book, held out) | +0.00440 | [-0.00081, +0.00953] |
| **Model minus perfect forecaster** | -0.00433 | — |

**The model's headline gap is 0.00433 Brier *smaller* than freshness
alone would have bought a perfect forecaster.** Read that way the headline is not
a positive result at all: handed a free information advantage worth
+0.00872, the model converted only +0.00440 of it. Everything
it added on top of seeing a newer price was negative. This is the framing to
quote — the raw difference against the book measures the publication schedule of
`/prices-history` far more than it measures `model/fair_value.py`.

The same simulation re-derives the construction artefact described above. Scoring the
perfect forecaster through the discarded stale-spot/fresh-horizon control instead of
the correct as-of one inflates its Brier by +0.00008 (CI [-0.00010, +0.00028]) — a penalty applied to a forecaster that
is by construction incapable of doing better. That much of the old control's answer
was pure artefact. On the real data the discarded row moved by
-0.00008 in total, the remainder being
the volatility estimate correctly moving back with everything else — which the
simulation cannot see, because it hands the forecaster the true sigma. This check is
permanent: if the horizon defect is reintroduced, this row moves and the control row
moves with it.

One thing the simulation makes plain: at evaluation fractions [0.2, 0.5, 0.8] the time remaining always exceeds the TWAP lookback, so the
endgame blend in `model/fair_value.py` — the branch most likely to hold an edge —
is **never exercised anywhere in this report**. `w > 0` changes only the variance
horizon. Nothing here tests the part of the model built for the last seconds.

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
than the book beats it on Brier without knowing anything more. This control moves
the model's whole forecast back to the last instant the venue actually published a
quote, so both forecasters see the same vintage. Held-out half only.

**What "same vintage" has to mean.** The model's forecast is made *as of* the
book's last publication: stale spot, stale volatility history, stale TWAP progress,
and a time to expiry measured from that instant rather than from the evaluation
instant. Staling the spot alone — which is what an earlier version of this control
did — produces a forecast that is not the correct conditional probability under any
information set at all. Brier is strictly proper, so that mismatch raises expected
Brier on its own and the control convicts a model that could be *perfect*. The size
of that construction artefact is measured directly below rather than argued about.
Mean handicap actually applied: **39.6s** per scored point.

| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |
|---|---:|---:|---:|---|---|
| 1s-fresh spot and horizon (headline) | 0.16803 | 0.18360 | +0.01558 | [+0.01030, +0.02047] | **yes** |
| as-of the book's vintage (control) | 0.18789 | 0.18360 | -0.00429 | [-0.00785, -0.00091] | no |
| _(discarded)_ stale spot, fresh horizon and sigma | 0.18856 | 0.18360 | -0.00495 | [-0.00896, -0.00123] | no |

The third row is the control this report used to run, kept so the correction is a
number rather than an assertion: it moved the reported difference by +0.00067. Two effects are folded into that. Fixing the
horizon *helps* the model — the simulated size of that piece is in the next section
and it is a pure construction artefact. Moving the volatility estimate back to the
as-of instant *hurts* it, and is not an artefact at all: a forecaster restricted to
the book's vintage does not get to re-estimate sigma at the evaluation instant. Both
belong in an as-of control; only the first was ever a bug.

Staling the model does not merely erase its margin, it **reverses** it: +0.01558 → -0.00429, with a 95% CI of [-0.00785, -0.00091] that lies below zero — though 0.4% of bootstrap resamples still put the model at or above the book, so read the direction as established and the magnitude as loosely pinned.

The headline row is not a measurement of forecasting skill. It is substantially a
measurement of the 1-minute publication interval of the endpoint the benchmark was
read from — which is exactly what the next section quantifies.

### `btc-up-or-down-5m` — what freshness alone is worth: the perfect-forecaster baseline

The control above answers "does the margin survive equalising the vintage?". It does
not answer the more useful question: **how big would the margin be if the model were
perfect and the only thing it had going for it was freshness?** Until that number
exists, a positive headline has nothing to be compared against.

So it is simulated. A driftless Brownian world is generated at each held-out window's
own estimated volatility, settling by the venue's own rule, and a forecaster that
knows the true conditional probability exactly is scored twice on it: once with the
evaluation instant's information, once restricted to that window's real publication
instants. The forecaster is identical in both arms, so the gap between them is
vintage and nothing else. No realised outcome is used.

**What this baseline assumes, and where it could be wrong.** The simulated world obeys
`model/fair_value.py`'s own assumptions — driftless, constant sigma over the window,
no jumps — because that is the only way to have a forecaster that is provably perfect.
Real BTC has fatter tails than that, and a jump inside the staleness gap is worth more
to a fresh forecaster than a diffusion of the same variance would be. So this number
is more likely to *understate* what freshness is worth than to overstate it, which
means the model's shortfall against it is if anything a lower bound. It is not a
measurement of the real freshness premium; it is a like-for-like reference point.

8 replicates × 1283 held-out windows (30792 simulated points), mean handicap 39.6s.

| quantity | value | 95% CI |
|---|---:|---|
| **Freshness alone, perfect forecaster** (Brier gain from being fresh) | +0.02724 | [+0.02587, +0.02852] |
| Observed headline gap (model vs book, held out) | +0.01558 | [+0.01030, +0.02047] |
| **Model minus perfect forecaster** | -0.01166 | — |

**The model's headline gap is 0.01166 Brier *smaller* than freshness
alone would have bought a perfect forecaster.** Read that way the headline is not
a positive result at all: handed a free information advantage worth
+0.02724, the model converted only +0.01558 of it. Everything
it added on top of seeing a newer price was negative. This is the framing to
quote — the raw difference against the book measures the publication schedule of
`/prices-history` far more than it measures `model/fair_value.py`.

The same simulation re-derives the construction artefact described above. Scoring the
perfect forecaster through the discarded stale-spot/fresh-horizon control instead of
the correct as-of one inflates its Brier by +0.00122 (CI [+0.00089, +0.00155]) — a penalty applied to a forecaster that
is by construction incapable of doing better. That much of the old control's answer
was pure artefact. On the real data the discarded row moved by
+0.00067 in total, the remainder being
the volatility estimate correctly moving back with everything else — which the
simulation cannot see, because it hands the forecaster the true sigma. This check is
permanent: if the horizon defect is reintroduced, this row moves and the control row
moves with it.

One thing the simulation makes plain: at evaluation fractions [0.2, 0.5, 0.8] the time remaining always exceeds the TWAP lookback, so the
endgame blend in `model/fair_value.py` — the branch most likely to hold an edge —
is **never exercised anywhere in this report**. `w > 0` changes only the variance
horizon. Nothing here tests the part of the model built for the last seconds.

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

**18 tail tests are run per series** (four price regions × market and model, plus the four regions inside each evaluation fraction). At a nominal 95% each, one or two of them excluding zero is what a perfectly calibrated book looks like. Both intervals are therefore shown: the nominal one, and a Bonferroni family-wise interval over all 18. **Only the adjusted column is quoted as a finding.**

| forecaster | region | points | windows | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |
|---|---|---:|---:|---:|---:|---:|---|---|---|
| market | deep longshots (<10c) | 496 | 392 | 0.0440 | 0.0323 | -0.0117 | [-0.0264, +0.0044] | [-0.0335, +0.0147] | no |
| market | longshots (<25c) | 1020 | 621 | 0.1123 | 0.0912 | -0.0212 | [-0.0408, -0.0001] | [-0.0505, +0.0106] | nominal only |
| market | favourites (>75c) | 983 | 593 | 0.8903 | 0.8973 | +0.0070 | [-0.0168, +0.0290] | [-0.0303, +0.0382] | no |
| market | strong favourites (>90c) | 491 | 353 | 0.9586 | 0.9572 | -0.0014 | [-0.0242, +0.0177] | [-0.0368, +0.0259] | no |
| model | deep longshots (<10c) | 643 | 461 | 0.0325 | 0.0591 | +0.0266 | [+0.0073, +0.0476] | [-0.0004, +0.0602] | nominal only |
| model | longshots (<25c) | 1189 | 692 | 0.0993 | 0.1262 | +0.0268 | [+0.0042, +0.0515] | [-0.0070, +0.0668] | nominal only |
| model | favourites (>75c) | 1078 | 627 | 0.9064 | 0.9017 | -0.0047 | [-0.0277, +0.0154] | [-0.0358, +0.0234] | no |
| model | strong favourites (>90c) | 608 | 432 | 0.9690 | 0.9589 | -0.0101 | [-0.0275, +0.0055] | [-0.0352, +0.0147] | no |

**Does the bias concentrate at a particular time to expiry?** The same regions, market midpoint only, split by how much of the window had elapsed:

| fraction elapsed | region | points | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |
|---|---|---:|---:|---:|---:|---|---|---|
| 0.2 | longshots (<25c) | 89 | 0.2001 | 0.2022 | +0.0021 | [-0.0770, +0.0884] | [-0.1147, +0.1339] | no |
| 0.2 | favourites (>75c) | 111 | 0.8060 | 0.8018 | -0.0042 | [-0.0819, +0.0650] | [-0.1217, +0.0918] | no |
| 0.5 | deep longshots (<10c) | 120 | 0.0581 | 0.0583 | +0.0003 | [-0.0368, +0.0476] | [-0.0517, +0.0701] | no |
| 0.5 | longshots (<25c) | 372 | 0.1382 | 0.1022 | -0.0360 | [-0.0654, -0.0036] | [-0.0808, +0.0115] | nominal only |
| 0.5 | favourites (>75c) | 353 | 0.8771 | 0.8810 | +0.0039 | [-0.0315, +0.0368] | [-0.0495, +0.0489] | no |
| 0.5 | strong favourites (>90c) | 147 | 0.9436 | 0.9252 | -0.0184 | [-0.0663, +0.0211] | [-0.0883, +0.0368] | no |
| 0.8 | deep longshots (<10c) | 373 | 0.0391 | 0.0241 | -0.0150 | [-0.0288, +0.0018] | [-0.0345, +0.0110] | no |
| 0.8 | longshots (<25c) | 559 | 0.0812 | 0.0662 | -0.0150 | [-0.0342, +0.0057] | [-0.0410, +0.0173] | no |
| 0.8 | favourites (>75c) | 519 | 0.9172 | 0.9287 | +0.0115 | [-0.0113, +0.0309] | [-0.0235, +0.0435] | no |
| 0.8 | strong favourites (>90c) | 335 | 0.9664 | 0.9701 | +0.0037 | [-0.0156, +0.0212] | [-0.0248, +0.0284] | no |

What those two tables say:

- **Not significant after adjustment: longshots (<25c) (bias -0.0212, nominal CI [-0.0408, -0.0001], family-wise [-0.0505, +0.0106]).** This cell excluded zero at a nominal 95% and is the kind of hit an earlier version of this report quoted as a finding. 18 tail tests were run at 95%, so one or two nominal exclusions is what a perfectly calibrated book looks like; it touches the boundary and does not survive a Bonferroni correction over the family. **Not evidence of a tradable level bias.**
- **No single time-to-expiry carries the bias.** The only cell excluding zero even nominally is longshots (<25c) at 50% elapsed, and it does not survive the family-wise correction.
- Taken together: **no region of the price scale shows a bias that survives the 18-test correction**, which is the honest summary — this book is close to calibrated everywhere anyone would want to trade it, and the cells that looked otherwise are what running 18 tests at 95% produces.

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

**16 tail tests are run per series** (four price regions × market and model, plus the four regions inside each evaluation fraction). At a nominal 95% each, one or two of them excluding zero is what a perfectly calibrated book looks like. Both intervals are therefore shown: the nominal one, and a Bonferroni family-wise interval over all 16. **Only the adjusted column is quoted as a finding.**

| forecaster | region | points | windows | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |
|---|---|---:|---:|---:|---:|---:|---|---|---|
| market | deep longshots (<10c) | 836 | 657 | 0.0548 | 0.0395 | -0.0153 | [-0.0285, -0.0002] | [-0.0331, +0.0060] | nominal only |
| market | longshots (<25c) | 2214 | 1476 | 0.1290 | 0.1201 | -0.0088 | [-0.0243, +0.0069] | [-0.0306, +0.0165] | no |
| market | favourites (>75c) | 2161 | 1415 | 0.8765 | 0.8811 | +0.0046 | [-0.0122, +0.0208] | [-0.0225, +0.0272] | no |
| market | strong favourites (>90c) | 905 | 679 | 0.9490 | 0.9536 | +0.0046 | [-0.0107, +0.0193] | [-0.0191, +0.0281] | no |
| model | deep longshots (<10c) | 1874 | 1319 | 0.0305 | 0.0854 | +0.0549 | [+0.0403, +0.0698] | [+0.0342, +0.0767] | **yes** |
| model | longshots (<25c) | 3345 | 1913 | 0.0949 | 0.1414 | +0.0465 | [+0.0310, +0.0622] | [+0.0238, +0.0687] | **yes** |
| model | favourites (>75c) | 3024 | 1740 | 0.9106 | 0.8700 | -0.0406 | [-0.0553, -0.0263] | [-0.0633, -0.0188] | **yes** |
| model | strong favourites (>90c) | 1776 | 1193 | 0.9709 | 0.9296 | -0.0413 | [-0.0561, -0.0274] | [-0.0651, -0.0170] | **yes** |

**Does the bias concentrate at a particular time to expiry?** The same regions, market midpoint only, split by how much of the window had elapsed:

| fraction elapsed | region | points | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |
|---|---|---:|---:|---:|---:|---|---|---|
| 0.5 | deep longshots (<10c) | 218 | 0.0666 | 0.0642 | -0.0024 | [-0.0340, +0.0322] | [-0.0460, +0.0532] | no |
| 0.5 | longshots (<25c) | 898 | 0.1514 | 0.1370 | -0.0144 | [-0.0351, +0.0086] | [-0.0448, +0.0215] | no |
| 0.5 | favourites (>75c) | 899 | 0.8562 | 0.8554 | -0.0008 | [-0.0234, +0.0216] | [-0.0338, +0.0324] | no |
| 0.5 | strong favourites (>90c) | 261 | 0.9379 | 0.9425 | +0.0047 | [-0.0246, +0.0310] | [-0.0408, +0.0397] | no |
| 0.8 | deep longshots (<10c) | 618 | 0.0506 | 0.0307 | -0.0199 | [-0.0327, -0.0061] | [-0.0390, +0.0012] | nominal only |
| 0.8 | longshots (<25c) | 1313 | 0.1134 | 0.1081 | -0.0053 | [-0.0217, +0.0113] | [-0.0301, +0.0178] | no |
| 0.8 | favourites (>75c) | 1251 | 0.8918 | 0.9025 | +0.0106 | [-0.0047, +0.0259] | [-0.0136, +0.0346] | no |
| 0.8 | strong favourites (>90c) | 644 | 0.9535 | 0.9581 | +0.0046 | [-0.0111, +0.0186] | [-0.0216, +0.0252] | no |

What those two tables say:

- **Not significant after adjustment: deep longshots (<10c) (bias -0.0153, nominal CI [-0.0285, -0.0002], family-wise [-0.0331, +0.0060]).** This cell excluded zero at a nominal 95% and is the kind of hit an earlier version of this report quoted as a finding. 16 tail tests were run at 95%, so one or two nominal exclusions is what a perfectly calibrated book looks like; it touches the boundary and does not survive a Bonferroni correction over the family. **Not evidence of a tradable level bias.**
- **The model's tails are too thin.** It quotes deep longshots (<10c) at 0.0305 where 0.0854 actually happen (bias +0.0549, family-wise CI [+0.0342, +0.0767]) — it is more confident than the book that a longshot will not come in, and it is wrong about that. This one clears the multiplicity bar comfortably, unlike the market-side cells. It is the no-jumps, constant-sigma assumption in `model/fair_value.py` showing up exactly where its docstring says it will, and it is a reason to distrust the model's extreme quotes specifically.
- **No single time-to-expiry carries the bias.** The only cell excluding zero even nominally is deep longshots (<10c) at 80% elapsed, and it does not survive the family-wise correction.
- Taken together: **no region of the price scale shows a bias that survives the 16-test correction**, which is the honest summary — this book is close to calibrated everywhere anyone would want to trade it, and the cells that looked otherwise are what running 16 tests at 95% produces.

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
  whether the model forecasts better than the book, and the perfect-forecaster
  baseline, which says how much of the headline freshness alone accounts for.
  The control is built as an *as-of* forecast: spot, sigma, TWAP progress and the
  variance horizon all move back to the book's last publication together. Staling
  only the spot understates the difference by a measured amount, because a forecast
  assembled from two different instants is not the correct conditional probability
  under either of them and Brier is strictly proper. Removing this threat properly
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

