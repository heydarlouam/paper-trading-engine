"""CFD account valuation and maintenance-based margin state thresholds."""

from __future__ import annotations

from tengine.core.events import AccountId, InstrumentId
from tengine.core.fixed import Money, Rounding, div_round
from tengine.risk.margin import initial_requirement
from tengine.risk.monitor import assess
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.risk.snapshot import AccountSnapshot, PositionExposure

ACCOUNT = AccountId("acct-1")
AAPL = InstrumentId("AAPL")
POLICY = RiskPolicy()


def account(
    cash: str,
    *,
    longs: str = "0",
    shorts: str = "0",
    positions: tuple[PositionExposure, ...] = (),
    unmarked: tuple[InstrumentId, ...] = (),
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=ACCOUNT,
        cash=Money.parse(cash),
        long_market_value=Money.parse(longs),
        short_market_value=Money.parse(shorts),
        is_margin_account=True,
        unmarked=unmarked,
        positions=positions,
    )


def holding(quantity: int, value: str, *, instrument: InstrumentId = AAPL) -> PositionExposure:
    return PositionExposure(
        instrument_id=instrument,
        quantity=Money.from_int(quantity),
        market_value=Money.parse(value),
        is_long=quantity > 0,
        marked=True,
    )


def test_equity_is_settlement_cash_plus_long_value_less_short_value() -> None:
    held = account("5000", longs="20000", shorts="3000")
    assert held.equity == Money.parse("22000")


def test_gross_exposure_does_not_net_hedged_positions() -> None:
    held = account("0", longs="50000", shorts="50000")
    assert held.net_exposure.is_zero
    assert held.gross_exposure == Money.parse("100000")


def test_stale_marks_are_reported() -> None:
    assert account("100", unmarked=(AAPL,)).has_stale_marks


def test_leverage_is_fixed_at_three_hundred_to_one() -> None:
    assert POLICY.leverage == 300
    assert initial_requirement(Money.parse("20000"), POLICY) == Money.parse("66.666666667")


def test_equity_below_maintenance_is_a_margin_call_even_when_still_positive() -> None:
    # Equity is positive even though it is below the legacy maintenance calculation.
    held = account("-10000", longs="10010", positions=(holding(200, "10010"),))
    assessment = assess(held, POLICY)
    assert assessment.equity == Money.parse("10")
    assert assessment.state is MarginState.MARGIN_CALL


def test_zero_equity_reaches_the_liquidation_threshold() -> None:
    held = account("-10000", longs="10000", positions=(holding(200, "10000"),))
    assert assess(held, POLICY).state is MarginState.LIQUIDATING


def test_125_percent_of_maintenance_is_healthy() -> None:
    held = account("-9978.75", longs="10000", positions=(holding(200, "10000"),))
    # Maintenance is 17.00; equity is exactly 125% of that requirement.
    assert assess(held, POLICY).state is MarginState.HEALTHY


def test_between_100_and_125_percent_of_maintenance_is_at_risk() -> None:
    held = account("-9979", longs="10000", positions=(holding(200, "10000"),))
    assert assess(held, POLICY).state is MarginState.AT_RISK


def test_between_50_and_100_percent_of_maintenance_is_margin_call() -> None:
    held = account("-9990", longs="10000", positions=(holding(200, "10000"),))
    assert assess(held, POLICY).state is MarginState.MARGIN_CALL


def test_at_exactly_50_percent_of_maintenance_is_liquidating() -> None:
    held = account("-9991.5", longs="10000", positions=(holding(200, "10000"),))
    assert assess(held, POLICY).state is MarginState.LIQUIDATING


def test_negative_equity_triggers_stop_out() -> None:
    underwater = account("-10000", longs="9999", positions=(holding(200, "9999"),))
    assessment = assess(underwater, POLICY)
    assert assessment.equity == Money.parse("-1")
    assert assessment.state is MarginState.LIQUIDATING


def test_flat_negative_balance_also_triggers_stop_out() -> None:
    assert assess(account("-500"), POLICY).state is MarginState.LIQUIDATING


def test_margin_level_is_equity_divided_by_used_margin() -> None:
    held = account("-10000", longs="20000", positions=(holding(200, "20000"),))
    assessment = assess(held, POLICY)
    used_margin = initial_requirement(held.gross_exposure, POLICY)
    expected = div_round(held.equity.raw * 10_000, used_margin.raw, Rounding.DOWN)
    assert assessment.margin_ratio_bps == expected


def test_margin_level_is_undefined_without_used_margin() -> None:
    assert assess(account("10000"), POLICY).margin_ratio_bps is None


def test_negative_equity_has_a_positive_deficiency_for_display() -> None:
    held = account("-10000", longs="9999", positions=(holding(200, "9999"),))
    assessment = assess(held, POLICY)
    assert assessment.deficiency.is_positive
