"""Runtime risk-gate reservation tests."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tengine.core.events import (
    HedgeModeActivated,
    InstrumentId,
    OrderExpirySweep,
    OrderId,
    OrderRiskRejected,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
)
from tengine.core.fixed import Money
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.risk.pretrade import RiskDecision
from tengine.runtime.risk_gate import RiskGate
from tests.support import AAPL, ALICE, deposit, quote, submit, trade


def test_pending_market_order_uses_last_trade_when_no_quote_exists() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(trade(1, "100", instrument=AAPL))
    engine.apply(submit(2, "market-after-print", OrderType.MARKET, quantity=10))

    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    snapshot = gate.snapshot(ALICE, now_ns=2)

    # Ten lots at the last traded price of 100 have 1,000 notional and 1:300
    # initial margin. A print is weaker than a quote, but it is still a real price.
    assert snapshot.pending_margin == Money.parse("3.333333334")


def test_unpriced_pending_market_order_has_no_invented_reservation() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "unpriced-market", OrderType.MARKET, quantity=10))

    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    snapshot = gate.snapshot(ALICE, now_ns=1)

    assert snapshot.pending_margin.is_zero


def test_expired_day_order_releases_its_pending_margin_reservation() -> None:
    day_ns = 86_400_000_000_000
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "day-limit", OrderType.LIMIT, quantity=10, limit="100"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    before = gate.snapshot(ALICE, now_ns=1)
    assert before.pending_margin.is_positive

    engine.apply(OrderExpirySweep(ts_ns=day_ns))

    after = gate.snapshot(ALICE, now_ns=day_ns)
    assert after.pending_margin.is_zero


def test_pending_stop_is_revalidated_against_buying_power_at_quote_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "trigger-risk", OrderType.STOP, side=Side.BUY, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    def refuse(*args: object, **kwargs: object) -> RiskDecision:
        return RiskDecision.refuse("insufficient buying power at trigger")

    monkeypatch.setattr("tengine.runtime.risk_gate.evaluate", refuse)
    rejected = gate.screen_pending_triggers(quote(2, "100", "101"))

    assert len(rejected) == 1
    assert isinstance(rejected[0], OrderTriggerRejectRequested)
    assert str(rejected[0].order_id) == "trigger-risk"
    assert "at trigger" in rejected[0].reason


def test_trigger_rejection_releases_pending_margin_reservation() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "reject-reserve", OrderType.STOP, side=Side.BUY, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    before = gate.snapshot(ALICE, now_ns=1)
    assert before.pending_margin.is_positive
    engine.apply(
        OrderTriggerRejectRequested(
            ts_ns=2,
            account_id=ALICE,
            order_id=OrderId("reject-reserve"),
            reason="insufficient buying power at trigger",
        )
    )
    after = gate.snapshot(ALICE, now_ns=2)
    assert after.pending_margin.is_zero


def test_stop_order_is_not_revalidated_or_triggered_by_a_trade_print() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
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


def test_sl_tp_protection_pair_reserves_position_quantity_once() -> None:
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
    refusal = gate.screen(unrelated_close)
    assert isinstance(refusal, OrderRiskRejected)



def test_stale_quote_is_not_used_to_value_positions_or_add_risk() -> None:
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

    rejected = gate.screen(
        submit(21, "stale-new-risk", OrderType.MARKET, side=Side.BUY, quantity=1)
    )
    assert isinstance(rejected, OrderRiskRejected)
    assert "stale" in rejected.reason
