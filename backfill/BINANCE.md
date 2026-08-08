# Binance spot 1-second klines

High-resolution spot tape covering the same periods as the recorded Polymarket
windows, so short-horizon realized volatility and distance-from-window-open can
be computed over the exact seconds the book was quoting.

```bash
python3 -m backfill.binance --symbol BTCUSDT --days 14
python3 -m backfill.binance --symbols BTCUSDT,ETHUSDT --days 14
python3 -m backfill.binance --symbols BTCUSDT --start 2026-08-01 --end 2026-08-05
```

```python
from backfill.binance import load_klines, price_at

k = load_klines("BTCUSDT", window_open_epoch, window_close_epoch)
move = k["close"][-1] / price_at("BTCUSDT", window_open_epoch) - 1
```

## Read this before modelling with it

**Binance spot is the signal. It is not the settlement source.**

Polymarket's 5-minute and 15-minute up/down markets settle on a **Chainlink
TWAP** (30s and 60s respectively, as of 2026-08-07). Only the **hourly** markets
settle on the **Binance BTC/USDT candle**. Same-looking products, different
oracles.

So a model fit on this data predicts *Binance spot*, and for the 5m/15m series
that is a proxy for the settlement variable, not the variable itself. The gap
between them is basis risk, and it does not average out where it matters: the
working estimate is that around **15% of near-the-money windows settle on the
opposite side** from where the Binance print sat. Near-the-money is precisely
the region where a fair-value model is deciding anything, so that error is
concentrated exactly where the edge is supposed to be.

Two consequences for anything built on this module:

- Backtest 5m/15m strategies against the **recorded Chainlink TWAP feed** as
  the settlement truth, and use Binance only as an input feature. Scoring a
  5m strategy against the Binance close measures the wrong thing.
- The hourly series is the one lane with **no basis risk**. A model validated
  there is validated against its actual settlement source.

