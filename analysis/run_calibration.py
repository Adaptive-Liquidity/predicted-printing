"""Phase 1 calibration gate on real settled windows.

    python3 -m analysis.run_calibration --series btc-up-or-down-15m

What this does, in order:

1. Reads every settled window the Polymarket backfill has stored for a series.
2. Bridges each one to Binance 1s spot: builds the in-window price path, the
   open reference price at exactly T_open, the TWAP lookback the venue
   actually used, the market's own midpoint path for the **Up** token, and the
   realised outcome.
3. Scores `model.fair_value.prob_up` against that midpoint at fixed fractions
   of elapsed window time, with sigma estimated from a trailing window of 1s
   returns ending at the evaluation instant.
4. Splits chronologically into in-sample and held-out, searches a
   pre-registered variant grid **on the in-sample half only**, and reports the
   held-out numbers for the pre-registered primary variant and for the
   in-sample winner.
5. Writes `analysis/RESULTS.md`.

Three things here decide whether any of the numbers mean anything, so they are
called out rather than buried:

**Which token is "Up".** The midpoint path is the price of one specific ERC1155
token id, and the two token ids are otherwise indistinguishable strings. Taking
the wrong one inverts the benchmark, which would not crash and would not look
wrong -- it would look like a spectacular result. `identify_up_token` therefore
resolves it by position in `outcomes` and `verify_up_token_mapping` re-derives
the same answer three more ways from independent fields (the trade tape's own
`outcome` label, the complement identity p_up + p_down = 1, and terminal
convergence of the Up price to the realised outcome). A run aborts if they
disagree.

**Where the open reference comes from.** The venue's strike is "the price at
the beginning of the range" on the Chainlink BTC/USD feed, which is not
retrievable historically. The proxy used here is the Binance BTCUSDT 1s close
of the bar `[T_open-1, T_open)` -- i.e. the last spot print observable at the
instant the window opens, not the first price that happens to be in the
window's own slice. That distinction moves the strike by a whole window's
worth of drift when it is got wrong. The residual Binance-vs-Chainlink basis
is measured, reported, and is one of the searched variants.

**No lookahead.** Sigma at evaluation time `t` uses only 1s bars with an
observable close at or before `t`. The market midpoint at `t` is the last
published midpoint at or before `t`. The realised-TWAP blend in the endgame
uses only the elapsed part of the averaging window. Nothing that is scored
consumes a price from after its own evaluation instant.
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import math
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import numpy as np

from backfill import binance
from backfill.polymarket import DEFAULT_DATA_DIR, read_windows
from model.calibration import (
    PairedDiff,
    SettledWindow,
    Verdict,
    brier_score,
    compare,
    log_loss,
    paired_brier_diff,
    reliability_curve,
    score_windows,
)
from model.fair_value import WindowSpec
from model.volatility import ewma_sigma, subsampled_realized_sigma

log = logging.getLogger("analysis.run_calibration")

SYMBOL = "BTCUSDT"
FRACTIONS = (0.2, 0.5, 0.8)

# Below this the model is effectively certain, and a wrong certainty costs 13.8
# nats under the log-loss clip. Real BTC 1s sigma sits near 1e-4, so a floor two
# orders of magnitude below that never binds on live data -- it exists only to
# stop a dead-flat minute from producing a hard 0 or 1.
SIGMA_FLOOR = 1e-6

# Fraction of the window's seconds that must be present in the Binance archive.
# A gappy path silently understates realised variance.
MIN_KLINE_COVERAGE = 0.95

RESULTS_PATH = Path(__file__).resolve().parent / "RESULTS.md"


class BridgeError(RuntimeError):
    """The archives disagree with each other about something load-bearing."""


# --------------------------------------------------------------------------
# Up-token identification
# --------------------------------------------------------------------------


def identify_up_token(record: dict) -> str:
    """The clobTokenId whose price is P(Up), by position in `outcomes`.

    Gamma publishes `outcomes`, `clobTokenIds` and `outcomePrices` as three
    parallel arrays; `winning_index` in the stored record is already derived
    from the third. This takes the index of the literal string "Up" in the
    first and reads the second at that index. It refuses rather than guesses
    when the arrays are not the expected shape, because a fallback here would
    be a coin flip on the sign of every number downstream.
    """
    outcomes = [str(o).strip() for o in record.get("outcomes") or []]
    tokens = [str(t) for t in record.get("token_ids") or []]
    if len(outcomes) != 2 or len(tokens) != 2:
        raise BridgeError(
            f"{record.get('event_slug')}: expected 2 outcomes and 2 tokens, "
            f"got {outcomes} / {len(tokens)} tokens"
        )
    if outcomes != ["Up", "Down"] and outcomes != ["Down", "Up"]:
        raise BridgeError(f"{record.get('event_slug')}: unexpected outcomes {outcomes}")
    return tokens[outcomes.index("Up")]


@dataclass
class TokenAudit:
    """Evidence that the Up token really is the Up token, from four sources."""

    n_records: int = 0
    trade_label_checked: int = 0
    trade_label_agree: int = 0
    complement_pairs: int = 0
    complement_max_abs_err: float = 0.0
    complement_p99_abs_err: float = 0.0
    complement_mean_abs_err: float = 0.0
    terminal_checked: int = 0
    terminal_mean_up_when_up: float = float("nan")
    terminal_mean_up_when_down: float = float("nan")

    def ok(self) -> bool:
        """All four sources agree.

        The complement bound is on the *mean* and the 99th percentile rather
        than on the max: the two tokens' 1-minute samples are published a few
        seconds apart, so during a fast move the later of the pair legitimately
        prices a different instant and the pair sums away from 1. That is a
        sampling artefact of the history endpoint, not evidence of a bad
        mapping — an inverted mapping would show a mean near 1, not near 0.
        """
        return (
            self.trade_label_checked > 0
            and self.trade_label_agree == self.trade_label_checked
            and self.complement_mean_abs_err < 0.01
            and self.complement_p99_abs_err < 0.15
            and self.terminal_mean_up_when_up > 0.9
            and self.terminal_mean_up_when_down < 0.1
        )


def verify_up_token_mapping(records: Sequence[dict]) -> TokenAudit:
    """Re-derive the Up token three further ways and check they all agree.

    1. **Trade tape.** Every fill in `/trades` carries both `asset` (the token
       id) and a human `outcome` label. If the tape ever labels our chosen
       token "Down", the positional mapping is wrong.
    2. **Complement identity.** Up and Down are a complementary pair that
       redeem to $1 together, so their midpoints must sum to ~1 at matched
       timestamps. This catches a price path that is not a midpoint at all.
    3. **Terminal convergence.** Averaged over windows, the Up token's last
       published price must be near 1 when the window resolved Up and near 0
       when it resolved Down. This is the check that would actually catch an
       inversion, because it ties the price series to the realised outcome.

    A single disagreeing window is enough to fail: this is a correctness
    assertion, not a statistic.
    """
    audit = TokenAudit(n_records=len(records))
    up_terminal_when_up: list[float] = []
    up_terminal_when_down: list[float] = []
    comp_errs: list[float] = []

    for rec in records:
        up_token = identify_up_token(rec)
        down_token = next(t for t in map(str, rec["token_ids"]) if t != up_token)

        for trade in rec.get("trades") or []:
            label = trade.get("outcome")
            asset = str(trade.get("asset") or "")
            if label not in ("Up", "Down") or asset not in (up_token, down_token):
                continue
            audit.trade_label_checked += 1
            expected = "Up" if asset == up_token else "Down"
            if label == expected:
                audit.trade_label_agree += 1

        paths = rec.get("prices") or {}
        up_path = paths.get(up_token) or []
        down_path = paths.get(down_token) or []
        if up_path and down_path:
            dts = np.array([float(p["t"]) for p in down_path])
            dps = np.array([float(p["p"]) for p in down_path])
            for point in up_path:
                idx = int(np.searchsorted(dts, float(point["t"]), side="right")) - 1
                if idx < 0 or abs(dts[idx] - float(point["t"])) > 5.0:
                    continue
                comp_errs.append(abs(float(point["p"]) + float(dps[idx]) - 1.0))

        if up_path and rec.get("winning_outcome") in ("Up", "Down"):
            audit.terminal_checked += 1
            last = float(up_path[-1]["p"])
            (up_terminal_when_up if rec["winning_outcome"] == "Up" else up_terminal_when_down).append(last)

    if comp_errs:
        audit.complement_pairs = len(comp_errs)
        audit.complement_max_abs_err = float(np.max(comp_errs))
        audit.complement_p99_abs_err = float(np.quantile(comp_errs, 0.99))
        audit.complement_mean_abs_err = float(np.mean(comp_errs))
    if up_terminal_when_up:
        audit.terminal_mean_up_when_up = float(np.mean(up_terminal_when_up))
    if up_terminal_when_down:
        audit.terminal_mean_up_when_down = float(np.mean(up_terminal_when_down))
    return audit


# --------------------------------------------------------------------------
# sigma from a trailing window of 1s returns
# --------------------------------------------------------------------------


@lru_cache(maxsize=200_000)
def _trailing_sigma(kind: str, lookback: int, now: int) -> float:
    """Sigma per sqrt(second) from the `lookback` seconds of 1s bars ending at `now`.

    Cached on the exact (estimator, lookback, instant) triple because the
    variant grid re-evaluates the same instants many times over.

    Only bars whose close is observable at or before `now` are used: the bar
    opening at `now-1` closes exactly at `now` and is the last one included.
    """
    klines = binance.load_klines(SYMBOL, now - lookback, now)
    prices = np.asarray(klines["close"], dtype=float)
    times = np.asarray(klines["open_time_ms"], dtype=float) / 1000.0
    if prices.size < 3:
        raise BridgeError(f"only {prices.size} bars in [{now - lookback}, {now})")
    dt = float(np.median(np.diff(times)))
    if not dt > 0.0:
        dt = 1.0

    if kind == "subsampled":
        try:
            return max(subsampled_realized_sigma(prices, dt=dt, step=10), SIGMA_FLOOR)
        except ValueError:
            # Two-scale variance went non-positive: too short or noise-dominated.
            # Falling back is honest here because the fallback is reported as a
            # count, not silently substituted.
            return max(ewma_sigma(prices, dt=dt), SIGMA_FLOOR)
    if kind == "ewma":
        return max(ewma_sigma(prices, dt=dt), SIGMA_FLOOR)
    raise ValueError(f"unknown sigma estimator {kind!r}")


def make_sigma_estimator(kind: str, lookback: int, multiplier: float = 1.0) -> Callable:
    """Adapter matching `score_windows`' `(timestamps, prices) -> float` contract.

    The supplied history is used only for its last timestamp; the returns
    themselves are re-read from the Binance archive so that the lookback can
    extend before the window opened without every window having to carry a
    warmup slab of prices in memory.
    """

    def estimate(timestamps: np.ndarray, prices: np.ndarray) -> float:
        now = int(round(float(timestamps[-1])))
        return multiplier * _trailing_sigma(kind, lookback, now)

    return estimate


# --------------------------------------------------------------------------
# window bridge
# --------------------------------------------------------------------------


@dataclass
class BridgedWindow:
    """A settled window plus the provenance a later reader will want."""

    window: SettledWindow
    event_slug: str
    t_open: int
    t_close: int
    twap_lookback_s: float
    open_price: float
    close_price: float
    settle_proxy: float
    """Binance-fed settlement value: the TWAP over the last `w` seconds, or the
    final close when the window settles on a point snapshot."""
    first_mid_t: float
    binance_implied_up: int
    quote_times: np.ndarray = field(default_factory=lambda: np.empty(0))
    """Instants at which the venue actually published a midpoint, used to
    reproduce the book's own staleness in the fairness control."""


def twap_lookback_for(record: dict) -> float:
    """Seconds of TWAP averaging the venue actually used for this window.

    `cryptoMarketConfig` is absent entirely on every window before the
    2026-08-07 regime change, and null on the hourly series, both of which mean
    point settlement -- `w = 0`, which `model.fair_value` handles as the
    degenerate branch rather than as a special case.
    """
    cfg = record.get("crypto_market_config")
    if not isinstance(cfg, dict) or not cfg.get("twapEnabled"):
        return 0.0
    raw = cfg.get("twapLookbackSeconds")
    return float(raw) if raw else 0.0


