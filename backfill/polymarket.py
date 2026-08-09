"""Polymarket settled-window backfill.

Phase 1 needs a fair-value model, and a fair-value model needs settled windows:
for each one, what the market was quoting minute by minute, what actually
traded, and which side won. All three are still retrievable after expiry, from
three different services with three different rate limits and three different
ideas of pagination.

    python3 -m backfill.polymarket --series btc-up-or-down-15m --days 14
    python3 -m backfill.polymarket --all-series --days 7

Output is one gzipped JSONL file per series per UTC day under
`data/backfill/<series>/`, one record per window. A re-run reads what is
already on disk and fetches only the gaps, so an interrupted backfill is
resumed rather than repeated.

Field notes, all measured live on 2026-08-07/08. Each one fails silently or
truncates the result set if missed:

* Gamma returns **403** to urllib's default User-Agent (see recorder/config.py).
* `markets[0].clobTokenIds` is a JSON-encoded *string*, not a list.
* Event `startDate` is when the row was created, ~24h before the window opens.
  The real window start is the unix epoch in the slug: `btc-updown-15m-1786154400`.
* Gamma silently **caps `limit` at 100** however large a value is sent, so a
  two-day 15m range (192 windows) looks complete at 100 rows. Paging must
  continue until a short page arrives, and `offset` must advance by the number
  of rows actually returned — `offset=200` against a 100-row cap returns
  nothing at all rather than the third page.
* `/prices-history` returns `[]` for an expired market unless explicit
  `startTs`/`endTs` are passed; `interval=max` alone is not enough.
* `/trades` returns newest-first and caps `offset` at 10000, so a window busier
  than that has to be split by time instead of paged.

Everything here is public, unauthenticated and read-only.
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from recorder import config as recorder_config

log = logging.getLogger("backfill.polymarket")

GAMMA_BASE = recorder_config.GAMMA_BASE
CLOB_BASE = "https://clob.polymarket.com"
DATA_API_BASE = "https://data-api.polymarket.com"

# Same 403 trap as the recorder; a distinct agent string only so these requests
# are separable in anyone's logs.
HTTP_HEADERS = {**recorder_config.HTTP_HEADERS, "User-Agent": "aeon-polymarket-backfill/0.1"}

# Series definitions are shared with the recorder rather than restated, so the
# ids cannot drift apart between the live capture and its backfill.
SERIES_BY_SLUG = {s.slug: s for s in recorder_config.SERIES}

# Published ceilings are 500/10s (Gamma events), 1000/10s (CLOB prices-history)
# and 200/10s (data-api trades). These are a quarter of that: a backfill is
# never urgent, and being throttled mid-run costs more time than it saves.
GAMMA_RPS = 12.0
CLOB_RPS = 25.0
TRADES_RPS = 5.0

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data" / "backfill"

# Gamma's real page size. Requested explicitly so the short-page stop condition
# means "end of results" rather than "hit the undocumented cap".
GAMMA_PAGE = 100

TRADE_PAGE = 1000
# data-api answers 400 past this offset, so a busier window is bisected in time.
TRADE_OFFSET_CAP = 10000

# The price path and the closing prints straddle the nominal window bounds:
# midpoints are published a little before the open and after the close, and the
# settle-time prints land seconds after `endDate`. Fetching tight to the window
# silently clips both ends.
PRICE_PAD_SECS = 180
TRADE_PAD_SECS = 900

RETRY_ATTEMPTS = 5
BACKOFF_START = 1.0
BACKOFF_MAX = 30.0
HTTP_TIMEOUT = 30.0


class BackfillError(RuntimeError):
    """A request that exhausted its retries, or a payload we cannot trust."""


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------


class _Throttle:
    """Minimum spacing between requests to one service.

    Shared across worker threads, so the ceiling applies to the process rather
    than to each thread independently.
    """

    def __init__(self, per_second: float) -> None:
        self._interval = 1.0 / per_second
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            due = max(time.monotonic(), self._next)
            self._next = due + self._interval
        delay = due - time.monotonic()
        if delay > 0:
            time.sleep(delay)


GAMMA_THROTTLE = _Throttle(GAMMA_RPS)
CLOB_THROTTLE = _Throttle(CLOB_RPS)
TRADES_THROTTLE = _Throttle(TRADES_RPS)


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    try:
        return float(raw) if raw else None
    except ValueError:
        return None


def _get_json(base: str, path: str, params: dict, throttle: _Throttle) -> object:
    """GET with backoff on the failures that are actually transient.

    A 429 or 5xx is retried; any other 4xx is a request we got wrong, and
    retrying it only spends rate limit on the same rejection.
    """
    url = f"{base}{path}?{urllib.parse.urlencode(params)}"
    last: Exception | None = None
    for attempt in range(RETRY_ATTEMPTS):
        throttle.wait()
        try:
            req = urllib.request.Request(url, headers=HTTP_HEADERS)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise BackfillError(f"HTTP {exc.code} on {url}") from exc
            last = exc
            delay = _retry_after(exc) or BACKOFF_START * 2**attempt
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last = exc
            delay = BACKOFF_START * 2**attempt
        if attempt < RETRY_ATTEMPTS - 1:
            log.debug("retry %d/%d for %s: %s", attempt + 1, RETRY_ATTEMPTS, path, last)
            time.sleep(min(delay, BACKOFF_MAX))
    raise BackfillError(f"{url} failed after {RETRY_ATTEMPTS} attempts: {last}") from last


# --------------------------------------------------------------------------
# storage
# --------------------------------------------------------------------------


def _iso(epoch: int | float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def _day_key(epoch: int | float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%d")


GZIP_MAGIC = b"\x1f\x8b"


def _decode_member(blob: bytes, offset: int) -> tuple[dict, int] | None:
    """Decode the one gzip member starting at `offset`, or None if it will not."""
    decompressor = zlib.decompressobj(31)  # 31 = gzip wrapper, one member
    try:
        plain = decompressor.decompress(blob[offset:]) + decompressor.flush()
    except zlib.error:
        return None
    if not decompressor.eof:
        return None  # member truncated by an interrupted write
    try:
        return json.loads(plain), len(blob) - len(decompressor.unused_data)
    except json.JSONDecodeError:
        return None


def read_windows(path: Path) -> tuple[list[dict], int, int]:
    """Decode a window file, resynchronising past damage instead of stopping.

    Returns `(records, clean_end, damaged_bytes)`:

    * `records` — every record that decodes, including any *after* a bad one
    * `clean_end` — end of the last member reached without resynchronising,
      i.e. how much of the file is contiguous and known good
    * `damaged_bytes` — bytes skipped to get past damage

    Each record is its own gzip member, which is what makes recovery possible:
    one corrupt member costs one window rather than the rest of the file.
    Stopping at the first bad byte and truncating there discarded every later
    member too, including the ones that decode perfectly — an odd way to treat
    data whose only virtue is that it still exists. Member boundaries are found
    by scanning for the gzip magic; a false positive inside compressed bytes
    simply fails to decode and the scan moves on.
    """
    blob = path.read_bytes()
    records: list[dict] = []
    offset = 0
    clean_end = 0
    damaged = 0
    resynced = False
    while offset < len(blob):
        decoded = _decode_member(blob, offset)
        if decoded is not None:
            record, offset = decoded
            records.append(record)
            if not resynced:
                clean_end = offset
            continue
        # Damage. Find the next member that actually decodes; if there is none,
        # the remainder is a torn tail from an interrupted write.
        nxt = blob.find(GZIP_MAGIC, offset + 1)
        while nxt != -1 and _decode_member(blob, nxt) is None:
            nxt = blob.find(GZIP_MAGIC, nxt + 1)
        if nxt == -1:
            break
        damaged += nxt - offset
        offset = nxt
        resynced = True
    return records, clean_end, damaged


class WindowStore:
    """One gzipped JSONL file per UTC day, appended one record at a time.

    Each record is an independent gzip member, flushed and fsynced before the
    next fetch starts. That costs some compression ratio and buys the property
    the recorder's sink also insists on: an interrupt can cost at most the
    record in flight, never the file.
    """

    def __init__(self, root: Path, series_slug: str) -> None:
        self.dir = Path(root) / series_slug
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._known: dict[str, set[str]] = {}

    def path_for(self, day: str) -> Path:
        return self.dir / f"windows-{day}.jsonl.gz"

    def existing(self, day: str) -> set[str]:
        """Event slugs already stored for `day`, repairing a torn tail first."""
        with self._lock:
            if day in self._known:
                return self._known[day]
            path = self.path_for(day)
            slugs: set[str] = set()
            if path.exists():
                records, clean_end, damaged = read_windows(path)
                size = path.stat().st_size
                if damaged:
                    # Damage with good members behind it. Truncating would
                    # destroy those to tidy up the one that is already lost,
                    # so the file is left exactly as it is and the reader
                    # resynchronises past the hole on every pass.
                    log.error(
                        "%s: %d unreadable bytes mid-file; %d records recovered past them "
                        "and the file is left intact",
                        path.name,
                        damaged,
                        len(records),
                    )
                elif clean_end < size:
                    # Pure torn tail: nothing readable follows, so trimming it
                    # costs nothing and keeps the next append clean.
                    log.warning(
                        "%s: dropping %d unreadable trailing bytes", path.name, size - clean_end
                    )
                    with open(path, "r+b") as fh:
                        fh.truncate(clean_end)
                slugs = {r["event_slug"] for r in records if r.get("event_slug")}
            self._known[day] = slugs
            return slugs

    def append(self, day: str, row: dict) -> None:
        member = gzip.compress(
            json.dumps(row, separators=(",", ":"), default=str).encode() + b"\n", 6
        )
        with self._lock:
            with open(self.path_for(day), "ab") as fh:
                fh.write(member)
                fh.flush()
                os.fsync(fh.fileno())
            self._known.setdefault(day, set()).add(row["event_slug"])


# --------------------------------------------------------------------------
# enumeration
# --------------------------------------------------------------------------


def enumerate_events(
    series: recorder_config.Series, start: datetime, end: datetime
) -> list[dict]:
    """Every settled event for a series whose window ends in [start, end]."""
    stamp = "%Y-%m-%dT%H:%M:%SZ"
    events: list[dict] = []
    seen: set[str] = set()
    offset = 0
    while True:
        page = _get_json(
            GAMMA_BASE,
            "/events",
            {
                "series_id": series.series_id,
                "closed": "true",
                "end_date_min": start.strftime(stamp),
                "end_date_max": end.strftime(stamp),
                "order": "endDate",
                "ascending": "false",
                "limit": GAMMA_PAGE,
                "offset": offset,
            },
            GAMMA_THROTTLE,
        )
        if not isinstance(page, list):
            raise BackfillError(f"{series.slug}: unexpected Gamma payload {type(page)}")
        if not page:
            break
        for event in page:
            slug = event.get("slug")
            if slug and slug not in seen:
                seen.add(slug)
                events.append(event)
        # Advance by what came back, not by what we asked for: Gamma caps the
        # page at 100 and an offset past the real page boundary returns [].
        offset += len(page)
        if len(page) < GAMMA_PAGE:
            break
    return events


def parse_event(series: recorder_config.Series, event: dict) -> dict | None:
    """Flatten one Gamma event into the fields a calibration run needs.

    Returns None only when the event carries no market at all — a shell that
    never got provisioned. Everything else is kept, including unresolved rows,
    which are counted rather than dropped.
    """
    markets = event.get("markets") or []
    if not markets:
        log.warning("%s: event %s has no market", series.slug, event.get("slug"))
        return None
    market = markets[0]
    slug = event.get("slug") or market.get("slug") or ""

    end_raw = event.get("endDate") or market.get("endDate")
    if not end_raw:
        log.warning("%s: %s has no endDate", series.slug, slug)
        return None
    try:
        window_end = int(datetime.fromisoformat(str(end_raw).replace("Z", "+00:00")).timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        # One malformed endDate used to escape as a ValueError past main()'s
        # BackfillError handler and take every remaining series' run with it.
        log.warning("%s: unparseable endDate %r on %s", series.slug, end_raw, slug)
        return None

    # The epoch in the slug is the window open. `startDate` is row-creation
    # time, ~24h earlier, and using it would put every fetch range in the wrong
    # day. If a slug ever stops carrying it, derive the start and say so in the
    # record rather than passing off a guess as measured.
    tail = slug.rsplit("-", 1)[-1]
    if tail.isdigit():
        window_start, start_source = int(tail), "slug"
    else:
        window_start, start_source = window_end - series.window_secs, "derived"
        log.warning("%s: no epoch in slug %r; deriving window start", series.slug, slug)

    tokens = _json_field(market.get("clobTokenIds"), slug, "clobTokenIds")
    outcomes = _json_field(market.get("outcomes"), slug, "outcomes")
    prices = _json_field(market.get("outcomePrices"), slug, "outcomePrices")

    # Resolution is encoded as a "1"/"0" pair against `outcomes`. A pair that is
    # neither leaves the winner null; the summary counts those separately so an
    # unresolved window cannot masquerade as a settled one.
    winning_index = next((i for i, p in enumerate(prices) if str(p).strip() == "1"), None)
    # `outcomes` and `outcomePrices` are separate JSON-encoded strings, so
    # nothing guarantees they are the same length -- the token lookup below
    # already bounds-checks; this one did not, and an IndexError from it would
    # have escaped the same way a bad endDate did.
    if winning_index is not None and winning_index >= len(outcomes):
        log.warning(
            "%s: winning index %d outside %d outcome(s) on %s",
            series.slug,
            winning_index,
            len(outcomes),
            slug,
        )

    return {
        "series": series.slug,
        "series_id": series.series_id,
        "event_slug": slug,
        "window_start": window_start,
        "window_start_iso": _iso(window_start),
        "window_start_source": start_source,
        "window_end": window_end,
        "window_end_iso": _iso(window_end),
        "window_secs": window_end - window_start,
        "condition_id": market.get("conditionId"),
        "token_ids": [str(t) for t in tokens],
        "outcomes": [str(o) for o in outcomes],
        "outcome_prices": [str(p) for p in prices],
        "winning_index": winning_index,
        "winning_outcome": (
            outcomes[winning_index]
            if winning_index is not None and winning_index < len(outcomes)
            else None
        ),
        "winning_token_id": (
            str(tokens[winning_index])
            if winning_index is not None and winning_index < len(tokens)
            else None
        ),
        "closed_time": market.get("closedTime") or event.get("closedTime"),
        "uma_resolution_status": market.get("umaResolutionStatus"),
        "crypto_market_config": market.get("cryptoMarketConfig"),
        # The whole event verbatim, for the same reason the recorder stores raw
        # frames: a field we do not need today is free to keep and impossible
        # to recover once the window is old enough to fall out of the API.
        "event": event,
    }


def _json_field(raw: object, slug: str, name: str) -> list:
    """Decode a Gamma field that arrives as a JSON-encoded string."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return raw
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        log.warning("%s: unparseable %s %r", slug, name, raw)
        return []
    return value if isinstance(value, list) else []


