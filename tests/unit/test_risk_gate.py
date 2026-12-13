"""CFD order gate: no affordability checks, only position-bound close safety."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tengine.core.events import (
    HedgeModeActivated,
    InstrumentId,
    OrderRiskRejected,
    OrderType,
    PositionId,
    Side,
)
from tengine.core.fixed import Money
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.runtime.risk_gate import RiskGate
from tests.support import AAPL, ALICE, deposit, quote, submit, trade


def test_pending_orders_do_not_reserve_margin_or_cash() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "pending-limit", OrderType.LIMIT, quantity=10, limit="100"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    snapshot = gate.snapshot(ALICE, now_ns=1)

    assert snapshot.pending_margin.is_zero
    assert snapshot.pending_cash.is_zero


def test_opening_stop_order_is_not_revalidated_for_buying_power_at_trigger() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    engine.apply(submit(1, "trigger-risk", OrderType.STOP, side=Side.BUY, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    assert gate.screen_pending_triggers(quote(2, "100", "101")) == []


def test_stop_order_is_not_revalidated_by_a_trade_print() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    engine.apply(submit(1, "print-cannot-trigger", OrderType.STOP, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    assert gate.screen_pending_triggers(trade(2, "102", 100)) == []


def test_reduce_only_order_cannot_reverse_or_target_another_instrument() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(HedgeModeActivated(ts_ns=0))
    books.apply(deposit("100000"))
    engine.apply(submit(1, "bound-open", OrderType.MARKET, side=Side.BUY, quantity=10))
    books.apply_all(engine.apply(quote(2, "99", "100")))

    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)
    position_id = PositionId("bound-open")

    wrong_side = replace(
        submit(3, "wrong-side-close", OrderType.STOP, side=Side.BUY, quantity=1, stop="101"),
        position_id=position_id,
    )
    wrong_instrument = replace(
        submit(
            4,
            "wrong-instrument-close",
            OrderType.STOP,
            side=Side.SELL,
            quantity=1,
            stop="90",
        ),
        instrument_id=InstrumentId("MSFT"),
        position_id=position_id,
    )

    side_refusal = gate.screen(wrong_side)
    instrument_refusal = gate.screen(wrong_instrument)
    assert isinstance(side_refusal, OrderRiskRejected)
    assert "unreserved quantity" in side_refusal.reason
    assert isinstance(instrument_refusal, OrderRiskRejected)
    assert "unreserved quantity" in instrument_refusal.reason


def test_sl_tp_pair_reserves_position_quantity_once() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(HedgeModeActivated(ts_ns=0))
    books.apply(deposit("100000"))
    engine.apply(submit(1, "open-leg", OrderType.MARKET, side=Side.BUY, quantity=10))
    fills = engine.apply(quote(2, "99", "100"))
    books.apply_all(fills)

    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)
    position_id = PositionId("open-leg")
    stop_loss = replace(
        submit(3, "sl-leg", OrderType.STOP, side=Side.SELL, quantity=10, stop="90"),
        position_id=position_id,
        protection_group_id="group-1",
    )
    take_profit = replace(
        submit(4, "tp-leg", OrderType.LIMIT, side=Side.SELL, quantity=10, limit="110"),
        position_id=position_id,
        protection_group_id="group-1",
    )

    assert gate.screen(stop_loss) is None
    engine.apply(stop_loss)
    assert gate.screen(take_profit) is None
    engine.apply(take_profit)

    unrelated_close = replace(
        submit(5, "manual-close", OrderType.STOP, side=Side.SELL, quantity=1, stop="80"),
        position_id=position_id,
    )
    assert isinstance(gate.screen(unrelated_close), OrderRiskRejected)


def test_stale_quote_is_not_used_to_value_positions_but_does_not_block_orders() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    books.apply(HedgeModeActivated(ts_ns=0))

    opening = submit(1, "stale-open", OrderType.MARKET, side=Side.BUY, quantity=10)
    books.apply_all(engine.apply(opening))
    stale_quote = quote(2, "99", "100")
    books.apply_all(engine.apply(stale_quote))

    tracker = StalenessTracker(threshold_ns=10)
    tracker.observe(stale_quote)
    gate = RiskGate(engine=engine, books=books, staleness=tracker)
    gate.register_account(ALICE, is_margin=True)

    snapshot = gate.snapshot(ALICE, now_ns=20)
    assert snapshot.has_stale_marks
    assert snapshot.positions[0].marked is False

    accepted = gate.screen(
        submit(21, "stale-new-order", OrderType.MARKET, side=Side.BUY, quantity=1)
    )
    assert accepted is None
