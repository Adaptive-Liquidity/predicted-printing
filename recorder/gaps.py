"""Coverage and gap detection over the raw archive.

    python3 -m recorder.gaps data/raw

`recorder.archive` answers "is each file readable"; this answers the question
that actually matters for a feed with no history endpoint: *what is missing*.
Those are different questions, and the first one cannot reach the second. The
sink creates a file only when it has a message to write, so an outage spanning
a whole hour leaves no file at all — and a check that iterates the files it can
find is structurally unable to report a hole that has no filename. Silence
inside a file is equally invisible to a per-file record count.

So both are measured here:

* **Missing hour-stamps** — every hour between the first and last file that has
  no file at all.
* **Inter-record deltas** — every jump in `rx_ns` longer than the stream's
  `config.STALE_AFTER_SECS`, which is the same threshold the live watchdog uses,
  so an outage reported here is one the recorder should also have logged.

Coverage is quoted against the observed record span rather than wall-clock
since the recorder was first started: an hour that was never recorded because
the process was not running yet is not a gap, and inflating the denominator to
make the number look worse is as dishonest as clipping it to look better. Head
and tail hours are therefore excluded by construction — the number is "of the
time we were supposed to be recording, how much did we get".
"""

from __future__ import annotations

import gzip
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import config
from .archive import TRUNCATION_ERRORS

# `rtds-20260808-01Z.jsonl.gz` and `rtds-20260808-01Z-62654.jsonl.gz` are both
# ours: the run-id suffix was added after the first day of capture, so the
# pattern has to keep reading the files recorded before it existed.
_NAME_RE = re.compile(r"^(?P<stream>[a-z]+)-(?P<day>\d{8})-(?P<hour>\d{2})Z(?:-(?P<run>.+?))?\.jsonl\.gz$")

# Every line starts with this key, so the timestamp can be lifted off the front
# of the line instead of parsing the whole record. At ~38M CLOB records a full
# json.loads per line turns a two-minute sweep into an hour.
_RX_PREFIX = b'{"rx_ns":'


@dataclass
class Gap:
    """One measured interruption in a stream, in local receive time."""

    start_ns: int
    end_ns: int

    @property
    def duration_secs(self) -> float:
        return (self.end_ns - self.start_ns) / 1e9

    def __str__(self) -> str:
        return (
            f"{_iso(self.start_ns)} .. {_iso(self.end_ns)}  "
            f"{self.duration_secs:>10.1f}s ({self.duration_secs / 3600:.2f}h)"
        )


@dataclass
class StreamCoverage:
    """What a stream's archive actually contains, and what it does not."""

    stream: str
    threshold_secs: float
    files: int = 0
    records: int = 0
    empty_files: list[str] = field(default_factory=list)
    missing_hours: list[str] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    first_ns: int | None = None
    last_ns: int | None = None

    @property
    def span_secs(self) -> float:
        if self.first_ns is None or self.last_ns is None:
            return 0.0
        return (self.last_ns - self.first_ns) / 1e9

    @property
    def missing_secs(self) -> float:
        return sum(g.duration_secs for g in self.gaps)

    @property
    def coverage(self) -> float:
        """Fraction of the observed span with no gap longer than the threshold."""
        span = self.span_secs
        if span <= 0:
            return 0.0
        return max(0.0, (span - self.missing_secs) / span)


