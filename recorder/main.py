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

        streams = {
            "rtds": stream_state(
                "rtds",
                self.rtds.last_message,
                {
                    "messages": self.rtds.messages,
                    "connects": self.rtds.connects,
                    "errors": self.rtds.errors,
                    "stalls": self.rtds.stalls,
                },
            ),
            "clob": stream_state(
                "clob",
                self.clob.last_message,
                {
                    "messages": self.clob.messages,
                    "connects": self.clob.connects,
                    "errors": self.clob.errors,
                    "stalls": self.clob.stalls,
                    "subscribed_tokens": len(self.clob.subscribed),
                },
            ),
            "gamma": stream_state(
                "gamma",
                self.sinks["gamma"].last_write,
                {"failures": self.discovery.failures},
            ),
        }
        windows = [
            {
                "series": w.series_slug,
                "event_slug": w.event_slug,
                "ends_in_secs": round(w.seconds_remaining, 1),
            }
            for w in sorted(self.discovery.windows.values(), key=lambda w: w.end)
        ]
        return {
            "updated": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            "uptime_secs": round(now - self.started, 1),
            "healthy": not any(s["stale"] for s in streams.values()),
            "streams": streams,
            "windows": windows,
        }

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
            for name, state in snap["streams"].items():
                if state["stale"]:
                    log.warning(
                        "%s stale: no message for %ss", name, state["last_message_age_secs"]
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