# --------------------------------------------------------------------------
# per-window fetches
# --------------------------------------------------------------------------


def fetch_price_path(token_id: str, start: int, end: int) -> list[dict]:
    """1-minute midpoint path for one CLOB token.

    Explicit `startTs`/`endTs` are mandatory: for an expired market the same
    request without them returns an empty history and no error. `fidelity` is
    in minutes and 1 is the floor.
    """
    payload = _get_json(
        CLOB_BASE,
        "/prices-history",
        {"market": token_id, "startTs": start, "endTs": end, "fidelity": 1},
        CLOB_THROTTLE,
    )
    if not isinstance(payload, dict):
        raise BackfillError(f"prices-history returned {type(payload)} for {token_id}")
    return payload.get("history") or []


def fetch_trades(condition_id: str, start: int, end: int, depth: int = 0) -> list[dict]:
    """Every taker trade printed against a market, newest-first from the API.

    Pages by offset until a short page arrives. The offset ceiling is 10000
    (400 beyond it), so a window with more prints than that is bisected in
    time instead — which is why this recurses.
    """
    collected: list[dict] = []
    offset = 0
    while True:
        page = _get_json(
            DATA_API_BASE,
            "/trades",
            {
                "market": condition_id,
                "limit": TRADE_PAGE,
                "start": start,
                "end": end,
                "offset": offset,
            },
            TRADES_THROTTLE,
        )
        if not isinstance(page, list):
            raise BackfillError(f"trades returned {type(page)} for {condition_id}")
        collected.extend(page)
        offset += len(page)
        if len(page) < TRADE_PAGE:
            return collected
        if offset >= TRADE_OFFSET_CAP:
            break

    if depth >= 6 or end - start <= 1:
        raise BackfillError(
            f"{condition_id}: cannot page past offset {TRADE_OFFSET_CAP} in [{start},{end}]"
        )
    mid = start + (end - start) // 2
    halves = fetch_trades(condition_id, start, mid, depth + 1)
    halves += fetch_trades(condition_id, mid + 1, end, depth + 1)
    # The halves are exact and disjoint, but the truncated first pass is not
    # discarded blindly: merging and de-duplicating is cheap insurance against
    # an off-by-one at the split.
    return _dedupe_trades(collected + halves)


