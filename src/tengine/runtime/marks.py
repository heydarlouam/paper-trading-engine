"""Executable two-sided prices for valuing open CFD positions.

Longs are valued at Bid and shorts at Ask: those are the prices at which each leg can
actually be closed. A missing quote remains absent, allowing the snapshot to report
stale valuation rather than silently presenting a midpoint or fabricated price.
"""

from __future__ import annotations

from tengine.core.events import AccountId, InstrumentId
from tengine.core.fixed import Price
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.portfolio.state import QuoteMark

__all__ = ["mark_of", "quote_mark_of", "marks_for", "marks_for_all"]


def mark_of(engine: EngineState, instrument_id: InstrumentId) -> Price | None:
    """Mid of the last seen quote, or None if the engine has never seen one."""
    quote = engine.last_quote(instrument_id)
    if quote is None:
        return None
    # Floor division on the raw integers: a half-nanodollar mid is not a real price, and
    # rounding it either way would bias every valuation in that direction.
    return Price((quote.bid.raw + quote.ask.raw) // 2)


def quote_mark_of(engine: EngineState, instrument_id: InstrumentId) -> QuoteMark | None:
    """Bid/Ask pair used for executable-side valuation."""
    quote = engine.last_quote(instrument_id)
    if quote is None:
        return None
    return QuoteMark(bid=quote.bid, ask=quote.ask)


def marks_for(
    engine: EngineState, books: Bookkeeper, account_id: AccountId
) -> dict[InstrumentId, QuoteMark]:
    """Two-sided marks for every instrument one account holds."""
    marks: dict[InstrumentId, QuoteMark] = {}
    for hedge_position in books.hedge_positions(account_id):
        mark = quote_mark_of(engine, hedge_position.position.instrument_id)
        if mark is not None:
            marks[hedge_position.position.instrument_id] = mark
    return marks


def marks_for_all(engine: EngineState, books: Bookkeeper) -> dict[InstrumentId, QuoteMark]:
    """Two-sided marks for every instrument any account holds."""
    marks: dict[InstrumentId, QuoteMark] = {}
    for account_id in books.account_ids():
        marks.update(marks_for(engine, books, account_id))
    return marks
