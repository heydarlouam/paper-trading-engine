"""Accounts, positions, balances, and the ledger.

Balances are served from the ledger's *entries*, not from the ``balances`` cache. The
cache exists and is kept current, but the derivation is cheap at this scale and serving
the authoritative figure means an API response can never disagree with the postings
behind it. When volume makes that expensive, the cache is already there to switch to --
and the property tests already prove the two agree.
"""

from __future__ import annotations

import hashlib
import json
import uuid

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_books, get_engine, get_runner, get_session, get_tenant
from tengine.api.idempotency import KeyedLocks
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
from tengine.persistence import models
from tengine.persistence.repositories import (
    AccountRepository,
    CloseRequestRepository,
    InstrumentRepository,
    LedgerRepository,
    OrderRepository,
    PortfolioRepository,
)
from tengine.portfolio.closing import close_refusal
from tengine.runtime.runner import EngineRunner, SubmissionRefused
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(tags=["portfolio"])

_clock = LiveClock()
_UNPROCESSABLE = 422

_close_locks = KeyedLocks()
"""One lock per (account, key), so a retried close sees the first attempt's outcome."""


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

    # Covers every request field that changes what the close does. A retry with a
    # different volume or symbol is a different intent and must not replay this one.
    fingerprint = _close_fingerprint(account=account, symbol=instrument.id, body=body)

    if idempotency_key is None:
        return await _execute_close(
            session=session,
            tenant=tenant,
            runner=runner,
            books=books,
            engine=engine,
            account=account,
            instrument=instrument,
            body=body,
            fingerprint=fingerprint,
            requests=None,
            idempotency_key=None,
        )

    requests = CloseRequestRepository(session, tenant)
    # One request per key at a time: the second must see the first's outcome instead of
    # racing it to the engine.
    async with _close_locks.hold(f"{account}:{idempotency_key}"):
        recorded = await requests.by_key(account, idempotency_key)
        if recorded is not None:
            return await _replay_close(session, tenant, recorded, fingerprint)
        return await _execute_close(
            session=session,
            tenant=tenant,
            runner=runner,
            books=books,
            engine=engine,
            account=account,
            instrument=instrument,
            body=body,
            fingerprint=fingerprint,
            requests=requests,
            idempotency_key=idempotency_key,
        )


async def _execute_close(
    *,
    session: AsyncSession,
    tenant: TenantContext,
    runner: EngineRunner,
    books: Bookkeeper,
    engine: EngineState,
    account: AccountId,
    instrument: models.Instrument,
    body: ClosePositionIn,
    fingerprint: str,
    requests: CloseRequestRepository | None,
    idempotency_key: str | None,
) -> OrderOut:
    """Decide the size and side, then submit the close through the writer.

    The early check exists to answer an obviously invalid request with a clear message.
    The check that counts runs inside ``runner.submit_checked``: positions and working
    orders are read in the same task that journals the order, with every other
    submission queued behind it, so two concurrent closes cannot both pass it.
    """
    instrument_id = InstrumentId(instrument.id)
    held = books.portfolio.position(account, instrument_id).quantity
    requested = body.parsed_quantity()
    open_quantity = abs(Quantity(held.raw))
    if held.is_zero:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"no open position in {instrument.id}",
        )
    if requested is not None and requested > open_quantity:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"close volume {requested} exceeds the open position of {open_quantity} lots",
        )
    quantity = open_quantity if requested is None else requested
    side = Side.SELL if held.is_positive else Side.BUY

    refusal = close_refusal(
        position=held,
        working=engine.working_orders(),
        account=account,
        instrument_id=instrument_id,
        side=side,
        quantity=quantity,
    )
    if refusal is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
    validate_lot_size(quantity, instrument.contract_specs)

    order_id = OrderId(
        uuid.uuid4().hex
        if idempotency_key is None
        else str(uuid.uuid5(uuid.NAMESPACE_URL, f"tengine:close:{account}:{idempotency_key}"))
    )

    def precondition() -> str | None:
        """Re-decided by the writer, atomically with every other submission."""
        return close_refusal(
            position=books.portfolio.position(account, instrument_id).quantity,
            working=engine.working_orders(),
            account=account,
            instrument_id=instrument_id,
            side=side,
            quantity=quantity,
        )

    try:
        produced = await runner.submit_checked(
            OrderSubmitted(
                ts_ns=_clock.now_ns(),
                account_id=account,
                order_id=order_id,
                instrument_id=instrument_id,
                side=side,
                order_type=OrderType.MARKET,
                quantity=quantity,
                time_in_force=TimeInForce.DAY,
            ),
            precondition,
        )
    except SubmissionRefused as refusal_error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=refusal_error.reason
        ) from refusal_error

    for event in produced:
        if isinstance(event, OrderRejected | OrderRiskRejected):
            raise HTTPException(status_code=_UNPROCESSABLE, detail=event.reason)

    stored = await OrderRepository(session, tenant).by_id(str(order_id))
    if stored is None:  # pragma: no cover - the projection is written before we return
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="order was not recorded"
        )

    if requests is not None and idempotency_key is not None:
        requests.add(
            account_id=account,
            key=idempotency_key,
            instrument_id=instrument.id,
            fingerprint=fingerprint,
            order_id=str(order_id),
            ts_ns=stored.created_at_ns,
        )
        try:
            await session.flush()
        except IntegrityError:
            # Only a second process can reach this, because the key is locked in this
            # one. The close itself already happened, so the caller is given the order
            # rather than a failure that would invite a retry.
            await session.rollback()

    return order_out(stored)


def _close_fingerprint(*, account: AccountId, symbol: str, body: ClosePositionIn) -> str:
    """Deterministic digest of the request fields that change the close.

    Canonical because two requests that differ only in field order or whitespace are the
    same request, and must replay rather than conflict.
    """
    canonical = json.dumps(
        {
            "account_id": str(account),
            "symbol": symbol,
            "quantity": body.quantity,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def _replay_close(
    session: AsyncSession,
    tenant: TenantContext,
    record: models.CloseRequest,
    fingerprint: str,
) -> OrderOut:
    """Return the order a key already produced, or refuse a different request."""
    if record.fingerprint != fingerprint:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used for a different close request",
        )
    order = await OrderRepository(session, tenant).by_id(record.order_id)
    if order is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="the close recorded for this Idempotency-Key is no longer readable",
        )
    return order_out(order)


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
