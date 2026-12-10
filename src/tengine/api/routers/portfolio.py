"""Accounts, positions, balances, and the ledger.

Balances are served from the ledger's *entries*, not from the ``balances`` cache. The
cache exists and is kept current, but the derivation is cheap at this scale and serving
the authoritative figure means an API response can never disagree with the postings
behind it. When volume makes that expensive, the cache is already there to switch to --
and the property tests already prove the two agree.
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_books, get_engine, get_session, get_tenant
from tengine.api.schemas import (
    AccountOut,
    BalancesOut,
    InstrumentOut,
    LedgerEntryOut,
    PositionOut,
)
from tengine.core.events import AccountId, InstrumentId
from tengine.core.fixed import Price
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence.repositories import (
    AccountRepository,
    InstrumentRepository,
    LedgerRepository,
    PortfolioRepository,
)
from tengine.tenancy.context import TenantContext
from tengine.tenancy.scoping import mark_unscoped

router = APIRouter(tags=["portfolio"])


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
