"""External market quotes and compatibility market snapshots.

Hand-injected quotes are admin-only by default because they change the executable market for every account. Production trading should be driven by the configured external market-data feed. The legacy book response never publishes customer orders as market liquidity.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.config import Settings
from tengine.api.deps import (
    get_current_user,
    get_engine,
    get_runner,
    get_session,
    get_settings,
    get_staleness,
)
from tengine.api.schemas import BookOut, QuoteIn
from tengine.core.clock import LiveClock
from tengine.core.events import InstrumentId, MarketQuote
from tengine.core.fixed import Price, Quantity
from tengine.engine.state import EngineState
from tengine.persistence.models import User
from tengine.persistence.repositories import InstrumentRepository
from tengine.runtime.runner import EngineRunner
from tengine.marketdata.staleness import StalenessTracker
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
    staleness: StalenessTracker = Depends(get_staleness),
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

    event = MarketQuote(
        ts_ns=_clock.now_ns(),
        instrument_id=InstrumentId(instrument.id),
        bid=bid,
        ask=ask,
        bid_size=Quantity.parse(body.bid_size),
        ask_size=Quantity.parse(body.ask_size),
    )
    staleness.observe(event)
    produced = await runner.submit(event)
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
    """Return external quote data; customer orders are not public market liquidity.

    The bids/asks arrays remain empty for response compatibility. CFD users do not trade
    against another account and must not see other accounts working instructions.
    """
    mark_unscoped(session)
    instrument = await InstrumentRepository(session).by_symbol(symbol)
    if instrument is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown symbol")

    instrument_id = InstrumentId(instrument.id)
    quote = engine.last_quote(instrument_id)
    last = engine.last_trade(instrument_id)
    reference = engine.reference_price(instrument_id)
    index = engine.index_price(instrument_id)
    mark = engine.mark_price(instrument_id)

    return BookOut(
        symbol=instrument.symbol,
        bids=[],
        asks=[],
        quote_bid=None if quote is None else str(quote.bid),
        quote_ask=None if quote is None else str(quote.ask),
        quote_bid_size=None if quote is None else str(quote.bid_size),
        quote_ask_size=None if quote is None else str(quote.ask_size),
        quote_ts_ns=None if quote is None else quote.ts_ns,
        last_trade=None if last is None else str(last),
        reference=None if reference is None else str(reference),
        index_price=None if index is None else str(index.price),
        index_ts_ns=None if index is None else index.ts_ns,
        mark_price=None if mark is None else str(mark.price),
        mark_ts_ns=None if mark is None else mark.ts_ns,
        mark_index_price=None if mark is None else str(mark.index_price),
        mark_premium_bps=None if mark is None else mark.premium_bps,
    )
