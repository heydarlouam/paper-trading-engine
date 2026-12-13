"""The Phase 4 acceptance criterion.

> Margin call triggers and liquidates in a scripted scenario.

The scenario is a $10,000 margin account that buys 200 units at $100 on two-to-one
leverage, then watches the market fall. The policy is supplied explicitly below. It runs through the whole stack -- the risk
gate, the engine, the ledger, the margin heartbeat -- with a ``ManualClock`` and quotes
driven by hand, so the crash happens exactly when the test says it does.

The arithmetic that makes the thresholds land where they do, for anyone reading this
later. The loan is fixed at ~$10,000, so at price *p*:

    equity      = 200p - 10,000
    requirement = 25% x 200p = 50p

A call is issued when equity < requirement, which is p < $66.67. Liquidation follows at
half the requirement, p < $57.14. The prices below are chosen to step across both.
"""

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
    FundsDeposited,
    InstrumentId,
    MarketQuote,
    OrderFilled,
    OrderId,
    OrderRiskRejected,
    OrderSubmitted,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.core.journal import EventJournal
from tengine.engine.fees import ZeroFees
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.runtime.margin_watch import MarginWatch
from tengine.marketdata.staleness import StalenessTracker
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner

ACCOUNT = AccountId("acct-margin")
AAPL = InstrumentId("AAPL")
SECOND_NS = 1_000_000_000

POLICY = RiskPolicy(
    leverage=2,
    initial_margin_bps=5_000,
    maintenance_long_bps=2_500,
    maintenance_short_bps=3_000,
    day_trade_multiplier=2,
)
"""The 2:1 policy this scenario's arithmetic assumes, stated explicitly.

The deployment default is 1:300 with a 0.17% maintenance rate. Under it the call and
liquidation thresholds for this position sit a cent apart (equity 200p - 10,000 against
0.34p of requirement), so they cannot be stepped across with distinct prices and the
boundary test would prove nothing. Passing the policy in tests the state machine rather
than the deployment constant, which is what ``RiskPolicy`` exists for.
"""


class Scenario:
    """A margin account, a market, and a heartbeat under the test's control."""

    def __init__(
        self, runner: EngineRunner, gate: RiskGate, watch: MarginWatch, clock: ManualClock
    ):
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

    async def order(
        self, side: Side, quantity: int, *, position_id: PositionId | None = None
    ) -> list[Event]:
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
                position_id=position_id,
            )
        )

    async def beat(self) -> list[Event]:
        """One heartbeat. Advanced past the equity sampler's throttle each time."""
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
    gate = RiskGate(engine=engine, books=books, policy=POLICY)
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
    await built.quote("100")
    yield built

    await runner.stop()
    journal.close()


async def open_the_position(scenario: Scenario) -> None:
    """Buy 200 shares at ~$100: $20,000 of stock on $10,000 of equity."""
    await scenario.order(Side.BUY, 200)
    await scenario.quote("100")
    assert scenario.position == Quantity.from_int(200)


