"""Append-only capture of raw upstream messages.

The recorder's one irreplaceable job is to not lose data: the Chainlink TWAP
feed and CLOB order-book depth have no history endpoint, so anything missed is
gone permanently. Two rules follow from that:

1. Messages are stored *verbatim*, exactly as the venue sent them. Parsing and
   normalisation happen later, downstream, where a mistake can be corrected by
   re-running against this archive. A sink that parsed first would turn a
   schema misread into permanent data loss.
2. Every write is flushed. Buffering would trade a crash-window of lost
   messages for throughput we do not need at these volumes.
"""

from __future__ import annotations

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

    Safe to call from multiple tasks; a lock serialises rotation and write so a
    roll cannot interleave with a record.
    """

    def __init__(
        self, root: Path, stream: str, rotate_secs: int = 3600, run_id: str | None = None
    ) -> None:
        self.dir = Path(root) / stream
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stream = stream
        self.rotate_secs = rotate_secs
        # Each process run gets its own files. Appending across runs would put
        # a fresh gzip member after one the previous run was killed mid-write,
        # and a torn member makes every record *after* it unreadable -- so a
        # restart could silently bury the data it was meant to preserve.
        self.run_id = run_id or f"{os.getpid()}"
        self._lock = threading.Lock()
        self._fh: gzip.GzipFile | None = None
        self._slot: int | None = None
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
            self.records += 1
            self.bytes_written += len(payload)
            self.last_write = now

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None