The 15% figure is a prior carried in from research, not yet measured from our
own data. It cannot be measured until the recorder's Chainlink capture and this
archive overlap — see [Cross-validation](#cross-validation) below.

## Why the bulk archive and not the REST API

`api.binance.com` returns **HTTP 451** from a US IP; the kline endpoint is
simply unavailable here. `data.binance.vision` — the bulk archive behind the
same brand — is reachable and carries 1s spot klines back to each symbol's
listing (verified `BTCUSDT-1s-2017-08.zip` through the present).

There is deliberately **no fallback to the live API**. A fallback would work on
one machine and 451 on another, which is worse than one failure mode.

```
https://data.binance.vision/data/spot/{daily|monthly}/klines/{SYMBOL}/{interval}/{SYMBOL}-{interval}-{YYYY-MM-DD|YYYY-MM}.zip
                                                                                    ...same name... .zip.CHECKSUM
```

Futures have **no 1s klines** (404 on every path tried). Spot only.

This module pulls **daily** files only. Monthly files exist and are one request
instead of thirty, but a day is the unit of resumability: an interrupted
monthly pull throws away 71 MB of work, and mixing the two would mean two code
paths deciding which one already covers a given date.

## Measured facts

Verified live 2026-08-07/08 from a US IP.

| | |
|---|---|
| Daily zip, BTCUSDT 1s | 1.83 – 2.62 MB (14-day sample) |
| Daily zip, ETHUSDT 1s | 1.43 – 2.17 MB |
| Uncompressed CSV | ~12.5 MB/day |
| Rows per day | **exactly 86,400** on every day sampled |
| Parsed `.npz` cache | ~3.4 MB per symbol-day |
| Publication lag | ~T+1; today is never available, yesterday usually is |
| Monthly zip, BTCUSDT 1s | 71.6 MB (2026-07) |

A 14-day, two-symbol backfill measured end to end:

```
downloaded         26 symbol-days (2 already cached)
bytes downloaded   50,974,665
rows indexed       2,419,200
date span          2026-07-25..2026-08-07
elapsed            53.2s
disk raw           55,129,703 bytes
disk parsed        96,781,720 bytes
```

**Budget roughly 5.4 MB per symbol-day on disk** (2.0 MB zip + 3.4 MB index).
Two symbols for a year is about 4 GB. That is small next to the recorder's
5.6 GB/day, but it is not free, and the parsed index is the larger half.
Deleting `data/binance/parsed/` is always safe — it rebuilds from the zips.

Re-running a completed backfill: **0.08 s, zero bytes**, checksums re-verified.

### Surprises

- **Timestamps are in MICROseconds.** `open_time` for 2026-08-05T00:00:00Z is
  `1785888000000000`. Binance's REST API returns milliseconds and every
  reference documents this column as milliseconds. Read as ms, that value is
  the year 58539 — which is loud. What is *not* loud is the same mistake in a
  duration: a 15-minute window becomes 900,000 seconds and the query returns
  everything. The parser normalises by magnitude, so a revert to ms keeps
  working rather than shifting the tape 1000x in silence.
- **No gaps.** Every day sampled had all 86,400 seconds present, including
  zero-volume seconds (which carry a flat OHLC and `trades=0`). Do not assume
  a missing second means anything other than a broken file.
- **Files are not header-less forever.** Some vintages of these archives carry a
  header row. The parser tolerates one unparseable leading row and fails loudly
  on a second, rather than skipping rows wherever they appear.

## Integrity

Every file is checked against its published SHA-256 sidecar, on download **and**
on every cache hit.

This is not ceremony. A truncated download decompresses to a *shorter but
perfectly valid* CSV — `zipfile` does not complain, the rows that are there are
correct, and the only symptom is that some seconds are missing. That flows
straight into a realized-volatility estimate as a lower number, and there is no
downstream check that would catch it. The hash is the only thing between that
and a plausible-looking wrong answer.

On mismatch, `fetch_day` deletes the local file and raises `ChecksumMismatch`,
so the next run refetches instead of skipping a corrupt file forever. Verified
by flipping one byte in a cached zip: detected, deleted, refetched, byte-identical.

Re-hashing costs ~2 MB per cached day. `--no-reverify` skips it and is the
weaker mode; it exists for sweeps over hundreds of days, not for normal use.

Downloads land through a `.part` temp name and `os.replace`, so a process killed
mid-write cannot leave a short file that the next run's existence check waves
through.

## Layout

```
data/binance/raw/BTCUSDT/BTCUSDT-1s-2026-08-07.zip           # verbatim, as served
data/binance/raw/BTCUSDT/BTCUSDT-1s-2026-08-07.zip.CHECKSUM  # published hash, kept
data/binance/parsed/BTCUSDT/BTCUSDT-1s-2026-08-07.npz        # int64 times + (N,4) float64
```

The zip is kept verbatim for the same reason the recorder stores raw messages:
a parser bug is then a re-run, not a redownload, and the published checksum
stays meaningful against the bytes on disk. `data/` is gitignored.

`BINANCE_DATA_DIR` overrides the root. `BINANCE_DAY_CACHE` sets how many days
stay resident in memory (default 16).

## Lookup API

`load_klines(symbol, start_epoch, end_epoch)` — epochs in **seconds**,
half-open `[start, end)` so back-to-back windows tile without double-counting
the boundary second.

Returns a numpy structured array with fields
`open_time_ms, open, high, low, close` when numpy is installed, and a list of
`(open_time_ms, open, high, low, close)` tuples when it is not. Both index and
unpack identically; only vectorised field access (`k["close"]`) is numpy-only.

Measured on a 15-minute window (900 rows): **4.5 ms cold** (loads the day's
`.npz`), **0.013 ms warm** from the in-process LRU. Without numpy: 144 ms cold,
because the zip is re-decoded, and 0.061 ms warm. Sweeping thousands of windows
over a handful of days is therefore bounded by the day cache, not by the query.

`price_at(symbol, epoch)` returns the close of the last kline at or before
`epoch` — "where was spot when this window opened". It raises rather than
returning a print more than `max_staleness_secs` old (default 60), because a
stale price silently substituted for a missing one is what makes a
distance-from-open feature look informative when it is not.

Both raise `MissingDay` if a UTC day in range was never backfilled. Returning a
short result instead would let a gap in the archive reach a volatility estimate
disguised as a flat market. Unit confusion is rejected too: an epoch large
enough to be milliseconds is an error, not a reinterpretation.

## Cross-validation

The recorder captures Binance spot live on the RTDS `crypto_prices` topic
(symbol `btcusdt`, price in `full_accuracy_value`). Comparing those ticks
second-by-second against this archive is the real check that the two agree, and
it is the check that would catch a units or alignment error that all the
internal consistency tests above would pass.

**It cannot be run yet.** The recorder started at 2026-08-08T01:50Z and the
archive's latest published day is 2026-08-07 — no overlap. Run it once
`BTCUSDT-1s-2026-08-08.zip` publishes.

What is available now is a continuity check across the seam, which is
consistent but proves much less:

```
archive close  2026-08-07T23:59:59Z   64923.19
recorder live  2026-08-08T01:50:50Z   64913.38   (1h51m later, -9.81)
```
