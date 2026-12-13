"""Buying power, 1:300 demo margin requirements, the margin machine, and the pre-trade gate.

Every function under test is pure, so a scenario is a snapshot rather than a session.
That is the whole reason the risk package takes an ``AccountSnapshot``: a margin call at
$68 a share is three lines here instead of forty events through an engine.
"""

from __future__ import annotations

import pytest

from tengine.core.events import (
    AccountId,
    InstrumentId,
    OrderId,
    OrderSubmitted,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.risk.buying_power import (
    BuyingPowerKind,
    buying_power,
    cash_buying_power,
    day_trade_buying_power,
    overnight_buying_power,
)
from tengine.risk.daytrades import DayTradeCounter
from tengine.risk.margin import initial_requirement, maintenance_excess, maintenance_requirement
from tengine.risk.monitor import assess, liquidation_shortfall
from tengine.risk.policy import DayTradingRegime, MarginState, RiskPolicy
from tengine.risk.pretrade import evaluate, liquidation_orders
from tengine.risk.snapshot import AccountSnapshot, PositionExposure

ACCOUNT = AccountId("acct-1")
AAPL = InstrumentId("AAPL")
MSFT = InstrumentId("MSFT")
POLICY = RiskPolicy()
DAY_NS = 86_400 * 1_000_000_000


def holding(quantity: int, value: str, *, instrument: InstrumentId = AAPL) -> PositionExposure:
    return PositionExposure(
        instrument_id=instrument,
        quantity=Money.from_int(quantity),
        market_value=Money.parse(value),
        is_long=quantity > 0,
        marked=True,
    )


def account(
    cash: str,
    *,
    longs: str = "0",
    shorts: str = "0",
    margin: bool = True,
    positions: tuple[PositionExposure, ...] = (),
    day_trades: int = 0,
    unmarked: tuple[InstrumentId, ...] = (),
) -> AccountSnapshot:
    return AccountSnapshot(
        account_id=ACCOUNT,
        cash=Money.parse(cash),
        long_market_value=Money.parse(longs),
        short_market_value=Money.parse(shorts),
        is_margin_account=margin,
        day_trades_used=day_trades,
        unmarked=unmarked,
        positions=positions,
    )


def order(
    side: Side,
    quantity: int,
    *,
    instrument: InstrumentId = AAPL,
    position_id: PositionId | None = None,
) -> OrderSubmitted:
    return OrderSubmitted(
        ts_ns=1,
        account_id=ACCOUNT,
        order_id=OrderId("o1"),
        instrument_id=instrument,
        side=side,
        order_type=OrderType.MARKET,
        quantity=Quantity.from_int(quantity),
        time_in_force=TimeInForce.DAY,
        position_id=position_id,
    )


class TestSnapshotArithmetic:
    def test_equity_is_cash_plus_longs_less_shorts(self) -> None:
        held = account("5000", longs="20000", shorts="3000")
        assert held.equity == Money.parse("22000")

    def test_gross_exposure_does_not_net(self) -> None:
        """A book long 50k and short 50k has zero net exposure and a very real margin
        requirement. Netting would report it as flat."""
        hedged = account("0", longs="50000", shorts="50000")
        assert hedged.net_exposure.is_zero
        assert hedged.gross_exposure == Money.parse("100000")

    def test_stale_marks_are_reported(self) -> None:
        assert account("100", unmarked=(AAPL,)).has_stale_marks


class TestBuyingPower:
    def test_a_flat_margin_account_gets_three_hundred_to_one_capacity(self) -> None:
        """At 1:300, $10,000 of equity supports $3,000,000 of additional notional."""
        assert overnight_buying_power(account("10000"), POLICY) == Money.parse("3000000")

    def test_existing_exposure_consumes_one_three_hundredth_of_its_notional(self) -> None:
        """Existing $20,000 exposure reserves $66.6666667 at 1:300 leverage."""
        invested = account("-10000", longs="20000", positions=(holding(200, "20000"),))
        assert invested.equity == Money.parse("10000")
        assert overnight_buying_power(invested, POLICY) == Money.parse("2979999.9999999")

    def test_existing_ten_thousand_exposure_reduces_capacity_by_its_margin(self) -> None:
        held = account("0", longs="10000", positions=(holding(100, "10000"),))
        assert overnight_buying_power(held, POLICY) == Money.parse("2989999.9999998")

    def test_a_cash_account_has_no_leverage(self) -> None:
        assert cash_buying_power(account("10000", margin=False)) == Money.parse("10000")

    def test_a_cash_account_asked_for_overnight_gets_its_cash(self) -> None:
        """Not an error and not 2x: a cash account simply has one answer."""
        assert overnight_buying_power(account("10000", margin=False), POLICY) == Money.parse(
            "10000"
        )

    def test_buying_power_is_never_negative(self) -> None:
        """A negative allowance is not a number any caller can use, and would make the
        comparison at every call site subtly wrong."""
        underwater = account("-30000", longs="10000", positions=(holding(100, "10000"),))
        assert overnight_buying_power(underwater, POLICY).is_zero
        assert cash_buying_power(underwater).is_zero

    def test_day_trade_leverage_is_four_times_maintenance_excess(self) -> None:
        flat = account("10000")
        assert day_trade_buying_power(flat, POLICY) == Money.parse("40000")

    def test_dispatch_matches_the_direct_functions(self) -> None:
        held = account("10000")
        assert buying_power(held, POLICY, BuyingPowerKind.CASH) == cash_buying_power(held)
        assert buying_power(held, POLICY, BuyingPowerKind.OVERNIGHT) == overnight_buying_power(
            held, POLICY
        )
        assert buying_power(held, POLICY, BuyingPowerKind.DAY_TRADE) == day_trade_buying_power(
            held, POLICY
        )


class TestDayTradingRegimes:
    """FINRA Notice 26-10 replaced the PDT rule; the default follows it.

    The engine's intraday regime is an approximation (see ``docs/data-caveats.md``), and
    LEGACY_PDT stays selectable for comparison.
    """

    def test_the_default_follows_finra_notice_26_10(self) -> None:
        assert RiskPolicy().regime is DayTradingRegime.INTRADAY_MARGIN
        assert not RiskPolicy().enforces_pdt_minimum

    def test_the_legacy_rule_is_still_selectable(self) -> None:
        legacy = RiskPolicy(regime=DayTradingRegime.LEGACY_PDT)
        assert legacy.enforces_pdt_minimum

    def test_the_regime_does_not_change_overnight_buying_power(self) -> None:
        """Order acceptance uses overnight buying power, so the regime cannot block an order."""
        small = account("10000", day_trades=10)
        legacy = RiskPolicy(regime=DayTradingRegime.LEGACY_PDT)
        intraday = RiskPolicy(regime=DayTradingRegime.INTRADAY_MARGIN)
        assert overnight_buying_power(small, legacy) == overnight_buying_power(small, intraday)

    def test_a_small_pattern_day_trader_loses_day_trade_leverage(self) -> None:
        """This is the LEGACY_PDT behaviour, so the policy is stated rather than defaulted."""
        small = account("10000", day_trades=10)
        legacy = RiskPolicy(regime=DayTradingRegime.LEGACY_PDT)
        assert day_trade_buying_power(small, legacy) == overnight_buying_power(small, legacy)

    def test_a_large_pattern_day_trader_keeps_it(self) -> None:
        large = account("30000", day_trades=10)
        assert day_trade_buying_power(large, POLICY) == Money.parse("120000")

    def test_under_the_intraday_regime_there_is_no_flat_minimum(self) -> None:
        policy = RiskPolicy(regime=DayTradingRegime.INTRADAY_MARGIN)
        small = account("10000", day_trades=10)
        assert day_trade_buying_power(small, policy) == Money.parse("40000")

    def test_an_occasional_day_trader_is_not_a_pattern_day_trader(self) -> None:
        occasional = account("10000", day_trades=2)
        assert day_trade_buying_power(occasional, POLICY) == Money.parse("40000")


class TestMarginRequirements:
    def test_longs_require_the_configured_seventeen_basis_points(self) -> None:
        held = account("-10000", longs="20000")
        assert maintenance_requirement(held, POLICY).total == Money.parse("34")

    def test_shorts_require_the_configured_twenty_basis_points(self) -> None:
        """Short maintenance remains higher than long maintenance."""
        held = account("30000", shorts="20000")
        assert maintenance_requirement(held, POLICY).total == Money.parse("40")

    def test_a_cash_account_has_no_maintenance_requirement(self) -> None:
        """It borrowed nothing, so there is nothing to call."""
        held = account("0", longs="20000", margin=False)
        assert maintenance_requirement(held, POLICY).is_zero

    def test_initial_margin_is_exactly_one_over_three_hundred(self) -> None:
        assert initial_requirement(Money.parse("20000"), POLICY) == Money.parse("66.666666667")

    def test_requirements_round_up(self) -> None:
        """Rounded down, the broker could not actually meet the requirement."""
        odd = account("0", longs="1")
        assert maintenance_requirement(odd, POLICY).total.raw >= 1

    def test_excess_is_equity_less_requirement(self) -> None:
        held = account("-10000", longs="20000")
        assert maintenance_excess(held, POLICY) == Money.parse("9966")

    def test_a_policy_with_maintenance_above_initial_is_refused(self) -> None:
        """Every new long position would be an instant margin call."""
        with pytest.raises(ValueError, match="immediate margin call"):
            RiskPolicy(initial_margin_bps=2_000, maintenance_long_bps=5_000)

    def test_a_policy_with_short_maintenance_above_initial_is_refused(self) -> None:
        """The short-side requirement must obey the same initial-margin ceiling."""
        with pytest.raises(ValueError, match="immediate margin call"):
            RiskPolicy(initial_margin_bps=2_000, maintenance_short_bps=5_000)


class TestTheMarginMachine:
    """A $10k-equity account near the 1:300 maintenance boundary as price falls."""

    @staticmethod
    def at(price: str | int) -> AccountSnapshot:
        from decimal import Decimal

        value = str(Decimal(str(price)) * 200)
        return account("-10000", longs=value, positions=(holding(200, value),))

    @pytest.mark.parametrize(
        ("price", "expected"),
        [
            ("100", MarginState.HEALTHY),
            ("50.11", MarginState.HEALTHY),
            ("50.09", MarginState.AT_RISK),
            ("50.05", MarginState.MARGIN_CALL),
            ("50.00", MarginState.LIQUIDATING),
        ],
    )
    def test_the_state_tracks_the_price(self, price: str, expected: MarginState) -> None:
        assert assess(self.at(price), POLICY).state is expected

    def test_recovery_is_symmetric(self) -> None:
        """An account whose equity comes back is no longer called."""
        assert assess(self.at("50.00"), POLICY).state is MarginState.LIQUIDATING
        assert assess(self.at("100"), POLICY).state is MarginState.HEALTHY

    def test_a_flat_account_is_healthy(self) -> None:
        assert assess(account("10000"), POLICY).state is MarginState.HEALTHY

    def test_a_flat_account_with_negative_cash_is_called(self) -> None:
        """No positions to require margin, but a deficit is still a deficit."""
        assert assess(account("-500"), POLICY).state is MarginState.MARGIN_CALL

    def test_the_assessment_explains_itself(self) -> None:
        described = assess(self.at("50.05"), POLICY).describe()
        assert "MARGIN_CALL" in described
        assert "short by" in described

    def test_the_deficiency_is_the_call_amount(self) -> None:
        called = assess(self.at("50.05"), POLICY)
        assert called.deficiency == Money.parse("7.017")  # 17.017 required, 10 equity

    def test_a_healthy_account_has_no_deficiency(self) -> None:
        assert assess(self.at("100"), POLICY).deficiency.is_zero

    def test_the_ratio_is_reported_but_not_decided_on(self) -> None:
        """Equity over exposure is the number a trader recognises; the decision uses the
        maintenance requirement, which knows about direction."""
        assert assess(self.at("100"), POLICY).margin_ratio_bps == 5_000  # 50%

    def test_a_flat_account_has_no_ratio(self) -> None:
        """No exposure means the ratio is undefined. It must not read as zero."""
        assert assess(account("10000"), POLICY).margin_ratio_bps is None

    def test_an_account_with_exposure_and_no_equity_has_a_zero_ratio(self) -> None:
        """Defined and genuinely zero, which is different from undefined."""
        # Cash of -20000 against 20000 of longs leaves equity at zero with exposure present.
        assert assess(account("-20000", longs="20000"), POLICY).margin_ratio_bps == 0

    def test_only_the_called_states_block_new_risk(self) -> None:
        assert not MarginState.HEALTHY.blocks_risk_increasing_orders
        assert not MarginState.AT_RISK.blocks_risk_increasing_orders
        assert MarginState.MARGIN_CALL.blocks_risk_increasing_orders
        assert MarginState.LIQUIDATING.blocks_risk_increasing_orders

    def test_states_are_ordered_by_severity(self) -> None:
        assert MarginState.LIQUIDATING.is_worse_than(MarginState.MARGIN_CALL)
        assert not MarginState.HEALTHY.is_worse_than(MarginState.AT_RISK)


class TestPreTradeGate:
    def test_an_affordable_order_is_allowed(self) -> None:
        held = account("10000")
        decision = evaluate(
            order(Side.BUY, 100),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("100"),
        )
        assert decision.allowed

    def test_an_unaffordable_order_is_refused_with_the_numbers(self) -> None:
        held = account("10000")
        decision = evaluate(
            order(Side.BUY, 31000),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("100"),
        )
        assert not decision.allowed
        assert decision.required == Money.parse("3100000")
        assert decision.available == Money.parse("3000000")
        assert "insufficient buying power" in decision.reason

    def test_a_called_account_cannot_add_risk(self) -> None:
        held = account("-10000", longs="10010", positions=(holding(200, "10010"),))
        decision = evaluate(
            order(Side.BUY, 10),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("50.05"),
        )
        assert not decision.allowed
        assert "may only reduce risk" in decision.reason

    def test_a_called_account_may_still_close(self) -> None:
        """Refusing this would trap a trader in the position they are escaping."""
        held = account("-10000", longs="10010", positions=(holding(200, "10010"),))
        decision = evaluate(
            order(Side.SELL, 200, position_id=PositionId("legacy")),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("65"),
        )
        assert decision.allowed

    def test_a_called_account_may_partially_close(self) -> None:
        held = account("-10000", longs="10010", positions=(holding(200, "10010"),))
        decision = evaluate(
            order(Side.SELL, 50, position_id=PositionId("legacy")),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("65"),
        )
        assert decision.allowed

    def test_selling_more_than_you_hold_is_not_reducing(self) -> None:
        """It flips to a short, and the far side is new exposure the account may not
        be able to carry."""
        held = account("-10000", longs="10010", positions=(holding(200, "10010"),))
        decision = evaluate(
            order(Side.SELL, 500, position_id=PositionId("legacy")),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("65"),
        )
        assert not decision.allowed

    def test_selling_when_flat_is_not_reducing(self) -> None:
        held = account("10000", margin=False)
        decision = evaluate(
            order(Side.SELL, 10),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("100"),
        )
        assert not decision.allowed
        assert "margin account" in decision.reason

    def test_closing_needs_no_buying_power(self) -> None:
        broke = account("0", longs="10000", positions=(holding(100, "10000"),))
        decision = evaluate(
            order(Side.SELL, 100, position_id=PositionId("legacy")),
            broke,
            POLICY,
            assess(broke, POLICY),
            reference_price=Price.parse("100"),
        )
        assert decision.allowed

    def test_an_unpriceable_market_order_is_allowed_through(self) -> None:
        """With no quote there is no cost to check, and inventing one would be worse
        than letting the engine hold the order until a price exists."""
        held = account("10000")
        decision = evaluate(order(Side.BUY, 100), held, POLICY, assess(held, POLICY))
        assert decision.allowed

    def test_a_position_in_another_instrument_is_not_cover_for_a_short(self) -> None:
        """Holding MSFT does not make selling AAPL a close. A cash account is used here
        because it makes the distinction visible: the sell is refused as *opening a
        short*, which is the classification being tested."""
        held = account(
            "0", longs="10000", margin=False, positions=(holding(100, "10000", instrument=MSFT),)
        )
        decision = evaluate(
            order(Side.SELL, 100, instrument=AAPL),
            held,
            POLICY,
            assess(held, POLICY),
            reference_price=Price.parse("100"),
        )
        assert not decision.allowed
        assert "margin account" in decision.reason

    def test_a_position_in_another_instrument_does_not_let_you_trade_under_a_call(
        self,
    ) -> None:
        """The same classification, from the other side: a called account cannot sell an
        instrument it does not hold, because that opens exposure rather than closing it."""
        held = account(
            "-10000",
            longs="10010",
            positions=(holding(200, "10010"),),
        )
        called = assess(held, POLICY)
        assert called.state.blocks_risk_increasing_orders

        decision = evaluate(
            order(Side.SELL, 100, instrument=MSFT),
            held,
            POLICY,
            called,
            reference_price=Price.parse("100"),
        )
        assert not decision.allowed
        assert "may only reduce risk" in decision.reason


class TestLiquidation:
    def test_nothing_is_liquidated_below_the_threshold(self) -> None:
        held = account("-10000", longs="13000", positions=(holding(200, "13000"),))
        assert liquidation_orders(held, assess(held, POLICY)) == ()

    def test_a_liquidating_account_closes_its_position(self) -> None:
        held = account("-10000", longs="10000", positions=(holding(200, "10000"),))
        closing = liquidation_orders(held, assess(held, POLICY))
        assert closing == ((PositionId("legacy"), AAPL, Side.SELL, Quantity.from_int(200)),)

    def test_a_short_is_closed_by_buying(self) -> None:
        held = AccountSnapshot(
            account_id=ACCOUNT,
            cash=Money.parse("11000"),
            long_market_value=Money.zero(),
            short_market_value=Money.parse("20000"),
            is_margin_account=True,
            positions=(
                PositionExposure(
                    instrument_id=AAPL,
                    quantity=Money.from_int(-200),
                    market_value=Money.parse("20000"),
                    is_long=False,
                    marked=True,
                ),
            ),
        )
        closing = liquidation_orders(held, assess(held, POLICY))
        assert closing and closing[0][2] is Side.BUY

    def test_the_largest_position_is_closed_first(self) -> None:
        """Fewest fills to reach the target, and each fill pays the spread."""
        held = account(
            "-21000",
            longs="21000",
            positions=(holding(100, "6000"), holding(100, "15000", instrument=MSFT)),
        )
        closing = liquidation_orders(held, assess(held, POLICY))
        assert closing[0][1] == MSFT

    def test_the_shortfall_is_reported(self) -> None:
        held = account("-10000", longs="10000", positions=(holding(200, "10000"),))
        assert liquidation_shortfall(assess(held, POLICY), POLICY).is_positive

    def test_a_healthy_account_has_no_shortfall(self) -> None:
        held = account("10000")
        assert liquidation_shortfall(assess(held, POLICY), POLICY).is_zero


class TestDayTradeCounter:
    def test_a_round_trip_counts_once(self) -> None:
        counter = DayTradeCounter()
        counter.apply(_fill(Side.BUY, ts_ns=DAY_NS))
        counter.apply(_fill(Side.SELL, ts_ns=DAY_NS + 3600))
        assert counter.count(ACCOUNT, DAY_NS) == 1

    def test_buying_without_selling_is_not_a_day_trade(self) -> None:
        counter = DayTradeCounter()
        counter.apply(_fill(Side.BUY, ts_ns=DAY_NS))
        assert counter.count(ACCOUNT, DAY_NS) == 0

    def test_three_buys_and_one_sell_is_one_round_trip(self) -> None:
        counter = DayTradeCounter()
        for _ in range(3):
            counter.apply(_fill(Side.BUY, ts_ns=DAY_NS))
        counter.apply(_fill(Side.SELL, ts_ns=DAY_NS))
        assert counter.count(ACCOUNT, DAY_NS) == 1

    def test_positions_held_overnight_are_not_day_trades(self) -> None:
        counter = DayTradeCounter()
        counter.apply(_fill(Side.BUY, ts_ns=DAY_NS))
        counter.apply(_fill(Side.SELL, ts_ns=DAY_NS * 2))
        assert counter.count(ACCOUNT, DAY_NS * 2) == 0

    def test_the_window_is_five_days(self) -> None:
        counter = DayTradeCounter()
        counter.apply(_fill(Side.BUY, ts_ns=DAY_NS))
        counter.apply(_fill(Side.SELL, ts_ns=DAY_NS))
        assert counter.count(ACCOUNT, DAY_NS * 5) == 1, "still inside the window"
        assert counter.count(ACCOUNT, DAY_NS * 6) == 0, "now outside it"

    def test_the_pattern_label_needs_more_than_the_limit(self) -> None:
        counter = DayTradeCounter()
        for index in range(4):
            counter.apply(_fill(Side.BUY, ts_ns=DAY_NS, instrument=InstrumentId(f"S{index}")))
            counter.apply(_fill(Side.SELL, ts_ns=DAY_NS, instrument=InstrumentId(f"S{index}")))
        assert counter.is_pattern_day_trader(ACCOUNT, DAY_NS, limit=3)


def _fill(side: Side, *, ts_ns: int, instrument: InstrumentId = AAPL):
    from tengine.core.events import FillId, OrderFilled

    return OrderFilled(
        ts_ns=ts_ns,
        account_id=ACCOUNT,
        order_id=OrderId("o1"),
        fill_id=FillId("f1"),
        instrument_id=instrument,
        side=side,
        price=Price.parse("100"),
        quantity=Quantity.from_int(10),
        fees=Money.zero(),
        leaves_quantity=Quantity.zero(),
    )
