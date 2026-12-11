"""biquote.io real-time quotes over the ASP.NET Core SignalR hub.

Protocol, in order, for each connection attempt
-----------------------------------------------
1. ``POST /hubs/tick/negotiate?negotiateVersion=1`` returns a ``connectionToken``.
2. A WebSocket opens at ``/hubs/tick?id=<token>``.
3. The client sends a handshake ``{"protocol":"json","version":1}``, terminated by the
   SignalR record separator (0x1E). The server answers ``{}``.
4. The client invokes ``Subscribe`` with the symbol list.
5. The server pushes ``ReceiveTick`` invocations; the client sends a ping (type 6)
   every ``keepalive_seconds`` so an idle connection is not dropped by the server.

Subscriptions do not survive a reconnect, so every attempt repeats steps 1-4. Retrying,
backoff and counting live in ``resilient_frames``, exactly as for the other adapters.

Timestamps
----------
The hub stamps ticks in whole seconds and the documentation warns that several updates
can share one timestamp. The engine's clock therefore uses **arrival time** at this
process, the same convention the Binance adapter uses for quotes. Exchange time is
discarded deliberately rather than mixed with arrival time in one series.

Displayed size
--------------
The hub sends bid and ask prices only, with no depth. The fill model needs a displayed
size, so every quote carries ``displayed_units`` in underlying units. The default is a
large, explicit assumption that lets a demo order fill at the quoted price. It is not a
measurement of liquidity, and it should be read that way in any result built on it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Final

from tengine.core.clock import Clock, LiveClock
from tengine.core.events import InstrumentId, MarketQuote
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.canonical import MarketEvent
from tengine.marketdata.connection import BackoffPolicy, ConnectionStats, resilient_frames
from tengine.marketdata.wire import WireError, loads_exact

__all__ = [
    "BIQUOTE_BASE",
    "BiquoteFeed",
    "BiquoteSignalRTransport",
    "handshake_message",
    "negotiate",
    "signalr_split",
    "subscribe_message",
]

logger = logging.getLogger("tengine.marketdata.biquote")

BIQUOTE_BASE: Final = "https://biquote.io"
HUB_PATH: Final = "/hubs/tick"
RECORD_SEPARATOR: Final = "\x1e"
DEFAULT_DISPLAYED_UNITS: Final = "1000000"

_INVOCATION = 1
_PING = 6
_CLOSE = 7
_COMPLETION = 3


def handshake_message() -> str:
    return json.dumps({"protocol": "json", "version": 1}) + RECORD_SEPARATOR


def subscribe_message(symbols: Sequence[str], invocation_id: str = "1") -> str:
    payload = {
        "type": _INVOCATION,
        "invocationId": invocation_id,
        "target": "Subscribe",
        "arguments": [list(symbols)],
    }
    return json.dumps(payload) + RECORD_SEPARATOR


def signalr_split(raw: str | bytes) -> list[str]:
    """Split one WebSocket frame into SignalR messages. A frame may carry several."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    return [part for part in text.split(RECORD_SEPARATOR) if part.strip()]


