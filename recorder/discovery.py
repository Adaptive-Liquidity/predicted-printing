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
import urllib.error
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
    return Window(
        series_slug=series.slug,
        event_slug=event.get("slug", ""),
        condition_id=market.get("conditionId", ""),
        token_ids=tuple(str(t) for t in tokens),
        end=datetime.fromisoformat(end_raw.replace("Z", "+00:00")),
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


class Discovery:
    """Maintains the live set of windows across every configured series."""

    def __init__(self, sink: JsonlSink) -> None:
        self.sink = sink
        self.windows: dict[str, Window] = {}
        self.last_success: float | None = None
        self.failures = 0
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

    async def poll_once(self) -> None:
        loop = asyncio.get_running_loop()
        found: dict[str, Window] = {}
        for series in config.SERIES:
            try:
                # urllib is blocking; keep it off the event loop so a slow
                # Gamma response cannot stall the websocket readers.
                windows = await loop.run_in_executor(None, _fetch_series, series, self.sink)
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                self.failures += 1
                log.warning("discovery failed for %s: %s", series.slug, exc)
                continue
            for window in windows:
                found[window.event_slug] = window

        if not found:
            return

        before = set(self.token_ids)
        # Drop expired windows, but only for series we actually re-polled: one
        # series failing should not silently unsubscribe the others.
        polled_series = {w.series_slug for w in found.values()}
        self.windows = {
            slug: win
            for slug, win in self.windows.items()
            if win.series_slug not in polled_series and win.seconds_remaining > -120
        } | found
        self.last_success = asyncio.get_running_loop().time()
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
