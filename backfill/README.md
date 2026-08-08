# backfill

Phase 1. The recorder captures what has no history endpoint; this package
fetches what does.

The immediate purpose is calibration data for a fair-value model: a large set of
**settled** windows, each with the resolution, the minute-by-minute quote path,
and the trade tape. One module per source, so a failing venue cannot take the
others down with it.

## Polymarket

```bash
python3 -m backfill.polymarket --series btc-up-or-down-15m --days 14
python3 -m backfill.polymarket --all-series --days 7
```

| Flag | Default | Meaning |
|---|---|---|
| `--series SLUG` | — | Repeatable. One of the four series in [recorder/config.py](../recorder/config.py) |
| `--all-series` | — | Every configured series |
| `--days N` | `7` | Lookback, fractional allowed |
| `--until ISO` | now | End of the range, e.g. `2026-07-25T00:00:00Z` |
| `--workers N` | `4` | Windows fetched concurrently |
| `--max-windows N` | — | Stop after N *new* windows per series; for smoke tests |
| `--data-dir PATH` | `data/backfill` | Output root |

Exit status is `1` if any window failed or the run was interrupted, so it is
usable from a scheduler.

### Output

One gzipped JSONL file per series per UTC day, keyed on the day the window
*ended*:

```
data/backfill/btc-up-or-down-15m/windows-20260807.jsonl.gz
```

One record per window:

```json
{"series":"btc-up-or-down-15m","event_slug":"btc-updown-15m-1786070700",
 "window_start":1786070700,"window_start_iso":"2026-08-07T02:45:00Z","window_start_source":"slug",
 "window_end":1786071600,"window_end_iso":"2026-08-07T03:00:00Z","window_secs":900,
 "condition_id":"0x3f25…","token_ids":["1085…","1033…"],
 "outcomes":["Up","Down"],"outcome_prices":["0","1"],
 "winning_index":1,"winning_outcome":"Down","winning_token_id":"1033…",
 "closed_time":"2026-08-07 03:01:25+00","uma_resolution_status":"resolved",
 "crypto_market_config":{"id":"btc-15m-twap-60","asset":"btc","duration":"15m",
                         "twapEnabled":true,"twapLookbackSeconds":60},
 "price_range":[1786070520,1786071780],"trade_range":[1786069800,1786072500],
 "prices":{"1085…":[{"t":1786070528,"p":0.505}]},"price_points":{"1085…":21,"1033…":21},
 "trades":[{"timestamp":1786069815,"side":"BUY","outcome":"Down","price":0.5,"size":15}],
 "trade_count":883,
 "event":{"…":"the whole Gamma event, verbatim"}}
```

`event` holds the untouched Gamma payload, for the same reason the recorder
stores raw frames: a field we do not need today is free to keep and impossible
to recover once the window ages out. The flattened fields above it are
convenience, not the source of truth.

`price_range` and `trade_range` are wider than the window on purpose. Midpoints
are published before the open and after the close, quoting starts up to ~15
minutes early, and the settle-time prints land seconds *after* `endDate` —
fetching tight to the window silently clips all three. Every raw timestamp is
kept, so downstream can narrow the range; it cannot widen it.

### Resuming

Records are appended one at a time, each as its own gzip member, flushed and
`fsync`ed before the next fetch starts. A re-run reads what is on disk and
fetches only the missing windows, so an interrupted backfill continues rather
than repeats, and an interrupt costs at most the record in flight.

If a previous run *was* killed mid-write, the tail member is truncated. Since
everything after a torn member is unreadable to a normal gzip reader, the store
drops those bytes on the next touch (logged) instead of appending behind them
and burying the new records too. Deleting a day file is the way to force a
refetch of that day.

A window that fails is **not** written, so the next run retries it. A window
that legitimately returns nothing (empty price path, no trades) *is* written,
with the counts recorded — that distinction is what stops a quiet market from
being retried forever and a broken fetch from being mistaken for a quiet one.

### Summary

```
series                     found  stored     new  failed  no-price  unresolved   points    trades
-------------------------------------------------------------------------------------------------
btc-up-or-down-15m            95      12      83       0         0           0     3458     68473
```

`found` is windows in range, `stored` already on disk, `new` fetched this run.
Failures are listed under the table with their reason; re-running retries them.

### Field notes

Measured live on 2026-08-07/08. Each of these fails silently or truncates the
result set rather than raising:

- Gamma returns **403** to urllib's default User-Agent. An explicit UA is required.
- `markets[0].clobTokenIds`, `outcomes` and `outcomePrices` are JSON-encoded
  **strings**, not lists.
- Event `startDate` is when the row was created, ~24h before the window opens.
  The real window start is the unix epoch in the slug (`btc-updown-15m-1786154400`).
  **The hourly series is the exception** — its slugs are
  `bitcoin-up-or-down-august-7-2026-1am-et`, with no epoch at all, so its start
  is derived from `endDate` minus the series duration and tagged
  `window_start_source: "derived"`.
- Gamma silently **caps `limit` at 100** no matter what is requested. A two-day
  15m range is 192 windows and looks complete at 100. Worse, `offset` must
  advance by the number of rows actually returned: `offset=200` against the
  100-row cap returns `[]`, not the third page, so a naive pager sees an early
  end of results rather than an error.
- `/prices-history` returns an empty history for an expired market unless
  explicit `startTs`/`endTs` are passed. `fidelity` is in **minutes** and 1 is
  the floor; in practice that yields roughly one midpoint per minute.
- `/trades` returns newest-first and answers 400 past `offset=10000`, so a
  window busier than that is bisected in time rather than paged.
- A **nonexistent** token or condition id returns HTTP 200 with an empty body
  from both `/prices-history` and `/trades` — identical to a genuinely quiet
  market. The `no-price` column in the summary is the only signal that a token
  mapping has gone wrong; a nonzero value there deserves investigation, not a
  shrug.
- The hourly series has `cryptoMarketConfig: null`, no TWAP fields at all,
  consistent with it settling on the Binance candle rather than the Chainlink
  TWAP the 5m/15m markets use. Same-looking product, different oracle.

Request rates are held at roughly a quarter of the published ceilings
(500/10s Gamma, 1000/10s CLOB, 200/10s data-api). A backfill is never urgent,
and being throttled mid-run costs more time than the extra rate saves.

Everything used here is public, unauthenticated and read-only.
