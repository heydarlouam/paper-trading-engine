"""Event builders shared across the engine test suites.

Keeping these in one place matters more than usual here: a test that quietly builds an
order with a slightly different default (a different TIF, a different account) reads as
if it is testing one thing while actually testing another. Every builder below takes
plain strings for money so a test's intent is legible at a glance -- ``limit="99.50"``
rather than ``Price(99_500_000_000)``.
"""

from __future__ import annotations

from tengine.core.events import (
    AccountId,
    Event,
    FillId,
    FundsDeposited,
    InstrumentId,
    MarketQuote,
    MarketTrade,
    OrderCancelRequested,
    OrderFilled,
    OrderId,
    OrderStatus,
    OrderSubmitted,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
    encode_event,
)
from tengine.core.events import dumps_canonical as _dumps
from tengine.core.fixed import Money, Price, Quantity
from tengine.oms.order import Order

AAPL = InstrumentId("AAPL")
MSFT = InstrumentId("MSFT")
ALICE = AccountId("acct-alice")
BOB = AccountId("acct-bob")


def quote(
    ts_ns: int,
    bid: str,
    ask: str,
    *,
    bid_size: int = 100,
    ask_size: int = 100,
    instrument: InstrumentId = AAPL,
) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id=instrument,
        bid=Price.parse(bid),
        ask=Price.parse(ask),
        bid_size=Quantity.from_int(bid_size),
        ask_size=Quantity.from_int(ask_size),
    )


def trade(
    ts_ns: int,
    price: str,
    size: int = 100,
    *,
    instrument: InstrumentId = AAPL,
) -> MarketTrade:
    return MarketTrade(
        ts_ns=ts_ns,
        instrument_id=instrument,
        price=Price.parse(price),
        size=Quantity.from_int(size),
    )


def submit(
    ts_ns: int,
    order_id: str,
    order_type: OrderType,
    *,
    side: Side = Side.BUY,
    quantity: int = 10,
    limit: str | None = None,
    stop: str | None = None,
    tif: TimeInForce = TimeInForce.DAY,
    account: AccountId = ALICE,
    instrument: InstrumentId = AAPL,
) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=ts_ns,
        account_id=account,
        order_id=OrderId(order_id),
        instrument_id=instrument,
        side=side,
        order_type=order_type,
        quantity=Quantity.from_int(quantity),
        time_in_force=tif,
        limit_price=None if limit is None else Price.parse(limit),
        stop_price=None if stop is None else Price.parse(stop),
    )


def cancel(ts_ns: int, order_id: str, *, account: AccountId = ALICE) -> OrderCancelRequested:
    return OrderCancelRequested(ts_ns=ts_ns, account_id=account, order_id=OrderId(order_id))


def order(
    order_id: str,
    order_type: OrderType,
    *,
    side: Side = Side.BUY,
    quantity: int = 10,
    limit: str | None = None,
    stop: str | None = None,
    tif: TimeInForce = TimeInForce.DAY,
    arrival: int = 1,
    account: AccountId = ALICE,
    instrument: InstrumentId = AAPL,
    status: OrderStatus = OrderStatus.PENDING,
    filled: int = 0,
    triggered: bool | None = None,
) -> Order:
    """Build a working order directly, bypassing the engine.

    Used by the book and fill-model tests, which need to construct book states that
    would take a long event sequence to reach through ``EngineState``.
    """
    is_stop = order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
    return Order(
        account_id=account,
        order_id=OrderId(order_id),
        instrument_id=instrument,
        side=side,
        order_type=order_type,
        quantity=Quantity.from_int(quantity),
        time_in_force=tif,
        arrival=arrival,
        limit_price=None if limit is None else Price.parse(limit),
        stop_price=None if stop is None else Price.parse(stop),
        status=status,
        filled_quantity=Quantity.from_int(filled),
        triggered=(not is_stop) if triggered is None else triggered,
    )


def canonical(events: list[Event]) -> list[str]:
    """Encode events to canonical JSON lines, for exact-match comparison."""
    return [_dumps(encode_event(event)) for event in events]


def fill(
    fill_id: str,
    side: Side,
    quantity: int,
    price: str,
    *,
    fees: str = "0",
    ts_ns: int = 1_000,
    account: AccountId = ALICE,
    instrument: InstrumentId = AAPL,
    order_id: str | None = None,
    position_id: PositionId | None = None,
    leaves: int = 0,
) -> OrderFilled:
    """An execution, built directly rather than driven through the engine.

    The ledger consumes fills, so its tests are clearer stating the execution outright
    than arranging the quotes that would have produced it.
    """
    return OrderFilled(
        ts_ns=ts_ns,
        account_id=account,
        order_id=OrderId(order_id or f"order-{fill_id}"),
        fill_id=FillId(fill_id),
        instrument_id=instrument,
        side=side,
        price=Price.parse(price),
        quantity=Quantity.from_int(quantity),
        fees=Money.parse(fees),
        leaves_quantity=Quantity.from_int(leaves),
        position_id=position_id or PositionId(order_id or f"order-{fill_id}"),
    )


def deposit(
    amount: str,
    *,
    ts_ns: int = 1,
    account: AccountId = ALICE,
    reference: str = "opening",
) -> FundsDeposited:
    return FundsDeposited(
        ts_ns=ts_ns,
        account_id=account,
        amount=Money.parse(amount),
        reference=reference,
    )
