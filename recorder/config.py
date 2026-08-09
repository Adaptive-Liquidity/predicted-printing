"""Static configuration for the Phase 0 recorder.

Every value here was verified against the live APIs on 2026-08-07; see
../research/01-polymarket-api-surface.md for provenance.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_WS = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
RTDS_WS = "wss://ws-live-data.polymarket.com"

# Gamma returns 403 to urllib's default agent; any explicit UA is accepted.
HTTP_HEADERS = {
    "User-Agent": "aeon-polymarket-recorder/0.1",
    "Accept": "application/json",
}

# RTDS carries every asset on one topic, so no per-symbol subscription is
# needed. `crypto_prices` is Binance spot; the `chainlink` and `twap_*` topics
# are the feeds the 5m/15m/4h markets actually settle against.
RTDS_TOPICS = (
    "crypto_prices",
    "crypto_prices_chainlink",
    "crypto_prices_twap_thirty",
    "crypto_prices_twap_sixty",
)

# Heartbeat cadences required by each venue (docs + observed).
CLOB_PING_SECS = 10.0
RTDS_PING_SECS = 5.0


@dataclass(frozen=True)
class Series:
    """A recurring Polymarket market series to record."""

    slug: str
    series_id: int
    window_secs: int
    # How many not-yet-closed windows to hold an order-book subscription on.
    # Windows are created ~24h early, so this bounds the subscription set to
    # the ones with live quoting rather than every pre-created shell.
    lookahead: int = 2


# Ranked per PLAN.md: 15m is the core lane, hourly the no-basis-risk lane,
# 5m maker-only. Recording is cheap; strategy selection happens downstream.
SERIES: tuple[Series, ...] = (
    Series("btc-up-or-down-15m", 10192, 900, lookahead=2),
    Series("btc-up-or-down-5m", 10684, 300, lookahead=3),
    Series("eth-up-or-down-5m", 10683, 300, lookahead=2),
    Series("btc-up-or-down-hourly", 10114, 3600, lookahead=1),
)

DISCOVERY_POLL_SECS = 30.0

# Reconnect backoff: fast first retry so a routine disconnect costs ~1s of
# depth, then exponential up to a ceiling so an outage does not hammer the API.
BACKOFF_START = 1.0
BACKOFF_MAX = 60.0

# A stream that has produced nothing for this long is reported unhealthy.
# The book feed is quiet between trades, so this is deliberately generous;
# RTDS ticks about once a second.
STALE_AFTER_SECS = {"clob": 180.0, "rtds": 30.0, "gamma": 180.0}


@dataclass
class Settings:
    data_dir: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "RECORDER_DATA_DIR",
                Path(__file__).resolve().parent.parent / "data" / "raw",
            )
        )
    )
    status_path: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "RECORDER_STATUS_PATH",
                Path(__file__).resolve().parent.parent / "data" / "status.json",
            )
        )
    )
    # status.json only ever describes now, and the process log is rotated and
    # untracked, so a finished outage leaves no trace in either. Recovered
    # outages are appended here and kept.
    gaps_path: Path = field(
        default_factory=lambda: Path(
            os.environ.get(
                "RECORDER_GAPS_PATH",
                Path(__file__).resolve().parent.parent / "data" / "gaps.jsonl",
            )
        )
    )
    # Roll a new file every hour so a crash can never corrupt more than the
    # current hour, and so files stay individually loadable.
    rotate_secs: int = 3600

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir)
        self.status_path = Path(self.status_path)
        self.gaps_path = Path(self.gaps_path)
