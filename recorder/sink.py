"""Append-only capture of raw upstream messages.

The recorder's one irreplaceable job is to not lose data: the Chainlink TWAP
feed and CLOB order-book depth have no history endpoint, so anything missed is
gone permanently. Two rules follow from that:

1. Messages are stored *verbatim*, exactly as the venue sent them. Parsing and
   normalisation happen later, downstream, where a mistake can be corrected by
   re-running against this archive. A sink that parsed first would turn a
   schema misread into permanent data loss.
2. Every write is flushed, and the file is fsynced on a short interval.
   Buffering would trade a crash-window of lost messages for throughput we do
   not need at these volumes.

On (2), the honest version: flushing hands the bytes to the kernel, which
protects them from the process dying but not from the host dying. fsync is
what makes them durable, and the backfill -- whose data is re-downloadable --
already fsyncs every record. Doing the same here was measured rather than
assumed: gzip + flush + fsync per record runs at **667 msg/s** on this host,
under the ~800 msg/s CLOB peak, against ~145k msg/s for flush alone. Per-record
fsync would therefore drop live data at exactly the busy moments worth
recording, and, because `write()` is called synchronously on the event loop
(below), each 1.5 ms fsync would also stall the heartbeat and the watchdog.

So the guarantee is bounded rather than absolute, and stated rather than
quietly dropped: fsync runs at most once per `fsync_secs` (default 1s),
measured at ~141k msg/s. A host that loses power can cost up to one second of
capture. A process that crashes costs nothing.
"""

from __future__ import annotations

import contextlib
import gzip
import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path


def _hour_stamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y%m%d-%HZ")


class JsonlSink:
    """One gzipped, hourly-rotated JSONL file per stream.

    **One writer per sink.** Each stream owns its own sink and is the only
    thing that writes to it. The lock serialises rotation against write so a
    roll cannot interleave with a record, and it makes concurrent writers safe
    from *corruption* -- but it does not make them safe from *interleaving*:
    two writers would produce a file whose records are no longer in receive
    order, which every consumer here assumes, `recorder.gaps` most of all.
    Treat the single-writer property as the invariant and the lock as the
    backstop, not the other way round.

    `write()` also runs synchronously on the event loop for the rtds and clob
    streams. It is cheap (~7 us/record measured), but it is not free: a large
    enough burst delays the heartbeat and the watchdog along with everything
    else on the loop.
    """

    def __init__(
        self,
        root: Path,
        stream: str,
        rotate_secs: int = 3600,
        run_id: str | None = None,
        fsync_secs: float = 1.0,
    ) -> None:
        self.dir = Path(root) / stream
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stream = stream
        self.rotate_secs = rotate_secs
        self.fsync_secs = fsync_secs
        # Each process run gets its own files. Appending across runs would put
        # a fresh gzip member after one the previous run was killed mid-write,
        # and a torn member makes every record *after* it unreadable -- so a
        # restart could silently bury the data it was meant to preserve.
        #
        # The pid alone does not identify a run: under systemd in a container
        # the recorder can come back as pid 1 every time, and a restart loop
        # would then reuse the previous run's filename and reintroduce exactly
        # the torn-member problem this is here to avoid. The random suffix is
        # what actually makes it unique; the pid is kept only because it makes
        # a file easy to match against a log line.
        self.run_id = run_id or f"{os.getpid()}-{os.urandom(3).hex()}"
        self._lock = threading.Lock()
        self._fh: gzip.GzipFile | None = None
        self._slot: int | None = None
        # -inf, not 0: `time.monotonic()` is measured from an arbitrary point
        # (boot, here), so a zero start makes the first fsync depend on host
        # uptime rather than on the interval.
        self._last_fsync = float("-inf")
        self.records = 0
        self.bytes_written = 0
        self.last_write: float | None = None

    def _path_for(self, epoch: float) -> Path:
        return self.dir / f"{self.stream}-{_hour_stamp(epoch)}-{self.run_id}.jsonl.gz"

    def _ensure_open(self, epoch: float) -> gzip.GzipFile:
        slot = int(epoch // self.rotate_secs)
        if self._fh is None or slot != self._slot:
            if self._fh is not None:
                self._fh.close()
            # Append mode: a restart within the same hour continues the file
            # rather than truncating it.
            self._fh = gzip.open(self._path_for(epoch), "ab")
            self._slot = slot
        return self._fh

    def write(self, src: str, raw: object) -> None:
        """Record one upstream message with local receive timestamps.

        `rx_ns` is the local clock at receipt. Venue-supplied timestamps live
        untouched inside `raw`; keeping both lets downstream code measure feed
        latency and detect clock drift instead of having to trust either one.
        """
        now = time.time()
        line = json.dumps(
            {
                "rx_ns": time.time_ns(),
                "rx": datetime.fromtimestamp(now, UTC).isoformat().replace("+00:00", "Z"),
                "src": src,
                "raw": raw,
            },
            separators=(",", ":"),
            default=str,
        )
        payload = line.encode() + b"\n"
        with self._lock:
            fh = self._ensure_open(now)
            fh.write(payload)
            fh.flush()
            monotonic = time.monotonic()
            if monotonic - self._last_fsync >= self.fsync_secs:
                os.fsync(fh.fileno())
                self._last_fsync = monotonic
            self.records += 1
            self.bytes_written += len(payload)
            self.last_write = now

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                # An orderly shutdown is the one moment the interval guarantee
                # can be closed out completely, so it is.
                with contextlib.suppress(OSError, ValueError):
                    self._fh.flush()
                    os.fsync(self._fh.fileno())
                self._fh.close()
                self._fh = None
