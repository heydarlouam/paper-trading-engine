"""Regression tests for the demo platform's per-standard-lot commission."""

from __future__ import annotations

import pytest

from tengine.core.events import (
    MarketQuote,
    OrderCancelRequested,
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
from tests.support import AAPL, ALICE, deposit


@pytest.mark.parametrize(
    ("lots", "expected_fee"),
    [
        ("0.01", "0.40"),
        ("0.02", "0.80"),
        ("0.10", "4.00"),
        ("0.33", "13.20"),
        ("0.50", "20.00"),
        ("1.00", "40.00"),
    ],
)
def test_charges_exactly_40_usd_per_standard_lot(lots: str, expected_fee: str) -> None:
    fee = PerLotFees().compute(
        side=Side.BUY,
        price=Price.parse("2500"),
        quantity=Quantity.parse(lots),
    )

    assert fee == Money.parse(expected_fee)


def test_fee_is_independent_of_side_price_and_contract_multiplier() -> None:
    model = PerLotFees()

    buy = model.compute(
        side=Side.BUY,
        price=Price.parse("2500"),
        quantity=Quantity.parse("0.25"),
        multiplier=100,
    )
    sell = model.compute(
        side=Side.SELL,
        price=Price.parse("1.25"),
        quantity=Quantity.parse("0.25"),
        multiplier=1,
    )

    assert buy == Money.parse("10")
    assert sell == Money.parse("10")


@pytest.mark.parametrize("lots", ["0", "-0.01"])
def test_rejects_non_positive_fill_quantity(lots: str) -> None:
    with pytest.raises(ValueError, match="quantity must be positive"):
        PerLotFees().compute(
            side=Side.BUY,
            price=Price.parse("100"),
            quantity=Quantity.parse(lots),
        )


def test_engine_default_charges_commission_on_an_actual_fill() -> None:
    engine = EngineState(fill_model=QuoteDrivenFillModel(slippage=NoSlippage()))
    engine.apply(market_order("default-fee", "0.01"))

    fills = [event for event in engine.apply(quote(2, "1")) if isinstance(event, OrderFilled)]

    assert len(fills) == 1
    assert fills[0].fees == Money.parse("0.40")


def market_order(order_id: str, lots: str) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=1,
        account_id=ALICE,
        order_id=OrderId(order_id),
        instrument_id=AAPL,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        quantity=Quantity.parse(lots),
        time_in_force=TimeInForce.DAY,
        limit_price=None,
        stop_price=None,
    )


def quote(ts_ns: int, ask_size: str) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id=AAPL,
        bid=Price.parse("99"),
        ask=Price.parse("101"),
        bid_size=Quantity.parse("1"),
        ask_size=Quantity.parse(ask_size),
    )


def test_partial_fill_commissions_sum_exactly_to_cumulative_lot_fee() -> None:
    engine = EngineState(
        fill_model=QuoteDrivenFillModel(slippage=NoSlippage()),
        fee_model=PerLotFees(),
    )
    engine.apply(market_order("partial", "0.03"))

    first = [event for event in engine.apply(quote(2, "0.01")) if isinstance(event, OrderFilled)]
    second = [event for event in engine.apply(quote(3, "0.02")) if isinstance(event, OrderFilled)]

    assert len(first) == len(second) == 1
    assert first[0].quantity == Quantity.parse("0.01")
    assert first[0].fees == Money.parse("0.40")
    assert second[0].quantity == Quantity.parse("0.02")
    assert second[0].fees == Money.parse("0.80")
    assert first[0].fees + second[0].fees == Money.parse("1.20")
    assert first[0].fees + second[0].fees == PerLotFees().compute(
        side=Side.BUY,
        price=Price.parse("101"),
        quantity=Quantity.parse("0.03"),
    )


def test_unfilled_pending_order_does_not_incur_commission() -> None:
    engine = EngineState(
        fill_model=QuoteDrivenFillModel(slippage=NoSlippage()),
        fee_model=PerLotFees(),
    )
    pending = OrderSubmitted(
        ts_ns=1,
        account_id=ALICE,
        order_id=OrderId("pending"),
        instrument_id=AAPL,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=Quantity.parse("0.01"),
        time_in_force=TimeInForce.DAY,
        limit_price=Price.parse("50"),
        stop_price=None,
    )

    books = Bookkeeper()
    books.apply(deposit("1000"))
    books.apply_all(engine.apply(pending))
    assert not any(isinstance(event, OrderFilled) for event in engine.apply(quote(2, "1")))

    cancelled = engine.apply(
        OrderCancelRequested(ts_ns=3, account_id=ALICE, order_id=OrderId("pending"))
    )
    books.apply_all(cancelled)
    assert books.fees_paid(ALICE).is_zero
