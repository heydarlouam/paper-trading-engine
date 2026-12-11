"""Current prices for valuing a book.

A mark is the **mid** of the last quote the engine saw, not the bid, the ask, or the
last print. The mid is the neutral choice: valuing longs at the bid and shorts at the
ask would be the conservative one, but applying it consistently means an account is
reported as having lost the spread the instant it opens a position, which double-counts
the slippage the fill already charged.

Instruments with no quote yet are simply **absent** from the mapping rather than present
with a zero. Every consumer treats absence as "unknown" and falls back to cost; a zero
would read as a total loss and would trigger a margin call on a solvent account the
moment a feed dropped, which is the worst possible response to missing data.
"""

from __future__ import annotations

from tengine.core.events import AccountId, InstrumentId
from tengine.core.fixed import Price
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper

__all__ = ["mark_of", "marks_for", "marks_for_all"]


def mark_of(engine: EngineState, instrument_id: InstrumentId) -> Price | None:
    """Mid of the last seen quote, or None if the engine has never seen one."""
    quote = engine.last_quote(instrument_id)
    if quote is None:
        return None
    # Floor division on the raw integers: a half-nanodollar mid is not a real price, and
    # rounding it either way would bias every valuation in that direction.
    return Price((quote.bid.raw + quote.ask.raw) // 2)


def marks_for(
    engine: EngineState, books: Bookkeeper, account_id: AccountId
) -> dict[InstrumentId, Price]:
    """Marks for everything one account holds."""
    marks: dict[InstrumentId, Price] = {}
    for hedge_position in books.hedge_positions(account_id):
        mark = mark_of(engine, hedge_position.position.instrument_id)
        if mark is not None:
            marks[hedge_position.position.instrument_id] = mark
    return marks


def marks_for_all(engine: EngineState, books: Bookkeeper) -> dict[InstrumentId, Price]:
    """Marks for every instrument any account holds. Used by the margin sweep."""
    marks: dict[InstrumentId, Price] = {}
    for account_id in books.account_ids():
        marks.update(marks_for(engine, books, account_id))
    return marks
