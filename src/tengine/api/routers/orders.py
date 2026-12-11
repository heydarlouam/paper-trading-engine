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

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.api.deps import get_engine, get_runner, get_session, get_tenant
from tengine.api.schemas import (
    AmendOrder,
    FillOut,
    OrderOut,
    PlaceOrder,
    PositionProtectionIn,
    PositionProtectionOut,
)
from tengine.core.clock import LiveClock
from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderAmendRejected,
    OrderAmendRequested,
    OrderCancelRejected,
    OrderCancelRequested,
    OrderId,
    OrderRejected,
    OrderRiskRejected,
    OrderStatus,
    OrderSubmitted,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Price
from tengine.engine.state import EngineState
from tengine.oms.order import Order
from tengine.persistence import models
from tengine.persistence.repositories import InstrumentRepository, OrderRepository
from tengine.runtime.runner import EngineRunner, SubmissionRefused
from tengine.tenancy.context import TenantContext

router = APIRouter(prefix="/orders", tags=["orders"])

_UNPROCESSABLE = 422
"""Well-formed request, semantically refused.

Written as a literal rather than ``status.HTTP_422_*`` because starlette renamed
that constant and deprecated the old spelling; the number is stable and the name
is not.
"""

_clock = LiveClock()

_ORDER_KEY_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://tengine.local/orders/idempotency")
"""Fixed namespace so the same (account, key) always names the same order id.

The id is the idempotency record. A retry with the same key derives the same id, so the
engine can recognise it as a duplicate; no separate table is needed. The price is that
the id reveals nothing about the request, so the request's own fields are compared
against the stored order before a replay is returned (see ``_same_request``).
"""

_DUPLICATE_REASON = "idempotency: this order id was already submitted"
"""Refusal text the writer returns for a duplicate. The handler matches it exactly."""


def _order_id_for(account_id: AccountId, key: str) -> OrderId:
    return OrderId(uuid.uuid5(_ORDER_KEY_NAMESPACE, f"{account_id}\x1f{key}").hex)


def _same_request(order: models.Order, body: PlaceOrder, instrument_id: str) -> bool:
    """Whether a stored order is exactly what this request asked for.

    Compared field by field on the stored, normalised values, so ``0.10`` and ``0.1``
    count as the same quantity and a retry that changed the size does not.
    """
    return (
        order.instrument_id == instrument_id
        and order.side == body.side
        and order.order_type == body.order_type
        and order.time_in_force == body.time_in_force
        and order.quantity == body.parsed_quantity()
        and order.limit_price == body.parsed_limit()
        and order.stop_price == body.parsed_stop()
        and order.position_id == body.position_id
    )


def _replay(order: models.Order, body: PlaceOrder, instrument_id: str) -> OrderOut:
    """Answer a repeated request from the record of the first one, without re-executing."""
    if not _same_request(order, body, instrument_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used for a different order",
        )
    if order.status is OrderStatus.REJECTED:
        raise HTTPException(
            status_code=_UNPROCESSABLE,
            detail="this request was rejected earlier; send it with a new Idempotency-Key",
        )
    return order_out(order)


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
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key", min_length=8, max_length=96
    ),
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
    engine: EngineState = Depends(get_engine),
) -> OrderOut:
    """Place an order.

    With an ``Idempotency-Key`` header, a repeated request returns the order from the first
    one and never reaches the engine again: no second order, fill, fee, or balance change.
    Without the header the request is not deduplicated. A refused request (422) records
    nothing, so the same key may be used again after the cause is fixed.
    """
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

    orders = OrderRepository(session, tenant)
    if idempotency_key is None:
        order_id = OrderId(uuid.uuid4().hex)
    else:
        order_id = _order_id_for(account_id, idempotency_key)
        recorded = await orders.by_id(str(order_id))
        if recorded is not None:
            return _replay(recorded, body, instrument.id)

    submission = OrderSubmitted(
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
    try:
        if idempotency_key is None:
            produced = await runner.submit(submission)
        else:
            # The duplicate check runs inside the single writer, so two identical requests
            # racing each other cannot both be accepted: the second is refused there.
            produced = await runner.submit_checked(
                submission,
                lambda: _DUPLICATE_REASON if engine.knows_order(order_id) else None,
            )
    except SubmissionRefused as refusal:
        if refusal.reason != _DUPLICATE_REASON:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=refusal.reason
            ) from refusal
        recorded = await orders.by_id(str(order_id))
        if recorded is None:
            # Accepted by the engine but not yet visible to this session. The client
            # should retry the same key; the order exists and will be replayed.
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ORDER_PROJECTION_PENDING: this accepted order is still being recorded; retry with the same Idempotency-Key",
                headers={"Retry-After": "1"},
            ) from refusal
        return _replay(recorded, body, instrument.id)

    for event in produced:
        # Two refusals, both 422 and both carrying the reason. The engine rejects an
        # order whose *shape* is wrong; the risk gate rejects one the account cannot
        # afford. They arrive as different events because only one of them ever reaches
        # the engine -- see runtime.risk_gate -- but the caller does not care which.
        if isinstance(event, OrderRejected | OrderRiskRejected):
            raise HTTPException(status_code=_UNPROCESSABLE, detail=event.reason)

    stored = await orders.by_id(str(order_id))
    if stored is None:  # pragma: no cover - the projection is written before we return
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="order was not recorded"
        )
    return order_out(stored)


