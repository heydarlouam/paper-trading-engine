"""Close-volume reservations distinguish protective alternatives from active closes."""

from __future__ import annotations

from dataclasses import replace

from tengine.core.events import InstrumentId, OrderType, PositionId, Side
from tengine.core.fixed import Quantity
from tengine.portfolio.closing import close_refusal, pending_closing_quantity
from tests.support import ALICE, order


def test_manual_close_in_protection_group_still_reserves_close_volume() -> None:
    position_id = PositionId("position-1")
    group_id = "protection-1"
    manual_close = replace(
        order("manual-close", OrderType.MARKET, side=Side.SELL, quantity=5),
        position_id=position_id,
        protection_group_id=group_id,
    )
    stop_loss = replace(
        order("stop-loss", OrderType.STOP, side=Side.SELL, quantity=10, stop="90"),
        position_id=position_id,
        protection_group_id=group_id,
    )
    take_profit = replace(
        order("take-profit", OrderType.LIMIT, side=Side.SELL, quantity=10, limit="110"),
        position_id=position_id,
        protection_group_id=group_id,
    )
    working = [manual_close, stop_loss, take_profit]

    reserved = pending_closing_quantity(
        working,
        account=ALICE,
        instrument_id=InstrumentId("AAPL"),
        side=Side.SELL,
        position_id=position_id,
    )

    # The manual close counts; its SL/TP alternatives do not add another 20 lots.
    assert reserved == Quantity.parse("5")
    refusal = close_refusal(
        position=Quantity.parse("10"),
        working=working,
        account=ALICE,
        instrument_id=InstrumentId("AAPL"),
        side=Side.SELL,
        quantity=Quantity.parse("6"),
        position_id=position_id,
    )
    assert refusal is not None
    assert "5 lots of this position are already being closed" in refusal
