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

### Configuration

Series, lookahead depth, and paths live in [recorder/config.py](recorder/config.py).
`RECORDER_DATA_DIR` and `RECORDER_STATUS_PATH` override the defaults.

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
