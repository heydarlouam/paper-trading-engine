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
    TradeResultOut,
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
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Quantity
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
from tengine.portfolio.state import QuoteMark, mark_for_position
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
        balance=books.balance(account),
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
    rows = await PortfolioRepository(session, tenant).hedge_positions(
        AccountId(account_id) if account_id else None
    )
    out: list[PositionOut] = []
    for row in rows:
        account = AccountId(row.account_id)
        position_id = PositionId(row.position_id)
        live = books.position_by_id(position_id)
        if live is None:
            continue
        instrument = InstrumentId(row.instrument_id)
        multiplier = books.multiplier(instrument)
        marks = _current_marks(books, engine, account)
        close_mark = mark_for_position(marks, instrument, is_long=live.is_long)
        out.append(
            PositionOut(
                position_id=row.position_id,
                account_id=row.account_id,
                symbol=row.instrument_id,
                quantity=str(row.quantity),
                cost_basis=str(row.cost_basis),
                average_cost=str(live.average_cost(multiplier)),
                realized_pnl=str(row.realized_pnl),
                unrealized_pnl=(
                    None if close_mark is None else str(live.unrealized_pnl(close_mark, multiplier))
                ),
                mark=None if close_mark is None else str(close_mark),
            )
        )
    return out


@router.get(
    "/accounts/{account_id}/trade-results", response_model=list[TradeResultOut]
)
async def trade_results(
    account_id: str,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[TradeResultOut]:
    """Return lifetime realised PnL and fees for each fully closed Hedge Mode position.

    Gross realised PnL comes from the persisted position projection; fees are summed
    from every append-only fill for that position. The browser never reconstructs PnL.
    """
    account = AccountId(account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    positions = await PortfolioRepository(session, tenant).hedge_positions(
        account, include_closed=True
    )
    fills = await OrderRepository(session, tenant).all_fills(account)
    fees_by_position: dict[str, Money] = {}
    for fill in fills:
        if fill.position_id is None:
            continue
        fees_by_position[fill.position_id] = (
            fees_by_position.get(fill.position_id, Money.zero()) + fill.fees
        )

    return [
        TradeResultOut(
            position_id=row.position_id,
            realized_pnl=str(row.realized_pnl),
            fees=str(fees_by_position.get(row.position_id, Money.zero())),
            net_pnl=str(row.realized_pnl - fees_by_position.get(row.position_id, Money.zero())),
        )
        for row in positions
        if row.quantity.is_zero
    ]


@router.post(
    "/positions/{position_id}/close", response_model=OrderOut, status_code=status.HTTP_201_CREATED
)
async def close_position(
    position_id: str,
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
    account = AccountId(body.account_id)
    if not tenant.owns(account):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")
    target_id = PositionId(position_id)
    target = books.position_by_id(target_id)
    if target is None:
        # Backwards-compatible symbol form is accepted only when it resolves to
        # exactly one open hedge leg. Ambiguous symbols must use position_id.
        instrument_by_symbol = await InstrumentRepository(session).by_symbol(position_id)
        if instrument_by_symbol is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown position")
        matches = [
            item
            for item in books.hedge_positions(account)
            if item.position.instrument_id == InstrumentId(instrument_by_symbol.id)
        ]
        if not matches:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"no open position in {instrument_by_symbol.id}",
            )
        if len(matches) != 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="multiple hedge positions exist; specify position_id",
            )
        target_id = matches[0].position_id
        target = matches[0].position
    if target.account_id != account or target.is_flat:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown open position")
    instrument = await session.get(models.Instrument, str(target.instrument_id))
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="position instrument is unavailable"
        )

    fingerprint = _close_fingerprint(account=account, position_id=target_id, body=body)
    if idempotency_key is None:
        return await _execute_close(
            session=session,
            tenant=tenant,
            runner=runner,
            books=books,
            engine=engine,
            account=account,
            position_id=target_id,
            instrument=instrument,
            body=body,
            fingerprint=fingerprint,
            requests=None,
            idempotency_key=None,
        )

    requests = CloseRequestRepository(session, tenant)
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
            position_id=target_id,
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
    position_id: PositionId,
    instrument: models.Instrument,
    body: ClosePositionIn,
    fingerprint: str,
    requests: CloseRequestRepository | None,
    idempotency_key: str | None,
) -> OrderOut:
    held_position = books.position_by_id(position_id)
    if held_position is None or held_position.account_id != account or held_position.is_flat:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="position is no longer open"
        )
    instrument_id = InstrumentId(instrument.id)
    held = held_position.quantity
    requested = body.parsed_quantity()
    open_quantity = abs(Quantity(held.raw))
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
        position_id=position_id,
        now_ns=_clock.now_ns(),
    )
    if refusal is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=refusal)
    validate_lot_size(quantity, instrument.contract_specs)
    order_id = OrderId(
        uuid.uuid4().hex
        if idempotency_key is None
        else str(
            uuid.uuid5(
                uuid.NAMESPACE_URL, f"tengine:close:{account}:{position_id}:{idempotency_key}"
            )
        )
    )

    def precondition() -> str | None:
        current = books.position_by_id(position_id)
        if current is None or current.account_id != account:
            return "target position no longer exists"
        return close_refusal(
            position=current.quantity,
            working=engine.working_orders(),
            account=account,
            instrument_id=instrument_id,
            side=side,
            quantity=quantity,
            position_id=position_id,
            now_ns=_clock.now_ns(),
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
                position_id=position_id,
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
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="order was not recorded"
        )

    if requests is not None and idempotency_key is not None:
        requests.add(
            account_id=account,
            key=idempotency_key,
            instrument_id=instrument.id,
            position_id=str(position_id),
            fingerprint=fingerprint,
            order_id=str(order_id),
            ts_ns=stored.created_at_ns,
        )
        try:
            await session.flush()
        except IntegrityError:
            await session.rollback()
    return order_out(stored)


def _close_fingerprint(
    *, account: AccountId, position_id: PositionId, body: ClosePositionIn
) -> str:
    canonical = json.dumps(
        {"account_id": str(account), "position_id": str(position_id), "quantity": body.quantity},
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
) -> dict[InstrumentId, QuoteMark]:
    """Executable Bid/Ask marks for every instrument the account holds.

    Instruments with no quote yet are absent, which the callers surface as null rather
    than as zero.
    """
    marks: dict[InstrumentId, QuoteMark] = {}
    for hedge_position in books.hedge_positions(account):
        quote = engine.last_quote(hedge_position.position.instrument_id)
        if quote is not None:
            marks[hedge_position.position.instrument_id] = QuoteMark(
                bid=quote.bid,
                ask=quote.ask,
            )
    return marks
