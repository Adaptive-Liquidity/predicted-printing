"""Binance spot 1-second klines, fetched from the bulk archive.

This is the *signal* side of the dataset: the recorder captures Polymarket's
book and its Chainlink settlement feed live, and this module supplies the
matching high-resolution spot tape so short-horizon realized volatility and
distance-from-open can be computed over the same windows. See BINANCE.md for
why Binance spot is not interchangeable with the settlement price.

Three constraints shape the whole file, each verified live on 2026-08-07:

1. **`api.binance.com` returns HTTP 451 from a US IP.** The REST kline endpoint
   is unusable here. `data.binance.vision` — the bulk archive behind the same
   brand — is reachable and carries 1s spot klines back to listing. There is no
   fallback to the live API, deliberately: a silent fallback would work on one
   machine and 451 on another.

2. **Every archive file has a `.CHECKSUM` sibling and it is checked.** A
   truncated download decompresses to a *shorter but perfectly valid* CSV, so
   corruption here does not raise; it just quietly removes seconds from the
   tape and biases every volatility estimate computed downstream. The hash is
   the only thing standing between that and a plausible-looking wrong number.

3. **Archive timestamps are in MICROseconds, not milliseconds.** Binance's own
   REST API returns milliseconds and the column is universally documented as
   milliseconds, but the files served today carry `1785888000000000` for
   2026-08-05T00:00:00Z. Read as ms that is the year 58539. Everything here is
   normalised to milliseconds at parse time, by magnitude, so a future switch
   back does not silently shift the tape by three orders of magnitude.

    python3 -m backfill.binance --symbol BTCUSDT --days 14
    python3 -m backfill.binance --symbols BTCUSDT,ETHUSDT --days 14
    python3 -m backfill.binance --symbols BTCUSDT --start 2026-08-01 --end 2026-08-05
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path

try:  # Optional: only makes the on-disk cache and slicing faster.
    import numpy as np
except ImportError:  # pragma: no cover - exercised by uninstalling numpy
    np = None

ARCHIVE_BASE = "https://data.binance.vision/data/spot"
INTERVAL = "1s"

# The archive does not reject urllib's default agent the way Gamma does, but
# an identifiable UA costs nothing and makes us visible in their logs if we
# ever pull hard enough to matter.
HTTP_HEADERS = {"User-Agent": "aeon-polymarket-backfill/0.1"}

HTTP_TIMEOUT_SECS = 120.0
# Transient 5xx/socket failures on a 2 MB file; a fixed small backoff is enough
# because we are pulling tens of files, not thousands.
HTTP_RETRIES = 3
HTTP_RETRY_SLEEP_SECS = 2.0

SECS_PER_DAY = 86_400

_REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("BINANCE_DATA_DIR", _REPO_ROOT / "data" / "binance"))
RAW_DIR = DATA_DIR / "raw"
PARSED_DIR = DATA_DIR / "parsed"

# Days held in memory at once, across all symbols. A day is ~2.4 MB resident
# with numpy, ~25 MB as Python objects without it, so the default is chosen for
# the no-numpy case; raise it when sweeping long backtests on a big machine.
DAY_CACHE_SIZE = int(os.environ.get("BINANCE_DAY_CACHE", "16"))


class BinanceArchiveError(RuntimeError):
    """Base for every failure this module raises deliberately."""


class ChecksumMismatch(BinanceArchiveError):
    """A downloaded or cached file did not match its published SHA-256.

    Always fatal for that file. The local copy is deleted so a re-run refetches
    rather than skipping a corrupt file forever.
    """


class DayNotPublished(BinanceArchiveError):
    """The archive has no file for this symbol/day (HTTP 404).

    Expected for today and often for yesterday — daily files land roughly T+1 —
    and permanent for days before the symbol listed. Not an error in itself,
    which is why callers distinguish it from `BinanceArchiveError`.
    """


class MissingDay(BinanceArchiveError):
    """A day was requested from the cache but has never been downloaded.

    Raised rather than silently returning a short result: a gap in the tape
    that reads as "no data" is indistinguishable from "a flat market" once it
    reaches a volatility estimate.
    """


# --------------------------------------------------------------------------
# Archive paths and fetching
# --------------------------------------------------------------------------


def _day_name(symbol: str, day: date) -> str:
    return f"{symbol}-{INTERVAL}-{day.isoformat()}"


def _archive_url(symbol: str, day: date) -> str:
    return (
        f"{ARCHIVE_BASE}/daily/klines/{symbol}/{INTERVAL}/{_day_name(symbol, day)}.zip"
    )


def zip_path(symbol: str, day: date) -> Path:
    return RAW_DIR / symbol / f"{_day_name(symbol, day)}.zip"


def _checksum_path(symbol: str, day: date) -> Path:
    return RAW_DIR / symbol / f"{_day_name(symbol, day)}.zip.CHECKSUM"


def _parsed_path(symbol: str, day: date) -> Path:
    """Where the numpy fast-lookup cache for a day lives. numpy-only.

    Without numpy there is no on-disk parsed form at all — the zip is
    re-decoded on demand — rather than a second hand-rolled format to keep in
    sync with the first.
    """
    return PARSED_DIR / symbol / f"{_day_name(symbol, day)}.npz"


def _http_get(url: str) -> bytes:
    """GET with a small retry budget. 404 is translated, never retried."""
    last: Exception | None = None
    for attempt in range(HTTP_RETRIES):
        try:
            req = urllib.request.Request(url, headers=HTTP_HEADERS)
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SECS) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise DayNotPublished(f"404 {url}") from exc
            if exc.code == 451:
                raise BinanceArchiveError(
                    f"451 from {url} -- this host is geo-blocked here. The bulk "
                    "archive should not 451; check the URL is data.binance.vision."
                ) from exc
            last = exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if attempt + 1 < HTTP_RETRIES:
            time.sleep(HTTP_RETRY_SLEEP_SECS * (attempt + 1))
    raise BinanceArchiveError(f"GET {url} failed after {HTTP_RETRIES} tries: {last}")


def _parse_checksum(blob: bytes, expect_name: str) -> str:
    """Pull the hex digest out of a `<sha256>  <filename>` sidecar.

    The filename is checked too. A digest that belongs to a different file
    would otherwise "verify" nothing while looking like it verified something.
    """
    text = blob.decode("ascii", "replace").strip()
    parts = text.split()
    if len(parts) < 2 or len(parts[0]) != 64:
        raise BinanceArchiveError(f"unparseable CHECKSUM: {text[:120]!r}")
    if parts[1] != expect_name:
        raise BinanceArchiveError(
            f"CHECKSUM names {parts[1]!r}, expected {expect_name!r}"
        )
    return parts[0].lower()


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class DayFetch:
    """Outcome of making one symbol-day present and verified on disk."""

    symbol: str
    day: date
    path: Path | None
    bytes_downloaded: int = 0
    cached: bool = False
    published: bool = True


def fetch_day(symbol: str, day: date, *, reverify: bool = True) -> DayFetch:
    """Ensure one symbol-day is on disk and matches its published SHA-256.

    Idempotent: an already-verified day makes no network request at all. With
    `reverify` (the default) the cached zip is re-hashed against its stored
    sidecar, which is cheap (~2 MB) and catches bit-rot or a half-copied file
    that a plain existence check would wave through.

    Raises `ChecksumMismatch` on a bad hash, having first deleted the file, so
    the next run refetches instead of trusting it.
    """
    zpath = zip_path(symbol, day)
    cpath = _checksum_path(symbol, day)
    name = f"{_day_name(symbol, day)}.zip"

    if zpath.exists() and cpath.exists():
        if not reverify:
            return DayFetch(symbol, day, zpath, cached=True)
        expected = _parse_checksum(cpath.read_bytes(), name)
        actual = _sha256(zpath)
        if actual != expected:
            zpath.unlink()
            raise ChecksumMismatch(
                f"cached {name} sha256={actual} != published {expected}; deleted"
            )
        return DayFetch(symbol, day, zpath, cached=True)

    url = _archive_url(symbol, day)
    try:
        checksum_blob = _http_get(url + ".CHECKSUM")
    except DayNotPublished:
        return DayFetch(symbol, day, None, published=False)
    expected = _parse_checksum(checksum_blob, name)

    blob = _http_get(url)
    actual = hashlib.sha256(blob).hexdigest()
    if actual != expected:
        raise ChecksumMismatch(
            f"downloaded {name} sha256={actual} != published {expected}"
        )

    # Write through a temp name: a process killed mid-write must not leave a
    # short file that the existence check above would later treat as present.
    zpath.parent.mkdir(parents=True, exist_ok=True)
    tmp = zpath.with_suffix(".zip.part")
    tmp.write_bytes(blob)
    os.replace(tmp, zpath)
    cpath.write_bytes(checksum_blob)
    return DayFetch(symbol, day, zpath, bytes_downloaded=len(blob))


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

# Archive rows: open_time, open, high, low, close, volume, close_time,
# quote_volume, trades, taker_buy_base, taker_buy_quote, ignore.
_COL_OPEN_TIME, _COL_OPEN, _COL_HIGH, _COL_LOW, _COL_CLOSE = 0, 1, 2, 3, 4

# Milliseconds since epoch will not reach 1e14 until the year 5138, and
# microseconds passed it in 1973. The gap is wide enough to switch on.
_MICROSECOND_THRESHOLD = 100_000_000_000_000


def _normalise_open_time(value: int) -> int:
    """Return milliseconds, whatever unit the archive used this decade.

    Files served in 2026 use microseconds despite the column being documented
    as milliseconds everywhere. Detecting by magnitude means a revert to ms
    keeps working instead of shifting every timestamp by 1000x in silence.
    """
    return value // 1000 if value >= _MICROSECOND_THRESHOLD else value


def _read_day_csv(zpath: Path) -> tuple[list[int], list[tuple[float, float, float, float]]]:
    """Decode one archive zip into parallel time and OHLC lists."""
    with zipfile.ZipFile(zpath) as zf:
        names = [n for n in zf.namelist() if n.endswith(".csv")]
        if len(names) != 1:
            raise BinanceArchiveError(f"{zpath.name} holds {len(names)} CSVs, expected 1")
        with zf.open(names[0]) as raw:
            text = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            times: list[int] = []
            prices: list[tuple[float, float, float, float]] = []
            for row in csv.reader(text):
                if not row:
                    continue
                try:
                    open_time = int(row[_COL_OPEN_TIME])
                except ValueError:
                    # Some vintages of these files carry a header line. Skip it
                    # once; a second unparseable row means the layout changed.
                    if times:
                        raise BinanceArchiveError(
                            f"{zpath.name}: unparseable open_time {row[0]!r} at row "
                            f"{len(times) + 1}"
                        ) from None
                    continue
                times.append(_normalise_open_time(open_time))
                prices.append(
                    (
                        float(row[_COL_OPEN]),
                        float(row[_COL_HIGH]),
                        float(row[_COL_LOW]),
                        float(row[_COL_CLOSE]),
                    )
                )
    if not times:
        raise BinanceArchiveError(f"{zpath.name} decoded to zero rows")
    return times, prices


def build_day_cache(symbol: str, day: date, *, force: bool = False) -> int:
    """Decode a downloaded zip into the fast-lookup cache. Returns row count.

    With numpy this is an `.npz` of an int64 time column and an (N, 4) float64
    price block — about 2.4 MB per symbol-day, which loads in a few
    milliseconds versus ~2 s to re-inflate and re-parse the zip. Without numpy
    the zip is parsed on demand and only the in-process LRU helps.
    """
    zpath = zip_path(symbol, day)
    if not zpath.exists():
        raise MissingDay(f"{zpath} not downloaded")

    if np is None:
        # No cache to build; count the rows so the caller still gets a
        # measured number rather than a guess.
        return len(_read_day_csv(zpath)[0])

    ppath = _parsed_path(symbol, day)
    if ppath.exists() and not force:
        with np.load(ppath) as handle:
            return int(handle["t"].shape[0])

    times, prices = _read_day_csv(zpath)
    ppath.parent.mkdir(parents=True, exist_ok=True)
    # np.savez appends ".npz" unless the name already ends with it, so the
    # temp name must too or os.replace below would move a file that is not
    # the one just written.
    tmp = ppath.with_name(ppath.name + ".part.npz")
    np.savez(
        tmp,
        t=np.asarray(times, dtype=np.int64),
        p=np.asarray(prices, dtype=np.float64),
    )
    os.replace(tmp, ppath)
    return len(times)


@lru_cache(maxsize=DAY_CACHE_SIZE)
def _day_arrays(symbol: str, iso_day: str):
    """Load one day into memory. Keyed by string so `lru_cache` stays hashable."""
    day = date.fromisoformat(iso_day)
    ppath = _parsed_path(symbol, day)
    if np is not None:
        if not ppath.exists():
            build_day_cache(symbol, day)
        with np.load(ppath) as handle:
            return handle["t"], handle["p"]
    zpath = zip_path(symbol, day)
    if not zpath.exists():
        raise MissingDay(f"{zpath} not downloaded")
    return _read_day_csv(zpath)


# --------------------------------------------------------------------------
# Lookup API
# --------------------------------------------------------------------------


def _to_ms(epoch: float, label: str) -> int:
    """Interpret a caller-supplied epoch as seconds and return milliseconds.

    The recorder timestamps in seconds and this archive in microseconds, so a
    unit mix-up is the likeliest way to get an empty result that looks like a
    quiet market. Anything already large enough to be ms or us is rejected
    outright rather than silently reinterpreted.
    """
    value = float(epoch)
    if value >= 1e11:
        raise ValueError(
            f"{label}={epoch!r} looks like milliseconds or microseconds; "
            "load_klines takes epoch SECONDS"
        )
    if value <= 0:
        raise ValueError(f"{label}={epoch!r} is not a positive epoch")
    return int(value * 1000)


def _days_spanning(start_ms: int, end_ms: int) -> list[date]:
    first = datetime.fromtimestamp(start_ms / 1000, UTC).date()
    last = datetime.fromtimestamp((end_ms - 1) / 1000, UTC).date()
    out, cur = [], first
    while cur <= last:
        out.append(cur)
        cur += timedelta(days=1)
    return out


def load_klines(symbol: str, start_epoch: float, end_epoch: float):
    """Return the 1s klines with `start_epoch <= open_time < end_epoch`.

    Epochs are **seconds**; the interval is half-open so back-to-back windows
    tile without double-counting the boundary second.

    Returns a numpy structured array with fields
    `open_time_ms, open, high, low, close` when numpy is installed, and a list
    of `(open_time_ms, open, high, low, close)` tuples when it is not. Both are
    sequences of five-element records that index and unpack identically; only
    the vectorised field access (`out["close"]`) is numpy-only.

    Raises `MissingDay` if any UTC day the range touches has not been
    backfilled. Returning a short array instead would let a gap in the archive
    reach a volatility estimate disguised as a flat market.
    """
    start_ms = _to_ms(start_epoch, "start_epoch")
    end_ms = _to_ms(end_epoch, "end_epoch")
    if end_ms <= start_ms:
        raise ValueError(f"end_epoch {end_epoch!r} is not after start_epoch {start_epoch!r}")

    chunks = []
    for day in _days_spanning(start_ms, end_ms):
        times, prices = _day_arrays(symbol, day.isoformat())
        if np is not None:
            lo = int(np.searchsorted(times, start_ms, "left"))
            hi = int(np.searchsorted(times, end_ms, "left"))
        else:
            lo = bisect_left(times, start_ms)
            hi = bisect_left(times, end_ms)
        if hi > lo:
            chunks.append((times[lo:hi], prices[lo:hi]))

    if np is None:
        return [(t, *p) for times, prices in chunks for t, p in zip(times, prices)]

    dtype = np.dtype(
        [
            ("open_time_ms", "<i8"),
            ("open", "<f8"),
            ("high", "<f8"),
            ("low", "<f8"),
            ("close", "<f8"),
        ]
    )
    total = sum(len(t) for t, _ in chunks)
    out = np.empty(total, dtype=dtype)
    at = 0
    for times, prices in chunks:
        n = len(times)
        out["open_time_ms"][at : at + n] = times
        out["open"][at : at + n] = prices[:, 0]
        out["high"][at : at + n] = prices[:, 1]
        out["low"][at : at + n] = prices[:, 2]
        out["close"][at : at + n] = prices[:, 3]
        at += n
    return out


def price_at(symbol: str, epoch: float, *, max_staleness_secs: float = 60.0) -> float:
    """Close of the last kline at or before `epoch` (seconds).

    Intended for "where was spot when this window opened". Raises if the
    nearest kline is more than `max_staleness_secs` old, because a stale print
    silently substituted for a missing one is exactly the error that makes a
    distance-from-open feature look informative when it is not.
    """
    target_ms = _to_ms(epoch, "epoch")
    day = datetime.fromtimestamp(target_ms / 1000, UTC).date()
    absent: list[str] = []
    for candidate in (day, day - timedelta(days=1)):
        try:
            times, prices = _day_arrays(symbol, candidate.isoformat())
        except MissingDay as exc:
            # The previous-day fallback exists for windows opening at UTC
            # midnight -- precisely when the target day is the one most likely
            # not to be downloaded. Letting the first candidate raise meant the
            # fallback could never run in the case it was written for.
            absent.append(str(exc))
            continue
        if np is not None:
            idx = int(np.searchsorted(times, target_ms, "right")) - 1
        else:
            idx = bisect_right(times, target_ms) - 1
        if idx < 0:
            continue
        age = (target_ms - int(times[idx])) / 1000.0
        if age > max_staleness_secs:
            raise MissingDay(
                f"nearest {symbol} kline to {epoch} is {age:.1f}s stale "
                f"(limit {max_staleness_secs}s)"
            )
        return float(prices[idx][3] if np is None else prices[idx, 3])
    detail = f" ({'; '.join(absent)})" if absent else ""
    raise MissingDay(f"no {symbol} klines at or before epoch {epoch}{detail}")


# --------------------------------------------------------------------------
# Backfill driver
# --------------------------------------------------------------------------


@dataclass
class Summary:
    """Measured outcome of a backfill run. Every field is counted, not inferred."""

    symbols: list[str] = field(default_factory=list)
    days_requested: int = 0
    downloaded: int = 0
    already_cached: int = 0
    unpublished: list[str] = field(default_factory=list)
    checksum_failures: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    bytes_downloaded: int = 0
    rows: int = 0
    first_day: date | None = None
    last_day: date | None = None
    elapsed_secs: float = 0.0

    @property
    def ok(self) -> bool:
        return not self.checksum_failures and not self.errors


def backfill(
    symbols: list[str],
    days: list[date],
    *,
    reverify: bool = True,
    progress=None,
) -> Summary:
    """Download, verify, and index every symbol-day. Safe to re-run."""
    started = time.time()
    summary = Summary(symbols=list(symbols), days_requested=len(symbols) * len(days))

    for symbol in symbols:
        for day in days:
            label = f"{symbol} {day.isoformat()}"
            try:
                got = fetch_day(symbol, day, reverify=reverify)
            except ChecksumMismatch as exc:
                summary.checksum_failures.append(f"{label}: {exc}")
                if progress:
                    progress(f"  {label}  CHECKSUM FAILURE")
                continue
            except BinanceArchiveError as exc:
                summary.errors.append(f"{label}: {exc}")
                if progress:
                    progress(f"  {label}  ERROR {exc}")
                continue

            if not got.published:
                summary.unpublished.append(label)
                if progress:
                    progress(f"  {label}  not published yet")
                continue

            if got.cached:
                summary.already_cached += 1
            else:
                summary.downloaded += 1
                summary.bytes_downloaded += got.bytes_downloaded

            try:
                rows = build_day_cache(symbol, day)
            except BinanceArchiveError as exc:
                summary.errors.append(f"{label}: {exc}")
                if progress:
                    progress(f"  {label}  PARSE ERROR {exc}")
                continue

            summary.rows += rows
            summary.first_day = day if summary.first_day is None else min(summary.first_day, day)
            summary.last_day = day if summary.last_day is None else max(summary.last_day, day)
            if progress:
                state = "cached" if got.cached else f"fetched {got.bytes_downloaded / 1e6:.2f} MB"
                progress(f"  {label}  {state}, {rows} rows")

    summary.elapsed_secs = time.time() - started
    return summary


def recent_days(count: int, end: date | None = None) -> list[date]:
    """The `count` UTC days ending at `end` (default: yesterday).

    Daily archive files land roughly T+1, so today is never available and
    yesterday sometimes is not either. Unpublished days are reported by the
    backfill rather than silently dropped here.
    """
    last = end or (datetime.now(UTC).date() - timedelta(days=1))
    return [last - timedelta(days=n) for n in range(count - 1, -1, -1)]


def _dir_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python3 -m backfill.binance",
        description="Backfill Binance spot 1s klines from data.binance.vision.",
    )
    parser.add_argument("--symbol", help="single symbol, e.g. BTCUSDT")
    parser.add_argument("--symbols", help="comma-separated, e.g. BTCUSDT,ETHUSDT")
    parser.add_argument("--days", type=int, help="number of UTC days back from --end")
    parser.add_argument("--start", help="first UTC day, YYYY-MM-DD (with --end)")
    parser.add_argument("--end", help="last UTC day, YYYY-MM-DD (default: yesterday)")
    parser.add_argument(
        "--no-reverify",
        action="store_true",
        help="trust cached zips without re-hashing them (faster, weaker)",
    )
    args = parser.parse_args(argv)

    names = []
    if args.symbol:
        names.append(args.symbol)
    if args.symbols:
        names.extend(args.symbols.split(","))
    symbols = [s.strip().upper() for s in names if s.strip()]
    if not symbols:
        parser.error("give --symbol or --symbols")

    end = date.fromisoformat(args.end) if args.end else None
    if args.start:
        first = date.fromisoformat(args.start)
        last = end or (datetime.now(UTC).date() - timedelta(days=1))
        if last < first:
            parser.error("--end is before --start")
        days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
    elif args.days:
        if args.days < 1:
            parser.error("--days must be >= 1")
        days = recent_days(args.days, end)
    else:
        parser.error("give --days or --start")

    print(
        f"backfill {','.join(symbols)} {INTERVAL} "
        f"{days[0].isoformat()}..{days[-1].isoformat()} "
        f"({len(symbols) * len(days)} symbol-days, ~"
        f"{len(symbols) * len(days) * 2.0:.0f} MB raw + "
        f"{len(symbols) * len(days) * 2.4:.0f} MB parsed)"
    )

    summary = backfill(
        symbols, days, reverify=not args.no_reverify, progress=lambda m: print(m, flush=True)
    )

    span = (
        f"{summary.first_day.isoformat()}..{summary.last_day.isoformat()}"
        if summary.first_day
        else "(none)"
    )
    print(
        "\n"
        f"symbols            {','.join(summary.symbols)}\n"
        f"symbol-days asked  {summary.days_requested}\n"
        f"downloaded         {summary.downloaded}\n"
        f"already cached     {summary.already_cached}\n"
        f"not yet published  {len(summary.unpublished)}\n"
        f"checksum failures  {len(summary.checksum_failures)}\n"
        f"other errors       {len(summary.errors)}\n"
        f"bytes downloaded   {summary.bytes_downloaded:,}\n"
        f"rows indexed       {summary.rows:,}\n"
        f"date span          {span}\n"
        f"elapsed            {summary.elapsed_secs:.1f}s\n"
        f"disk raw           {_dir_bytes(RAW_DIR):,} bytes  ({RAW_DIR})\n"
        f"disk parsed        {_dir_bytes(PARSED_DIR):,} bytes  ({PARSED_DIR})"
    )
    for label in summary.unpublished:
        print(f"not published: {label}")
    for line in summary.checksum_failures:
        print(f"CHECKSUM FAILURE: {line}", file=sys.stderr)
    for line in summary.errors:
        print(f"ERROR: {line}", file=sys.stderr)

    return 0 if summary.ok else 1


if __name__ == "__main__":
    sys.exit(main())