def _dedupe_trades(trades: list[dict]) -> list[dict]:
    seen: set[tuple] = set()
    out = []
    for trade in trades:
        key = (
            trade.get("transactionHash"),
            trade.get("proxyWallet"),
            trade.get("asset"),
            trade.get("side"),
            trade.get("size"),
            trade.get("price"),
            trade.get("timestamp"),
        )
        if key not in seen:
            seen.add(key)
            out.append(trade)
    return out


def fetch_window(row: dict) -> dict:
    """Attach the price paths and trade tape to a parsed window.

    A failure in either leg raises rather than storing a half-window: the file
    is the skip list, so a partial record would be permanently mistaken for a
    complete one on the next run.
    """
    start, end = row["window_start"], row["window_end"]
    price_range = [start - PRICE_PAD_SECS, end + PRICE_PAD_SECS]
    trade_range = [start - TRADE_PAD_SECS, end + TRADE_PAD_SECS]

    prices = {token: fetch_price_path(token, *price_range) for token in row["token_ids"]}

    condition_id = row.get("condition_id")
    trades = fetch_trades(condition_id, *trade_range) if condition_id else []
    trades.sort(key=lambda t: (t.get("timestamp") or 0))

    return {
        **row,
        "fetched_at": _iso(time.time()),
        "price_range": price_range,
        "trade_range": trade_range,
        "prices": prices,
        "price_points": {token: len(path) for token, path in prices.items()},
        "trades": trades,
        "trade_count": len(trades),
    }


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------


