"""Accounts, positions, balances, and the ledger.

Balances are served from the ledger's *entries*, not from the ``balances`` cache. The
cache exists and is kept current, but the derivation is cheap at this scale and serving
the authoritative figure means an API response can never disagree with the postings
behind it. When volume makes that expensive, the cache is already there to switch to --
and the property tests already prove the two agree.
"""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_books, get_engine, get_runner, get_session, get_tenant
from tengine.api.routers.orders import order_out, validate_lot_size
from tengine.api.schemas import (
    AccountOut,
    BalancesOut,
    ClosePositionIn,
    InstrumentOut,
    LedgerEntryOut,
    OrderOut,
    PositionOut,
)
from tengine.core.clock import LiveClock
from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderId,
    OrderRejected,
    OrderRiskRejected,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Price, Quantity
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence.repositories import (
    AccountRepository,
    InstrumentRepository,
    LedgerRepository,
    OrderRepository,
    PortfolioRepository,
)
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(tags=["portfolio"])

_clock = LiveClock()
_UNPROCESSABLE = 422


@router.get("/accounts", response_model=list[AccountOut])
async def list_accounts(
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[AccountOut]:
    accounts = await AccountRepository(session, tenant).for_user()
    return [
        AccountOut(
            id=account.id,
            name=account.name,
            base_currency=account.base_currency,
            mode=account.mode,
        )
        for account in accounts
    ]


@router.get("/accounts/{account_id}/balances", response_model=BalancesOut)
async def balances(
    account_id: str,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    books: Bookkeeper = Depends(get_books),
    engine: EngineState = Depends(get_engine),
) -> BalancesOut:
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    totals = await LedgerRepository(session, tenant).balances(account)
    marks = _current_marks(books, engine, account)
    return BalancesOut.build(
        account_id,
        {key.value: value for key, value in totals.items()},
        equity=books.equity(account, marks),
        unrealized=books.unrealized_pnl(account, marks),
    )


@router.get("/positions", response_model=list[PositionOut])
async def positions(
    account_id: str | None = None,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    books: Bookkeeper = Depends(get_books),
    engine: EngineState = Depends(get_engine),
) -> list[PositionOut]:
    rows = await PortfolioRepository(session, tenant).positions(
        AccountId(account_id) if account_id else None
    )

    out: list[PositionOut] = []
    for row in rows:
        account = AccountId(row.account_id)
        instrument = InstrumentId(row.instrument_id)
        live = books.portfolio.position(account, instrument)
        multiplier = books.portfolio.multiplier(instrument)
        marks = _current_marks(books, engine, account)
        mark = marks.get(instrument)

        out.append(
            PositionOut(
                account_id=row.account_id,
                symbol=row.instrument_id,
                quantity=str(row.quantity),
                cost_basis=str(row.cost_basis),
                average_cost=str(live.average_cost(multiplier)),
                realized_pnl=str(row.realized_pnl),
                # Left null rather than zero when there is no mark: a position valued at
                # zero because the feed dropped would read as a total loss.
                unrealized_pnl=None if mark is None else str(live.unrealized_pnl(mark, multiplier)),
                mark=None if mark is None else str(mark),
            )
        )
    return out


@router.post(
    "/positions/{symbol}/close", response_model=OrderOut, status_code=status.HTTP_201_CREATED
)
async def close_position(
    symbol: str,
    body: ClosePositionIn,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key", min_length=8, max_length=96
    ),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
    books: Bookkeeper = Depends(get_books),
    engine: EngineState = Depends(get_engine),
) -> OrderOut:
    """Close all or part of one position with a market order.

    A close is an ordinary opposite-side market order, so it takes the same path as any
    other trade: the fill model gives it the far touch -- the bid for a long, the ask
    for a short -- the fee model charges commission on the closed volume, and the
    ledger posts realized PnL, cost basis and the released margin from that one fill.
    Nothing here recomputes money; it decides *how much* and *which side* and then lets
    the engine execute.

    The side is derived from the position, never taken from the caller, so this
    endpoint cannot be used to open or flip a position. Closing more than is open is a
    422 rather than a silent clamp, and an order that would close the same position
    twice is a 409: a second close after the first fills would open a reverse position
    and charge commission for it.
    """
    account = AccountId(body.account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    instrument = await InstrumentRepository(session).by_symbol(symbol)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown symbol {symbol!r}"
        )
    instrument_id = InstrumentId(instrument.id)

    held = books.portfolio.position(account, instrument_id).quantity
    if held.is_zero:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"no open position in {instrument.id}",
        )

    open_quantity = abs(Quantity(held.raw))
    side = Side.SELL if held.is_positive else Side.BUY
    requested = body.parsed_quantity()
    quantity = open_quantity if requested is None else requested
    if quantity > open_quantity:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"close volume {quantity} exceeds the open position of {open_quantity} lots",
        )
    validate_lot_size(quantity, instrument.contract_specs)

    order_id = OrderId(
        uuid.uuid4().hex
        if idempotency_key is None
        else str(uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:close:{account}:{idempotency_key}"))
    )
    # A retry of a request that already got through must return that same order, not
    # trip the in-flight guard below. The key is the caller's promise that this is the
    # same intent, so it is checked first.
    replay = await OrderRepository(session, tenant).by_id(str(order_id))
    if replay is not None:
        return order_out(replay)

    already_closing = _pending_closing_quantity(engine, account, instrument_id, side)
    if already_closing + quantity > open_quantity:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"{already_closing} lots of this position are already being closed; "
                f"{open_quantity - already_closing} remain closeable"
            ),
        )

    produced = await runner.submit(
        OrderSubmitted(
            ts_ns=_clock.now_ns(),
            account_id=account,
            order_id=order_id,
            instrument_id=instrument_id,
            side=side,
            order_type=OrderType.MARKET,
            quantity=quantity,
            time_in_force=TimeInForce.DAY,
        )
    )
    for event in produced:
        if isinstance(event, OrderRejected | OrderRiskRejected):
            raise HTTPException(status_code=_UNPROCESSABLE, detail=event.reason)

    stored = await OrderRepository(session, tenant).by_id(str(order_id))
    if stored is None:  # pragma: no cover - the projection is written before we return
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="order was not recorded"
        )
    return order_out(stored)


