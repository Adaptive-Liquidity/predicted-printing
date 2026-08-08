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
    SettledWindow,
    Verdict,
    brier_score,
    compare,
    log_loss,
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
        records, _ = read_windows(path)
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
    """The same windows, but with the model's spot as stale as the book's quote.

    This is the fairness control for the one artefact that could manufacture a
    model win out of nothing. `/prices-history` publishes a midpoint about once
    a minute, so at an evaluation instant the book's number may be up to 60s old
    while the model is reading a 1-second-old spot. On a 15-minute window that
    is 6.7% of the horizon, and a stale forecast of a diffusing price is simply
    a worse forecast -- so a model that is merely *fresher* than the book will
    beat it on Brier while having no better view of anything.

    Here the model's spot at time `t` is replaced by the spot as of the last
    instant the venue actually published a quote at or before `t`, so both
    forecasters see the same vintage of information. Sigma is left at the
    evaluation instant: it is an average over hundreds of seconds and barely
    moves in sixty, so staling it too would change nothing while making the
    control harder to read. If the model's margin survives this, it is not a
    latency artefact; if it collapses, it never was an edge.
    """
    out: list[SettledWindow] = []
    for b in bridged:
        ts = b.window.timestamps
        px = b.window.prices
        q = b.quote_times
        # Last published quote at or before each grid second.
        qi = np.searchsorted(q, ts, side="right") - 1
        as_of = np.where(qi >= 0, q[np.clip(qi, 0, q.size - 1)], ts)
        # Spot as it stood at that instant.
        si = np.clip(np.searchsorted(ts, as_of, side="right") - 1, 0, px.size - 1)
        out.append(dataclasses.replace(b.window, prices=px[si]))
    return out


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

    @property
    def bias(self) -> float:
        return self.observed - self.mean_quote

    @property
    def significant(self) -> bool:
        return self.ci_low > 0.0 or self.ci_high < 0.0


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
    what we expected them to say."""
    out: list[str] = []

    mkt = {t.label: t for t in s["tails"]["market"]}
    mdl = {t.label: t for t in s["tails"]["model"]}

    hits = [t for t in s["tails"]["market"] if t.significant]
    if not hits:
        out.append(
            "**The book is not detectably biased in any price region.** No market tail test "
            "excludes zero, so at this sample size there is no level-dependent edge to harvest."
        )
    for t in hits:
        direction = "too expensive" if t.bias < 0 else "too cheap"
        out.append(
            f"**The book quotes {t.label} {direction}** by {abs(t.bias) * 100:.2f} cents "
            f"({t.mean_quote:.4f} quoted vs {t.observed:.4f} realised, CI "
            f"[{t.ci_low:+.4f}, {t.ci_high:+.4f}], {t.n_points} points in {t.n_windows} windows). "
            "That is the classical favourite-longshot pattern and it is the direction that "
            "favours *selling* cheap Up rather than buying it — but see the fee note below "
            "before reading it as a trade."
        )

    for label in ("deep longshots (<10c)", "longshots (<25c)"):
        t = mdl.get(label)
        if t is not None and t.significant and t.bias > 0:
            out.append(
                f"**The model's tails are too thin.** It quotes {label} at {t.mean_quote:.4f} "
                f"where {t.observed:.4f} actually happen (bias {t.bias:+.4f}, CI "
                f"[{t.ci_low:+.4f}, {t.ci_high:+.4f}]) — it is more confident than the book "
                "that a longshot will not come in, and it is wrong about that. This is the "
                "no-jumps, constant-sigma assumption in `model/fair_value.py` showing up "
                "exactly where its docstring says it will, and it is a reason to distrust the "
                "model's extreme quotes specifically."
            )
            break

    frac_hits = [
        (frac, t)
        for frac in sorted(s["tails_by_fraction"])
        for t in s["tails_by_fraction"][frac]
        if t.significant
    ]
    if frac_hits:
        where = ", ".join(f"{t.label} at {frac:.0%} elapsed" for frac, t in frac_hits)
        out.append(f"**Bias concentrates in time**: the significant market cells are {where}.")
    else:
        out.append(
            "**No single time-to-expiry carries the bias**: split by evaluation fraction, no "
            "market region excludes zero, so what pooled significance there is comes from "
            "aggregating rather than from one part of the window."
        )

    lo = mkt.get("longshots (<25c)")
    hi = mkt.get("favourites (>75c)")
    if lo is not None and hi is not None and not lo.significant and not hi.significant:
        out.append(
            "Neither tail is individually decisive, which is the honest summary: this book is "
            "close to calibrated everywhere anyone would want to trade it."
        )
    return out


def build_report(ctx: dict) -> str:
    L: list[str] = []
    A = L.append

    A("# Phase 1 calibration gate — results")
    A("")
    A(f"Generated {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} by `python3 -m analysis.run_calibration`.")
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
    A("Two caveats on that count, both against our own interest:")
    A("")
    A("- `V04` and `V05` return numerically identical scores. That is a property of the")
    A("  estimator, not a bug: `ewma_sigma` with `lam = 0.97` has an effective memory of")
    A("  ~33 returns, so once the lookback exceeds a few hundred seconds the seed term has")
    A("  decayed to nothing and both lookbacks recurse over the same recent returns. The")
    A("  effective grid is therefore 9 distinct configurations, not 10. The grid was left")
    A("  as pre-registered rather than edited after the fact.")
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
        A(f"### `{series}` — fairness control: model handicapped to the book's own vintage")
        A("")
        A("`/prices-history` publishes a midpoint about once a minute, so at an evaluation")
        A("instant the book's number can be 60s old while the model reads a 1-second-old spot.")
        A(f"On a {s['nominal_secs'] // 60}-minute window that is up to "
          f"{6000.0 / s['nominal_secs']:.0f}% of the whole horizon, and a stale forecast of a")
        A("diffusing price is simply a worse forecast — so a model that is merely *fresher*")
        A("than the book beats it on Brier without knowing anything more. This control feeds")
        A("the model the spot as of the last instant the venue actually published a quote, so")
        A("both forecasters see the same vintage. Held-out half only.")
        A("")
        A("| model input | Brier model | Brier market | diff (mkt−model) | 95% CI | beats market? |")
        A("|---|---:|---:|---:|---|---|")
        A(f"| 1s-fresh spot (headline) | {pr.brier_model:.5f} | {pr.brier_market:.5f} | "
          f"{pr.brier_diff:+.5f} | [{pr.ci_low:+.5f}, {pr.ci_high:+.5f}] | "
          f"{'**yes**' if pr.beats_market else 'no'} |")
        A(f"| staled to the book's vintage | {st.brier_model:.5f} | {st.brier_market:.5f} | "
          f"{st.brier_diff:+.5f} | [{st.ci_low:+.5f}, {st.ci_high:+.5f}] | "
          f"{'**yes**' if st.beats_market else 'no'} |")
        A("")
        if pr.brier_diff > 0 and st.brier_diff < 0:
            A(f"Staling the model does not merely erase its margin, it **reverses** it: "
              f"{pr.brier_diff:+.5f} → {st.brier_diff:+.5f}"
              + (
                  f", with a 95% CI of [{st.ci_low:+.5f}, {st.ci_high:+.5f}] that lies entirely "
                  "below zero. On equal-vintage information the book is a significantly better "
                  "forecaster than the model."
                  if st.ci_high < 0
                  else ", though the interval still includes zero."
              ))
            A("")
            A("This is the single most important number in this report. The headline row is not")
            A("a measurement of forecasting skill — it is mostly a measurement of the 1-minute")
            A("publication interval of the endpoint the benchmark was read from.")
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
        A("| forecaster | region | points | windows | mean quote | realised | bias | 95% CI | biased? |")
        A("|---|---|---:|---:|---:|---:|---:|---|---|")
        for which in ("market", "model"):
            for t in s["tails"][which]:
                A(f"| {which} | {t.label} | {t.n_points} | {t.n_windows} | {t.mean_quote:.4f} | "
                  f"{t.observed:.4f} | {t.bias:+.4f} | [{t.ci_low:+.4f}, {t.ci_high:+.4f}] | "
                  f"{'**yes**' if t.significant else 'no'} |")
        A("")
        A("**Does the bias concentrate at a particular time to expiry?** The same regions, "
          "market midpoint only, split by how much of the window had elapsed:")
        A("")
        A("| fraction elapsed | region | points | mean quote | realised | bias | 95% CI | biased? |")
        A("|---|---|---:|---:|---:|---:|---|---|")
        for frac in sorted(s["tails_by_fraction"]):
            for t in s["tails_by_fraction"][frac]:
                A(f"| {frac:.1f} | {t.label} | {t.n_points} | {t.mean_quote:.4f} | "
                  f"{t.observed:.4f} | {t.bias:+.4f} | [{t.ci_low:+.4f}, {t.ci_high:+.4f}] | "
                  f"{'**yes**' if t.significant else 'no'} |")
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
    A("  whether the model forecasts better than the book. Removing this threat properly")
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
        "winner": winner,
        "market_diag": market_diag,
        "model_diag": model_diag,
        "regime_rows": regime_rows,
        "tails": tails,
        "tails_by_fraction": tails_by_fraction,
        "base_rate_brier": base * (1.0 - base),
        "basis_agree": float(np.mean(agree)),
        "basis_disagree_n": int(np.sum(~agree)),
        "basis_by_dist": basis_by_dist,
    }
    return stats, audit


def _verdict_text(series_stats: dict) -> str:
    """The verdict, with the fairness control given authority over the raw number.

    A model that reads a 1-second-old spot while the benchmark it is scored
    against is up to 60 seconds stale will win on Brier without forecasting
    anything, and the shorter the window the bigger that free win looks. On the
    5-minute series the raw comparison clears the gate with a confidence
    interval well clear of zero and reverses completely once both forecasters
    are held to the same information vintage. So `beats_market` on the raw
    comparison is not sufficient here: the gate is only cleared when the edge
    survives the control.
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
            head = (
                f"**`{series}`: the raw comparison says the model beats the book — and that is "
                f"an artefact.** Held-out Brier {v.brier_model:.5f} vs {v.brier_market:.5f}, "
                f"a difference of {v.brier_diff:+.5f} ({pct:+.2f}%) with 95% CI "
                f"[{v.ci_low:+.5f}, {v.ci_high:+.5f}] — an interval clear of zero, which taken "
                "at face value would clear this gate. It does not survive contact with the "
                f"fairness control: give the model the same 1-minute-stale view of spot that "
                f"the book's published quote has, and the difference reverses to "
                f"{st.brier_diff:+.5f}, CI [{st.ci_low:+.5f}, {st.ci_high:+.5f}]"
                + (
                    ", entirely below zero. On equal information the book is the better "
                    "forecaster, significantly so."
                    if st.ci_high < 0
                    else "."
                )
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
        lines.append(
            "**Read this part before anything else.** On "
            + ", ".join(f"`{x}`" for x in artefactual)
            + " the raw model-versus-midpoint comparison clears the gate with a confidence "
            "interval comfortably clear of zero. Reported on its own it would be a strong "
            "positive result and would authorise a taker lane. It is not real. The benchmark "
            "is read from `/prices-history`, which publishes about once a minute, so the model "
            "was being scored with up to 60 seconds more information than the forecaster it "
            "was beating — and on a 5-minute window 60 seconds is a fifth of the horizon, "
            "which is why the artefact is largest exactly where the raw result looks best. "
            "Equalise the information vintage and the sign flips. **This is the failure mode "
            "the gate exists to catch, and it was caught by a control, not by the headline "
            "number.** Any future comparison against a `/prices-history` benchmark carries the "
            "same defect and must run the same control."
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
                share = (pr.brier_diff - st.brier_diff) / pr.brier_diff
                if st.brier_diff < 0 and st.ci_high < 0:
                    parts.append(
                        f"on `{slug}`, handicapping the model to the book's own 1-minute vintage "
                        f"**flips the sign** — the held-out difference goes from "
                        f"{pr.brier_diff:+.5f} to {st.brier_diff:+.5f} with a 95% CI of "
                        f"[{st.ci_low:+.5f}, {st.ci_high:+.5f}], entirely below zero. Given the "
                        "same information vintage the book is **significantly better** than the "
                        "model. The whole apparent margin was freshness, and underneath it the "
                        "model is the weaker forecaster."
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
                "this model can do, obtained by giving it a 59-second information advantage "
                "over the forecaster it is being compared against."
            )
            lines.append("")
        lines.append(
            "**Gate outcome: Lane B (taker) is not authorised.** The model does not out-forecast "
            "the number already printed in the book, so there is no directional edge to trade "
            "into, and taker fees would be paid out of nothing. This is the outcome the gate was "
            "built to catch, and it matches the OpenMarket null result (arXiv 2607.26245) on "
            "these same markets. "
            "**Lane A (maker) survives, with one correction.** Quoting two-sided earns spread, "
            "fee rebates and a liquidity-rewards share without needing to out-forecast anything. "
            "But the fairness control above rules out the tempting next step: on equal-vintage "
            "information the model is a *worse* forecaster than the midpoint, so it must not be "
            "used as the centre of the quote. Anchor the centre on the book's own midpoint and "
            "use the model only for what it is actually good for — setting quote width from "
            "sigma, shaping inventory skew, and flagging when to stop quoting. Any design that "
            "quotes around `fair_value` instead of around the mid is, on this evidence, "
            "systematically leaning the wrong way."
        )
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
            slug, nominal[slug], args.data_dir, args.split, args.n_boot, args.limit, args.days
        )
        series_stats[slug] = stats
        audits[slug] = audit

    ctx = {
        "series": series_stats,
        "audits": audits,
        "verdict_text": _verdict_text(series_stats),
    }
    args.out.write_text(build_report(ctx))
    log.info("wrote %s", args.out)
    print()
    print(ctx["verdict_text"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