def negotiate(base_url: str = BIQUOTE_BASE, *, timeout: float = 10.0) -> str:
    """Return the connection token for the WebSocket. Blocking; run it in a thread."""
    url = f"{base_url}{HUB_PATH}/negotiate?negotiateVersion=1"
    request = urllib.request.Request(
        url, data=b"", method="POST", headers={"Content-Type": "text/plain;charset=UTF-8"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = loads_exact(response.read())
    if not isinstance(body, dict):
        raise WireError("biquote negotiate did not return a JSON object")
    token = body.get("connectionToken")
    if not isinstance(token, str) or not token:
        raise WireError("biquote negotiate returned no connectionToken")
    return token


def _kind(value: object) -> int | None:
    """Message type codes. ``loads_exact`` keeps every number as text, so compare as int."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.lstrip("-").isdigit():
        return int(value)
    return None


def _raise_on_control(message: str) -> None:
    """Turn server-side close and error messages into a reconnect, not a silent stall."""
    try:
        parsed = loads_exact(message)
    except ValueError:
        return
    if not isinstance(parsed, dict):
        return
    if "error" in parsed:
        raise ConnectionError(f"biquote hub error: {parsed['error']}")
    kind = _kind(parsed.get("type"))
    if kind == _CLOSE:
        raise ConnectionError(f"biquote closed the hub connection: {parsed.get('error', '')}")
    if kind == _COMPLETION and parsed.get("error"):
        raise ConnectionError(
            f"biquote rejected invocation {parsed.get('invocationId')}: {parsed['error']}"
        )


@dataclass(slots=True)
class BiquoteSignalRTransport:
    """One connection attempt: negotiate, handshake, subscribe, then yield raw messages.

    Satisfies the ``Transport`` protocol. Everything that must survive a reconnect
    (the subscription list, the keepalive) is re-established inside ``frames``.
    """

    symbols: Sequence[str]
    base_url: str = BIQUOTE_BASE
    keepalive_seconds: float = 15.0
    open_timeout: float = 10.0
    negotiate_timeout: float = 10.0

    def frames(self) -> AsyncIterator[str]:
        return self._frames()

    async def _frames(self) -> AsyncIterator[str]:
        import websockets

        if not self.symbols:
            raise ValueError("biquote transport needs at least one symbol")

        token = await asyncio.to_thread(negotiate, self.base_url, timeout=self.negotiate_timeout)
        parts = urllib.parse.urlsplit(self.base_url)
        scheme = "wss" if parts.scheme == "https" else "ws"
        url = f"{scheme}://{parts.netloc}{HUB_PATH}?id={urllib.parse.quote(token)}"

        async with websockets.connect(
            url, open_timeout=self.open_timeout, ping_interval=20.0
        ) as socket:
            await socket.send(handshake_message())
            # The handshake reply arrives before anything else. Only once it is read is it
            # safe to invoke, and a rejected handshake must fail here, not later.
            for message in signalr_split(await socket.recv()):
                _raise_on_control(message)

            await socket.send(subscribe_message(self.symbols))
            keepalive = asyncio.create_task(self._keepalive(socket))
            try:
                async for raw in socket:
                    for message in signalr_split(raw):
                        _raise_on_control(message)
                        yield message
            finally:
                keepalive.cancel()

    async def _keepalive(self, socket: object) -> None:
        ping = json.dumps({"type": _PING}) + RECORD_SEPARATOR
        while True:
            await asyncio.sleep(self.keepalive_seconds)
            await socket.send(ping)  # type: ignore[attr-defined]


@dataclass(slots=True)
class BiquoteFeed:
    """Normalises ``ReceiveTick`` invocations into canonical quotes, reconnecting on failure."""

    transport: BiquoteSignalRTransport
    clock: Clock = field(default_factory=LiveClock)
    backoff: BackoffPolicy = field(default_factory=BackoffPolicy)
    stats: ConnectionStats = field(default_factory=ConnectionStats)
    max_attempts: int | None = None
    rng: random.Random | None = None
    displayed_units: str = DEFAULT_DISPLAYED_UNITS

    async def stream(self) -> AsyncIterator[MarketEvent]:
        frames = resilient_frames(
            self.transport,
            backoff=self.backoff,
            stats=self.stats,
            max_attempts=self.max_attempts,
            rng=self.rng,
        )
        async for frame in frames:
            event = self._decode(frame)
            if event is not None:
                self.stats.last_frame_ns = event.ts_ns
                yield event

    def _decode(self, frame: str | bytes) -> MarketEvent | None:
        # The transport splits frames on the record separator; tolerate a trailing one too.
        if isinstance(frame, str):
            frame = frame.rstrip(RECORD_SEPARATOR)
        try:
            envelope = loads_exact(frame)
            if not isinstance(envelope, dict):
                raise WireError("message is not an object")
            if (
                _kind(envelope.get("type")) != _INVOCATION
                or envelope.get("target") != "ReceiveTick"
            ):
                return None  # handshake reply, pings, and anything else the hub sends
            arguments = envelope.get("arguments")
            if (
                not isinstance(arguments, list)
                or not arguments
                or not isinstance(arguments[0], dict)
            ):
                raise WireError("ReceiveTick without a tick object")
            return self._quote(arguments[0])
        except (WireError, ValueError, KeyError, TypeError) as error:
            self.stats.decode_errors += 1
            self.stats.last_error = f"{type(error).__name__}: {error}"
            logger.warning("dropping unreadable biquote message: %s", error)
            return None

    def _quote(self, tick: dict[str, object]) -> MarketQuote | None:
        symbol = tick.get("symbol")
        if not isinstance(symbol, str):
            raise WireError("tick has no symbol")
        if symbol not in self.transport.symbols:
            return None  # the hub may echo symbols we did not ask for

        bid = Price.parse(_text(tick, "bid"))
        ask = Price.parse(_text(tick, "ask"))
        if bid >= ask:
            raise WireError(f"biquote {symbol}: bid {bid} is not below ask {ask}")
        size = Quantity.parse(self.displayed_units)
        return MarketQuote(
            ts_ns=self.clock.now_ns(),
            instrument_id=InstrumentId(symbol),
            bid=bid,
            ask=ask,
            bid_size=size,
            ask_size=size,
        )


def _text(tick: dict[str, object], key: str) -> str:
    value = tick.get(key)
    if value is None or isinstance(value, (bool, dict, list)):
        raise WireError(f"tick field {key!r} is missing or not a number")
    return str(value)
