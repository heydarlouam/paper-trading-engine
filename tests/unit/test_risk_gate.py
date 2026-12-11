"""Runtime risk-gate reservation tests."""

from __future__ import annotations

from tengine.core.events import OrderExpirySweep, OrderTriggerRejectRequested, OrderType
from tengine.core.fixed import Money
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.risk.pretrade import RiskDecision
from tengine.runtime.risk_gate import RiskGate
from tests.support import AAPL, ALICE, deposit, submit, trade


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
    engine.apply(submit(1, "trigger-risk", OrderType.STOP, side=__import__("tengine.core.events", fromlist=["Side"]).Side.BUY, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    def refuse(*args: object, **kwargs: object) -> RiskDecision:
        return RiskDecision.refuse("insufficient buying power at trigger")

    monkeypatch.setattr("tengine.runtime.risk_gate.evaluate", refuse)
    rejected = gate.screen_pending_triggers(quote(2, "100", "101"))

    assert len(rejected) == 1
    assert isinstance(rejected[0], OrderTriggerRejectRequested)
    assert rejected[0].order_id.value == "trigger-risk"
    assert "at trigger" in rejected[0].reason


def test_stop_order_is_not_revalidated_or_triggered_by_a_trade_print() -> None:
    engine = EngineState()
    books = Bookkeeper({AAPL: 1})
    books.apply(deposit("100000"))
    engine.apply(submit(1, "print-cannot-trigger", OrderType.STOP, stop="101"))
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ALICE, is_margin=True)

    assert gate.screen_pending_triggers(trade(2, "102", 100)) == []
