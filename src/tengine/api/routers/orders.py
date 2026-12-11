"""Placing, listing, and cancelling orders.

``POST /orders`` awaits the engine's answer rather than returning 202. The queue exists
so that there is exactly one writer, not so that callers have to model asynchrony: the
client asked whether the order was accepted, and the engine knows within microseconds.

A rejected order returns **422** rather than 400. The request was well-formed -- the
engine looked at it and declined, which is a semantic failure, not a parsing one.
"""

from __future__ import annotations

import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_runner, get_session, get_tenant
from tengine.api.schemas import AmendOrder, FillOut, OrderOut, PlaceOrder
from tengine.core.clock import LiveClock
from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderAmendRejected,
    OrderAmendRequested,
    OrderCancelRejected,
    OrderCancelRequested,
    OrderId,
    PositionId,
    OrderRejected,
    OrderRiskRejected,
    OrderSubmitted,
)
from tengine.persistence import models
from tengine.persistence.repositories import InstrumentRepository, OrderRepository
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.context import TenantContext

router = APIRouter(prefix="/orders", tags=["orders"])

_UNPROCESSABLE = 422
"""Well-formed request, semantically refused.

Written as a literal rather than ``status.HTTP_422_*`` because starlette renamed
that constant and deprecated the old spelling; the number is stable and the name
is not.
"""

_clock = LiveClock()


def order_out(order: models.Order) -> OrderOut:
    return OrderOut(
        id=order.id,
        account_id=order.account_id,
        symbol=order.instrument_id,
        side=order.side,
        order_type=order.order_type,
        time_in_force=order.time_in_force,
        status=order.status.value,
        quantity=str(order.quantity),
        filled_quantity=str(order.filled_quantity),
        leaves_quantity=str(order.quantity - order.filled_quantity),
        limit_price=None if order.limit_price is None else str(order.limit_price),
        stop_price=None if order.stop_price is None else str(order.stop_price),
        created_at_ns=order.created_at_ns,
        updated_at_ns=order.updated_at_ns,
        position_id=order.position_id,
    )


@router.post("", response_model=OrderOut, status_code=status.HTTP_201_CREATED)
async def place_order(
    body: PlaceOrder,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> OrderOut:
    account_id = AccountId(body.account_id)
    if not tenant.owns(account_id):
        # 404, not 403: confirming that an account exists but is not yours is an
        # information leak, and there is nothing useful the caller can do with it.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown account")

    instrument = await InstrumentRepository(session).by_symbol(body.symbol)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=f"unknown symbol {body.symbol!r}"
        )

    validate_lot_size(body.parsed_quantity(), instrument.contract_specs)

    order_id = OrderId(uuid.uuid4().hex)
    produced = await runner.submit(
        OrderSubmitted(
            ts_ns=_clock.now_ns(),
            account_id=account_id,
            order_id=order_id,
            instrument_id=InstrumentId(instrument.id),
            side=body.side,
            order_type=body.order_type,
            quantity=body.parsed_quantity(),
            time_in_force=body.time_in_force,
            limit_price=body.parsed_limit(),
            stop_price=body.parsed_stop(),
            position_id=None if body.position_id is None else PositionId(body.position_id),
        )
    )

    for event in produced:
        # Two refusals, both 422 and both carrying the reason. The engine rejects an
        # order whose *shape* is wrong; the risk gate rejects one the account cannot
        # afford. They arrive as different events because only one of them ever reaches
        # the engine -- see runtime.risk_gate -- but the caller does not care which.
        if isinstance(event, OrderRejected | OrderRiskRejected):
            raise HTTPException(status_code=_UNPROCESSABLE, detail=event.reason)

    stored = await OrderRepository(session, tenant).by_id(str(order_id))
    if stored is None:  # pragma: no cover - the projection is written before we return
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="order was not recorded"
        )
    return order_out(stored)


@router.get("", response_model=list[OrderOut])
async def list_orders(
    account_id: str | None = None,
    open_only: bool = False,
    limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[OrderOut]:
    orders = await OrderRepository(session, tenant).list(
        account_id=AccountId(account_id) if account_id else None,
        open_only=open_only,
        limit=limit,
    )
    return [order_out(order) for order in orders]


@router.get("/fills", response_model=list[FillOut])
async def list_fills(
    account_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[FillOut]:
    fills = await OrderRepository(session, tenant).fills(
        account_id=AccountId(account_id) if account_id else None, limit=limit
    )
    return [
        FillOut(
            id=fill.id,
            order_id=fill.order_id,
            symbol=fill.instrument_id,
            side=fill.side,
            price=str(fill.price),
            quantity=str(fill.quantity),
            fees=str(fill.fees),
            executed_at_ns=fill.executed_at_ns,
            position_id=fill.position_id,
        )
        for fill in fills
    ]


@router.get("/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: str,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
) -> OrderOut:
    order = await OrderRepository(session, tenant).by_id(order_id)
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown order")
    return order_out(order)


@router.patch("/{order_id}", response_model=OrderOut)
async def amend_order(
    order_id: str,
    body: AmendOrder,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> OrderOut:
    existing = await OrderRepository(session, tenant).by_id(order_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown order")

    instrument = await session.get(models.Instrument, existing.instrument_id)
    if instrument is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="order instrument is unavailable"
        )
    validate_lot_size(body.parsed_quantity(), instrument.contract_specs)

    produced = await runner.submit(
        OrderAmendRequested(
            ts_ns=_clock.now_ns(),
            account_id=AccountId(existing.account_id),
            order_id=OrderId(order_id),
            expected_quantity=existing.quantity,
            expected_filled_quantity=existing.filled_quantity,
            expected_limit_price=existing.limit_price,
            expected_stop_price=existing.stop_price,
            expected_time_in_force=existing.time_in_force,
            quantity=body.parsed_quantity(),
            limit_price=body.parsed_limit(),
            stop_price=body.parsed_stop(),
            time_in_force=body.time_in_force,
        )
    )
    rejection = next((event for event in produced if isinstance(event, OrderAmendRejected)), None)
    if rejection is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=rejection.reason)

    await session.refresh(existing)
    return order_out(existing)


@router.delete("/{order_id}", response_model=OrderOut)
async def cancel_order(
    order_id: str,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> OrderOut:
    existing = await OrderRepository(session, tenant).by_id(order_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown order")

    produced = await runner.submit(
        OrderCancelRequested(
            ts_ns=_clock.now_ns(),
            account_id=AccountId(existing.account_id),
            order_id=OrderId(order_id),
        )
    )

    for event in produced:
        if isinstance(event, OrderCancelRejected):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=event.reason)

    await session.refresh(existing)
    return order_out(existing)


def validate_lot_size(quantity: object, contract_specs: str) -> None:
    """Enforce 0.01..1.00 lots in exact 0.01 increments."""
    from tengine.core.fixed import Quantity

    try:
        specs = json.loads(contract_specs)
        minimum = Quantity.parse(str(specs["min_size"]))
        maximum = Quantity.parse(str(specs["max_size"]))
        step = Quantity.parse(str(specs["step_size"]))
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="instrument lot specification is invalid",
        ) from error

    if not isinstance(quantity, Quantity):
        raise TypeError("quantity must be a fixed-point Quantity")
    if not minimum.is_positive or not step.is_positive or quantity < minimum or quantity > maximum:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"volume must be between {minimum} and {maximum} lots",
        )
    if (quantity.raw - minimum.raw) % step.raw:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail=f"volume must use increments of {step} lots",
        )
