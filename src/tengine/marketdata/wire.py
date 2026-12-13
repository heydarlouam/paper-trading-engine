"""Decoding vendor payloads without losing precision.

Every live adapter's parsing lives here as **pure functions from bytes to canonical
events**. That separation is the whole reason live adapters can be tested at all: a
recorded payload goes in, an event comes out, and no socket is involved. The connection
machinery in ``connection.py`` is then tested separately against a fake transport, so
neither test ever depends on a venue being up.

The precision trap
------------------
The two venues disagree about how to put a price on the wire:

* **Binance** sends numbers as JSON *strings*: ``{"b": "87.66"}``. The text goes
  straight into ``Price.parse``.
* **Alpaca** sends them as JSON *numbers*: ``{"bp": 87.66}``. A standard ``json.loads``
  turns that into a Python float, and 87.66 is not representable in binary floating
  point -- what is actually stored is 87.65999999999999658939.

It is worth being precise about how bad that is, because the obvious framing overstates
it. ``str()`` on such a float returns ``'87.66'``, since CPython prints the shortest
decimal that round-trips, so a decoder that immediately stringifies would in fact get
the right answer for this value. The danger is narrower and more insidious:

* **any arithmetic before conversion loses it** -- a mid computed as ``(bid + ask) / 2``
  in floats, or a scale-9 conversion written as ``int(value * 10**9)``, which is the
  natural thing to write and is wrong;
* it makes correctness depend on shortest-repr round-tripping, which is a real property
  of CPython but a fragile thing to rest a money path on;
* and it puts a float in a system whose architecture test bans them, so the next person
  to touch the file inherits a landmine rather than a rule.

``json.loads(payload, parse_float=str, parse_int=str)`` avoids the question entirely.
Python hands those hooks the **raw text of the number as it appeared in the document**,
so ``87.66`` arrives as ``"87.66"`` and no float is ever constructed. One keyword
argument, and the guarantee stops being conditional on anything.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final

from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.canonical import MarketEvent

__all__ = [
    "WireError",
    "decode_alpaca",
    "decode_alpaca_frame",
    "decode_binance_book_ticker",
    "decode_binance_trade",
    "loads_exact",
]

_NANOS_PER_MILLI: Final = 1_000_000


class WireError(ValueError):
    """A payload that cannot be decoded into a canonical event.

    Raised rather than returning None so a malformed message is visible. The adapter
    catches it, counts it, and carries on -- one bad frame must not take the feed down,
    but it must not be silent either.
    """


def loads_exact(payload: str | bytes) -> object:
    """``json.loads`` that never constructs a float.

    ``parse_float`` and ``parse_int`` receive the raw text of each number, so exact
    decimal strings reach ``Price.parse`` instead of binary approximations of them.
    """
    return json.loads(payload, parse_float=str, parse_int=str)


def _field(message: Mapping[str, object], key: str, context: str) -> str:
    value = message.get(key)
    if value is None:
        raise WireError(f"{context}: missing field {key!r}")
    if not isinstance(value, str):
        # Everything should already be a string: loads_exact converts numbers to text.
        raise WireError(f"{context}: field {key!r} is {type(value).__name__}, expected text")
    return value


def _as_mapping(decoded: object, context: str) -> Mapping[str, object]:
    if not isinstance(decoded, dict):
        raise WireError(f"{context}: expected an object, got {type(decoded).__name__}")
    return decoded


# --------------------------------------------------------------------------------------
# Binance
# --------------------------------------------------------------------------------------


def decode_binance_book_ticker(payload: str | bytes, ts_ns: int) -> MarketQuote:
    """Decode a ``<symbol>@bookTicker`` frame.

    ``{"u": 400900217, "s": "BNBUSDT", "b": "25.35", "B": "31.2", "a": "25.36", "A": "40.6"}``

    The spot stream carries **no timestamp**, only an order-book update id, so the
    caller supplies one. That is worth being explicit about: the engine's notion of time
    for a Binance quote is arrival time at this process, not exchange time, and the
    difference is the network latency the caveats document already disclaims.
    """
    message = _as_mapping(loads_exact(payload), "binance bookTicker")
    # A combined stream wraps the payload: {"stream": "...", "data": {...}}.
    inner = message.get("data")
    if isinstance(inner, dict):
        message = inner

    symbol = _field(message, "s", "binance bookTicker")
    bid = Price.parse(_field(message, "b", "binance bookTicker"))
    ask = Price.parse(_field(message, "a", "binance bookTicker"))
    if bid >= ask:
        raise WireError(
            f"binance bookTicker for {symbol}: bid {bid} is not below ask {ask}; "
            "a crossed book is not a quote the fill model can use"
        )
    try:
        return MarketQuote(
            ts_ns=ts_ns,
            instrument_id=InstrumentId(symbol.upper()),
            bid=bid,
            ask=ask,
            bid_size=Quantity.parse(_field(message, "B", "binance bookTicker")),
            ask_size=Quantity.parse(_field(message, "A", "binance bookTicker")),
        )
    except ValueError as exc:
        raise WireError(f"binance bookTicker for {symbol}: invalid quote: {exc}") from exc


def decode_binance_trade(payload: str | bytes) -> MarketTrade:
    """Decode a ``<symbol>@trade`` frame.

    ``{"e": "trade", "E": 1672515782136, "s": "BNBUSDT", "t": 12345,
       "p": "25.35", "q": "0.5", "T": 1672515782136, "m": true}``

    Unlike bookTicker this one *does* carry an exchange timestamp (``T``, milliseconds),
    so it is used in preference to arrival time.
    """
    message = _as_mapping(loads_exact(payload), "binance trade")
    inner = message.get("data")
    if isinstance(inner, dict):
        message = inner

    traded_at = _field(message, "T", "binance trade")
    return MarketTrade(
        ts_ns=int(traded_at) * _NANOS_PER_MILLI,
        instrument_id=InstrumentId(_field(message, "s", "binance trade").upper()),
        price=Price.parse(_field(message, "p", "binance trade")),
        size=Quantity.parse(_field(message, "q", "binance trade")),
    )


# --------------------------------------------------------------------------------------
# Alpaca
# --------------------------------------------------------------------------------------


def _alpaca_timestamp(raw: str) -> int:
    """RFC 3339 with nanosecond precision, which ``datetime`` cannot hold.

    ``2021-02-22T15:51:45.335689322Z`` has nine fractional digits; ``datetime`` stores
    six. Truncating would quietly discard the nanoseconds the engine orders events by,
    so the fractional part is parsed as an integer and added back at full precision.
    """
    text = raw.rstrip("Z")
    whole, _, fraction = text.partition(".")
    # Explicitly UTC: the wire format ends in Z, and a naive datetime's .timestamp()
    # would silently interpret it as this machine's local time.
    seconds = int(datetime.fromisoformat(whole).replace(tzinfo=UTC).timestamp())

    nanos = int((fraction + "000000000")[:9]) if fraction else 0
    return seconds * 1_000_000_000 + nanos


def decode_alpaca(payload_message: Mapping[str, object]) -> MarketEvent | None:
    """Decode one message from an Alpaca v2 stream frame.

    Alpaca sends an *array* of messages per frame, so the caller splits them and passes
    each here. Control messages -- subscription confirmations, errors, the success
    handshake -- return None rather than raising: they are expected traffic, not
    malformed data.

    Quote: ``{"T": "q", "S": "AMD", "bp": 87.66, "bs": 1, "ap": 87.68, "as": 4, "t": ...}``
    Trade: ``{"T": "t", "S": "AAPL", "p": 126.55, "s": 1, "t": ...}``

    Note ``bp``/``ap`` arrive as JSON numbers; ``loads_exact`` must have been used to
    read the frame or the price is already a float by the time it gets here.
    """
    kind = payload_message.get("T")

    if kind == "q":
        symbol = _field(payload_message, "S", "alpaca quote")
        bid = Price.parse(_field(payload_message, "bp", "alpaca quote"))
        ask = Price.parse(_field(payload_message, "ap", "alpaca quote"))
        if bid >= ask:
            raise WireError(f"alpaca quote for {symbol}: bid {bid} is not below ask {ask}")
        return MarketQuote(
            ts_ns=_alpaca_timestamp(_field(payload_message, "t", "alpaca quote")),
            instrument_id=InstrumentId(symbol.upper()),
            bid=bid,
            ask=ask,
            # Sizes are in round lots of 100 on the quote feed, which is the convention
            # the venue publishes rather than a choice made here.
            bid_size=Quantity.parse(_field(payload_message, "bs", "alpaca quote")).times_int(100),
            ask_size=Quantity.parse(_field(payload_message, "as", "alpaca quote")).times_int(100),
        )

    if kind == "t":
        return MarketTrade(
            ts_ns=_alpaca_timestamp(_field(payload_message, "t", "alpaca trade")),
            instrument_id=InstrumentId(_field(payload_message, "S", "alpaca trade").upper()),
            price=Price.parse(_field(payload_message, "p", "alpaca trade")),
            size=Quantity.parse(_field(payload_message, "s", "alpaca trade")),
        )

    # "success", "subscription", "error" and anything else the venue adds later.
    return None


def decode_alpaca_frame(payload: str | bytes) -> list[MarketEvent]:
    """Decode a whole Alpaca frame, which is an array of messages."""
    decoded = loads_exact(payload)
    if not isinstance(decoded, list):
        raise WireError(f"alpaca frame: expected an array, got {type(decoded).__name__}")

    events: list[MarketEvent] = []
    for entry in decoded:
        if not isinstance(entry, dict):
            raise WireError("alpaca frame: array entry is not an object")
        event = decode_alpaca(entry)
        if event is not None:
            events.append(event)
    return events