def _iso(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_hour(name: str) -> datetime | None:
    """The UTC hour a file's name claims, or None if it is not one of ours."""
    match = _NAME_RE.match(name)
    if match is None:
        return None
    return datetime.strptime(f"{match['day']}{match['hour']}", "%Y%m%d%H").replace(tzinfo=UTC)


def iter_rx_ns(path: Path):
    """Yield `rx_ns` for every complete record, in file order.

    Any line that does not start with the expected key falls back to a full
    parse, so a schema change degrades to slow rather than to wrong. An
    unterminated tail ends the iteration quietly for the reason archive.py
    documents: the writer is still running, or was killed before closing.
    """
    try:
        with gzip.open(path, "rb") as fh:
            for line in fh:
                if line.startswith(_RX_PREFIX):
                    end = line.find(b",", len(_RX_PREFIX))
                    if end > 0:
                        try:
                            yield int(line[len(_RX_PREFIX) : end])
                            continue
                        except ValueError:
                            pass
                try:
                    rx = json.loads(line).get("rx_ns")
                except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
                    continue  # trailing partial line, or something we do not write
                if isinstance(rx, int):
                    yield rx
    except TRUNCATION_ERRORS:
        return


def _first_rx_ns(path: Path) -> int | None:
    for rx in iter_rx_ns(path):
        return rx
    return None


def scan_stream(directory: Path, stream: str, threshold_secs: float) -> StreamCoverage:
    """Walk one stream's files in receive-time order and measure the holes."""
    cov = StreamCoverage(stream=stream, threshold_secs=threshold_secs)
    paths = sorted(p for p in directory.glob("*.jsonl.gz") if parse_hour(p.name))
    cov.files = len(paths)
    if not paths:
        return cov

    # Two runs can both own the same hour, and their names do not sort into
    # chronological order, so the first record decides the sequence.
    ordered: list[tuple[int, Path]] = []
    for path in paths:
        first = _first_rx_ns(path)
        if first is None:
            cov.empty_files.append(path.name)
            continue
        ordered.append((first, path))
    ordered.sort()

    hours = sorted({parse_hour(p.name) for p in paths})
    cursor = hours[0]
    while cursor <= hours[-1]:
        if cursor not in hours:
            cov.missing_hours.append(cursor.strftime("%Y-%m-%dT%HZ"))
        cursor += timedelta(hours=1)

    threshold_ns = int(threshold_secs * 1e9)
    previous: int | None = None
    for _, path in ordered:
        for rx in iter_rx_ns(path):
            cov.records += 1
            if cov.first_ns is None:
                cov.first_ns = rx
            if previous is not None and rx - previous > threshold_ns:
                cov.gaps.append(Gap(previous, rx))
            # A clock step backwards would otherwise manufacture a gap on the
            # next record; carry the high-water mark instead.
            previous = rx if previous is None else max(previous, rx)
            cov.last_ns = previous
    return cov


def scan(root: Path | str) -> dict[str, StreamCoverage]:
    root = Path(root)
    out: dict[str, StreamCoverage] = {}
    for directory in sorted(p for p in root.iterdir() if p.is_dir()):
        stream = directory.name
        threshold = config.STALE_AFTER_SECS.get(stream, 180.0)
        out[stream] = scan_stream(directory, stream, threshold)
    return out


def report(coverages: dict[str, StreamCoverage]) -> int:
    """Print the measured picture. Returns the number of streams with gaps."""
    degraded = 0
    span_total = missing_total = 0.0
    for cov in coverages.values():
        print(f"\n{cov.stream}  {cov.files} files, {cov.records} records")
        if cov.first_ns is None:
            print("  no records")
            degraded += 1
            continue
        print(f"  span      {_iso(cov.first_ns)} .. {_iso(cov.last_ns)}  ({cov.span_secs / 3600:.1f}h)")
        if cov.missing_hours:
            print(f"  no file for {len(cov.missing_hours)} hour(s): {', '.join(cov.missing_hours)}")
        for name in cov.empty_files:
            print(f"  EMPTY     {name}")
        if cov.gaps:
            print(f"  {len(cov.gaps)} gap(s) over {cov.threshold_secs:.0f}s:")
            for gap in cov.gaps:
                print(f"    {gap}")
        else:
            print(f"  no gap over {cov.threshold_secs:.0f}s")
        print(f"  coverage  {cov.coverage * 100:.2f}%  ({cov.missing_secs / 3600:.2f}h missing)")
        span_total += cov.span_secs
        missing_total += cov.missing_secs
        if cov.gaps or cov.missing_hours or cov.empty_files:
            degraded += 1

    total = (span_total - missing_total) / span_total if span_total else 0.0
    print(f"\ntotal coverage {total * 100:.2f}% across {len(coverages)} streams "
          f"({missing_total / 3600:.2f}h missing of {span_total / 3600:.1f}h)")
    # A file that stops decoding part-way through shows up here as a gap, but
    # only as a gap; whether the file itself is damaged is the other tool's job.
    print("run `python3 -m recorder.archive` to tell a damaged file from a real outage")
    return degraded


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    root = Path(argv[0]) if argv else Path("data/raw")
    if not root.is_dir():
        print(f"no archive directory at {root}")
        return 1
    return 1 if report(scan(root)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
