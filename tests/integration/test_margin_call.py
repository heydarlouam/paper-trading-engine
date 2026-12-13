"""CFD stop-out: working orders are cancelled at the configured maintenance cushion."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

from tengine.core.bus import InProcessBus
from tengine.core.clock import ManualClock
from tengine.core.events import (
    AccountId,
    Event,
    ForcedPositionCloseRequested,
    FundsDeposited,
    HedgeModeActivated,
    InstrumentId,
    MarketQuote,
    OrderAccepted,
    OrderCanceled,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.core.journal import EventJournal
from tengine.engine.fees import ZeroFees
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.risk.policy import MarginState
from tengine.runtime.margin_watch import MarginWatch
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner, SubmissionRefused

ACCOUNT = AccountId("acct-margin")
AAPL = InstrumentId("AAPL")
MSFT = InstrumentId("MSFT")
SECOND_NS = 1_000_000_000


class Scenario:
    def __init__(
        self, runner: EngineRunner, gate: RiskGate, watch: MarginWatch, clock: ManualClock
    ) -> None:
        self.runner = runner
        self.gate = gate
        self.watch = watch
        self.clock = clock
        self._seq = 0

    def _next_ts(self) -> int:
        self._seq += 1
        return self._seq * SECOND_NS

    async def quote(self, price: str, size: int = 5_000) -> list[Event]:
        event = MarketQuote(
            ts_ns=self._next_ts(),
            instrument_id=AAPL,
            bid=Price.parse(price),
            ask=Price.parse(price),
            bid_size=Quantity.from_int(size),
            ask_size=Quantity.from_int(size),
        )
        if self.gate.staleness is not None:
            self.gate.staleness.observe(event)
        return await self.runner.submit(event)

    async def order(self, side: Side, quantity: int) -> list[Event]:
        return await self.runner.submit(
            OrderSubmitted(
                ts_ns=self._next_ts(),
                account_id=ACCOUNT,
                order_id=OrderId(f"o{self._seq}"),
                instrument_id=AAPL,
                side=side,
                order_type=OrderType.MARKET,
                quantity=Quantity.from_int(quantity),
                time_in_force=TimeInForce.DAY,
            )
        )

    async def beat(self) -> list[Event]:
        self.clock.advance_by(90 * SECOND_NS)
        return await self.watch.sweep()

    @property
    def state(self) -> MarginState:
        return self.gate.assess(ACCOUNT, self.clock.now_ns()).state

    @property
    def position(self) -> Quantity:
        return self.gate.books.portfolio.position(ACCOUNT, AAPL).quantity


@pytest_asyncio.fixture
async def scenario(tmp_path: Path) -> AsyncIterator[Scenario]:
    journal = EventJournal(tmp_path / "margin.jsonl")
    engine, books = EngineState(fee_model=ZeroFees()), Bookkeeper()
    gate = RiskGate(engine=engine, books=books)
    gate.register_account(ACCOUNT, is_margin=True)
    runner = EngineRunner(
        engine=engine, books=books, journal=journal, bus=InProcessBus(), risk=gate
    )
    await runner.start()
    clock = ManualClock(start_ns=SECOND_NS)
    watch = MarginWatch(runner, gate, clock=clock)
    built = Scenario(runner, gate, watch, clock)
    await runner.submit(
        FundsDeposited(
            ts_ns=1, account_id=ACCOUNT, amount=Money.from_int(10_000), reference="opening"
        )
    )
    await runner.submit(HedgeModeActivated(ts_ns=2))
    await built.quote("100")
    yield built
    await runner.stop()
    journal.close()


async def open_the_position(scenario: Scenario) -> None:
    await scenario.order(Side.BUY, 200)
    await scenario.quote("100")
    assert scenario.position == Quantity.from_int(200)


async def test_forced_close_cannot_overclose_or_reverse_a_position(scenario: Scenario) -> None:
    await open_the_position(scenario)
    hedge = scenario.gate.books.hedge_positions(ACCOUNT)[0]
    quote = scenario.runner.engine.last_quote(AAPL)
    assert quote is not None
    before_seq = scenario.runner.journal.last_seq

    with pytest.raises(SubmissionRefused, match="exactly offset"):
        await scenario.runner.submit(
            ForcedPositionCloseRequested(
                ts_ns=scenario._next_ts(),
                account_id=ACCOUNT,
                order_id=OrderId("oversized-forced-close"),
                instrument_id=AAPL,
                position_id=hedge.position_id,
                side=Side.SELL,
                quantity=Quantity.from_int(201),
                price=quote.bid,
            )
        )

    assert scenario.runner.journal.last_seq == before_seq
    assert scenario.position == Quantity.from_int(200)


async def test_positive_equity_never_triggers_stop_out(scenario: Scenario) -> None:
    await open_the_position(scenario)
    await scenario.quote("60")
    emitted = await scenario.beat()

    assert not any(isinstance(event, OrderFilled) for event in emitted)
    assert scenario.state is MarginState.HEALTHY
    assert scenario.position == Quantity.from_int(200)
    assert scenario.watch.liquidations == 0


async def test_positive_equity_below_50_percent_maintenance_is_stopped_out(
    scenario: Scenario,
) -> None:
    scenario.gate.staleness = StalenessTracker(threshold_ns=120 * SECOND_NS)
    await open_the_position(scenario)
    await scenario.quote("50.10")

    assessment = scenario.gate.assess(ACCOUNT, scenario.clock.now_ns())
    assert assessment.equity.is_positive
    assert assessment.state is MarginState.LIQUIDATING

    emitted = await scenario.beat()
    assert any(isinstance(event, OrderFilled) for event in emitted)
    assert scenario.position.is_zero
    assert scenario.watch.liquidations == 1


async def test_negative_equity_closes_position_at_fresh_executable_quote(
    scenario: Scenario,
) -> None:
    scenario.gate.staleness = StalenessTracker(threshold_ns=120 * SECOND_NS)
    await open_the_position(scenario)
    await scenario.quote("40")

    emitted = await scenario.beat()

    close = next(event for event in emitted if isinstance(event, OrderFilled))
    assert close.side is Side.SELL
    assert close.price == Price.parse("39.95")
    assert close.position_id is not None
    assert scenario.position.is_zero
    assert scenario.watch.liquidations == 1
    assert scenario.gate.books.ledger.is_balanced


async def test_negative_equity_does_not_trigger_stop_out_from_a_stale_quote(
    scenario: Scenario,
) -> None:
    scenario.gate.staleness = StalenessTracker(threshold_ns=30 * SECOND_NS)
    await open_the_position(scenario)
    await scenario.quote("40")

    emitted = await scenario.beat()

    assert emitted == []
    assert scenario.position == Quantity.from_int(200)
    assert scenario.watch.liquidations == 0


async def test_negative_equity_cancels_pending_orders_without_a_fill_or_fee(
    scenario: Scenario,
) -> None:
    await open_the_position(scenario)
    pending = OrderSubmitted(
        ts_ns=10,
        account_id=ACCOUNT,
        order_id=OrderId("pending-other-symbol"),
        instrument_id=MSFT,
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=Quantity.parse("0.10"),
        time_in_force=TimeInForce.GTC,
        limit_price=Price.parse("1"),
    )
    accepted = await scenario.runner.submit(pending)
    assert any(isinstance(event, OrderAccepted) for event in accepted)
    assert scenario.runner.engine.order(pending.order_id) is not None

    await scenario.quote("40")
    emitted = await scenario.beat()

    assert any(isinstance(event, OrderCanceled) for event in emitted)
    assert scenario.runner.engine.order(pending.order_id) is None
    assert scenario.position.is_zero
    assert scenario.gate.books.fees_paid(ACCOUNT).is_zero


async def test_negative_equity_closes_every_symbol_and_both_hedge_directions(
    scenario: Scenario,
) -> None:
    await open_the_position(scenario)
    short_order = OrderSubmitted(
        ts_ns=scenario._next_ts(),
        account_id=ACCOUNT,
        order_id=OrderId("msft-short"),
        instrument_id=MSFT,
        side=Side.SELL,
        order_type=OrderType.MARKET,
        quantity=Quantity.from_int(100),
        time_in_force=TimeInForce.DAY,
    )
    accepted = await scenario.runner.submit(short_order)
    assert any(isinstance(event, OrderAccepted) for event in accepted)
    await scenario.runner.submit(
        MarketQuote(
            ts_ns=scenario._next_ts(),
            instrument_id=MSFT,
            bid=Price.parse("100"),
            ask=Price.parse("101"),
            bid_size=Quantity.from_int(5000),
            ask_size=Quantity.from_int(5000),
        )
    )
    assert scenario.gate.books.portfolio.position(ACCOUNT, MSFT).quantity == -Quantity.from_int(100)

    await scenario.quote("40")
    await scenario.runner.submit(
        MarketQuote(
            ts_ns=scenario._next_ts(),
            instrument_id=MSFT,
            bid=Price.parse("200"),
            ask=Price.parse("201"),
            bid_size=Quantity.from_int(5000),
            ask_size=Quantity.from_int(5000),
        )
    )
    emitted = await scenario.beat()

    closes = [event for event in emitted if isinstance(event, OrderFilled)]
    assert len(closes) == 2
    by_symbol = {event.instrument_id: event for event in closes}
    assert by_symbol[AAPL].side is Side.SELL
    assert by_symbol[AAPL].price == Price.parse("39.95")
    assert by_symbol[MSFT].side is Side.BUY
    assert by_symbol[MSFT].price == Price.parse("201.211")
    assert scenario.gate.books.portfolio.positions(ACCOUNT) == ()


async def test_orders_are_accepted_without_buying_power_screening(scenario: Scenario) -> None:
    await open_the_position(scenario)
    accepted = await scenario.order(Side.BUY, 500)

    assert any(isinstance(event, OrderAccepted) for event in accepted)
    assert scenario.runner.engine.order(OrderId(f"o{scenario._seq}")) is not None


async def test_market_order_waits_for_the_next_market_quote(scenario: Scenario) -> None:
    before = scenario.position
    accepted = await scenario.order(Side.BUY, 1)

    assert any(isinstance(event, OrderAccepted) for event in accepted)
    assert not any(isinstance(event, OrderFilled) for event in accepted)
    assert scenario.position == before

    filled = await scenario.quote("100")
    assert any(isinstance(event, OrderFilled) for event in filled)
    assert scenario.position == before + Quantity.from_int(1)
