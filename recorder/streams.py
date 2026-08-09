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
from websockets.exceptions import ConnectionClosed

from . import config
from .discovery import Discovery
from .sink import JsonlSink

log = logging.getLogger("recorder.streams")

# `ConnectionClosedError` descends from `WebSocketException`, *not* from the
# builtin `ConnectionError`, so an isinstance check against the builtin never
# matches a real venue disconnect. Every close was landing in the generic error
# tally as a result, and the stall counter only ever saw watchdog-raised
# stalls. The two are classified separately below, on the actual types.
SLOW_CONSUMER_CODE = 1013

# Floor for the retry delay after a session that produced no messages, widened
# per consecutive dud. `_backoff` is reset on every successful connect, so a
# server that accepts a connection and immediately closes it would otherwise be
# retried once a second indefinitely.
UNPRODUCTIVE_BACKOFF_SECS = 5.0


class ServerClosed(Exception):
    """The venue ended the stream cleanly, without us asking it to.

    `websockets`' async iterator treats a clean close as end-of-iteration and
    returns normally, which is indistinguishable here from an intentional
    resubscribe teardown -- both just end the read. The reader raises this
    instead of returning, so an unasked-for close is counted, logged and backed
    off rather than reconnected in silence.
    """


def close_code(exc: BaseException) -> int | None:
    """Close code carried by a close exception, if it carries one."""
    if isinstance(exc, ServerClosed):
        return exc.args[1] if len(exc.args) > 1 else None
    if isinstance(exc, ConnectionClosed):
        close = exc.rcvd or exc.sent
        return close.code if close is not None else None
    return None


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
        # A venue-initiated close, a subset of which are 1013 "slow consumer":
        # frames already dropped upstream, so a permanent hole in the archive.
        self.closes = 0
        self.slow_consumer = 0
        # Closed cleanly by the server without us asking. Distinct from
        # `resubscribes`, which is a teardown we chose.
        self.clean_closes = 0
        self.resubscribes = 0
        self._backoff = config.BACKOFF_START
        self._connected_at = time.time()
        self._messages_at_connect = 0
        self._unproductive_streak = 0

    def counters(self) -> dict[str, int]:
        """Everything the health snapshot reports for this stream."""
        return {
            "messages": self.messages,
            "connects": self.connects,
            "errors": self.errors,
            "stalls": self.stalls,
            "closes": self.closes,
            "slow_consumer": self.slow_consumer,
            "clean_closes": self.clean_closes,
            "resubscribes": self.resubscribes,
        }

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
        # Reaching here means the iterator ended, which it only does on a clean
        # close from the far end; a teardown we initiated cancels this task
        # instead. See ServerClosed.
        raise ServerClosed(f"{self.name} closed cleanly by server", ws.close_code)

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
            self._messages_at_connect = self.messages
            await ws.send(frame)
            log.info("%s connected", self.name)
            resubscribe = asyncio.create_task(self.should_reconnect())
            tasks = [
                asyncio.create_task(self._read(ws)),
                asyncio.create_task(self._heartbeat(ws)),
                asyncio.create_task(self._watchdog()),
                resubscribe,
            ]
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    # Surface transport errors to the retry loop; a clean
                    # should_reconnect() win falls through silently.
                    task.result()
                if resubscribe in done:
                    self.resubscribes += 1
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
                delay = self._classify(exc)
                await asyncio.sleep(delay)
                self._backoff = min(self._backoff * 2, config.BACKOFF_MAX)

    def _classify(self, exc: Exception) -> float:
        """Count what just went wrong, log it, and return the retry delay."""
        self.errors += 1
        code = close_code(exc)
        if isinstance(exc, ServerClosed):
            self.clean_closes += 1
        elif isinstance(exc, ConnectionClosed):
            self.closes += 1
            if code == SLOW_CONSUMER_CODE:
                # Not a hiccup: the venue discarded frames addressed to us
                # before closing, so those messages are already lost.
                self.slow_consumer += 1
        elif isinstance(exc, ConnectionError):
            # Only the watchdog raises the builtin here; see _watchdog.
            self.stalls += 1

        # A session that delivered nothing is either a server refusing to serve
        # or a subscription that is not producing. Retrying it at BACKOFF_START
        # is a reconnect storm, so consecutive duds widen a floor under the
        # normal backoff. One message is enough to clear it.
        if self.messages > self._messages_at_connect:
            self._unproductive_streak = 0
        else:
            self._unproductive_streak += 1
        floor = min(
            UNPRODUCTIVE_BACKOFF_SECS * self._unproductive_streak, config.BACKOFF_MAX
        )
        delay = max(self._backoff, floor)
        log.warning(
            "%s disconnected (%s%s); retry in %.0fs",
            self.name,
            exc,
            f", close code {code}" if code is not None else "",
            delay,
        )
        return delay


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