def _pending_closing_quantity(
    engine: EngineState, account: AccountId, instrument_id: InstrumentId, side: Side
) -> Quantity:
    """Lots already promised to closing this position by working orders."""
    total = Quantity.zero()
    for order in engine.working_orders():
        if (
            order.account_id == account
            and order.instrument_id == instrument_id
            and order.side is side
        ):
            total = total + order.leaves_quantity
    return total


@router.get("/accounts/{account_id}/ledger", response_model=list[LedgerEntryOut])
async def ledger(
    account_id: str,
    limit: int = Query(default=200, ge=1, le=1000),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[LedgerEntryOut]:
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    entries = await LedgerRepository(session, tenant).entries(account, limit=limit)
    return [
        LedgerEntryOut(
            id=entry.id,
            txn_id=entry.txn_id,
            account_type=entry.account_type,
            debit=str(entry.debit),
            credit=str(entry.credit),
            created_at_ns=entry.created_at_ns,
        )
        for entry in entries
    ]


@router.get("/instruments", response_model=list[InstrumentOut])
async def instruments(session: AsyncSession = Depends(get_session)) -> list[InstrumentOut]:
    """Reference data, shared by every tenant and readable without authentication."""
    mark_unscoped(session)
    rows = await InstrumentRepository(session).active()
    return [
        InstrumentOut(
            id=row.id,
            symbol=row.symbol,
            asset_class=row.asset_class,
            multiplier=row.multiplier,
            min_size=str(json.loads(row.contract_specs)["min_size"]),
            max_size=str(json.loads(row.contract_specs)["max_size"]),
            step_size=str(json.loads(row.contract_specs)["step_size"]),
            price_precision=int(json.loads(row.contract_specs)["price_precision"]),
            contract_size=str(json.loads(row.contract_specs)["contract_size"]),
        )
        for row in rows
    ]


def _current_marks(
    books: Bookkeeper, engine: EngineState, account: AccountId
) -> dict[InstrumentId, Price]:
    """Latest mid for every instrument the account holds.

    Marks come from the engine's last seen quote rather than from a stored price, so a
    valuation is never staler than the feed. Instruments with no quote yet are simply
    absent, which the callers above surface as null rather than as zero.
    """
    marks: dict[InstrumentId, Price] = {}
    for position in books.portfolio.positions(account):
        quote = engine.last_quote(position.instrument_id)
        if quote is not None:
            marks[position.instrument_id] = Price((quote.bid.raw + quote.ask.raw) // 2)
    return marks