@dataclass
class Tally:
    """What a run actually did, per series. Failures are counted, never hidden."""

    found: int = 0
    skipped: int = 0
    fetched: int = 0
    failed: int = 0
    unresolved: int = 0
    empty_prices: int = 0
    # Windows that traded but returned no price history at all. A wrong
    # token_id yields a well-formed empty `/prices-history`, indistinguishable
    # from a genuinely untraded market -- except that a market with prints on
    # the tape and no midpoints anywhere is not thin, it is mismapped. Counted
    # separately because the stored file is also the skip list: once a window
    # is written it is never retried, so an empty answer accepted here is
    # accepted permanently. Flagged, not failed: the evidence is strong, not
    # conclusive.
    suspect_token_map: int = 0
    price_points: int = 0
    trades: int = 0
    errors: list[str] = field(default_factory=list)

    def note_failure(self, slug: str, exc: BaseException) -> None:
        self.failed += 1
        if len(self.errors) < 20:
            self.errors.append(f"{slug}: {exc}")


def backfill_series(
    series: recorder_config.Series,
    start: datetime,
    end: datetime,
    root: Path,
    workers: int = 4,
    max_windows: int | None = None,
) -> Tally:
    tally = Tally()
    store = WindowStore(root, series.slug)

    events = enumerate_events(series, start, end)
    rows = []
    for event in events:
        try:
            row = parse_event(series, event)
        except Exception as exc:  # noqa: BLE001 - one bad event, not one dead run
            log.warning("%s: unparseable event %s: %s", series.slug, event.get("slug"), exc)
            tally.note_failure(str(event.get("slug") or "<no slug>"), exc)
            continue
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda r: r["window_end"])
    tally.found = len(rows)
    log.info("%s: %d settled windows in range", series.slug, len(rows))

    pending: list[dict] = []
    for row in rows:
        if row["event_slug"] in store.existing(_day_key(row["window_end"])):
            tally.skipped += 1
        else:
            pending.append(row)
    if max_windows is not None:
        pending = pending[:max_windows]

    if not pending:
        log.info("%s: nothing to fetch (%d already stored)", series.slug, tally.skipped)
        return tally

    log.info("%s: fetching %d windows with %d workers", series.slug, len(pending), workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(fetch_window, row): row for row in pending}
        try:
            for done in as_completed(futures):
                row = futures[done]
                try:
                    record = done.result()
                except (BackfillError, urllib.error.URLError, TimeoutError, OSError) as exc:
                    log.warning("%s: %s", row["event_slug"], exc)
                    tally.note_failure(row["event_slug"], exc)
                    continue
                store.append(_day_key(record["window_end"]), record)
                tally.fetched += 1
                points = sum(record["price_points"].values())
                tally.price_points += points
                tally.trades += record["trade_count"]
                if points == 0:
                    tally.empty_prices += 1
                    if record["trade_count"] > 0:
                        tally.suspect_token_map += 1
                        log.warning(
                            "%s: %d trades but no price history — check the token mapping",
                            record["event_slug"],
                            record["trade_count"],
                        )
                if record["winning_index"] is None:
                    tally.unresolved += 1
                if tally.fetched % 50 == 0:
                    log.info("%s: %d/%d", series.slug, tally.fetched, len(pending))
        except KeyboardInterrupt:
            # Everything already appended is on disk and fsynced; the next run
            # picks up from there.
            for future in futures:
                future.cancel()
            raise
    return tally


