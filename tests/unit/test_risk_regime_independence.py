"""The risk controls do not depend on the day-trading regime.

The regime is a reporting choice: it changes the displayed day-trade figure and nothing
else. These tests run the same snapshots through every regime and require identical
verdicts from each control, so a future change that lets the regime leak into a control
fails here, not in production.
"""

from __future__ import annotations

import pytest

from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.risk.buying_power import buying_power, overnight_buying_power
from tengine.risk.margin import maintenance_requirement
from tengine.risk.monitor import assess, liquidation_shortfall
from tengine.risk.policy import DayTradingRegime, RiskPolicy
from tengine.risk.pretrade import evaluate
from tengine.risk.snapshot import AccountSnapshot, PositionExposure

ACCOUNT = AccountId("acct-1")
AAPL = InstrumentId("AAPL")
REGIMES = [
    DayTradingRegime.LEGACY_PDT,
    DayTradingRegime.INTRADAY_MARGIN,
    DayTradingRegime.UNRESTRICTED,
]


def policy_for(regime: DayTradingRegime) -> RiskPolicy:
    return RiskPolicy(regime=regime)


def snap(
    cash: str,
    *,
    longs: str = "0",
    shorts: str = "0",
    margin: bool = True,
    day_trades: int = 0,
    pending_margin: str = "0",
    pending_cash: str = "0",
    positions: tuple[PositionExposure, ...] = (),
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=ACCOUNT,
        cash=Money.parse(cash),
        long_market_value=Money.parse(longs),
        short_market_value=Money.parse(shorts),
        is_margin_account=margin,
        day_trades_used=day_trades,
        pending_margin=Money.parse(pending_margin),
        pending_cash=Money.parse(pending_cash),
        unmarked=(),
        positions=positions,
    )


def buy(quantity: int) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=1,
        account_id=ACCOUNT,
        order_id=OrderId("o1"),
        instrument_id=AAPL,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        quantity=Quantity.from_int(quantity),
        time_in_force=TimeInForce.DAY,
    )


SCENARIOS = {
    "healthy": snap("10000"),
    "pattern_day_trader_small": snap("10000", day_trades=10),
    "large_with_exposure": snap("-50000", longs="100000"),
    "at_the_margin_line": snap("-9950", longs="10000"),
    "called": snap("-9999", longs="10010"),
    "zero_equity_with_exposure": snap("-10000", longs="10000"),
    "cash_account": snap("10000", margin=False),
    "pending_margin_consumes_power": snap("10000", pending_margin="2000"),
}


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_maintenance_and_state_are_identical_across_regimes(name: str) -> None:
    held = SCENARIOS[name]
    verdicts = {
        (
            maintenance_requirement(held, policy_for(r)).total,
            assess(held, policy_for(r)).state,
            liquidation_shortfall(assess(held, policy_for(r)), policy_for(r)),
        )
        for r in REGIMES
    }
    assert len(verdicts) == 1, f"a control depends on the regime for {name}"


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_order_acceptance_is_identical_across_regimes(name: str) -> None:
    held = SCENARIOS[name]
    outcomes = set()
    for regime in REGIMES:
        policy = policy_for(regime)
        decision = evaluate(
            buy(10), held, policy, assess(held, policy), reference_price=Price.parse("100")
        )
        outcomes.add((decision.allowed, decision.reason))
    assert len(outcomes) == 1, f"order acceptance depends on the regime for {name}"


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_overnight_buying_power_is_identical_across_regimes(name: str) -> None:
    held = SCENARIOS[name]
    values = {overnight_buying_power(held, policy_for(r)) for r in REGIMES}
    assert len(values) == 1


def test_the_regime_changes_only_the_reported_day_trade_figure() -> None:
    """The one figure that is allowed to differ, and only for a flagged small account."""
    held = SCENARIOS["pattern_day_trader_small"]
    legacy = buying_power(held, policy_for(DayTradingRegime.LEGACY_PDT), kind=_day_trade())
    intraday = buying_power(held, policy_for(DayTradingRegime.INTRADAY_MARGIN), kind=_day_trade())
    assert legacy != intraday


def _day_trade():  # type: ignore[no-untyped-def]
    from tengine.risk.buying_power import BuyingPowerKind

    return BuyingPowerKind.DAY_TRADE


def test_the_margin_call_still_fires_under_every_regime() -> None:
    called = SCENARIOS["called"]
    states = {assess(called, policy_for(r)).state for r in REGIMES}
    assert states == {assess(called, RiskPolicy()).state}
    assert assess(called, RiskPolicy()).is_called


def test_an_over_capacity_order_is_refused_under_every_regime() -> None:
    held = snap("10000")
    for regime in REGIMES:
        policy = policy_for(regime)
        decision = evaluate(
            buy(100_000), held, policy, assess(held, policy), reference_price=Price.parse("100")
        )
        assert not decision.allowed, regime
        assert "insufficient buying power" in decision.reason
