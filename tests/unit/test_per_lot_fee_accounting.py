"""End-to-end fee posting checks across opening and closing executions."""

from __future__ import annotations

from tests.support import AAPL, ALICE, deposit

from tengine.core.events import (
    MarketQuote,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import PerLotFees
from tengine.engine.fills import QuoteDrivenFillModel
from tengine.engine.slippage import NoSlippage
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper


def market_order(order_id: str, side: Side) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=1,
        account_id=ALICE,
        order_id=OrderId(order_id),
        instrument_id=AAPL,
        side=side,
        order_type=OrderType.MARKET,
        quantity=Quantity.parse("0.01"),
        time_in_force=TimeInForce.DAY,
        limit_price=None,
        stop_price=None,
    )


def market_quote(ts_ns: int) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id=AAPL,
        bid=Price.parse("99"),
        ask=Price.parse("101"),
        bid_size=Quantity.parse("1"),
        ask_size=Quantity.parse("1"),
    )


def test_opening_and_closing_fills_both_post_commission_once() -> None:
    engine = EngineState(
        fill_model=QuoteDrivenFillModel(slippage=NoSlippage()),
        fee_model=PerLotFees(),
    )
    books = Bookkeeper()
    books.apply(deposit("10000"))

    engine.apply(market_order("open-long", Side.BUY))
    opening = [
        event
        for event in engine.apply(market_quote(2))
        if isinstance(event, OrderFilled)
    ]
    assert len(opening) == 1
    assert opening[0].fees == Money.parse("0.40")
    books.apply_all(opening)

    engine.apply(market_order("close-long", Side.SELL))
    closing = [
        event
        for event in engine.apply(market_quote(3))
        if isinstance(event, OrderFilled)
    ]
    assert len(closing) == 1
    assert closing[0].fees == Money.parse("0.40")
    books.apply_all(closing)

    assert books.fees_paid(ALICE) == Money.parse("0.80")
    assert books.cash(ALICE) == Money.parse("9999.18")
    assert books.portfolio.position(ALICE, AAPL).quantity.is_zero


def test_replaying_a_fee_bearing_fill_does_not_double_post_commission() -> None:
    books = Bookkeeper()
    books.apply(deposit("10000"))
    fee_bearing_fill = __import__("tests.support", fromlist=["fill"]).fill(
        "fee-idempotency",
        Side.BUY,
        1,
        "100",
        fees="0.40",
    )

    assert len(books.apply(fee_bearing_fill)) == 1
    assert books.fees_paid(ALICE) == Money.parse("0.40")
    assert books.apply(fee_bearing_fill) == []
    assert books.fees_paid(ALICE) == Money.parse("0.40")
    assert books.portfolio.position(ALICE, AAPL).quantity == Quantity.from_int(1)