def _print_summary(results: dict[str, Tally]) -> None:
    header = (
        f"{'series':<24}{'found':>8}{'stored':>8}{'new':>8}"
        f"{'failed':>8}{'no-price':>10}{'suspect':>9}{'unresolved':>12}"
        f"{'points':>9}{'trades':>10}"
    )
    print(header)
    print("-" * len(header))
    total = Tally()
    for slug, t in results.items():
        print(
            f"{slug:<24}{t.found:>8}{t.skipped:>8}{t.fetched:>8}"
            f"{t.failed:>8}{t.empty_prices:>10}{t.suspect_token_map:>9}{t.unresolved:>12}"
            f"{t.price_points:>9}{t.trades:>10}"
        )
        for name in ("found", "skipped", "fetched", "failed", "unresolved",
                     "empty_prices", "suspect_token_map", "price_points", "trades"):
            setattr(total, name, getattr(total, name) + getattr(t, name))
        total.errors.extend(t.errors)
    print("-" * len(header))
    print(
        f"{'total':<24}{total.found:>8}{total.skipped:>8}{total.fetched:>8}"
        f"{total.failed:>8}{total.empty_prices:>10}{total.suspect_token_map:>9}"
        f"{total.unresolved:>12}{total.price_points:>9}{total.trades:>10}"
    )
    if total.suspect_token_map:
        print(
            f"\n{total.suspect_token_map} window(s) traded but returned no price history. "
            "That is what a wrong token_id looks like; these are already stored and will "
            "not be retried, so check the mapping before trusting them as thin markets."
        )
    if total.errors:
        print(f"\nfirst {len(total.errors)} failures (re-run to retry them):")
        for line in total.errors:
            print(f"  {line}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m backfill.polymarket",
        description="Backfill settled Polymarket up/down windows with prices and trades.",
    )
    parser.add_argument(
        "--series",
        action="append",
        choices=sorted(SERIES_BY_SLUG),
        help="series slug; repeatable",
    )
    parser.add_argument("--all-series", action="store_true", help="every configured series")
    parser.add_argument("--days", type=float, default=7.0, help="lookback in days (default 7)")
    parser.add_argument(
        "--until",
        help="ISO end of the range, e.g. 2026-08-01T00:00:00Z (default: now)",
    )
    parser.add_argument("--workers", type=int, default=4, help="concurrent windows (default 4)")
    parser.add_argument(
        "--max-windows", type=int, help="stop after N new windows per series (smoke tests)"
    )
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    if args.all_series:
        selected = list(SERIES_BY_SLUG.values())
    elif args.series:
        selected = [SERIES_BY_SLUG[s] for s in dict.fromkeys(args.series)]
    else:
        parser.error("pass --series <slug> (repeatable) or --all-series")

    end = (
        datetime.fromisoformat(args.until.replace("Z", "+00:00")).astimezone(UTC)
        if args.until
        else datetime.now(UTC)
    )
    start = end - timedelta(days=args.days)
    log.info("range %s .. %s", start.isoformat(), end.isoformat())

    results: dict[str, Tally] = {}
    interrupted = False
    for series in selected:
        try:
            results[series.slug] = backfill_series(
                series, start, end, args.data_dir, args.workers, args.max_windows
            )
        except KeyboardInterrupt:
            interrupted = True
            log.warning("interrupted; stored windows are intact, re-run to continue")
            break
        except BackfillError as exc:
            # Enumeration failed outright, so this series has no usable window
            # list. Report it and keep going: one dead series must not cost the
            # others their run.
            log.error("%s: enumeration failed: %s", series.slug, exc)
            tally = Tally()
            tally.note_failure(series.slug, exc)
            results[series.slug] = tally
        except Exception as exc:  # noqa: BLE001 - same rule, unanticipated cause
            # Anything not anticipated above lands here for the same reason: a
            # malformed field in one series' payload is not a reason to abandon
            # the other three, and the queued series are the ones whose data is
            # still missing.
            log.exception("%s: unexpected failure", series.slug)
            tally = Tally()
            tally.note_failure(series.slug, exc)
            results[series.slug] = tally

    _print_summary(results)
    failed = any(t.failed for t in results.values())
    return 1 if (failed or interrupted) else 0


if __name__ == "__main__":
    raise SystemExit(main())