class TestTheAcceptanceScenario:
    async def test_the_full_path_from_healthy_to_liquidated(self, scenario: Scenario) -> None:
        """The criterion itself: a call triggers, and the position is closed out."""
        await open_the_position(scenario)
        assert scenario.state is MarginState.HEALTHY

        seen: list[MarginState] = []
        for price in ("80", "72", "65", "55"):
            await scenario.quote(price)
            await scenario.beat()
            seen.append(scenario.state)

        assert MarginState.AT_RISK in seen
        assert MarginState.MARGIN_CALL in seen
        assert seen[-1] is MarginState.LIQUIDATING
        assert scenario.watch.liquidations >= 1, "a closing order was submitted"

        # A liquidating order is an ordinary market order: it fills on the next market
        # event, not at submission. One more tick closes the position.
        filled = await scenario.quote("55")
        assert any(isinstance(event, OrderFilled) for event in filled)
        assert scenario.position.is_zero, "the position was closed out"

    async def test_the_books_still_balance_after_a_forced_liquidation(
        self, scenario: Scenario
    ) -> None:
        """A forced close goes through the same ledger path as any other fill."""
        await open_the_position(scenario)
        for price in ("70", "60", "50"):
            await scenario.quote(price)
            await scenario.beat()
        await scenario.quote("50")

        books = scenario.gate.books
        assert books.ledger.is_balanced
        assets, claims = books.ledger.accounting_equation(ACCOUNT)
        assert assets == claims

    async def test_the_loss_is_realised(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        for price in ("70", "55"):
            await scenario.quote(price)
            await scenario.beat()
        await scenario.quote("55")

        assert scenario.gate.books.realized_pnl(ACCOUNT).is_negative

    async def test_repeated_sweeps_do_not_submit_duplicate_liquidations(
        self, scenario: Scenario
    ) -> None:
        await open_the_position(scenario)
        await scenario.quote("55")
        await scenario.beat()

        working = scenario.gate.engine.working_orders()
        assert len(working) == 1
        assert working[0].order_id.startswith("liq-")
        assert scenario.watch.liquidations == 1

        repeated = await scenario.beat()

        assert not any(isinstance(event, OrderRiskRejected) for event in repeated)
        assert len(scenario.gate.engine.working_orders()) == 1
        assert scenario.watch.liquidations == 1

    async def test_partial_liquidation_reserves_only_the_remaining_position(
        self, scenario: Scenario
    ) -> None:
        await open_the_position(scenario)
        await scenario.quote("55")
        await scenario.beat()

        # The forced market order is 200 shares. Give the next quote only 50 shares
        # of bid liquidity so it remains working with 150 shares left.
        filled = await scenario.quote("55", size=50)
        assert any(isinstance(event, OrderFilled) for event in filled)
        assert scenario.position == Quantity.from_int(150)

        repeated = await scenario.beat()

        assert not any(isinstance(event, OrderRiskRejected) for event in repeated)
        working = scenario.gate.engine.working_orders()
        assert len(working) == 1
        assert working[0].leaves_quantity == Quantity.from_int(150)
        assert scenario.watch.liquidations == 1


class TestTransitions:
    async def test_a_transition_is_published_once(self, scenario: Scenario) -> None:
        """A status that has not changed is not news. Emitting it every beat would
        drown the stream it shares with fills."""
        await open_the_position(scenario)
        await scenario.quote("72")

        first = await scenario.beat()
        assert any(type(event).__name__ == "MarginStatusChanged" for event in first)

        second = await scenario.beat()
        assert not any(type(event).__name__ == "MarginStatusChanged" for event in second)

    async def test_the_transition_carries_the_numbers(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        await scenario.quote("72")
        emitted = await scenario.beat()

        change = next(e for e in emitted if type(e).__name__ == "MarginStatusChanged")
        assert change.previous == "HEALTHY"
        assert change.current == "AT_RISK"
        assert change.equity.is_positive

    async def test_recovery_transitions_back(self, scenario: Scenario) -> None:
        """An account whose equity comes back is no longer called."""
        await open_the_position(scenario)
        await scenario.quote("72")
        await scenario.beat()
        assert scenario.state is MarginState.AT_RISK

        await scenario.quote("100")
        await scenario.beat()
        assert scenario.state is MarginState.HEALTHY

    async def test_a_healthy_account_is_never_liquidated(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        for _ in range(3):
            await scenario.beat()
        assert scenario.watch.liquidations == 0
        assert scenario.position == Quantity.from_int(200)


class TestTheGateInTheRunner:
    async def test_an_unaffordable_order_never_reaches_the_engine(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        produced = await scenario.order(Side.BUY, 500)

        assert len(produced) == 1
        assert isinstance(produced[0], OrderRiskRejected)
        assert "insufficient buying power" in produced[0].reason
        assert scenario.gate.engine.order(OrderId(f"o{scenario._seq}")) is None

    async def test_a_refused_order_is_journalled_without_a_submission(
        self, scenario: Scenario
    ) -> None:
        """The property that keeps replay honest: the engine cannot accept an order it
        was never given, so a replayed journal reproduces the refusal for free."""
        await open_the_position(scenario)
        await scenario.order(Side.BUY, 500)

        kinds = [type(record.event).__name__ for record in scenario.runner.journal.replay()]
        assert "OrderRiskRejected" in kinds
        # The refused submission is absent: every OrderSubmitted in the journal is one
        # the gate let through.
        submissions = kinds.count("OrderSubmitted")
        accepted = kinds.count("OrderAccepted")
        assert submissions == accepted

    async def test_a_called_account_cannot_add_but_can_close(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        await scenario.quote("65")
        await scenario.beat()
        assert scenario.state is MarginState.MARGIN_CALL

        blocked = await scenario.order(Side.BUY, 1)
        assert isinstance(blocked[0], OrderRiskRejected)
        assert "may only reduce risk" in blocked[0].reason

        closing = await scenario.order(
            Side.SELL, 200, position_id=PositionId(f"legacy:{ACCOUNT}:{AAPL}")
        )
        assert not any(isinstance(event, OrderRiskRejected) for event in closing)


class TestReplay:
    async def test_a_scenario_with_a_refusal_replays_identically(
        self, scenario: Scenario, tmp_path: Path
    ) -> None:
        """Recovery must reproduce the live run exactly, refusals included."""
        await open_the_position(scenario)
        await scenario.order(Side.BUY, 500)  # refused
        await scenario.quote("72")
        await scenario.beat()

        live_engine = scenario.gate.engine
        live_books = scenario.gate.books

        rebuilt_engine, rebuilt_books = EngineState(fee_model=ZeroFees()), Bookkeeper()
        for record in scenario.runner.journal.replay():
            rebuilt_engine.apply(record.event)
            rebuilt_books.apply(record.event)

        assert rebuilt_engine.to_snapshot() == live_engine.to_snapshot()
        assert rebuilt_books.ledger.balances(ACCOUNT) == live_books.ledger.balances(ACCOUNT)


class TestEquitySampling:
    async def test_the_sweep_records_the_curve(self, scenario: Scenario) -> None:
        await open_the_position(scenario)
        for price in ("95", "90", "85"):
            await scenario.quote(price)
            await scenario.beat()

        curve = scenario.watch.equity.curve(ACCOUNT)
        assert len(curve) >= 3
        assert all(point.equity.raw != 0 for point in curve)

    async def test_sampling_is_throttled(self, scenario: Scenario) -> None:
        """At the 500 ms heartbeat, an unthrottled sampler would store 172,800 points a
        day for a statistic computed over daily returns."""
        await open_the_position(scenario)
        recorder = scenario.watch.equity

        # The first sample always lands: there is nothing to throttle against yet.
        await scenario.watch.sweep()
        before = len(recorder.curve(ACCOUNT))
        assert before == 1

        # Three more sweeps, all inside one throttle window.
        for _ in range(3):
            scenario.clock.advance_by(SECOND_NS)
            await scenario.watch.sweep()

        assert len(recorder.curve(ACCOUNT)) == before, "no new samples inside the window"

        # Past the window, sampling resumes.
        scenario.clock.advance_by(90 * SECOND_NS)
        await scenario.watch.sweep()
        assert len(recorder.curve(ACCOUNT)) == before + 1


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        ("100", MarginState.HEALTHY),
        ("72", MarginState.AT_RISK),
        ("65", MarginState.MARGIN_CALL),
        ("55", MarginState.LIQUIDATING),
    ],
)
async def test_each_threshold_is_reached_at_the_expected_price(
    scenario: Scenario, price: str, expected: MarginState
) -> None:
    """Pinning the boundaries: equity = 200p - 10,000 against a requirement of 50p."""
    await open_the_position(scenario)
    await scenario.quote(price)
    scenario.clock.advance_by(SECOND_NS)
    assert scenario.state is expected



async def test_stale_market_data_never_triggers_forced_liquidation(scenario: Scenario) -> None:
    scenario.gate.staleness = StalenessTracker(threshold_ns=30 * SECOND_NS)
    await open_the_position(scenario)
    await scenario.quote("55")

    emitted = await scenario.beat()

    assert emitted == []
    assert scenario.watch.liquidations == 0
    assert scenario.position == Quantity.from_int(200)
    assert scenario.watch.equity.curve(ACCOUNT) == ()