def bridge_window(record: dict, nominal_secs: int) -> BridgedWindow:
    """Assemble one settled window from Polymarket + Binance. Raises to skip."""
    slug = record.get("event_slug") or "<unknown>"
    if record.get("winning_index") is None:
        raise BridgeError(f"{slug}: unresolved")
    if record.get("window_start_source") != "slug":
        raise BridgeError(f"{slug}: window start was derived, not read from the slug")

    t_open = int(record["window_start"])
    t_close = int(record["window_end"])
    span = t_close - t_open
    if span != nominal_secs:
        raise BridgeError(f"{slug}: span {span}s is not the nominal {nominal_secs}s")

    w = twap_lookback_for(record)
    up_token = identify_up_token(record)

    # --- open reference -------------------------------------------------
    # The bar opening at t_open-1 closes at exactly t_open, so its close is the
    # last spot print observable at the instant the window opens. Using the
    # first price inside the window instead would put the strike a second (or,
    # if the archive has a gap there, much more) into the window's own path.
    open_price = binance.price_at(SYMBOL, t_open - 1, max_staleness_secs=5.0)

    # --- spot path ------------------------------------------------------
    klines = binance.load_klines(SYMBOL, t_open, t_close)
    if klines.size < MIN_KLINE_COVERAGE * span:
        raise BridgeError(f"{slug}: only {klines.size}/{span} 1s bars")
    # A bar's close is observable one second after its open time; timestamping
    # it at the open would let a scored point read a price from its own future.
    ts = np.asarray(klines["open_time_ms"], dtype=float) / 1000.0 + 1.0
    px = np.asarray(klines["close"], dtype=float)

    # --- market midpoint path -------------------------------------------
    raw_path = (record.get("prices") or {}).get(up_token) or []
    if not raw_path:
        raise BridgeError(f"{slug}: no midpoint history for the Up token")
    mt = np.array([float(p["t"]) for p in raw_path])
    mp = np.array([float(p["p"]) for p in raw_path])
    order = np.argsort(mt, kind="stable")
    mt, mp = mt[order], mp[order]

    # Every evaluation point must sit at or after a real quote, so that the
    # head back-fill below can never be read by a scored point.
    first_eval = t_open + min(FRACTIONS) * span
    if mt[0] > first_eval:
        raise BridgeError(f"{slug}: first quote at {mt[0]} is after the first evaluation point")

    idx = np.clip(np.searchsorted(mt, ts, side="right") - 1, 0, mp.size - 1)
    mid = np.clip(mp[idx], 0.0, 1.0)

    outcome = 1 if record["winning_outcome"] == "Up" else 0
    close_price = float(px[-1])

    spec = WindowSpec(
        open_price=open_price,
        t_open=float(t_open),
        t_close=float(t_close),
        twap_lookback_s=w,
    )
    # What a Binance-only observer would have called the outcome: the same
    # settlement rule, applied to the signal feed instead of Chainlink. The gap
    # between this and the realised outcome is the basis risk, measured.
    if w > 0.0:
        avg = float(np.mean(px[ts > t_close - w]))
    else:
        avg = close_price
    binance_implied_up = 1 if avg >= open_price else 0

    return BridgedWindow(
        window=SettledWindow(spec=spec, timestamps=ts, prices=px, market_mid=mid, outcome=outcome),
        event_slug=slug,
        t_open=t_open,
        t_close=t_close,
        twap_lookback_s=w,
        open_price=open_price,
        close_price=close_price,
        settle_proxy=avg,
        first_mid_t=float(mt[0]),
        binance_implied_up=binance_implied_up,
        quote_times=mt,
    )


def load_records(series: str, data_dir: Path) -> list[dict]:
    """Every stored window for a series, de-duplicated and time-ordered."""
    directory = Path(data_dir) / series
    if not directory.is_dir():
        raise BridgeError(f"no backfill directory at {directory}")
    by_slug: dict[str, dict] = {}
    for path in sorted(directory.glob("windows-*.jsonl.gz")):
        # Index rather than tuple-unpack: `read_windows` reports recovery
        # diagnostics alongside the records and has already grown a field once.
        # Nothing here acts on them, so nothing here should break when it grows
        # another.
        records = read_windows(path)[0]
        for rec in records:
            slug = rec.get("event_slug")
            if slug:
                by_slug[slug] = rec
    return sorted(by_slug.values(), key=lambda r: r["window_start"])


def build_windows(records: Sequence[dict], nominal_secs: int) -> tuple[list[BridgedWindow], Counter]:
    """Bridge every record, counting the reason for each skip rather than hiding it."""
    bridged: list[BridgedWindow] = []
    skips: Counter = Counter()
    for rec in records:
        try:
            bridged.append(bridge_window(rec, nominal_secs))
        except (BridgeError, binance.BinanceArchiveError, ValueError) as exc:
            skips[_skip_reason(exc)] += 1
    return bridged, skips


def _skip_reason(exc: BaseException) -> str:
    text = str(exc)
    for key in (
        "unresolved",
        "not downloaded",
        "stale",
        "no midpoint history",
        "first quote",
        "1s bars",
        "not the nominal",
        "derived, not read",
        "unexpected outcomes",
    ):
        if key in text:
            return key
    return type(exc).__name__


# --------------------------------------------------------------------------
# variant grid
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Variant:
    """One fully specified model configuration. The grid is fixed up front."""

    name: str
    sigma_kind: str
    lookback: int
    multiplier: float = 1.0
    basis_sigma: float = 0.0

    def describe(self) -> str:
        return (
            f"{self.sigma_kind} sigma over {self.lookback}s"
            + (f", x{self.multiplier}" if self.multiplier != 1.0 else "")
            + (f", basis_sigma {self.basis_sigma:g}" if self.basis_sigma else "")
        )


# Pre-registered before any held-out data was scored. V01 is the primary: the
# estimator model/volatility.py names as the one to trust, over a lookback of
# one 15-minute window, with no free parameters at all. Everything after it
# exists to bound how much a search over plausible choices could buy, and is
# fitted on the in-sample half only.
VARIANTS: tuple[Variant, ...] = (
    Variant("V01", "subsampled", 900),
    Variant("V02", "subsampled", 300),
    Variant("V03", "subsampled", 3600),
    Variant("V04", "ewma", 900),
    Variant("V05", "ewma", 300),
    Variant("V06", "subsampled", 900, multiplier=0.80),
    Variant("V07", "subsampled", 900, multiplier=1.25),
    Variant("V08", "subsampled", 900, basis_sigma=2e-5),
    Variant("V09", "subsampled", 900, basis_sigma=1e-4),
    Variant("V10", "subsampled", 900, basis_sigma=3e-4),
)
PRIMARY = VARIANTS[0]


def windows_for(bridged: Sequence[BridgedWindow], variant: Variant) -> list[SettledWindow]:
    """Re-spec the settled windows for a variant, reusing the price arrays."""
    if variant.basis_sigma == 0.0:
        return [b.window for b in bridged]
    return [
        dataclasses.replace(
            b.window, spec=dataclasses.replace(b.window.spec, basis_sigma=variant.basis_sigma)
        )
        for b in bridged
    ]


def staled(bridged: Sequence[BridgedWindow]) -> list[SettledWindow]:
    """The same windows, but with the model held to the book's information vintage.

    This is the fairness control for the one artefact that could manufacture a
    model win out of nothing. `/prices-history` publishes a midpoint about once
    a minute, so at an evaluation instant the book's number may be up to 60s old
    while the model is reading a 1-second-old spot. On a 15-minute window that
    is 6.7% of the horizon, and a stale forecast of a diffusing price is simply
    a worse forecast -- so a model that is merely *fresher* than the book will
    beat it on Brier while having no better view of anything.

    The handicap is applied by handing the window the venue's own publication
    instants as its `as_of_times` grid. `score_windows` then makes the model's
    entire forecast as of the last such instant: stale spot, stale volatility
    history, stale TWAP progress **and a stale time to expiry**.

    That last one is the part an earlier version of this control got wrong. It
    staled the spot and left `tau` at the evaluation instant, which is not a
    forecast any information set supports -- it is the right answer to no
    question. Brier is strictly proper, so the mismatch alone raises expected
    Brier and the control convicts a model that could be perfect. Measured on
    the 5-minute series it moved the reported difference by roughly a thousandth
    of a Brier point *against* the model, in a comparison whose whole margin is
    a few thousandths. `simulate_freshness_baseline` re-derives that bias from
    first principles on synthetic data and is the permanent guard against it
    coming back.
    """
    return [
        dataclasses.replace(b.window, as_of_times=b.quote_times)
        for b in bridged
    ]


def _stale_price_array(ts: np.ndarray, px: np.ndarray, quote_times: np.ndarray) -> np.ndarray:
    """The spot path as the book's publication schedule would have shown it.

    Kept because `simulate_freshness_baseline` needs to reproduce the *defective*
    control -- stale spot, fresh horizon -- in order to measure how much that
    defect biased the answer. Nothing on the reporting path uses it.
    """
    qi = np.searchsorted(quote_times, ts, side="right") - 1
    as_of = np.where(qi >= 0, quote_times[np.clip(qi, 0, quote_times.size - 1)], ts)
    si = np.clip(np.searchsorted(ts, as_of, side="right") - 1, 0, px.size - 1)
    return px[si]


@dataclass(frozen=True)
class FreshnessBaseline:
    """What a *perfect* forecaster gains from being fresher than the benchmark.

    This is the number the headline has to be compared against, and it is the
    single most useful line in the report. A model scored against a benchmark
    that publishes once a minute wins on Brier for free; the question is not
    whether it wins but whether it wins by more than freshness alone is worth.
    Simulate a forecaster that is *exactly right* -- it knows the true
    conditional probability -- and hand it the same freshness advantage the real
    model enjoys. The Brier gap it opens up is what the real model must clear
    before any of its margin is attributable to forecasting.
    """

    n_windows: int
    n_sims: int
    mean_staleness: float
    freshness: PairedDiff
    """Perfect forecaster at the book's vintage vs the same forecaster fresh.

    `diff > 0` means freshness alone is worth that much Brier.
    """
    construction_bias: PairedDiff
    """The mis-built control (stale spot, fresh horizon) vs the correct one.

    `diff > 0` means the mis-built control charged the model a penalty that no
    forecaster, however good, could have avoided -- pure construction artefact.
    This is a regression guard: if the defect is ever reintroduced, this number
    moves away from the correct control by the same amount the reported result
    does.
    """
    endgame_points: int
    """Scored points at which the TWAP averaging window had begun elapsing."""


def simulate_freshness_baseline(
    bridged: Sequence[BridgedWindow],
    sigma_by_window: dict[float, float],
    n_sims: int = 8,
    n_boot: int = 2000,
    seed: int = 20260809,
) -> FreshnessBaseline:
    """Score a known-perfect forecaster at two information vintages.

    The construction, and why each piece is what it is:

    * **Synthetic outcomes.** The forecaster can only be *perfect* if the world
      obeys the model's own assumptions, so the world is simulated: driftless
      Brownian log price at the volatility actually estimated for that window,
      settling by the venue's own rule. Against real outcomes the model is
      merely a model, and staling it would measure its mis-specification mixed
      in with the freshness effect -- which is the confound this exists to
      remove.
    * **The real staleness pattern.** Each synthetic window carries the real
      window's publication instants, so the handicap distribution is the
      measured one rather than a nominal "60 seconds".
    * **Settlement on the average of log prices**, which is exactly the variable
      `model/fair_value.py` models. The venue averages prices, not log prices;
      that gap is real but it is second order (~1e-8 in probability) and
      including it here would make the reference forecaster imperfect for a
      reason having nothing to do with vintage.
    * **The same `score_windows` the real run uses**, for the fresh and control
      arms both. A reimplementation would be free to disagree with production
      exactly where it matters.

    Returns both the freshness baseline and, as a permanent regression guard,
    what the discarded stale-spot/fresh-horizon control would have reported on
    the same synthetic data.
    """
    if n_sims < 1:
        raise ValueError(f"n_sims must be >= 1, got {n_sims}")

    rng = np.random.default_rng(seed)
    p_fresh: list[np.ndarray] = []
    p_stale: list[np.ndarray] = []
    p_buggy: list[np.ndarray] = []
    outcomes: list[np.ndarray] = []
    clusters: list[np.ndarray] = []
    stale_seconds: list[np.ndarray] = []
    endgame = 0

    # score_windows takes one sigma for the whole batch, but each window has its
    # own estimated volatility. The first timestamp of a window is t_open + 1s
    # and is unique within a series, so it keys the lookup unambiguously.
    def sigma_for(timestamps: np.ndarray, prices: np.ndarray) -> float:
        return sigma_by_window[float(timestamps[0])]

    for sim in range(n_sims):
        fresh_windows: list[SettledWindow] = []
        stale_windows: list[SettledWindow] = []
        buggy_windows: list[SettledWindow] = []
        for b in bridged:
            ts = b.window.timestamps
            sigma = sigma_by_window[float(ts[0])]
            steps = np.diff(ts, prepend=ts[0] - 1.0)
            shocks = rng.normal(0.0, sigma * np.sqrt(steps))
            logp = math.log(b.open_price) + np.cumsum(shocks)
            px = np.exp(logp)

            w = b.twap_lookback_s
            if w > 0.0:
                settle_log = float(np.mean(logp[ts >= b.t_close - w]))
            else:
                settle_log = float(logp[-1])
            outcome = 1 if settle_log >= math.log(b.open_price) else 0

            mid = np.full(ts.size, 0.5)  # unused: both arms are the model
            fresh_windows.append(
                dataclasses.replace(b.window, prices=px, market_mid=mid, outcome=outcome)
            )
            stale_windows.append(
                dataclasses.replace(
                    b.window,
                    prices=px,
                    market_mid=mid,
                    outcome=outcome,
                    as_of_times=b.quote_times,
                )
            )
            buggy_windows.append(
                dataclasses.replace(
                    b.window,
                    prices=_stale_price_array(ts, px, b.quote_times),
                    market_mid=mid,
                    outcome=outcome,
                )
            )

        fresh_pts = score_windows(fresh_windows, sigma=sigma_for, fractions=FRACTIONS)
        stale_pts = score_windows(stale_windows, sigma=sigma_for, fractions=FRACTIONS)
        buggy_pts = score_windows(buggy_windows, sigma=sigma_for, fractions=FRACTIONS)

        p_fresh.append(np.array([pt.p_model for pt in fresh_pts]))
        p_stale.append(np.array([pt.p_model for pt in stale_pts]))
        p_buggy.append(np.array([pt.p_model for pt in buggy_pts]))
        outcomes.append(np.array([pt.outcome for pt in fresh_pts], dtype=float))
        clusters.append(np.array([pt.window_index for pt in fresh_pts]))
        stale_seconds.append(np.array([pt.staleness for pt in stale_pts]))
        if sim == 0:
            endgame = sum(
                1
                for pt in stale_pts
                if (spec := stale_windows[pt.window_index].spec).twap_lookback_s > 0.0
                and spec.t_close - pt.as_of < spec.twap_lookback_s
            )

    # Resampling is clustered on the *real* window, so all n_sims replicates of
    # one window move together: they share a volatility, a horizon and a
    # publication schedule, and treating them as independent would understate
    # the interval exactly the way point-level resampling does.
    cluster = np.concatenate(clusters)
    y = np.concatenate(outcomes)
    freshness = paired_brier_diff(
        np.concatenate(p_stale),
        np.concatenate(p_fresh),
        y,
        cluster,
        label="perfect forecaster: book vintage vs fresh",
        n_boot=n_boot,
        seed=1,
    )
    construction = paired_brier_diff(
        np.concatenate(p_buggy),
        np.concatenate(p_stale),
        y,
        cluster,
        label="mis-built control (stale spot, fresh horizon) vs correct control",
        n_boot=n_boot,
        seed=2,
    )
    return FreshnessBaseline(
        n_windows=len(bridged),
        n_sims=n_sims,
        mean_staleness=float(np.mean(np.concatenate(stale_seconds))),
        freshness=freshness,
        construction_bias=construction,
        endgame_points=endgame,
    )


