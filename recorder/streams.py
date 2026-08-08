"""WebSocket recorders for the two live feeds.

Both venues expect an application-level text `PING` on a fixed cadence and will
drop a silent client, so each stream runs a heartbeat alongside its reader.

Neither reader interprets what it receives beyond finding the message boundary:
frames go to the sink verbatim. See sink.py for why.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

import websockets

from . import config
from .discovery import Discovery
from .sink import JsonlSink

log = logging.getLogger("recorder.streams")


class StreamRecorder:
    """Reconnecting websocket reader with exponential backoff.

    Subclasses supply the URL, the subscription frame, and the ping cadence.
    """

    name = "stream"
    url = ""
    ping_secs = 10.0

    def __init__(self, sink: JsonlSink) -> None:
        self.sink = sink
        self.messages = 0
        self.last_message: float | None = None
        self.connects = 0
        self.errors = 0
        self.stalls = 0
        self._backoff = config.BACKOFF_START
        self._connected_at = time.time()

    async def subscribe_frame(self) -> str | None:
        """Frame to send on connect, or None to skip this connection attempt."""
        raise NotImplementedError

    async def should_reconnect(self) -> bool:
        """Resolve when the connection should be torn down and rebuilt.

        Default: never — only transport errors cause a reconnect.
        """
        await asyncio.Event().wait()
        return True

    def record(self, raw: object) -> None:
        self.sink.write(self.name, raw)
        self.messages += 1
        self.last_message = time.time()

    async def _heartbeat(self, ws) -> None:
        while True:
            await asyncio.sleep(self.ping_secs)
            await ws.send("PING")

    async def _watchdog(self) -> None:
        """Force a reconnect when the feed goes quiet without erroring.

        Observed on RTDS during a live run: the socket stayed open and writable,
        our PINGs kept sending, and no exception was ever raised -- but the
        server stopped delivering. The reader sat in `async for` indefinitely
        while the process looked healthy. Transport-level errors alone are not
        enough to detect that, so silence itself has to be treated as a fault.
        """
        limit = config.STALE_AFTER_SECS[self.name]
        while True:
            await asyncio.sleep(min(5.0, limit / 2))
            age = time.time() - (self.last_message or self._connected_at)
            if age > limit:
                raise ConnectionError(f"{self.name} silent for {age:.0f}s (limit {limit:.0f}s)")

    async def _read(self, ws) -> None:
        async for frame in ws:
            if not frame or frame in ("PONG", "PING"):
                continue
            try:
                payload = json.loads(frame)
            except (json.JSONDecodeError, TypeError):
                # Never discard an unparseable frame: store it raw so a schema
                # change shows up in the archive instead of vanishing.
                self.record({"_unparsed": str(frame)[:20000]})
                continue
            # CLOB batches events into a list; RTDS sends one object.
            if isinstance(payload, list):
                for item in payload:
                    self.record(item)
            else:
                self.record(payload)

    async def _session(self) -> None:
        frame = await self.subscribe_frame()
        if frame is None:
            await asyncio.sleep(2.0)
            return
        # The library's RFC6455 keepalive is disabled deliberately: the CLOB
        # server does not answer protocol-level pings, so leaving it on tears
        # the connection down every ~45s with "keepalive ping timeout" and
        # refetches the whole book for nothing. Both venues want an
        # application-level "PING" text frame instead (see _heartbeat), and a
        # genuinely dead feed is caught by _watchdog.
        async with websockets.connect(
            self.url, open_timeout=20, close_timeout=5, ping_interval=None
        ) as ws:
            self.connects += 1
            self._backoff = config.BACKOFF_START
            self._connected_at = time.time()
            await ws.send(frame)
            log.info("%s connected", self.name)
            tasks = [
                asyncio.create_task(self._read(ws)),
                asyncio.create_task(self._heartbeat(ws)),
                asyncio.create_task(self._watchdog()),
                asyncio.create_task(self.should_reconnect()),
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    # Surface transport errors to the retry loop; a clean
                    # should_reconnect() win falls through silently.
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

    async def run(self) -> None:
        while True:
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.errors += 1
                if isinstance(exc, ConnectionError):
                    self.stalls += 1
                log.warning("%s disconnected (%s); retry in %.0fs", self.name, exc, self._backoff)
                await asyncio.sleep(self._backoff)
                self._backoff = min(self._backoff * 2, config.BACKOFF_MAX)


class RtdsRecorder(StreamRecorder):
    """Chainlink TWAP settlement feeds plus Binance spot, all assets.

    This is the highest-value stream in the system: the TWAP topics are the
    exact prices the 5m/15m/4h markets settle against, and they have no history
    endpoint. Every second not recorded here is permanently unrecoverable.
    """

    name = "rtds"
    url = config.RTDS_WS
    ping_secs = config.RTDS_PING_SECS

    async def subscribe_frame(self) -> str:
        return json.dumps(
            {
                "action": "subscribe",
                "subscriptions": [{"topic": t, "type": "update"} for t in config.RTDS_TOPICS],
            }
        )


class ClobRecorder(StreamRecorder):
    """Order-book depth, incremental price changes, and trades.

    The subscription set is whatever Discovery currently considers live, so the
    connection is rebuilt each time a window rolls. The venue offers no
    incremental subscribe, so a full reconnect is the supported path.
    """

    name = "clob"
    url = config.CLOB_WS
    ping_secs = config.CLOB_PING_SECS

    def __init__(self, sink: JsonlSink, discovery: Discovery) -> None:
        super().__init__(sink)
        self.discovery = discovery
        self.subscribed: tuple[str, ...] = ()

    async def subscribe_frame(self) -> str | None:
        tokens = self.discovery.token_ids
        if not tokens:
            return None
        self.discovery.changed.clear()
        self.subscribed = tokens
        return json.dumps(
            {
                "assets_ids": list(tokens),
                "type": "market",
                "initial_dump": True,
                "level": 2,
            }
        )

    async def should_reconnect(self) -> bool:
        await self.discovery.changed.wait()
        log.info("clob subscription set changed; rebuilding connection")
        return True