@router.put(
    "/positions/{position_id}/protection",
    response_model=PositionProtectionOut,
)
async def set_position_protection(
    position_id: str,
    body: PositionProtectionIn,
    tenant: TenantContext = Depends(get_tenant),
    session: AsyncSession = Depends(get_session),
    runner: EngineRunner = Depends(get_runner),
) -> PositionProtectionOut:
    """Set or clear the automatic SL/TP pair for one exact hedge position."""
    target_id = PositionId(position_id)
    position = runner.books.position_by_id(target_id)
    if position is None or position.is_flat or not tenant.owns(position.account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="unknown open position")

    instrument_id = InstrumentId(position.instrument_id)
    quote = runner.engine.last_quote(instrument_id)
    reference = (quote.bid if position.is_long else quote.ask) if quote is not None else None
    if reference is None and (body.stop_loss is not None or body.take_profit is not None):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="a current market price is required to set position protection",
        )

    stop_loss = body.parsed_stop_loss()
    take_profit = body.parsed_take_profit()
    if reference is not None:
        if position.is_long:
            if stop_loss is not None and stop_loss >= reference:
                raise HTTPException(
                    status_code=_UNPROCESSABLE, detail="long stop-loss must be below current Bid"
                )
            if take_profit is not None and take_profit <= reference:
                raise HTTPException(
                    status_code=_UNPROCESSABLE, detail="long take-profit must be above current Bid"
                )
        else:
            if stop_loss is not None and stop_loss <= reference:
                raise HTTPException(
                    status_code=_UNPROCESSABLE, detail="short stop-loss must be above current Ask"
                )
            if take_profit is not None and take_profit >= reference:
                raise HTTPException(
                    status_code=_UNPROCESSABLE, detail="short take-profit must be below current Ask"
                )

    active_group_orders = [
        order
        for order in runner.engine.working_orders()
        if order.position_id == target_id and order.protection_group_id is not None
    ]
    group_ids = {order.protection_group_id for order in active_group_orders}
    if len(group_ids) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="position has conflicting active protection groups",
        )
    if any(
        order.order_type not in {OrderType.STOP, OrderType.LIMIT} for order in active_group_orders
    ) or len({order.order_type for order in active_group_orders}) != len(active_group_orders):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="position protection group must contain at most one SL and one TP leg",
        )
    if body.stop_loss is not None and any(
        order.order_type is OrderType.STOP and order.triggered for order in active_group_orders
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="stop-loss has already triggered and is executing; cancel it before re-arming",
        )
    group_id = next(iter(group_ids), uuid.uuid4().hex)
    active_by_type = {order.order_type: order for order in active_group_orders}
    close_side = Side.SELL if position.is_long else Side.BUY
    quantity = abs(position.quantity)

    async def cancel_leg(order_type: OrderType) -> None:
        current = active_by_type.get(order_type)
        if current is None:
            return
        produced = await runner.submit(
            OrderCancelRequested(
                ts_ns=_clock.now_ns(),
                account_id=position.account_id,
                order_id=current.order_id,
            )
        )
        rejection = next(
            (event for event in produced if isinstance(event, OrderCancelRejected)), None
        )
        if rejection is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=rejection.reason)

    async def upsert_leg(
        order_type: OrderType, level: Price | None, current: Order | None
    ) -> str | None:
        if level is None:
            await cancel_leg(order_type)
            return None
        parsed_level = level
        if current is not None:
            produced = await runner.submit(
                OrderAmendRequested(
                    ts_ns=_clock.now_ns(),
                    account_id=position.account_id,
                    order_id=current.order_id,
                    expected_quantity=current.quantity,
                    expected_filled_quantity=current.filled_quantity,
                    expected_limit_price=current.limit_price,
                    expected_stop_price=current.stop_price,
                    expected_time_in_force=current.time_in_force,
                    quantity=current.filled_quantity + quantity,
                    limit_price=parsed_level if order_type is OrderType.LIMIT else None,
                    stop_price=parsed_level if order_type is OrderType.STOP else None,
                    time_in_force=TimeInForce.GTC,
                )
            )
            rejection = next(
                (event for event in produced if isinstance(event, OrderAmendRejected)), None
            )
            if rejection is not None:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=rejection.reason)
            return str(current.order_id)

        order_id = OrderId(uuid.uuid4().hex)
        produced = await runner.submit(
            OrderSubmitted(
                ts_ns=_clock.now_ns(),
                account_id=position.account_id,
                order_id=order_id,
                instrument_id=instrument_id,
                side=close_side,
                order_type=order_type,
                quantity=quantity,
                time_in_force=TimeInForce.GTC,
                limit_price=parsed_level if order_type is OrderType.LIMIT else None,
                stop_price=parsed_level if order_type is OrderType.STOP else None,
                position_id=target_id,
                protection_group_id=group_id,
            )
        )
        submit_rejection = next(
            (event for event in produced if isinstance(event, OrderRejected | OrderRiskRejected)),
            None,
        )
        if submit_rejection is not None:
            raise HTTPException(status_code=_UNPROCESSABLE, detail=submit_rejection.reason)
        return str(order_id)

    try:
        stop_id = await upsert_leg(OrderType.STOP, stop_loss, active_by_type.get(OrderType.STOP))
        take_profit_id = await upsert_leg(
            OrderType.LIMIT, take_profit, active_by_type.get(OrderType.LIMIT)
        )
    except HTTPException:
        # A pair is one protection instruction. Never leave only the first leg active
        # when the second leg could not be installed or amended.
        for order in tuple(runner.engine.working_orders()):
            if order.position_id == target_id and order.protection_group_id == group_id:
                await runner.submit(
                    OrderCancelRequested(
                        ts_ns=_clock.now_ns(),
                        account_id=position.account_id,
                        order_id=order.order_id,
                    )
                )
        raise
    return PositionProtectionOut(
        position_id=position_id,
        quantity=str(quantity),
        stop_loss_order_id=stop_id,
        take_profit_order_id=take_profit_id,
    )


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