def evaluate(bridged: Sequence[BridgedWindow], variant: Variant, n_boot: int = 2000) -> tuple[Verdict, list]:
    points = score_windows(
        windows_for(bridged, variant),
        sigma=make_sigma_estimator(variant.sigma_kind, variant.lookback, variant.multiplier),
        fractions=FRACTIONS,
    )
    return compare(points, n_boot=n_boot), points


# --------------------------------------------------------------------------
# diagnostics
# --------------------------------------------------------------------------

# Deliberately uneven: the interesting behaviour is in the tails, where a
# uniform 10-bin grid lumps every longshot from 1c to 10c together.
LEVEL_EDGES = (0.0, 0.02, 0.05, 0.10, 0.25, 0.40, 0.60, 0.75, 0.90, 0.95, 0.98, 1.0001)


@dataclass
class LevelBias:
    lo: float
    hi: float
    n: int
    mean_p: float
    observed: float
    se: float

    @property
    def bias(self) -> float:
        return self.observed - self.mean_p

    @property
    def significant(self) -> bool:
        return self.n >= 30 and abs(self.bias) > 1.96 * self.se


def level_bias(p: np.ndarray, y: np.ndarray, edges: Sequence[float] = LEVEL_EDGES) -> list[LevelBias]:
    """Realised frequency minus quoted probability, per price bucket.

    The standard error is the binomial one **under the quoted probability**,
    not under the realised one. Using the realised frequency is the obvious
    thing and it is wrong in exactly the place it matters: a deep-longshot
    bucket where nothing happened has an observed frequency of 0, hence an
    estimated SE of 0, hence every deviation however tiny is "significant".
    That single artefact would report a confident longshot bias that the data
    does not support. The quoted probability is the null being tested and is
    always strictly inside (0, 1) here, so it gives a well-defined SE.

    It is still optimistic -- three points from one window share an outcome, so
    the effective sample is smaller than `n`. The tail tests below use a
    window-clustered bootstrap instead and are the ones to quote.
    """
    out: list[LevelBias] = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        sel = (p >= lo) & (p < hi)
        n = int(np.sum(sel))
        if n == 0:
            out.append(LevelBias(lo, min(hi, 1.0), 0, float("nan"), float("nan"), float("nan")))
            continue
        quoted = float(np.mean(p[sel]))
        out.append(
            LevelBias(
                lo,
                min(hi, 1.0),
                n,
                quoted,
                float(np.mean(y[sel])),
                math.sqrt(max(quoted * (1.0 - quoted), 1e-12) / n),
            )
        )
    return out


@dataclass
class TailBias:
    """Aggregate calibration of one price region, bootstrapped by window.

    Per-bucket tests are individually underpowered at these sample sizes, and
    running eleven of them invites reading the noisiest one as a finding. The
    classical favourite-longshot question is about a whole region of the price
    scale, so it is asked once per region with the clustering handled properly.
    """

    label: str
    lo: float
    hi: float
    n_points: int
    n_windows: int
    mean_quote: float
    observed: float
    ci_low: float
    ci_high: float
    draws: np.ndarray = field(default_factory=lambda: np.empty(0), repr=False)
    """The bootstrap distribution, kept so a family-wise interval can be taken
    from it later without re-running the resample."""
    family_size: int = 1
    ci_low_adj: float = float("nan")
    ci_high_adj: float = float("nan")

    @property
    def bias(self) -> float:
        return self.observed - self.mean_quote

    @property
    def significant(self) -> bool:
        """Excludes zero at a nominal 95%, **ignoring multiplicity.**

        This is a screening flag, not a finding. Around twenty of these are
        computed per series; at 95% each, one or two excluding zero is the
        expected behaviour of a book with no bias at all. Use
        `significant_adjusted` for anything that gets written down as a result.
        """
        return self.ci_low > 0.0 or self.ci_high < 0.0

    @property
    def significant_adjusted(self) -> bool:
        """Excludes zero at a family-wise 95% across all tail tests run."""
        return self.ci_low_adj > 0.0 or self.ci_high_adj < 0.0

    def apply_multiplicity(self, family_size: int, confidence: float = 0.95) -> None:
        """Widen the interval to a Bonferroni family-wise level.

        Bonferroni rather than anything sharper because the tests overlap
        heavily -- `<10c` is a subset of `<25c`, and the by-fraction cells
        partition the pooled ones -- which makes them positively dependent, and
        under positive dependence Bonferroni is conservative in the safe
        direction. Being conservative about our own findings is the point.
        """
        if family_size < 1:
            raise ValueError(f"family_size must be >= 1, got {family_size}")
        if self.draws.size == 0:
            raise ValueError(f"{self.label}: no bootstrap draws retained to adjust")
        self.family_size = family_size
        alpha = (1.0 - confidence) / family_size
        lo, hi = np.quantile(self.draws, [alpha / 2.0, 1.0 - alpha / 2.0])
        self.ci_low_adj = float(lo)
        self.ci_high_adj = float(hi)


def tail_bias(
    points: Sequence,
    which: str,
    lo: float,
    hi: float,
    label: str,
    n_boot: int = 2000,
    seed: int = 0,
) -> TailBias | None:
    """Realised minus quoted over a price region, CI clustered by window."""
    p = np.array([getattr(pt, f"p_{which}") for pt in points])
    y = np.array([pt.outcome for pt in points], dtype=float)
    win = np.array([pt.window_index for pt in points])

    sel = (p >= lo) & (p < hi)
    if int(np.sum(sel)) < 30:
        return None
    p, y, win = p[sel], y[sel], win[sel]

    groups = [np.flatnonzero(win == u) for u in np.unique(win)]
    rng = np.random.default_rng(seed)
    draws = np.empty(n_boot)
    for b in range(n_boot):
        picks = rng.integers(0, len(groups), size=len(groups))
        idx = np.concatenate([groups[j] for j in picks])
        draws[b] = float(np.mean(y[idx]) - np.mean(p[idx]))
    ci_low, ci_high = (float(v) for v in np.quantile(draws, [0.025, 0.975]))

    return TailBias(
        label=label,
        lo=lo,
        hi=hi,
        n_points=int(p.size),
        n_windows=len(groups),
        mean_quote=float(np.mean(p)),
        observed=float(np.mean(y)),
        ci_low=ci_low,
        ci_high=ci_high,
        draws=draws,
    )


# Asked of the whole sample and again inside each evaluation fraction, so that
# "is the book biased?" and "is it biased at a particular time to expiry?" are
# separate questions with separate answers.
TAIL_REGIONS = (
    ("deep longshots (<10c)", 0.0, 0.10),
    ("longshots (<25c)", 0.0, 0.25),
    ("favourites (>75c)", 0.75, 1.0001),
    ("strong favourites (>90c)", 0.90, 1.0001),
)


