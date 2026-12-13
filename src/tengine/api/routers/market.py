"""Market data in and out.

``POST /market/quote`` injects a quote by hand. Its bid_size and ask_size fields are
standard lots, the same unit used by orders and fills. Live provider sizes are converted
from underlying units at the adapter boundary before reaching the engine.

One caveat worth stating rather than hiding: an injected quote is **global**. It moves
the market for every account, so on a shared deployment one user can fill another
user's resting orders. That is inherent to a single simulated market and is the honest
behaviour -- a per-user market would not be a market. A public deployment should
restrict this endpoint to admins; the flag is in ``Settings``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.config import Settings
from tengine.api.deps import get_current_user, get_engine, get_runner, get_session, get_settings
from tengine.api.schemas import BookOut, DepthLevelOut, QuoteIn
from tengine.core.clock import LiveClock
from tengine.core.events import InstrumentId, MarketQuote
from tengine.core.fixed import Price, Quantity
from tengine.engine.state import DepthLevel, EngineState
from tengine.persistence.models import User
from tengine.persistence.repositories import InstrumentRepository
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(prefix="/market", tags=["market"])

_UNPROCESSABLE = 422
"""Well-formed request, semantically refused.

Written as a literal rather than ``status.HTTP_422_*`` because starlette renamed
that constant and deprecated the old spelling; the number is stable and the name
is not.
"""

_clock = LiveClock()


@router.post("/quote", status_code=status.HTTP_202_ACCEPTED)
async def push_quote(
    body: QuoteIn,
    user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    settings: Settings = Depends(get_settings),
    runner: EngineRunner = Depends(get_runner),
) -> dict[str, str]:
    if settings.quotes_require_admin and not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="quote injection is restricted to admins on this deployment",
        )

    mark_unscoped(session)
    instrument = await InstrumentRepository(session).by_symbol(body.symbol)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown symbol {body.symbol!r}"
        )

    bid = Price.parse(body.bid)
    ask = Price.parse(body.ask)
    if bid >= ask:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"bid {bid} must be below ask {ask}: a crossed quote is not a market",
        )

    produced = await runner.submit(
        MarketQuote(
            ts_ns=_clock.now_ns(),
            instrument_id=InstrumentId(instrument.id),
            bid=bid,
            ask=ask,
            bid_size=Quantity.parse(body.bid_size),
            ask_size=Quantity.parse(body.ask_size),
        )
    )
    return {"symbol": instrument.symbol, "events_produced": str(len(produced))}


@router.get("/quote/{symbol}")
async def last_quote(
    symbol: str,
    session: AsyncSession = Depends(get_session),
    engine: EngineState = Depends(get_engine),
) -> dict[str, str | None]:
    """The most recent quote the engine has seen. Public: a quote is not private data."""
    mark_unscoped(session)
    instrument = await InstrumentRepository(session).by_symbol(symbol)
    if instrument is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown symbol")

    quote = engine.last_quote(InstrumentId(instrument.id))
    if quote is None:
        return {"symbol": instrument.symbol, "bid": None, "ask": None, "ts_ns": None}
    return {
        "symbol": instrument.symbol,
        "bid": str(quote.bid),
        "ask": str(quote.ask),
        "bid_size": str(quote.bid_size),
        "ask_size": str(quote.ask_size),
        "ts_ns": str(quote.ts_ns),
    }


@router.get("/book/{symbol}", response_model=BookOut)
async def order_book(
    symbol: str,
    levels: int = 10,
    session: AsyncSession = Depends(get_session),
    engine: EngineState = Depends(get_engine),
) -> BookOut:
    """The internal book and the outside quote, side by side.

    Public, like every other market-data endpoint here, and for the same reason: depth
    is public information at every venue. What is *not* public is who is at a price, so
    the levels carry an order count and nothing else -- see ``DepthLevelOut``.

    This is the endpoint that makes the matching engine visible. Without it the only
    evidence that users cross each other is a fill appearing in a blotter, which looks
    exactly like a fill from the outside market.
    """
    mark_unscoped(session)
    instrument = await InstrumentRepository(session).by_symbol(symbol)
    if instrument is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown symbol")

    instrument_id = InstrumentId(instrument.id)
    depth = engine.depth(instrument_id, levels=max(1, min(levels, 50)))
    quote = engine.last_quote(instrument_id)
    last = engine.last_trade(instrument_id)
    reference = engine.reference_price(instrument_id)

    return BookOut(
        symbol=instrument.symbol,
        bids=[_level(entry) for entry in depth.bids],
        asks=[_level(entry) for entry in depth.asks],
        quote_bid=None if quote is None else str(quote.bid),
        quote_ask=None if quote is None else str(quote.ask),
        quote_bid_size=None if quote is None else str(quote.bid_size),
        quote_ask_size=None if quote is None else str(quote.ask_size),
        quote_ts_ns=None if quote is None else quote.ts_ns,
        last_trade=None if last is None else str(last),
        reference=None if reference is None else str(reference),
        index_price=(
            None
            if engine.index_price(instrument_id) is None
            else str(engine.index_price(instrument_id).price)
        ),
        index_ts_ns=(
            None if engine.index_price(instrument_id) is None else engine.index_price(instrument_id).ts_ns
        ),
        mark_price=(
            None
            if engine.mark_price(instrument_id) is None
            else str(engine.mark_price(instrument_id).price)
        ),
        mark_ts_ns=(
            None if engine.mark_price(instrument_id) is None else engine.mark_price(instrument_id).ts_ns
        ),
        mark_index_price=(
            None
            if engine.mark_price(instrument_id) is None
            else str(engine.mark_price(instrument_id).index_price)
        ),
        mark_premium_bps=(
            None
            if engine.mark_price(instrument_id) is None
            else engine.mark_price(instrument_id).premium_bps
        ),
    )


def _level(entry: DepthLevel) -> DepthLevelOut:
    return DepthLevelOut(price=str(entry.price), quantity=str(entry.quantity), orders=entry.orders)
