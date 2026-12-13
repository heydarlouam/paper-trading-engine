"""Which position key a fill row must hold, one event shape at a time.

These are unit tests of the rule itself. The integration suite proves the same rule
against rows a rebuild wrote; here the goal is to state every shape exactly, including
the two that no producer in the current runtime emits.
"""

from __future__ import annotations

from tengine.core.events import (
    AccountId,
    FillId,
    InstrumentId,
    OrderFilled,
    OrderId,
    PositionId,
    Side,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.runtime.recovery import expected_fill_position_id


def _fill(position_id: PositionId | None) -> OrderFilled:
    return OrderFilled(
        ts_ns=1,
        account_id=AccountId("acct-1"),
        order_id=OrderId("order-1"),
        fill_id=FillId("fill-1"),
        instrument_id=InstrumentId("BTCUSD"),
        side=Side.BUY,
        price=Price.parse("100"),
        quantity=Quantity.parse("1"),
        fees=Money.zero(),
        leaves_quantity=Quantity.zero(),
        position_id=position_id,
    )


def test_a_post_cutover_fill_uses_the_events_position_id() -> None:
    """The engine always sets one, so this is the normal shape."""
    value, note = expected_fill_position_id(_fill(PositionId("leg-7")), hedge_mode_active=True)

    assert value == "leg-7"
    assert note is None


def test_a_post_cutover_fill_without_a_position_id_uses_the_order_id() -> None:
    """Option settlement emits this shape; the event states no identity."""
    value, note = expected_fill_position_id(_fill(None), hedge_mode_active=True)

    assert value == "order-1"
    assert note is not None
    assert "carries no position_id" in note


def test_a_pre_cutover_fill_keeps_the_legacy_key() -> None:
    """Replay regenerates a position ID, but the stored row is pre-cutover history."""
    value, note = expected_fill_position_id(_fill(PositionId("order-1")), hedge_mode_active=False)

    assert value == "legacy:acct-1:BTCUSD"
    assert note is not None
    assert "predates the hedge-mode cutover" in note


def test_a_pre_cutover_fill_without_a_position_id_keeps_the_legacy_key() -> None:
    """The oldest journals have neither a cutover nor a position on the fill."""
    value, note = expected_fill_position_id(_fill(None), hedge_mode_active=False)

    assert value == "legacy:acct-1:BTCUSD"
    assert note is not None
    assert "predates the hedge-mode cutover" in note