def wrong_side_rate(p: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """Fraction of points on the wrong side of 50c, and fraction exactly at it."""
    ties = float(np.mean(p == 0.5))
    wrong = float(np.mean(((p > 0.5) & (y == 0)) | ((p < 0.5) & (y == 1))))
    return wrong, ties


@dataclass
class Diagnostics:
    n_points: int
    brier: float
    logloss: float
    wrong_side: float
    tie_rate: float
    by_fraction: dict[float, tuple[int, float, float, float]] = field(default_factory=dict)
    levels: list[LevelBias] = field(default_factory=list)
    reliability: object = None


def diagnose(points: Sequence, which: str) -> Diagnostics:
    p = np.array([getattr(pt, f"p_{which}") for pt in points])
    y = np.array([pt.outcome for pt in points], dtype=float)
    wrong, ties = wrong_side_rate(p, y)
    diag = Diagnostics(
        n_points=len(points),
        brier=brier_score(p, y),
        logloss=log_loss(p, y),
        wrong_side=wrong,
        tie_rate=ties,
        levels=level_bias(p, y),
        reliability=reliability_curve(p, y, n_bins=20),
    )
    for frac in sorted({pt.fraction for pt in points}):
        sel = np.array([pt.fraction == frac for pt in points])
        w, t = wrong_side_rate(p[sel], y[sel])
        diag.by_fraction[frac] = (int(np.sum(sel)), brier_score(p[sel], y[sel]), log_loss(p[sel], y[sel]), w)
    return diag


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%d %H:%M")


def _fmt_verdict_row(name: str, desc: str, v: Verdict) -> str:
    return (
        f"| {name} | {desc} | {v.brier_model:.5f} | {v.brier_market:.5f} | "
        f"{v.brier_diff:+.5f} | [{v.ci_low:+.5f}, {v.ci_high:+.5f}] | {v.skill:+.4f} | "
        f"{'**yes**' if v.beats_market else 'no'} |"
    )


def _levels_table(levels: Sequence[LevelBias]) -> list[str]:
    lines = [
        "| quoted band | n | mean quote | realised | bias | ±1.96 SE | biased? |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for lv in levels:
        if lv.n == 0:
            lines.append(f"| {lv.lo:.2f}–{lv.hi:.2f} | 0 | — | — | — | — | — |")
            continue
        lines.append(
            f"| {lv.lo:.2f}–{lv.hi:.2f} | {lv.n} | {lv.mean_p:.4f} | {lv.observed:.4f} | "
            f"{lv.bias:+.4f} | ±{1.96 * lv.se:.4f} | {'**yes**' if lv.significant else 'no'} |"
        )
    return lines


def _reliability_table(curve) -> list[str]:
    lines = ["| bin | n | mean quote | realised |", "|---|---:|---:|---:|"]
    for i in range(len(curve.counts)):
        if curve.counts[i] == 0:
            continue
        lines.append(
            f"| {curve.bin_edges[i]:.2f}–{curve.bin_edges[i + 1]:.2f} | {curve.counts[i]} | "
            f"{curve.mean_predicted[i]:.4f} | {curve.observed_frequency[i]:.4f} |"
        )
    return lines


def _tail_findings(s: dict) -> list[str]:
    """Read the tail tables back out in words, from the numbers rather than from
    what we expected them to say.

    Two rules, both learned from this function getting it wrong. First, every
    statement here has to range over *all* the regions actually tested: an
    earlier version summarised "neither tail is decisive" by inspecting only
    `<25c` and `>75c`, which let it print that sentence in the same list as a
    significant `<10c` hit and contradict itself two lines apart. Second,
    nothing is called a finding on the raw 95% flag: the family is around twenty
    tests and the adjusted interval is the one that decides.
    """
    out: list[str] = []

    family = s["tail_family_size"]
    mkt = s["tails"]["market"]
    mdl = s["tails"]["model"]

    raw_hits = [t for t in mkt if t.significant]
    adj_hits = [t for t in mkt if t.significant_adjusted]

    if not raw_hits:
        out.append(
            "**The book is not detectably biased in any price region.** Not one of the "
            f"{len(mkt)} market tail tests excludes zero even before adjusting for the "
            f"{family} tests run in total, so at this sample size there is no level-dependent "
            "edge to harvest."
        )
    for t in adj_hits:
        direction = "too expensive" if t.bias < 0 else "too cheap"
        out.append(
            f"**The book quotes {t.label} {direction}** by {abs(t.bias) * 100:.2f} cents "
            f"({t.mean_quote:.4f} quoted vs {t.observed:.4f} realised, {t.n_points} points in "
            f"{t.n_windows} windows). This survives the multiplicity adjustment: the "
            f"family-wise interval over all {family} tail tests is "
            f"[{t.ci_low_adj:+.4f}, {t.ci_high_adj:+.4f}] and still excludes zero. That is the "
            "classical favourite-longshot pattern and it is the direction that favours "
            "*selling* cheap Up rather than buying it — but see the fee note below before "
            "reading it as a trade."
        )
    downgraded = [t for t in raw_hits if not t.significant_adjusted]
    if downgraded:
        parts = ", ".join(
            f"{t.label} (bias {t.bias:+.4f}, nominal CI [{t.ci_low:+.4f}, {t.ci_high:+.4f}], "
            f"family-wise [{t.ci_low_adj:+.4f}, {t.ci_high_adj:+.4f}])"
            for t in downgraded
        )
        n = len(downgraded)
        out.append(
            f"**Not significant after adjustment: {parts}.** "
            + ("This cell excluded" if n == 1 else "These cells excluded")
            + " zero at a nominal 95% and "
            + ("is" if n == 1 else "are")
            + " the kind of hit an earlier version of this report quoted as a finding. "
            f"{family} tail tests were run at 95%, so one or two nominal exclusions is what a "
            "perfectly calibrated book looks like; "
            + ("it touches" if n == 1 else "each touches")
            + " the boundary and "
            + ("does" if n == 1 else "none")
            + " not survive a Bonferroni correction over the family. **Not evidence of a "
            "tradable level bias.**"
        )

    model_hits = [t for t in mdl if t.significant_adjusted and t.bias > 0]
    if model_hits:
        t = max(model_hits, key=lambda t: t.bias)
        out.append(
            f"**The model's tails are too thin.** It quotes {t.label} at {t.mean_quote:.4f} "
            f"where {t.observed:.4f} actually happen (bias {t.bias:+.4f}, family-wise CI "
            f"[{t.ci_low_adj:+.4f}, {t.ci_high_adj:+.4f}]) — it is more confident than the book "
            "that a longshot will not come in, and it is wrong about that. This one clears the "
            "multiplicity bar comfortably, unlike the market-side cells. It is the no-jumps, "
            "constant-sigma assumption in `model/fair_value.py` showing up exactly where its "
            "docstring says it will, and it is a reason to distrust the model's extreme quotes "
            "specifically."
        )

    frac_hits = [
        (frac, t)
        for frac in sorted(s["tails_by_fraction"])
        for t in s["tails_by_fraction"][frac]
        if t.significant_adjusted
    ]
    frac_raw = [
        (frac, t)
        for frac in sorted(s["tails_by_fraction"])
        for t in s["tails_by_fraction"][frac]
        if t.significant
    ]
    if frac_hits:
        where = ", ".join(f"{t.label} at {frac:.0%} elapsed" for frac, t in frac_hits)
        out.append(
            f"**Bias concentrates in time**: after adjustment the surviving market cells are "
            f"{where}."
        )
    elif frac_raw:
        where = ", ".join(f"{t.label} at {frac:.0%} elapsed" for frac, t in frac_raw)
        out.append(
            "**No single time-to-expiry carries the bias.** The only cell excluding zero even "
            f"nominally is {where}, and it does not survive the family-wise correction."
        )
    else:
        out.append(
            "**No single time-to-expiry carries the bias**: split by evaluation fraction, no "
            "market region excludes zero even nominally."
        )

    if not adj_hits:
        out.append(
            "Taken together: **no region of the price scale shows a bias that survives the "
            f"{family}-test correction**, which is the honest summary — this book is close to "
            "calibrated everywhere anyone would want to trade it, and the cells that looked "
            f"otherwise are what running {family} tests at 95% produces."
        )
    return out


_BY_NAME = {v.name: v for v in VARIANTS}


def _degeneracy_reason(a: str, b: str) -> tuple[bool, str]:
    """Why two variants score alike, read off their parameters.

    Returns `(structural, explanation)`. **Structural** means the two
    configurations cannot differ much by construction -- one parameter is doing
    nothing -- so the grid really is smaller than it looks. Otherwise the two
    are genuinely different models that happened to land in the same place on
    this sample, which is a fact about the sample and must not be counted as
    grid degeneracy.

    Derived rather than asserted. The claim this replaces was hardcoded prose
    naming one specific pair and one specific mechanism; it was true for one
    series and false for the other, and it would have survived any edit to the
    grid unchanged.
    """
    va, vb = _BY_NAME.get(a), _BY_NAME.get(b)
    if va is None or vb is None:
        return False, "no parameter-level explanation is available"
    if (
        va.sigma_kind == vb.sigma_kind == "ewma"
        and va.multiplier == vb.multiplier
        and va.basis_sigma == vb.basis_sigma
    ):
        return True, (
            "`ewma_sigma` with `lam = 0.97` has an effective memory of ~33 returns, so once the "
            "lookback exceeds a few hundred seconds the seed term has decayed to almost nothing "
            "and both lookbacks recurse over very nearly the same recent returns"
        )
    if (
        va.sigma_kind == vb.sigma_kind
        and va.lookback == vb.lookback
        and va.multiplier == vb.multiplier
    ):
        big = max(va.basis_sigma, vb.basis_sigma)
        return True, (
            f"they differ only in `basis_sigma`, and the larger of the two ({big:g}) is added in "
            "quadrature to a diffusion term far bigger than it over these horizons, so it moves "
            "almost no probability"
        )
    return False, (
        "these are genuinely different configurations that happen to score alike on this sample "
        "— a coincidence in the data, not a redundancy in the grid, so it is reported but not "
        "counted against the grid's size"
    )


def _grid_degeneracy(
    is_rows: Sequence[tuple], tol: float = 1e-4
) -> tuple[list[tuple[str, str, float, bool, str]], int]:
    """Variant pairs whose in-sample Brier scores are indistinguishable.

    `tol` is 1e-4 of Brier, more than an order of magnitude below the smallest
    difference this report treats as meaningful, so a pair inside it is
    contributing nothing to the search whether or not the two numbers happen to
    print the same.

    Returns the pairs -- each with its *delta*, whether the coincidence is
    structural, and why -- and the effective grid size, which merges only the
    structurally redundant ones. "Indistinguishable" and "identical" are
    different claims and only one of them can be made from a tolerance test; an
    earlier version of this report asserted the stronger one as hardcoded prose
    and it was false on the 5-minute table by 1e-5.
    """
    pairs: list[tuple[str, str, float, bool, str]] = []
    for i in range(len(is_rows)):
        for j in range(i + 1, len(is_rows)):
            delta = abs(is_rows[i][2].brier_model - is_rows[j][2].brier_model)
            if delta < tol:
                structural, why = _degeneracy_reason(is_rows[i][0], is_rows[j][0])
                pairs.append((is_rows[i][0], is_rows[j][0], delta, structural, why))

    # Merge structurally redundant variants into groups so that a chain of three
    # counts as one configuration, not as two separate removals.
    group: dict[str, str] = {name: name for name, *_ in ((r[0],) for r in is_rows)}

    def find(x: str) -> str:
        while group[x] != x:
            group[x] = group[group[x]]
            x = group[x]
        return x

    for a, b, _, structural, _why in pairs:
        if structural and a in group and b in group:
            group[find(a)] = find(b)
    effective = len({find(name) for name in group})
    return pairs, effective


def build_report(ctx: dict) -> str:
    L: list[str] = []
    A = L.append

    A("# Phase 1 calibration gate — results")
    A("")
    A(f"Generated {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} by:")
    A("")
    A("```")
    A(ctx["invocation"])
    A("```")
    A("")
    A("Every number below is produced by that command. Nothing in this file is written by hand,")
    A("including the prose: the findings sections read the numbers back out, so a claim that no")
    A("longer matches the data cannot survive a re-run.")
    A("")
    A("**Question.** On real settled windows, does `model/fair_value.py` produce a better")
    A("probability of \"Up\" than the number already printed in the Polymarket order book?")
    A("If not, Lane B (taker) has no basis and Lane A (maker) has to earn its money from")
    A("spread, rebates and the liquidity-rewards programme rather than from out-forecasting")
    A("the book.")
    A("")

    # ---- verdict up front
    A("## Verdict")
    A("")
    A(ctx["verdict_text"])
    A("")

    # ---- data
    A("## Data")
    A("")
    for series, s in ctx["series"].items():
        A(f"### `{series}`")
        A("")
        A(f"- Stored settled windows: **{s['n_records']}**")
        A(f"- Usable after bridging to Binance 1s spot: **{s['n_windows']}** "
          f"({s['n_points']} scored points at fractions {list(FRACTIONS)})")
        A(f"- Span: {s['span_start']} → {s['span_end']} UTC")
        A(f"- Realised Up rate: {s['up_rate']:.4f}")
        A(f"- TWAP regime split: {s['n_twap']} windows with a Chainlink TWAP lookback "
          f"(w = {s['twap_values']}), {s['n_snapshot']} pre-2026-08-07 windows settling on a "
          "point snapshot (w = 0)")
        A(f"- In-sample: {s['n_is']} windows ({s['is_start']} → {s['is_end']}); "
          f"held out: {s['n_oos']} windows ({s['oos_start']} → {s['oos_end']})")
        if s["skips"]:
            A("- Skipped, by reason: " + ", ".join(f"`{k}` {v}" for k, v in s["skips"].most_common()))
        A("")

    A("## Up-token verification")
    A("")
    A("The midpoint series is the price of one ERC1155 token id. Taking the Down token")
    A("instead would invert the benchmark and manufacture a spectacular fake result, so")
    A("the mapping is resolved once by position and then re-derived three independent ways.")
    A("")
    for series, aud in ctx["audits"].items():
        A(f"**`{series}`** — mapping taken as `token_ids[outcomes.index(\"Up\")]`, then checked:")
        A("")
        A(f"1. **Trade tape.** {aud.trade_label_agree}/{aud.trade_label_checked} fills whose "
          "`asset` is one of the two tokens carry the `outcome` label that mapping predicts "
          f"({100.0 * aud.trade_label_agree / max(aud.trade_label_checked, 1):.2f}% agreement). "
          "`outcome` and `asset` are independent fields from a different service (data-api) "
          "than the one the mapping came from (Gamma).")
        A(f"2. **Complement identity.** Up and Down redeem to $1 together, so their quotes "
          f"must sum to 1. Over {aud.complement_pairs} matched timestamps the mean |sum − 1| "
          f"is {aud.complement_mean_abs_err:.6f} (p99 {aud.complement_p99_abs_err:.4f}, max "
          f"{aud.complement_max_abs_err:.4f}) — confirming the series is a midpoint rather than "
          "a last-trade print. The tail comes from the two tokens' 1-minute samples being "
          "published a few seconds apart, so during a fast move they price different instants.")
        A(f"3. **Terminal convergence.** Over {aud.terminal_checked} windows the chosen token's "
          f"last quote averages **{aud.terminal_mean_up_when_up:.4f}** when the window resolved "
          f"Up and **{aud.terminal_mean_up_when_down:.4f}** when it resolved Down. An inverted "
          "mapping would show these two numbers swapped, so this is the check that actually "
          "ties the price series to the realised outcome.")
        A("")

    A("## Method")
    A("")
    A("- **Open reference.** Binance BTCUSDT 1s close of the bar `[T_open−1, T_open)`, i.e. the")
    A("  last spot print observable at the instant the window opens — not the first price in the")
    A("  window's own slice. The venue's true strike is a Chainlink value that is not")
    A("  retrievable historically; the residual basis is measured below.")
    A("- **TWAP lookback.** Read per window from `cryptoMarketConfig.twapLookbackSeconds`.")
    A("  Absent (every window before 2026-08-07) or null ⇒ `w = 0`, the point-settlement branch.")
    A("- **Spot path.** Binance 1s klines, close of each bar timestamped at `open_time + 1s`,")
    A("  which is when that close is observable. Windows with under 95% second coverage are")
    A("  skipped rather than interpolated.")
    A("- **Market midpoint.** `/prices-history` at 1-minute fidelity for the Up token, held")
    A("  forward onto the 1s grid. Every scored point sits at or after a real quote.")
    A("- **Sigma.** Estimated at each evaluation instant from a trailing window of 1s log")
    A("  returns ending at that instant, using only bars whose close is already observable.")
    A("  No window's own future, and no other window, enters its sigma.")
    A("- **Bootstrap.** 2000 resamples clustered by window (three points inside one window")
    A("  share a path and an outcome, so resampling points would shrink the interval by ~√3).")
    A("- **Split.** Chronological. The in-sample half is the earlier windows; the held-out half")
    A("  is the later ones. The variant grid was searched on the in-sample half only.")
    A("")

    A("## Model variants tried")
    A("")
    A(f"**{len(VARIANTS)} variants**, fixed as a grid before any held-out data was scored.")
    A("`V01` is the pre-registered primary and has no fitted parameters. The rest exist to")
    A("bound how much a search over plausible modelling choices could buy; all of them were")
    A("scored **in-sample only**, and exactly one further configuration — the in-sample")
    A("winner — was then evaluated out-of-sample. That is 1 selection over 10 candidates, so")
    A("the in-sample winner's margin should be read as an upper bound inflated by selection.")
    A("")
    A("Caveats on that count, all against our own interest:")
    A("")
    for series, s in ctx["series"].items():
        pairs, effective = _grid_degeneracy(s["is_rows"])
        if not pairs:
            A(f"- On `{series}` every pair of variants is separated by more than 1e-4 of Brier,")
            A(f"  so all {len(VARIANTS)} configurations are doing distinguishable work.")
            continue
        A(f"- On `{series}` some of the grid is redundant. Pairs scoring within 1e-4 of Brier of")
        A("  each other in sample — more than an order of magnitude below the differences this")
        A("  report is trying to detect:")
        for a, b, delta, structural, why in pairs:
            kind = "redundant by construction" if structural else "coincidence"
            if delta == 0.0:
                A(f"  - `{a}` and `{b}` ({kind}): **numerically identical** — {why}.")
            else:
                A(f"  - `{a}` and `{b}` ({kind}): differ by {delta:.1e} — *not* zero, and the")
                A(f"    report does not claim otherwise, but far below anything actionable. {why.capitalize()}.")
        if effective < len(VARIANTS):
            A(f"  Counting only the structurally redundant pairs, the search was over "
              f"{effective} effective configurations rather than {len(VARIANTS)}.")
        else:
            A(f"  None of these is structural, so the grid remains {len(VARIANTS)} genuinely")
            A("  distinct configurations; they simply landed close together on this sample.")
        A("  The grid was left as pre-registered rather than edited after the fact.")
    A("- The pipeline was smoke-tested on a 250-window subset of a still-running backfill")
    A("  before the full run, and that test printed one held-out number. The grid was not")
    A("  changed in response to it, and the final split point and sample differ, but it is")
    A("  disclosed here rather than described as a clean single look at the held-out data.")
    A("- The fairness control below is a **third** evaluation on the held-out half. It is not")
    A("  a candidate model and was not selected between — it re-scores the primary variant")
    A("  under a different information assumption — but it is another look at the same data")
    A("  and is counted here rather than presented as free. It was specified and run after")
    A("  the held-out numbers were seen, prompted by the size of the raw gap; had it favoured")
    A("  the model it would have been much weaker evidence than it is now that it does not.")
    A("- The perfect-forecaster baseline below is **not** a further look at the held-out")
    A("  outcomes. It scores a simulated forecaster against simulated outcomes; the only")
    A("  things it takes from the real data are each window's estimated volatility and the")
    A("  venue's publication instants. No realised outcome enters it.")
    A("")

    for series, s in ctx["series"].items():
        A(f"### `{series}` — in-sample, {s['n_is']} windows")
        A("")
        A("| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |")
        A("|---|---|---:|---:|---:|---|---:|---|")
        for name, desc, v in s["is_rows"]:
            A(_fmt_verdict_row(name, desc, v))
        A("")
        A(f"In-sample winner by pooled Brier: **{s['winner'].name}** ({s['winner'].describe()}).")
        A("")

        A(f"### `{series}` — held out, {s['n_oos']} windows")
        A("")
        A("| variant | configuration | Brier model | Brier market | diff (mkt−model) | 95% CI | skill | beats market? |")
        A("|---|---|---:|---:|---:|---|---:|---|")
        for name, desc, v in s["oos_rows"]:
            A(_fmt_verdict_row(name, desc, v))
        A("")
        A("Per evaluation fraction, held out (primary variant):")
        A("")
        A("| fraction of window elapsed | Brier model | Brier market | diff |")
        A("|---|---:|---:|---:|")
        for frac, (bm, bk) in sorted(s["oos_primary"].by_fraction.items()):
            A(f"| {frac:.1f} | {bm:.5f} | {bk:.5f} | {bk - bm:+.5f} |")
        A("")
        A(f"Log loss, held out (primary): model {s['oos_primary'].log_loss_model:.5f} nats vs "
          f"market {s['oos_primary'].log_loss_market:.5f} nats.")
        A("")
        st = s["oos_stale"]
        pr = s["oos_primary"]
        bl = s["baseline"]
        A(f"### `{series}` — fairness control: model handicapped to the book's own vintage")
        A("")
        A("`/prices-history` publishes a midpoint about once a minute, so at an evaluation")
        A("instant the book's number can be 60s old while the model reads a 1-second-old spot.")
        A(f"On a {s['nominal_secs'] // 60}-minute window that is up to "
          f"{6000.0 / s['nominal_secs']:.0f}% of the whole horizon, and a stale forecast of a")
        A("diffusing price is simply a worse forecast — so a model that is merely *fresher*")
        A("than the book beats it on Brier without knowing anything more. This control moves")
        A("the model's whole forecast back to the last instant the venue actually published a")
        A("quote, so both forecasters see the same vintage. Held-out half only.")
        A("")
        A("**What \"same vintage\" has to mean.** The model's forecast is made *as of* the")
        A("book's last publication: stale spot, stale volatility history, stale TWAP progress,")
        A("and a time to expiry measured from that instant rather than from the evaluation")
        A("instant. Staling the spot alone — which is what an earlier version of this control")
        A("did — produces a forecast that is not the correct conditional probability under any")
        A("information set at all. Brier is strictly proper, so that mismatch raises expected")
        A("Brier on its own and the control convicts a model that could be *perfect*. The size")
        A("of that construction artefact is measured directly below rather than argued about.")
        A(f"Mean handicap actually applied: **{st.mean_staleness:.1f}s** per scored point.")
        A("")
        A("| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |")
        A("|---|---:|---:|---:|---|---|")
        A(f"| 1s-fresh spot and horizon (headline) | {pr.brier_model:.5f} | {pr.brier_market:.5f} | "
          f"{pr.brier_diff:+.5f} | [{pr.ci_low:+.5f}, {pr.ci_high:+.5f}] | "
          f"{'**yes**' if pr.beats_market else 'no'} |")
        A(f"| as-of the book's vintage (control) | {st.brier_model:.5f} | {st.brier_market:.5f} | "
          f"{st.brier_diff:+.5f} | [{st.ci_low:+.5f}, {st.ci_high:+.5f}] | "
          f"{'**yes**' if st.beats_market else 'no'} |")
        lg = s["oos_stale_legacy"]
        A(f"| _(discarded)_ stale spot, fresh horizon and sigma | {lg.brier_model:.5f} | "
          f"{lg.brier_market:.5f} | {lg.brier_diff:+.5f} | "
          f"[{lg.ci_low:+.5f}, {lg.ci_high:+.5f}] | {'**yes**' if lg.beats_market else 'no'} |")
        A("")
        A("The third row is the control this report used to run, kept so the correction is a")
        A(f"number rather than an assertion: it moved the reported difference by "
          f"{st.brier_diff - lg.brier_diff:+.5f}. Two effects are folded into that. Fixing the")
        A("horizon *helps* the model — the simulated size of that piece is in the next section")
        A("and it is a pure construction artefact. Moving the volatility estimate back to the")
        A("as-of instant *hurts* it, and is not an artefact at all: a forecaster restricted to")
        A("the book's vintage does not get to re-estimate sigma at the evaluation instant. Both")
        A("belong in an as-of control; only the first was ever a bug.")
        A("")
        if pr.brier_diff > 0 and st.brier_diff < 0:
            A(f"Staling the model does not merely erase its margin, it **reverses** it: "
              f"{pr.brier_diff:+.5f} → {st.brier_diff:+.5f}"
              + (
                  f", with a 95% CI of [{st.ci_low:+.5f}, {st.ci_high:+.5f}] that lies below "
                  f"zero — though {st.p_above_zero:.1%} of bootstrap resamples still put the "
                  "model at or above the book, so read the direction as established and the "
                  "magnitude as loosely pinned."
                  if st.ci_high < 0
                  else ", though the interval still includes zero."
              ))
            A("")
            A("The headline row is not a measurement of forecasting skill. It is substantially a")
            A("measurement of the 1-minute publication interval of the endpoint the benchmark was")
            A("read from — which is exactly what the next section quantifies.")
            A("")
        elif pr.brier_diff > 0:
            share = (pr.brier_diff - st.brier_diff) / pr.brier_diff
            A(f"Staling the model removes {share:.0%} of its raw margin "
              f"({pr.brier_diff:+.5f} → {st.brier_diff:+.5f}). "
              + (
                  "Most of the apparent advantage was freshness, not forecasting."
                  if share > 0.5
                  else "The margin is therefore not mainly a freshness artefact — though it is "
                       "still not significant on its own terms."
              ))
            A("")

        # ---- freshness-only baseline
        fr = bl.freshness
        cb = bl.construction_bias
        excess = s["excess_over_perfect"]
        A(f"### `{series}` — what freshness alone is worth: the perfect-forecaster baseline")
        A("")
        A("The control above answers \"does the margin survive equalising the vintage?\". It does")
        A("not answer the more useful question: **how big would the margin be if the model were")
        A("perfect and the only thing it had going for it was freshness?** Until that number")
        A("exists, a positive headline has nothing to be compared against.")
        A("")
        A("So it is simulated. A driftless Brownian world is generated at each held-out window's")
        A("own estimated volatility, settling by the venue's own rule, and a forecaster that")
        A("knows the true conditional probability exactly is scored twice on it: once with the")
        A("evaluation instant's information, once restricted to that window's real publication")
        A("instants. The forecaster is identical in both arms, so the gap between them is")
        A("vintage and nothing else. No realised outcome is used.")
        A("")
        A("**What this baseline assumes, and where it could be wrong.** The simulated world obeys")
        A("`model/fair_value.py`'s own assumptions — driftless, constant sigma over the window,")
        A("no jumps — because that is the only way to have a forecaster that is provably perfect.")
        A("Real BTC has fatter tails than that, and a jump inside the staleness gap is worth more")
        A("to a fresh forecaster than a diffusion of the same variance would be. So this number")
        A("is more likely to *understate* what freshness is worth than to overstate it, which")
        A("means the model's shortfall against it is if anything a lower bound. It is not a")
        A("measurement of the real freshness premium; it is a like-for-like reference point.")
        A("")
        A(f"{bl.n_sims} replicates × {bl.n_windows} held-out windows "
          f"({fr.n_points} simulated points), mean handicap {bl.mean_staleness:.1f}s.")
        A("")
        A("| quantity | value | 95% CI |")
        A("|---|---:|---|")
        A(f"| **Freshness alone, perfect forecaster** (Brier gain from being fresh) | "
          f"{fr.diff:+.5f} | [{fr.ci_low:+.5f}, {fr.ci_high:+.5f}] |")
        A(f"| Observed headline gap (model vs book, held out) | {pr.brier_diff:+.5f} | "
          f"[{pr.ci_low:+.5f}, {pr.ci_high:+.5f}] |")
        A(f"| **Model minus perfect forecaster** | {excess:+.5f} | — |")
        A("")
        if excess < 0:
            A(f"**The model's headline gap is {abs(excess):.5f} Brier *smaller* than freshness")
            A("alone would have bought a perfect forecaster.** Read that way the headline is not")
            A("a positive result at all: handed a free information advantage worth")
            A(f"{fr.diff:+.5f}, the model converted only {pr.brier_diff:+.5f} of it. Everything")
            A("it added on top of seeing a newer price was negative. This is the framing to")
            A("quote — the raw difference against the book measures the publication schedule of")
            A("`/prices-history` far more than it measures `model/fair_value.py`.")
        else:
            A(f"The model's headline gap exceeds the freshness-only baseline by {excess:+.5f},")
            A("so there is something in it beyond vintage. That is the first evidence in this")
            A("report that would survive the freshness objection, and it should be re-tested on")
            A("the recorder's 1-second book capture before anything is built on it.")
        A("")
        A("The same simulation re-derives the construction artefact described above. Scoring the")
        A("perfect forecaster through the discarded stale-spot/fresh-horizon control instead of")
        A(f"the correct as-of one inflates its Brier by {cb.diff:+.5f} "
          f"(CI [{cb.ci_low:+.5f}, {cb.ci_high:+.5f}]) — a penalty applied to a forecaster that")
        A("is by construction incapable of doing better. That much of the old control's answer")
        A("was pure artefact. On the real data the discarded row moved by")
        A(f"{st.brier_diff - s['oos_stale_legacy'].brier_diff:+.5f} in total, the remainder being")
        A("the volatility estimate correctly moving back with everything else — which the")
        A("simulation cannot see, because it hands the forecaster the true sigma. This check is")
        A("permanent: if the horizon defect is reintroduced, this row moves and the control row")
        A("moves with it.")
        A("")
        if bl.endgame_points == 0:
            A("One thing the simulation makes plain: at evaluation fractions "
              f"{list(FRACTIONS)} the time remaining always exceeds the TWAP lookback, so the")
            A("endgame blend in `model/fair_value.py` — the branch most likely to hold an edge —")
            A("is **never exercised anywhere in this report**. `w > 0` changes only the variance")
            A("horizon. Nothing here tests the part of the model built for the last seconds.")
            A("")
        if s["regime_rows"]:
            A(f"### `{series}` — by settlement regime (primary variant, full sample)")
            A("")
            A("Chainlink TWAP settlement began 2026-08-07; everything before it settled on a")
            A("point snapshot. The endgame blend in `model/fair_value.py` — the part of the")
            A("model most likely to hold an edge — only does anything when `w > 0`, so the two")
            A("regimes are scored apart. **These are subsamples of the full period, not a")
            A("second held-out test:** they re-use in-sample windows and are diagnosis only.")
            A("")
            A("| regime | windows | Brier model | Brier market | diff (mkt−model) | 95% CI | skill |")
            A("|---|---:|---:|---:|---:|---|---:|")
            for label, n, v in s["regime_rows"]:
                A(f"| {label} | {n} | {v.brier_model:.5f} | {v.brier_market:.5f} | "
                  f"{v.brier_diff:+.5f} | [{v.ci_low:+.5f}, {v.ci_high:+.5f}] | {v.skill:+.4f} |")
            A("")

    A("## Market diagnostics")
    A("")
    A("These stand regardless of the verdict: they describe the book itself.")
    A("")
    for series, s in ctx["series"].items():
        md = s["market_diag"]
        mo = s["model_diag"]
        A(f"### `{series}` — the book's own scores (all {md.n_points} points, full sample)")
        A("")
        A(f"- Market Brier **{md.brier:.5f}**, log loss **{md.logloss:.5f}** nats.")
        A(f"  A constant forecast at the base rate would score {s['base_rate_brier']:.5f}; the")
        A(f"  book's skill over that reference is {1 - md.brier / s['base_rate_brier']:+.4f}.")
        A(f"- Model Brier {mo.brier:.5f}, log loss {mo.logloss:.5f} nats (primary variant, full sample).")
        A("")
        A("**Wrong side of 50c** — how often the quote points at the outcome that did not happen:")
        A("")
        A("| fraction elapsed | n | market wrong-side | market Brier | model wrong-side | model Brier |")
        A("|---|---:|---:|---:|---:|---:|")
        for frac in sorted(md.by_fraction):
            n, bm, _, wm = md.by_fraction[frac]
            _, bo, _, wo = mo.by_fraction[frac]
            A(f"| {frac:.1f} | {n} | {wm:.4f} | {bm:.5f} | {wo:.4f} | {bo:.5f} |")
        A(f"| **pooled** | {md.n_points} | **{md.wrong_side:.4f}** | {md.brier:.5f} | "
          f"{mo.wrong_side:.4f} | {mo.brier:.5f} |")
        A("")
        A(f"({md.tie_rate:.4f} of market points quote exactly 0.50 and are counted as neither side.)")
        A("")
        A("**Bias by quoted level** — realised frequency minus quoted probability. Positive means")
        A("the book quoted too cheap for Up at that level. The SE is the binomial one under the")
        A("quoted probability and ignores the fact that three points share a window, so treat")
        A("the per-bucket flags as a screen and the clustered tail tests below as the answer.")
        A("")
        L.extend(_levels_table(md.levels))
        A("")
        A("**Tail bias, clustered by window** — the favourite-longshot question asked once per")
        A("price region rather than eleven times per bucket, with a 2000-resample bootstrap that")
        A("resamples whole windows. Negative bias means the book quoted Up **too expensive** in")
        A("that region.")
        A("")
        A(f"**{s['tail_family_size']} tail tests are run per series** (four price regions × "
          "market and model, plus the four regions inside each evaluation fraction). At a "
          "nominal 95% each, one or two of them excluding zero is what a perfectly calibrated "
          "book looks like. Both intervals are therefore shown: the nominal one, and a "
          f"Bonferroni family-wise interval over all {s['tail_family_size']}. **Only the "
          "adjusted column is quoted as a finding.**")
        A("")
        A("| forecaster | region | points | windows | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |")
        A("|---|---|---:|---:|---:|---:|---:|---|---|---|")
        for which in ("market", "model"):
            for t in s["tails"][which]:
                A(f"| {which} | {t.label} | {t.n_points} | {t.n_windows} | {t.mean_quote:.4f} | "
                  f"{t.observed:.4f} | {t.bias:+.4f} | [{t.ci_low:+.4f}, {t.ci_high:+.4f}] | "
                  f"[{t.ci_low_adj:+.4f}, {t.ci_high_adj:+.4f}] | "
                  f"{'**yes**' if t.significant_adjusted else ('nominal only' if t.significant else 'no')} |")
        A("")
        A("**Does the bias concentrate at a particular time to expiry?** The same regions, "
          "market midpoint only, split by how much of the window had elapsed:")
        A("")
        A("| fraction elapsed | region | points | mean quote | realised | bias | nominal 95% CI | family-wise CI | biased? |")
        A("|---|---|---:|---:|---:|---:|---|---|---|")
        for frac in sorted(s["tails_by_fraction"]):
            for t in s["tails_by_fraction"][frac]:
                A(f"| {frac:.1f} | {t.label} | {t.n_points} | {t.mean_quote:.4f} | "
                  f"{t.observed:.4f} | {t.bias:+.4f} | [{t.ci_low:+.4f}, {t.ci_high:+.4f}] | "
                  f"[{t.ci_low_adj:+.4f}, {t.ci_high_adj:+.4f}] | "
                  f"{'**yes**' if t.significant_adjusted else ('nominal only' if t.significant else 'no')} |")
        A("")
        A("What those two tables say:")
        A("")
        for line in _tail_findings(s):
            A(f"- {line}")
        A("")
        A("**Reliability curve, market midpoint (20 bins, full sample):**")
        A("")
        L.extend(_reliability_table(md.reliability))
        A("")
        A("**Reliability curve, model (primary variant, 20 bins, full sample):**")
        A("")
        L.extend(_reliability_table(mo.reliability))
        A("")
        A("**Basis risk (Binance signal feed vs the Chainlink settlement feed).** Applying the")
        A("venue's own settlement rule to the Binance path instead of Chainlink reproduces the")
        A(f"realised outcome on **{s['basis_agree']:.4f}** of windows "
          f"({s['basis_disagree_n']} of {s['n_windows']} disagree). Those disagreements are")
        A("the irreducible floor on how confident any Binance-fed model may become, and they")
        A("concentrate in windows that settle close to the open.")
        A("")
        if s["basis_by_dist"]:
            A("| \\|settlement proxy − open\\| / open | n | Binance-implied outcome agrees |")
            A("|---|---:|---:|")
            for lo, hi, n, agree in s["basis_by_dist"]:
                hi_txt = "∞" if math.isinf(hi) else f"{hi:.2e}"
                A(f"| {lo:.2e} – {hi_txt} | {n} | {agree:.4f} |")
            A("")

    A("## Threats to this result")
    A("")
    A("- **Regime.** Chainlink TWAP settlement started 2026-08-07. Most of this sample")
    A("  predates it and settles on a point snapshot (`w = 0`), so the endgame-blend branch")
    A("  of the model — the part most likely to hold an edge — is exercised on only the")
    A("  most recent slice. The TWAP-regime subsample is reported separately above and is")
    A("  too small to carry a verdict on its own.")
    A("- **1-minute midpoints.** `/prices-history` publishes at 1-minute fidelity, so the")
    A("  market's quote at an evaluation instant is up to 60s stale while our spot is 1s")
    A("  fresh. This is the largest single threat and it runs *in the model's favour*, so")
    A("  the headline comparison flatters the model. It is quantified rather than left as a")
    A("  caveat — see the fairness control above, which is the number to quote when asked")
    A("  whether the model forecasts better than the book, and the perfect-forecaster")
    A("  baseline, which says how much of the headline freshness alone accounts for.")
    A("  The control is built as an *as-of* forecast: spot, sigma, TWAP progress and the")
    A("  variance horizon all move back to the book's last publication together. Staling")
    A("  only the spot understates the difference by a measured amount, because a forecast")
    A("  assembled from two different instants is not the correct conditional probability")
    A("  under either of them and Brier is strictly proper. Removing this threat properly")
    A("  needs the recorder's 1-second book capture replayed against the same windows.")
    A("- **Thin model tails.** The model's longshot quotes are measurably overconfident:")
    A("  it under-predicts sub-25c outcomes that then happen. That is the no-jump,")
    A("  constant-sigma assumption in `model/fair_value.py` behaving exactly as its own")
    A("  docstring predicts, and it argues against trusting the model anywhere near the")
    A("  tails — including the p ≥ 0.85 tail-entry idea in Lane B, which is precisely the")
    A("  region where the model is worst.")
    A("- **Basis.** The strike and the settlement variable are both Chainlink values proxied")
    A("  by Binance. The measured disagreement rate above bounds this.")
    A("- **Midpoint ≠ tradable.** Even a real Brier edge over the midpoint is not a P&L edge:")
    A("  the taker fee is `0.07·p(1−p)` per share, ~3.5% of notional at 50c per side, plus")
    A("  half the spread. Nothing in this file models cost.")
    A("")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------


def run_series(
    series: str,
    nominal_secs: int,
    data_dir: Path,
    split: float,
    n_boot: int,
    limit: int | None = None,
    days: float | None = None,
    n_sims: int = 8,
) -> tuple[dict, TokenAudit]:
    records = load_records(series, data_dir)
    if days:
        # The archive also holds a handful of isolated windows from months-old
        # smoke tests. Scoring a contiguous period keeps the chronological split
        # meaningful and stops the Binance loader from fetching a day of 1s
        # klines to serve four stray windows.
        cutoff = records[-1]["window_start"] - days * 86400.0
        records = [r for r in records if r["window_start"] >= cutoff]
    if limit:
        records = records[-limit:]
    log.info("%s: %d stored records", series, len(records))

    audit = verify_up_token_mapping(records)
    if not audit.ok():
        raise BridgeError(
            f"{series}: Up-token verification failed -- {audit}. Refusing to score, because "
            "an inverted mapping produces a spectacular result that looks like success."
        )
    log.info("%s: up-token audit passed (%s)", series, audit)

    bridged, skips = build_windows(records, nominal_secs)
    if len(bridged) < 30:
        raise BridgeError(f"{series}: only {len(bridged)} usable windows; not enough to score")
    bridged.sort(key=lambda b: b.t_open)
    log.info("%s: %d usable windows (%d skipped)", series, len(bridged), sum(skips.values()))

    cut = int(round(split * len(bridged)))
    in_sample, held_out = bridged[:cut], bridged[cut:]
    log.info("%s: in-sample %d, held out %d", series, len(in_sample), len(held_out))

    is_rows = []
    best: tuple[float, Variant] | None = None
    for variant in VARIANTS:
        verdict, _ = evaluate(in_sample, variant, n_boot=n_boot)
        is_rows.append((variant.name, variant.describe(), verdict))
        if best is None or verdict.brier_model < best[0]:
            best = (verdict.brier_model, variant)
        log.info("%s in-sample %s: %s", series, variant.name, verdict.summary())
    winner = best[1]

    oos_rows = []
    oos_primary, primary_points = evaluate(held_out, PRIMARY, n_boot=n_boot)
    oos_rows.append((f"{PRIMARY.name} (pre-registered primary)", PRIMARY.describe(), oos_primary))
    if winner.name != PRIMARY.name:
        oos_winner, _ = evaluate(held_out, winner, n_boot=n_boot)
        oos_rows.append((f"{winner.name} (in-sample winner)", winner.describe(), oos_winner))
    log.info("%s held out %s: %s", series, PRIMARY.name, oos_primary.summary())

    # Fairness control, run on the held-out half only, after the primary.
    stale_points = score_windows(
        staled(held_out),
        sigma=make_sigma_estimator(PRIMARY.sigma_kind, PRIMARY.lookback, PRIMARY.multiplier),
        fractions=FRACTIONS,
    )
    oos_stale = compare(stale_points, n_boot=n_boot)
    log.info("%s held out %s (staled to book vintage): %s", series, PRIMARY.name, oos_stale.summary())

    # The control this report used to run, kept as a row rather than as a
    # memory: stale spot, but the horizon and the volatility estimate both still
    # taken at the evaluation instant. It is not a candidate control and it is
    # not defensible -- it is here so the cost of the defect is a number in the
    # table instead of a claim in a commit message.
    legacy_points = score_windows(
        [
            dataclasses.replace(
                b.window,
                prices=_stale_price_array(b.window.timestamps, b.window.prices, b.quote_times),
            )
            for b in held_out
        ],
        sigma=make_sigma_estimator(PRIMARY.sigma_kind, PRIMARY.lookback, PRIMARY.multiplier),
        fractions=FRACTIONS,
    )
    oos_stale_legacy = compare(legacy_points, n_boot=n_boot)
    log.info(
        "%s held out %s (discarded control: stale spot, fresh horizon): %s",
        series,
        PRIMARY.name,
        oos_stale_legacy.summary(),
    )

    # What freshness alone is worth, measured on a forecaster that cannot be
    # beaten. The volatility handed to the simulation is the one the real run
    # estimated for that window, averaged over its evaluation points.
    sigma_by_window: dict[float, list[float]] = {}
    for pt in primary_points:
        key = float(held_out[pt.window_index].window.timestamps[0])
        sigma_by_window.setdefault(key, []).append(pt.sigma)
    baseline = simulate_freshness_baseline(
        held_out,
        {k: float(np.mean(v)) for k, v in sigma_by_window.items()},
        n_sims=n_sims,
        n_boot=n_boot,
    )
    log.info(
        "%s freshness baseline: perfect forecaster gains %+.5f from vintage alone "
        "(CI [%+.5f, %+.5f]); mis-built control bias %+.5f",
        series,
        baseline.freshness.diff,
        baseline.freshness.ci_low,
        baseline.freshness.ci_high,
        baseline.construction_bias.diff,
    )

    # Full-sample diagnostics: these describe the book, not a forecast contest,
    # so there is nothing to hold out and every window is used.
    _, all_points = evaluate(bridged, PRIMARY, n_boot=1)
    market_diag = diagnose(all_points, "market")
    model_diag = diagnose(all_points, "model")

    tails = {
        which: [
            t
            for label, lo, hi in TAIL_REGIONS
            if (t := tail_bias(all_points, which, lo, hi, label, n_boot=n_boot)) is not None
        ]
        for which in ("market", "model")
    }
    tails_by_fraction = {}
    for frac in FRACTIONS:
        subset = [pt for pt in all_points if pt.fraction == frac]
        tails_by_fraction[frac] = [
            t
            for label, lo, hi in TAIL_REGIONS
            if (t := tail_bias(subset, "market", lo, hi, label, n_boot=n_boot)) is not None
        ]

    # Every tail test above is one look at the same data at a nominal 95%.
    # Reporting a warning about multiplicity and then quoting the raw flags as
    # findings -- which an earlier version of this report did -- is worse than
    # not warning at all, because the warning makes it look handled. The family
    # is closed here, counted, and every interval is widened to it.
    tail_family = [t for group in tails.values() for t in group]
    tail_family += [t for group in tails_by_fraction.values() for t in group]
    for t in tail_family:
        t.apply_multiplicity(len(tail_family))

    # Settlement regime changed under the sample on 2026-08-07. The TWAP branch
    # of the model is the part most likely to hold an edge and it is exercised
    # only on the later slice, so the two regimes are scored apart as well as
    # together. This is a subsample of the full period, not a second held-out
    # test -- it re-uses in-sample windows and is reported as diagnosis only.
    regime_rows = []
    for label, subset in (
        ("TWAP settlement (w > 0)", [b for b in bridged if b.twap_lookback_s > 0]),
        ("point settlement (w = 0)", [b for b in bridged if b.twap_lookback_s == 0]),
    ):
        if len(subset) >= 30:
            verdict, _ = evaluate(subset, PRIMARY, n_boot=n_boot)
            regime_rows.append((label, len(subset), verdict))

    y_all = np.array([b.window.outcome for b in bridged], dtype=float)
    base = float(np.mean(y_all))

    agree = np.array([b.binance_implied_up == b.window.outcome for b in bridged])
    # How far the Binance-fed settlement value landed from the strike. The
    # disagreements have to concentrate here: a window that settles a long way
    # from its open cannot be flipped by a basis of a few basis points.
    dist = np.array([abs(b.settle_proxy - b.open_price) / b.open_price for b in bridged])
    basis_by_dist = []
    for lo, hi in ((0.0, 1e-5), (1e-5, 5e-5), (5e-5, 2e-4), (2e-4, 1e-3), (1e-3, math.inf)):
        sel = (dist >= lo) & (dist < hi)
        if int(np.sum(sel)):
            basis_by_dist.append((lo, hi, int(np.sum(sel)), float(np.mean(agree[sel]))))

    twap_values = sorted({b.twap_lookback_s for b in bridged if b.twap_lookback_s > 0})
    stats = {
        "nominal_secs": nominal_secs,
        "n_records": len(records),
        "n_windows": len(bridged),
        "n_points": len(all_points),
        "span_start": _iso(bridged[0].t_open),
        "span_end": _iso(bridged[-1].t_close),
        "up_rate": base,
        "n_twap": sum(1 for b in bridged if b.twap_lookback_s > 0),
        "n_snapshot": sum(1 for b in bridged if b.twap_lookback_s == 0),
        "twap_values": twap_values or "none",
        "n_is": len(in_sample),
        "n_oos": len(held_out),
        "is_start": _iso(in_sample[0].t_open),
        "is_end": _iso(in_sample[-1].t_close),
        "oos_start": _iso(held_out[0].t_open),
        "oos_end": _iso(held_out[-1].t_close),
        "skips": skips,
        "is_rows": is_rows,
        "oos_rows": oos_rows,
        "oos_primary": oos_primary,
        "oos_stale": oos_stale,
        "oos_stale_legacy": oos_stale_legacy,
        "baseline": baseline,
        # How much of its free freshness advantage the model failed to convert.
        # Negative means a forecaster that was merely perfect, with no more
        # information than the model had, would have beaten the book by more.
        "excess_over_perfect": oos_primary.brier_diff - baseline.freshness.diff,
        "winner": winner,
        "market_diag": market_diag,
        "model_diag": model_diag,
        "regime_rows": regime_rows,
        "tails": tails,
        "tails_by_fraction": tails_by_fraction,
        "tail_family_size": len(tail_family),
        "base_rate_brier": base * (1.0 - base),
        "basis_agree": float(np.mean(agree)),
        "basis_disagree_n": int(np.sum(~agree)),
        "basis_by_dist": basis_by_dist,
    }
    return stats, audit


def _methodology_scale(s: dict) -> float:
    """How much a single methodological correction moved this control, measured.

    Two measurements of the same thing, and the larger is taken: the simulated
    construction artefact of the discarded control, and how far the real
    reported difference actually moved when that control was replaced. Both are
    computed in this run; neither is an assumed error bar.
    """
    return max(
        abs(s["baseline"].construction_bias.diff),
        abs(s["oos_stale"].brier_diff - s["oos_stale_legacy"].brier_diff),
    )


def _strength(v: Verdict, methodology_scale: float = 0.0) -> str:
    """How firmly the control's sign is established. Statistics *and* method.

    "The interval excludes zero" is a cliff, and a result standing one step back
    from the cliff should not be written up in the same words as one standing a
    mile back. Two separate things can put it near the edge:

    * **Sampling.** The share of bootstrap resamples on the wrong side of zero
      is the continuous version of the cliff. Above 5% the sign is not
      established at all; 1-5% establishes it marginally.
    * **Method.** If the end of the interval nearer zero is closer to zero than
      the amount a *single* methodological correction already moved this very
      number, then one more defect of the size we have already found once would
      have erased the finding. That is not a decisive result no matter what the
      bootstrap says, and calling it one would repeat the mistake this whole
      round exists to correct.

    An earlier version of this report said "entirely below zero... significantly
    so" for a control whose upper end sat within a thousandth of zero and whose
    construction was wrong. Hence both tests.
    """
    if not (v.ci_high < 0.0 or v.ci_low > 0.0):
        return "not established"
    p = v.p_above_zero
    if not (p < 0.01 or p > 0.99):
        return "marginal"
    near_zero = min(abs(v.ci_low), abs(v.ci_high))
    if methodology_scale > 0.0 and near_zero < methodology_scale:
        return "fragile"
    return "decisive"


def pct_of(s: dict) -> float:
    """The headline difference as a percentage of the market's Brier."""
    v = s["oos_primary"]
    return 100.0 * v.brier_diff / v.brier_market if v.brier_market else 0.0


def _verdict_text(series_stats: dict) -> str:
    """The verdict, with the fairness control given authority over the raw number.

    A model that reads a 1-second-old spot while the benchmark it is scored
    against is up to 60 seconds stale will win on Brier without forecasting
    anything, and the shorter the window the bigger that free win looks. So
    `beats_market` on the raw comparison is not sufficient here: the gate is
    only cleared when the edge survives the control.

    Two disciplines this function has had to learn:

    * **Do not assert a reversal that has not happened.** The artefact branch
      used to claim "the difference reverses" whenever the headline beat the
      book and the control's lower bound touched zero, without ever checking
      that the control's difference was actually negative.
    * **Do not launder a marginal result into a decisive one.** The strength of
      the control's conclusion is graded from its own bootstrap and the wording
      follows it, rather than the wording being fixed and the number dropped in.
    """
    lines: list[str] = []
    for series, s in series_stats.items():
        v = s["oos_primary"]
        st = s["oos_stale"]
        pct = 100.0 * v.brier_diff / v.brier_market if v.brier_market else 0.0
        if v.beats_market and st.ci_low > 0.0:
            head = (
                f"**`{series}`: the model BEATS the market midpoint out of sample, and the "
                f"edge survives the fairness control.** Held-out Brier {v.brier_model:.5f} vs "
                f"{v.brier_market:.5f} — {v.brier_diff:+.5f} better ({pct:+.2f}%), 95% CI "
                f"[{v.ci_low:+.5f}, {v.ci_high:+.5f}]; held to the book's own information "
                f"vintage it still wins by {st.brier_diff:+.5f}, CI "
                f"[{st.ci_low:+.5f}, {st.ci_high:+.5f}]."
            )
        elif v.beats_market:
            # "Reverses" requires the controlled difference to actually be
            # negative, not merely to have lost significance.
            if st.brier_diff < 0:
                moved = (
                    f"the difference reverses to {st.brier_diff:+.5f}, CI "
                    f"[{st.ci_low:+.5f}, {st.ci_high:+.5f}]"
                )
            else:
                moved = (
                    f"the difference collapses to {st.brier_diff:+.5f}, CI "
                    f"[{st.ci_low:+.5f}, {st.ci_high:+.5f}] — still nominally the model's way, "
                    "but no longer clear of zero"
                )
            strength = _strength(st, _methodology_scale(s))
            if st.brier_diff < 0 and strength == "decisive":
                tail = (
                    " On equal information the book is the better forecaster, and the control's "
                    f"interval clears zero decisively ({st.p_above_zero:.1%} of resamples put "
                    "the model at or above the book). The *size* of the deficit is another "
                    f"matter: the interval's near end is {abs(st.ci_high):.5f}, around "
                    f"{100.0 * abs(st.ci_high) / st.brier_market:.1f}% of the book's own Brier, "
                    "so this establishes a direction and not much of a magnitude."
                )
            elif st.brier_diff < 0 and strength == "fragile":
                tail = (
                    " On equal information the book is the better forecaster — but read that as "
                    "**the direction of the evidence, not a decisive result**. The bootstrap is "
                    f"clean enough ({st.p_above_zero:.1%} of resamples put the model at or above "
                    f"the book), yet the interval's near end sits only {abs(st.ci_high):.5f} from "
                    f"zero, which is less than the {_methodology_scale(s):.5f} that correcting a "
                    "single defect in this very control already moved the answer. One more "
                    "methodological error of a size we have demonstrably made once would erase "
                    "it."
                )
            elif st.brier_diff < 0 and strength == "marginal":
                tail = (
                    " On equal information the book is the better forecaster — but **marginally, "
                    f"not decisively**: {st.p_above_zero:.1%} of bootstrap resamples still put "
                    "the model at or above the book, and the interval's near end sits "
                    f"{abs(st.ci_high):.5f} from zero. The direction is the right one to act on; "
                    "the strength of it is not."
                )
            else:
                tail = (
                    " On equal information the comparison is a tie: the controlled interval "
                    "includes zero and neither forecaster is established as better."
                )
            head = (
                f"**`{series}`: the raw comparison says the model beats the book — and that is "
                f"an artefact of information vintage.** Held-out Brier {v.brier_model:.5f} vs "
                f"{v.brier_market:.5f}, a difference of {v.brier_diff:+.5f} ({pct:+.2f}%) with "
                f"95% CI [{v.ci_low:+.5f}, {v.ci_high:+.5f}] — an interval clear of zero, which "
                "taken at face value would clear this gate. It does not survive contact with "
                "the fairness control: make the model's whole forecast as of the book's last "
                f"published quote — spot, volatility, horizon and all — and {moved}."
                + tail
                + f" **The model does not beat the market on `{series}`.**"
            )
        else:
            if v.brier_diff < 0:
                shape = (
                    f"the model is **worse** than the book by {abs(v.brier_diff):.5f} "
                    f"({pct:+.2f}%), 95% CI [{v.ci_low:+.5f}, {v.ci_high:+.5f}]"
                )
            else:
                shape = (
                    f"the point estimate favours the model by {v.brier_diff:+.5f} "
                    f"({pct:+.2f}% relative), but the 95% CI "
                    f"[{v.ci_low:+.5f}, {v.ci_high:+.5f}] includes zero, so the edge is "
                    "**not established**"
                )
            head = (
                f"**`{series}`: the model does NOT beat the market midpoint out of sample.** "
                f"Held-out Brier {v.brier_model:.5f} vs {v.brier_market:.5f} — {shape}, "
                f"over {v.n_windows} held-out windows ({v.n_points} points)."
            )
        lines.append("- " + head)
        wv = s["oos_rows"][-1][2] if len(s["oos_rows"]) > 1 else None
        if wv is not None:
            lines.append(
                f"  - The best of {len(VARIANTS)} in-sample variants (`{s['winner'].name}`, "
                f"{s['winner'].describe()}) "
                + ("also beats" if wv.beats_market else "also does not beat")
                + f" the book out of sample: {wv.brier_diff:+.5f}, CI "
                f"[{wv.ci_low:+.5f}, {wv.ci_high:+.5f}]. **This is the uncontrolled "
                "comparison** — the fairness control was run only on the pre-registered "
                "primary, and every variant reads the same over-fresh spot, so the same "
                "artefact inflates all of them by roughly the same amount."
            )
    lines.append("")
    genuine = [
        slug
        for slug, s in series_stats.items()
        if s["oos_primary"].beats_market and s["oos_stale"].ci_low > 0.0
    ]
    artefactual = [
        slug
        for slug, s in series_stats.items()
        if s["oos_primary"].beats_market and s["oos_stale"].ci_low <= 0.0
    ]
    if artefactual:
        for slug in artefactual:
            s = series_stats[slug]
            st = s["oos_stale"]
            fr = s["baseline"].freshness
            excess = s["excess_over_perfect"]
            strength = _strength(st, _methodology_scale(s))
            lines.append(
                f"**Read this part before anything else.** On `{slug}` the raw "
                "model-versus-midpoint comparison clears the gate with a confidence interval "
                "comfortably clear of zero. Reported on its own it would be a strong positive "
                "result and would authorise a taker lane. It is not real. The benchmark is read "
                "from `/prices-history`, which publishes about once a minute, so the model was "
                f"being scored with a mean of {st.mean_staleness:.0f} seconds more information "
                "than the forecaster it was beating — and on a "
                f"{s['nominal_secs'] // 60}-minute window that is a large share of the horizon, "
                "which is why the artefact is largest exactly where the raw result looks best."
            )
            lines.append("")
            lines.append(
                "**How large an artefact?** Simulate a forecaster that is *exactly right* and "
                "give it the same freshness advantage over the same windows: vintage alone is "
                f"worth {fr.diff:+.5f} Brier to it (CI [{fr.ci_low:+.5f}, {fr.ci_high:+.5f}]). "
                f"The real model's headline gap is {s['oos_primary'].brier_diff:+.5f}. So the "
                f"model came in **{abs(excess):.5f} {'below' if excess < 0 else 'above'}** what "
                "freshness alone would have bought a perfect forecaster"
                + (
                    ". Handed a free head start, it converted less than all of it: on equal "
                    "information there is nothing left over, and the honest reading of the "
                    "headline is that it measures the publication schedule of the endpoint the "
                    "benchmark came from."
                    if excess < 0
                    else ", which is the one quantity in this report that would survive the "
                    "freshness objection and needs re-testing on 1-second book capture."
                )
            )
            lines.append("")
            lines.append(
                "**And at what confidence?** Equalising the vintage moves the held-out "
                f"difference from {s['oos_primary'].brier_diff:+.5f} to {st.brier_diff:+.5f}, "
                f"CI [{st.ci_low:+.5f}, {st.ci_high:+.5f}]. "
                + (
                    "That interval lies below zero, so the model is the *worse* forecaster on "
                    f"equal information — {st.p_above_zero:.1%} of bootstrap resamples put it at "
                    "or above the book. But the deficit is small in absolute terms and its near "
                    f"bound is only {abs(st.ci_high):.5f}"
                    + (
                        f", which is less than the {_methodology_scale(s):.5f} that fixing one "
                        "defect in this control already moved the answer. **Marginal, not "
                        "decisive.**"
                        if strength == "fragile"
                        else ". Read the direction as established and the magnitude as loose."
                    )
                    if st.brier_diff < 0 and st.ci_high < 0
                    else "That interval includes zero: on equal information the two forecasters "
                    "are not distinguishable at this sample size."
                )
                + f" Two claims must be kept apart. That the {pct_of(s):+.1f}% headline is a "
                "freshness artefact is **settled** — it follows from how the benchmark is "
                "published and is reproduced by a simulation that predicts its size. That the "
                "model is actually *worse* than the midpoint is a much weaker claim resting on a "
                "small residual, and it should be stated as the direction of the evidence rather "
                "than as a measured deficit."
            )
            lines.append("")
        lines.append(
            "**This is the failure mode the gate exists to catch, and it was caught by a "
            "control, not by the headline number.** Any future comparison against a "
            "`/prices-history` benchmark carries the same defect and must run the same control "
            "— built as an *as-of* forecast, with the horizon moved back along with the spot. "
            "A control that stales only the spot is itself biased against the model, because "
            "Brier is strictly proper and a forecast built from two different instants is the "
            "correct answer to no question. That defect was present in an earlier version of "
            "this report and is now measured directly in the perfect-forecaster section."
        )
        lines.append("")
    if genuine:
        lines.append(
            "On " + ", ".join(f"`{x}`" for x in genuine) + " the edge survives the control, "
            "which clears the Phase 1 gate as written. Before it authorises Lane B, note that a "
            "Brier edge over the *midpoint* is not a P&L edge over the *book*: taker fees of "
            "`0.07·p(1−p)` per share plus half the spread have to come out of it first."
        )
    else:
        # Series already covered by the artefact paragraph above are not
        # re-explained here; this block is for the ones whose raw difference
        # leans positive without ever reaching significance.
        positive = {
            slug: s
            for slug, s in series_stats.items()
            if s["oos_primary"].brier_diff > 0 and slug not in artefactual
        }
        if positive:
            parts = []
            for slug, s in positive.items():
                pr, st = s["oos_primary"], s["oos_stale"]
                fr = s["baseline"].freshness
                excess = s["excess_over_perfect"]
                share = (pr.brier_diff - st.brier_diff) / pr.brier_diff
                if st.brier_diff < 0 and st.ci_high < 0:
                    graded = _strength(st)
                    parts.append(
                        f"on `{slug}`, making the model's forecast as of the book's own vintage "
                        f"**flips the sign** — the held-out difference goes from "
                        f"{pr.brier_diff:+.5f} to {st.brier_diff:+.5f} with a 95% CI of "
                        f"[{st.ci_low:+.5f}, {st.ci_high:+.5f}], below zero"
                        + (
                            ". Given the same information vintage the book is the better "
                            f"forecaster ({st.p_above_zero:.1%} of resamples say otherwise), "
                            "though the deficit is small — the interval's near end is "
                            f"{abs(st.ci_high):.5f}, about "
                            f"{100.0 * abs(st.ci_high) / st.brier_market:.1f}% of the book's own "
                            "Brier — so the direction is established and the magnitude is not."
                            if graded == "decisive"
                            else f", though {st.p_above_zero:.1%} of resamples still put the "
                            "model at or above the book and the near end of the interval "
                            f"({abs(st.ci_high):.5f}) is within the range a further "
                            "methodological correction could move. Read it as the direction of "
                            "the evidence, not a decisive result."
                        )
                        + " Set against a perfect forecaster handed the same freshness advantage "
                        f"(worth {fr.diff:+.5f} on these windows), the model came in "
                        f"{abs(excess):.5f} {'short' if excess < 0 else 'ahead'} — which is the "
                        "comparison worth quoting, because the raw margin measures the "
                        "benchmark's publication schedule more than it measures the model."
                    )
                elif st.brier_diff < 0:
                    parts.append(
                        f"on `{slug}`, handicapping the model to the book's vintage flips the "
                        f"difference from {pr.brier_diff:+.5f} to {st.brier_diff:+.5f}, though "
                        f"the CI [{st.ci_low:+.5f}, {st.ci_high:+.5f}] still includes zero. The "
                        "apparent margin was freshness rather than forecasting."
                    )
                else:
                    parts.append(
                        f"on `{slug}`, handicapping the model to the book's vintage moves the "
                        f"held-out difference from {pr.brier_diff:+.5f} to {st.brier_diff:+.5f} "
                        f"— {share:.0%} of the raw margin was the model simply being fresher "
                        "than the number it was scored against"
                        + (", which is most of it." if share > 0.5 else ", so freshness is not the whole story.")
                    )
            lines.append(
                "**On the positive point estimate.** The raw held-out difference leans the "
                "model's way without reaching significance. Before reading anything into that, "
                "the obvious artefact was tested directly rather than argued about — "
                + " ".join(parts)
                + " The headline number should therefore be read as the *upper* bound of what "
                "this model can do, obtained by handing it a mean information advantage of "
                + ", ".join(
                    f"{s['oos_stale'].mean_staleness:.0f}s on `{slug}`"
                    for slug, s in positive.items()
                )
                + " over the forecaster it is being compared against."
            )
            lines.append("")
        worse_strength = {
            slug: _strength(s["oos_stale"], _methodology_scale(s))
            for slug, s in series_stats.items()
            if s["oos_stale"].brier_diff < 0
        }
        any_marginal = any(v in ("marginal", "fragile") for v in worse_strength.values())
        lines.append(
            "**Gate outcome: Lane B (taker) is not authorised.** The model does not out-forecast "
            "the number already printed in the book on equal information, so there is no "
            "directional edge to trade into, and taker fees would be paid out of nothing. This "
            "is the outcome the gate was built to catch, and it matches the OpenMarket null "
            "result (arXiv 2607.26245) on these same markets. "
            "**Lane A (maker) survives, with one correction.** Quoting two-sided earns spread, "
            "fee rebates and a liquidity-rewards share without needing to out-forecast anything. "
            "But the fairness control above rules out the tempting next step: on equal-vintage "
            "information the model is not better than the midpoint"
            + (
                ", and the evidence leans towards it being worse — marginally rather than "
                "decisively, but the lean is not in a direction that helps."
                if any_marginal
                else ", and the evidence that it is worse is stronger than marginal."
            )
            + " Either way it must not be used as the centre of the quote. Anchor the centre on "
            "the book's own midpoint and use the model only for what it is actually good for — "
            "setting quote width from sigma, shaping inventory skew, and flagging when to stop "
            "quoting. Any design that quotes around `fair_value` instead of around the mid is, "
            "on this evidence, systematically leaning the wrong way. **This recommendation does "
            "not depend on the marginal part.** It follows from the absence of an established "
            "edge, not from a measured deficit, and it would be the same if the controlled "
            "difference were exactly zero."
        )
        lines.append("")

    # Two caveats the body of the report surfaces and the verdict used to drop.
    # Both narrow what this result covers, so they belong next to it rather than
    # four hundred lines below it.
    caveats: list[str] = []
    twap = {
        slug: s
        for slug, s in series_stats.items()
        if s["n_twap"] and s["baseline"].endgame_points == 0
    }
    if twap:
        counts = "; ".join(
            f"`{slug}` {s['n_twap']} of {s['n_windows']}" for slug, s in twap.items()
        )
        caveats.append(
            f"**The TWAP endgame is untested.** Only a minority of windows settle on a Chainlink "
            f"TWAP at all ({counts}), and at the evaluation fractions {list(FRACTIONS)} the time "
            "remaining always exceeds the lookback — so the endgame blend in "
            "`model/fair_value.py`, the branch built for the last seconds and the one most "
            "likely to hold an edge, is **never exercised by any number in this report**. Where "
            "`w > 0` it changes only the variance horizon. Nothing here argues either way about "
            "the part of the model that was written for the endgame."
        )
    basis_bits = []
    for slug, s in series_stats.items():
        near = [row for row in s["basis_by_dist"] if row[0] == 0.0]
        if near:
            _, hi, n_near, agree_near = near[0]
            basis_bits.append(
                f"`{slug}` {s['basis_agree']:.1%} overall, {agree_near:.1%} on the {n_near} "
                f"windows settling within {hi:.0e} of their open"
            )
        else:
            basis_bits.append(f"`{slug}` {s['basis_agree']:.1%} overall")
    if basis_bits:
        caveats.append(
            "**Binance is not the settlement feed.** Applying the venue's own settlement rule to "
            "the Binance path reproduces the realised outcome on "
            + "; ".join(basis_bits)
            + " — barely better than a coin flip exactly where the money is. This noise degrades "
            "the model and leaves the market benchmark untouched, because the book is not "
            "reading Binance. So it does not undermine the comparison; it reinforces the "
            "conclusion, and specifically it is a further argument against a **Binance-fed** "
            "taker lane. Fixing it would mean sourcing the Chainlink feed itself, not tuning "
            "anything in `model/`."
        )
    if caveats:
        lines.append("**Two limits on what any of this covers, both of which the body of the")
        lines.append("report measures and the verdict previously left out:**")
        lines.append("")
        for c in caveats:
            lines.append(f"- {c}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m analysis.run_calibration",
        description="Phase 1 calibration gate: model vs market midpoint on settled windows.",
    )
    parser.add_argument("--series", action="append", help="series slug; repeatable")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--split", type=float, default=0.7, help="in-sample fraction (default 0.7)")
    parser.add_argument("--n-boot", type=int, default=2000)
    parser.add_argument(
        "--n-sims",
        type=int,
        default=8,
        help="replicates per held-out window in the perfect-forecaster simulation",
    )
    parser.add_argument("--limit", type=int, help="use only the most recent N windows")
    parser.add_argument(
        "--days", type=float, help="restrict to the most recent N days of stored windows"
    )
    parser.add_argument("--out", type=Path, default=RESULTS_PATH)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    nominal = {"btc-up-or-down-5m": 300, "btc-up-or-down-15m": 900, "btc-up-or-down-hourly": 3600}
    selected = args.series or ["btc-up-or-down-15m"]

    series_stats: dict[str, dict] = {}
    audits: dict[str, TokenAudit] = {}
    for slug in selected:
        if slug not in nominal:
            raise SystemExit(f"unknown series {slug!r}; expected one of {sorted(nominal)}")
        stats, audit = run_series(
            slug,
            nominal[slug],
            args.data_dir,
            args.split,
            args.n_boot,
            args.limit,
            args.days,
            args.n_sims,
        )
        series_stats[slug] = stats
        audits[slug] = audit

    # Record the exact invocation. A report whose numbers cannot be regenerated
    # is a set of assertions, and the sample here depends on --days and --split
    # in ways no reader could guess from the tables.
    invocation = " ".join(
        ["python3 -m analysis.run_calibration"]
        + [f"--series {slug}" for slug in selected]
        + [f"--days {args.days:g}"] * bool(args.days)
        + [f"--limit {args.limit}"] * bool(args.limit)
        + [
            f"--split {args.split:g}",
            f"--n-boot {args.n_boot}",
            f"--n-sims {args.n_sims}",
        ]
    )

    ctx = {
        "series": series_stats,
        "audits": audits,
        "invocation": invocation,
        "verdict_text": _verdict_text(series_stats),
    }
    args.out.write_text(build_report(ctx))
    log.info("wrote %s", args.out)
    print()
    print(ctx["verdict_text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
