# predicted-printing

A Polymarket short-duration crypto trading system, built evidence-first.

The target is the [learnwithmeai "Claude Code Polymarket bot"](https://www.learnwithmeai.com/p/claude-code-polymarket-bot),
which reported **2.1x in 18 days** on Bitcoin 5-minute up/down markets. That
result was paper-only, with no fees and no slippage modelled. The goal here is
to beat it *measurably* — under honest execution assumptions, with confidence
intervals rather than a single lucky run.

The infrastructure is public. The strategy design and the market research
behind it are kept private, for the same reason a market maker does not publish
its quotes: the counterparties here are mostly other bots.

## Why this is not a copy of that bot

Polymarket introduced taker fees on crypto markets in January 2026
(`fee = shares × 0.07 × p(1−p)`, about 3.5% of notional per side at 50¢)
specifically to kill the latency and favourite-following strategies that bot
belongs to. The only fully documented live results for that approach are
losses. **Makers pay zero and earn rebates**, which is where this system
plays instead.

On 2026-08-07 Polymarket also switched settlement from a point-in-time
snapshot to a **Chainlink TWAP** (30s for 5-minute markets, 60s for 15-minute
and 4-hour) and opened a $1M liquidity-rewards program. Every fair-value model
written before that date targets the wrong variable.

## Phase 0: the recorder (current)

The settlement oracle feed and order-book depth have **no history endpoint**.
They can only be captured live — every hour not recorded is permanently
unrecoverable. That makes the recorder the first thing built, before any
modelling or strategy work.

```bash
pip install -r requirements.txt
python3 -m recorder.main
```

Everything outside `recorder/` — `model/`, `analysis/`, `backfill/` and the
tests — additionally needs `pip install -r requirements-model.txt` (numpy,
scipy, pandas, pyarrow, pytest). The split is deliberate: the recorder stays
runnable on the standard library plus `websockets`, so the one process whose
input cannot be re-fetched has the fewest things that can break it.

Run it under systemd rather than by hand — see [Keeping it
running](#keeping-it-running). Doing it by hand cost about 15 hours of
unrecoverable capture in the first two days.

It runs three independent, self-restarting streams:

| Stream | Source | What it captures |
|---|---|---|
| `rtds` | `wss://ws-live-data.polymarket.com` | Chainlink TWAP-30s/60s (the actual settlement prices), Chainlink spot, and Binance spot — all assets |
| `clob` | `wss://ws-subscriptions-clob.polymarket.com/ws/market` | L2 book snapshots, incremental price changes with BBO, and trades |
| `gamma` | `https://gamma-api.polymarket.com` | Window discovery: token IDs, condition IDs, settlement config, expiry |

Everything is unauthenticated and read-only. Nothing in this process can place
an order or touch a wallet.

### Output

Messages are written **verbatim** as gzipped JSONL, rotated hourly:

```
data/raw/rtds/rtds-20260808-01Z.jsonl.gz
data/raw/clob/clob-20260808-01Z.jsonl.gz
data/raw/gamma/gamma-20260808-01Z.jsonl.gz
```

Each line wraps the untouched upstream message with local receive timestamps:

```json
{"rx_ns":1786153849659851726,"rx":"2026-08-08T01:50:49.659852Z","src":"rtds",
 "raw":{"topic":"crypto_prices_twap_thirty","payload":{"symbol":"btc/usd","value":64936.3,"window_s":30}}}
```

Storing raw rather than parsed data is deliberate. A schema misread in a
parser can be fixed and re-run against this archive; a schema misread in the
recorder would destroy the data itself. Keeping both the venue timestamp
(inside `raw`) and the local one (`rx_ns`) is what allows feed latency and
clock drift to be measured later instead of assumed.

Throughput is roughly **5.6 GB/day** compressed across four series.

### Health

`data/status.json` is rewritten every 15 seconds:

```json
{"updated":"2026-08-08T01:52:17Z","healthy":true,
 "streams":{"rtds":{"messages":2618,"last_message_age_secs":0.4,"stale":false}},
 "windows":[{"series":"btc-up-or-down-5m","event_slug":"btc-updown-5m-1786153800","ends_in_secs":162.1}]}
```

A stream that goes quiet past its threshold is flagged `stale` and logged.
Health is also asserted per *series*, not only per stream: all four series
share one Gamma sink, so one of them going dark writes no record, moves no
counter, and would otherwise leave every stream reporting healthy while its
order-book subscription drains to nothing. `series_without_windows` names any
configured series with no live window, and its presence makes the snapshot
unhealthy.

`data/status.json` only ever describes the present moment, and the process log
is rotated and untracked, so a finished outage leaves no evidence in either.
Recovered outages are therefore appended to `data/gaps.jsonl` — one line per
stream recovery, with the measured duration — and fsynced.

### Measuring what is missing

```bash
python3 -m recorder.archive data/raw   # are the files that exist readable
python3 -m recorder.gaps data/raw      # what is not there at all
```

These answer different questions and the first cannot reach the second. The
sink creates a file only when it has a message to write, so an outage covering
a whole hour leaves **no file**, and a check that iterates the files it can find
is structurally unable to report a hole with no filename. `recorder.gaps` walks
`rx_ns` across every file in receive order and reports missing hour-stamps,
every inter-record gap longer than the stream's staleness threshold, and a
coverage percentage per stream.

Measured on the archive as of 2026-08-09T19Z, across 41.4 hours: **54.6%
coverage**, 16 hours with no file at all, in two blocks (11.55 h and 6.87 h)
during which all three streams stopped together while the process itself stayed
alive — the signature of a host suspend, not a crash. The remaining rtds gaps
are 30–40 s watchdog reconnects.

### Configuration

Series, lookahead depth, and paths live in [recorder/config.py](recorder/config.py).
`RECORDER_DATA_DIR`, `RECORDER_STATUS_PATH` and `RECORDER_GAPS_PATH` override
the defaults.

### Keeping it running

A hand-started process dies with the terminal that started it, and the archive
above is what that costs. [deploy/polymarket-recorder.service](deploy/polymarket-recorder.service)
is the unit actually in use:

```bash
cp deploy/polymarket-recorder.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now polymarket-recorder.service
loginctl enable-linger $USER      # required, see below
```

Two details that are load-bearing rather than boilerplate:

- **`loginctl enable-linger`** — without it the user manager is torn down at
  logout and the recorder dies with it, which is the same failure as running it
  by hand, only quieter.
- **The unit uses an absolute interpreter path.** systemd does not inherit the
  login shell's `PATH`, so `env python3` resolves to the system Python, which
  has no `websockets` and fails on import. Change the path in the unit to
  whichever interpreter has the dependency installed.

`Restart=always` with `StartLimitIntervalSec=0` retries forever instead of
parking in `failed` after a burst — a night spent in `failed` is exactly the
outage the unit exists to prevent.

## Field notes

Behaviours measured live on 2026-08-07, each of which fails silently if missed:

- Gamma returns **403** to urllib's default User-Agent. An explicit UA is required.
- `clobTokenIds` is a JSON-encoded **string**, not a list.
- `startDate` on an event is when the row was *created* (~24h early), not when
  the trading window opens. The window start is the epoch in the slug.
- Querying `closed=false` without `end_date_min` returns stale never-resolved
  events from months back alongside the live ones.
- `/prices-history` returns `[]` for expired markets unless explicit
  `startTs`/`endTs` are passed.
- The 5m/15m markets settle on **Chainlink**, but the **hourly** markets settle
  on the **Binance BTC/USDT candle**. Different oracles, same-looking products.

## Status

Phase 0 (recorder) — running. Phases 1–4 (backfill, calibration, backtest,
paper) follow. Phase 5 (live) is gated behind explicit human approval and a
jurisdiction check; Polymarket's international API blocks US order placement.

Nothing here is investment advice.
