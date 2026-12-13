"""The CFD account model is independent of legacy day-trading regimes."""

from __future__ import annotations

import pytest

from tengine.core.events import AccountId, InstrumentId
from tengine.core.fixed import Money
from tengine.risk.margin import initial_requirement
from tengine.risk.monitor import assess
from tengine.risk.policy import DayTradingRegime, MarginState, RiskPolicy
from tengine.risk.snapshot import AccountSnapshot, PositionExposure

ACCOUNT = AccountId("acct-1")
AAPL = InstrumentId("AAPL")
REGIMES = list(DayTradingRegime)


def policy_for(regime: DayTradingRegime) -> RiskPolicy:
    return RiskPolicy(regime=regime)


def snap(cash: str, market_value: str = "0") -> AccountSnapshot:
    quantity = Money.parse(market_value)
    positions = (
        (
            PositionExposure(
                instrument_id=AAPL,
                quantity=Money.from_int(1),
                market_value=quantity,
                is_long=True,
                marked=True,
            ),
        )
        if not quantity.is_zero
        else ()
    )
    return AccountSnapshot(
        account_id=ACCOUNT,
        cash=Money.parse(cash),
        long_market_value=quantity,
        short_market_value=Money.zero(),
        is_margin_account=True,
        unmarked=(),
        positions=positions,
    )


@pytest.mark.parametrize("regime", REGIMES)
def test_leverage_is_300_to_1_for_every_legacy_regime(regime: DayTradingRegime) -> None:
    policy = policy_for(regime)
    assert policy.leverage == 300
    assert initial_requirement(Money.parse("300000"), policy) == Money.parse("1000")


@pytest.mark.parametrize("regime", REGIMES)
def test_maintenance_margin_states_are_independent_of_day_trade_regime(
    regime: DayTradingRegime,
) -> None:
    # Equity is $10 against a $17.017 maintenance requirement. The margin state is
    # identical across day-trading regimes: this is a margin call, not a PDT decision.
    assessment = assess(snap("-10000", "10010"), policy_for(regime))
    assert assessment.equity == Money.parse("10")
    assert assessment.state is MarginState.MARGIN_CALL


@pytest.mark.parametrize("regime", REGIMES)
def test_negative_equity_triggers_stop_out_for_every_regime(regime: DayTradingRegime) -> None:
    assessment = assess(snap("-10000", "9999"), policy_for(regime))
    assert assessment.equity == Money.parse("-1")
    assert assessment.state is MarginState.LIQUIDATING
