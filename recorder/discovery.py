"""Gamma window discovery.

Polymarket creates each up/down window as its own event roughly 24 hours ahead
of time, so the job here is not to detect creation but to keep a rolling set of
the windows close enough to expiry to be worth subscribing to.

Two field-level traps, both measured on 2026-08-07 and both silent if missed:

* `clobTokenIds` arrives as a JSON-encoded *string*, not a list.
* `startDate` is when the market row was created (~24h early), not when the
  trading window opens. The real window start is the epoch in the slug, and the
  window end is `endDate`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

from . import config
from .sink import JsonlSink

log = logging.getLogger("recorder.discovery")


@dataclass(frozen=True)
class Window:
    """One tradable window and the CLOB tokens that quote it."""

    series_slug: str
    event_slug: str
    condition_id: str
    token_ids: tuple[str, ...]
    end: datetime

    @property
    def seconds_remaining(self) -> float:
        return (self.end - datetime.now(UTC)).total_seconds()


def _get_json(url: str, timeout: float = 20.0) -> object:
    # Gamma 403s urllib's default User-Agent, so the header block is required
    # rather than cosmetic.
    req = urllib.request.Request(url, headers=config.HTTP_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def _parse_event(series: config.Series, event: dict) -> Window | None:
    markets = event.get("markets") or []
    if not markets:
        return None
    market = markets[0]
    raw_tokens = market.get("clobTokenIds")
    if not raw_tokens:
        # Seen on freshly created shells before the book is provisioned.
        return None
    try:
        tokens = json.loads(raw_tokens) if isinstance(raw_tokens, str) else raw_tokens
    except json.JSONDecodeError:
        log.warning("unparseable clobTokenIds on %s", event.get("slug"))
        return None
    end_raw = event.get("endDate")
    if not tokens or not end_raw:
        return None
    try:
        end = datetime.fromisoformat(str(end_raw).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        # A malformed endDate used to propagate out of the executor and abort
        # the whole poll cycle, taking the other series' subscriptions with it.
        # One unusable event is worth exactly one skipped event.
        log.warning("%s: unparseable endDate %r on %s", series.slug, end_raw, event.get("slug"))
        return None
    return Window(
        series_slug=series.slug,
        event_slug=event.get("slug", ""),
        condition_id=market.get("conditionId", ""),
        token_ids=tuple(str(t) for t in tokens),
        end=end,
    )


def _fetch_series(series: config.Series, sink: JsonlSink) -> list[Window]:
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urllib.parse.urlencode(
        {
            "series_id": series.series_id,
            "closed": "false",
            # Without end_date_min, Gamma returns stale never-resolved events
            # from months ago alongside the live ones.
            "end_date_min": now,
            "order": "endDate",
            "ascending": "true",
            "limit": series.lookahead,
        }
    )
    events = _get_json(f"{config.GAMMA_BASE}/events?{query}")
    if not isinstance(events, list):
        log.warning("%s: unexpected Gamma payload type %s", series.slug, type(events))
        return []

    windows = []
    for event in events:
        # Archive the event verbatim: this is the only record of the market's
        # settlement configuration and token mapping as it stood at capture
        # time, and it is what lets a backtest reconstruct the window later.
        sink.write("gamma", {"series": series.slug, "event": event})
        window = _parse_event(series, event)
        if window is not None:
            windows.append(window)
    return windows


@dataclass
class SeriesState:
    """Per-series poll outcome, tracked separately from the aggregate.

    Four series share one Gamma sink and one staleness clock, so a series that
    keeps answering with nothing usable writes no record of its own, moves no
    counter, and leaves the aggregate looking healthy while its subscription
    quietly drains to zero as the last window expires. On a 5m series that is
    about ten minutes from fine to blind. The only way to see it is to hold the
    state per series and check every configured one.
    """

    last_success: float | None = None
    last_fetch_ok: float | None = None
    consecutive_empty: int = 0
    windows: int = 0


class Discovery:
    """Maintains the live set of windows across every configured series."""

    def __init__(self, sink: JsonlSink) -> None:
        self.sink = sink
        self.windows: dict[str, Window] = {}
        self.last_success: float | None = None
        self.failures = 0
        self.series_state: dict[str, SeriesState] = {s.slug: SeriesState() for s in config.SERIES}
        # Set whenever the subscription target changes, so the book stream can
        # reconnect promptly instead of waiting out its poll interval.
        self.changed = asyncio.Event()

    @property
    def token_ids(self) -> tuple[str, ...]:
        seen: list[str] = []
        for window in sorted(self.windows.values(), key=lambda w: w.end):
            for token in window.token_ids:
                if token not in seen:
                    seen.append(token)
        return tuple(seen)

    def window_for_token(self, token_id: str) -> Window | None:
        for window in self.windows.values():
            if token_id in window.token_ids:
                return window
        return None

    def live_windows_by_series(self) -> dict[str, int]:
        """Live window count for every *configured* series, including zeroes.

        Counting what is present would hide the case that matters; the keys
        come from config so a series with nothing shows up as 0 rather than
        being absent from the report.
        """
        counts = {s.slug: 0 for s in config.SERIES}
        for window in self.windows.values():
            if window.series_slug in counts:
                counts[window.series_slug] += 1
        return counts

    async def poll_once(self) -> None:
        loop = asyncio.get_running_loop()
        found: dict[str, Window] = {}
        polled_series: set[str] = set()
        now = time.time()
        for series in config.SERIES:
            state = self.series_state.setdefault(series.slug, SeriesState())
            try:
                # urllib is blocking; keep it off the event loop so a slow
                # Gamma response cannot stall the websocket readers.
                windows = await loop.run_in_executor(None, _fetch_series, series, self.sink)
            except Exception as exc:  # noqa: BLE001 - one series must not end the cycle
                self.failures += 1
                log.warning("discovery failed for %s: %s", series.slug, exc)
                continue
            # "Polled" means the call came back, not that it came back with
            # something. A series answering successfully with nothing usable is
            # a distinct condition and is counted as one.
            polled_series.add(series.slug)
            state.last_fetch_ok = now
            if windows:
                state.last_success = now
                state.consecutive_empty = 0
            else:
                state.consecutive_empty += 1
                log.warning(
                    "%s: Gamma returned no usable window (%d poll(s) in a row); "
                    "its subscription will drain as the current windows expire",
                    series.slug,
                    state.consecutive_empty,
                )
            for window in windows:
                found[window.event_slug] = window

        if not polled_series:
            return

        before = set(self.token_ids)
        # Drop expired windows, but only for series we actually re-polled: one
        # series failing should not silently unsubscribe the others.
        self.windows = {
            slug: win
            for slug, win in self.windows.items()
            if win.series_slug not in polled_series and win.seconds_remaining > -120
        } | found
        self.last_success = asyncio.get_running_loop().time()
        for slug, count in self.live_windows_by_series().items():
            self.series_state.setdefault(slug, SeriesState()).windows = count
        if set(self.token_ids) != before:
            self.changed.set()

    async def run(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                self.failures += 1
                log.exception("discovery poll crashed; continuing")
            await asyncio.sleep(config.DISCOVERY_POLL_SECS)
