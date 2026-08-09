"""Recorder supervisor.

Runs discovery, the RTDS settlement feed, and the CLOB book feed concurrently,
each restarting independently, and publishes a health snapshot so a stall is
visible without reading the archive.

    python3 -m recorder.main

Read-only and unauthenticated: every endpoint used here is public, and nothing
in this process can place an order or touch a wallet.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from datetime import UTC, datetime

from . import config
from .discovery import Discovery
from .sink import JsonlSink
from .streams import ClobRecorder, RtdsRecorder

log = logging.getLogger("recorder")


class Recorder:
    def __init__(self, settings: config.Settings | None = None) -> None:
        self.settings = settings or config.Settings()
        root = self.settings.data_dir
        self.sinks = {
            name: JsonlSink(root, name, self.settings.rotate_secs)
            for name in ("gamma", "rtds", "clob")
        }
        self.discovery = Discovery(self.sinks["gamma"])
        self.rtds = RtdsRecorder(self.sinks["rtds"])
        self.clob = ClobRecorder(self.sinks["clob"], self.discovery)
        self.started = time.time()
        # Epoch of the last message seen before a stream went stale, so the
        # outage can be measured on recovery rather than estimated.
        self._stale_since: dict[str, float] = {}

    def last_message_epochs(self) -> dict[str, float | None]:
        return {
            "rtds": self.rtds.last_message,
            "clob": self.clob.last_message,
            "gamma": self.sinks["gamma"].last_write,
        }

    def snapshot(self) -> dict:
        now = time.time()

        def stream_state(name: str, last: float | None, extra: dict) -> dict:
            age = None if last is None else round(now - last, 1)
            stale = age is None or age > config.STALE_AFTER_SECS[name]
            return {
                "last_message_age_secs": age,
                "stale": stale,
                "records_written": self.sinks[name].records,
                "bytes_written": self.sinks[name].bytes_written,
                **extra,
            }

        last = self.last_message_epochs()
        streams = {
            "rtds": stream_state("rtds", last["rtds"], self.rtds.counters()),
            "clob": stream_state(
                "clob",
                last["clob"],
                {**self.clob.counters(), "subscribed_tokens": len(self.clob.subscribed)},
            ),
            "gamma": stream_state("gamma", last["gamma"], {"failures": self.discovery.failures}),
        }
        windows = [
            {
                "series": w.series_slug,
                "event_slug": w.event_slug,
                "ends_in_secs": round(w.seconds_remaining, 1),
            }
            for w in sorted(self.discovery.windows.values(), key=lambda w: w.end)
        ]
        # Staleness is per *sink*, and all four series share the gamma sink, so
        # one series going dark leaves every stream looking healthy. Health has
        # to be asserted against the configured series list, not against what
        # happens to be present.
        live = self.discovery.live_windows_by_series()
        series = {}
        for slug, count in live.items():
            state = self.discovery.series_state.get(slug)
            series[slug] = {
                "live_windows": count,
                "consecutive_empty_polls": getattr(state, "consecutive_empty", 0),
                "last_window_age_secs": (
                    None
                    if state is None or state.last_success is None
                    else round(now - state.last_success, 1)
                ),
            }
        starved = sorted(slug for slug, count in live.items() if count < 1)
        return {
            "updated": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "uptime_secs": round(now - self.started, 1),
            "healthy": not any(s["stale"] for s in streams.values()) and not starved,
            "streams": streams,
            "series": series,
            "series_without_windows": starved,
            "windows": windows,
        }

    def _record_outage(self, stream: str, start: float, end: float) -> None:
        """Append one recovered outage to the durable gap log.

        status.json is a snapshot and the log file is rotated and gitignored,
        so neither of them remembers an outage once it is over -- the only
        lasting evidence would be a hole in the archive, which is exactly what
        this is meant to make cheap to see. Appended, flushed and fsynced,
        because a record of lost data that is itself lost on the next crash is
        worth nothing.
        """
        record = {
            "stream": stream,
            "gap_start": datetime.fromtimestamp(start, UTC).isoformat().replace("+00:00", "Z"),
            "gap_end": datetime.fromtimestamp(end, UTC).isoformat().replace("+00:00", "Z"),
            "outage_secs": round(end - start, 3),
            "threshold_secs": config.STALE_AFTER_SECS[stream],
        }
        log.warning("%s recovered after %.1fs of silence", stream, end - start)
        try:
            path = self.settings.gaps_path
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as fh:
                fh.write(json.dumps(record, separators=(",", ":")) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError:
            log.exception("could not append to the gap log")

    def _track_staleness(self, snap: dict) -> None:
        """Log staleness, and on recovery write down how long it lasted."""
        last = self.last_message_epochs()
        for name, state in snap["streams"].items():
            if state["stale"]:
                if name not in self._stale_since:
                    # The gap opens at the last message, not at detection.
                    self._stale_since[name] = last[name] if last[name] is not None else self.started
                log.warning("%s stale: no message for %ss", name, state["last_message_age_secs"])
            elif name in self._stale_since:
                start = self._stale_since.pop(name)
                self._record_outage(name, start, last[name] or time.time())

    async def _health_loop(self) -> None:
        path = self.settings.status_path
        path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            await asyncio.sleep(15.0)
            snap = self.snapshot()
            # Write via a temp file so a reader never sees a half-written doc.
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap, indent=2))
            tmp.replace(path)
            self._track_staleness(snap)
            for slug in snap["series_without_windows"]:
                log.error(
                    "%s has NO live window: the recorder is blind to that series "
                    "while every stream still reports healthy",
                    slug,
                )
            log.info(
                "rtds=%d clob=%d gamma=%d windows=%d",
                snap["streams"]["rtds"]["messages"],
                snap["streams"]["clob"]["messages"],
                snap["streams"]["gamma"]["records_written"],
                len(snap["windows"]),
            )

    async def run(self) -> None:
        # Seed the window set before the book stream tries to subscribe.
        await self.discovery.poll_once()
        log.info("seeded %d windows", len(self.discovery.windows))

        tasks = [
            asyncio.create_task(self.discovery.run(), name="discovery"),
            asyncio.create_task(self.rtds.run(), name="rtds"),
            asyncio.create_task(self.clob.run(), name="clob"),
            asyncio.create_task(self._health_loop(), name="health"),
        ]
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            log.info("shutting down")
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            for sink in self.sinks.values():
                sink.close()
            log.info("final: %s", json.dumps(self.snapshot()["streams"]))


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(Recorder().run())


if __name__ == "__main__":
    main()
