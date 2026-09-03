"""Position maths: the four things a fill can do, and the sign conventions."""

from __future__ import annotations

import pytest

from tengine.core.events import Side
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.portfolio.positions import Position, apply_fill
from tests.support import AAPL, ALICE


def flat() -> Position:
    return Position.flat(ALICE, AAPL)


def held(quantity: int, average_cost: str, realized: str = "0", multiplier: int = 1) -> Position:
    """Build a position from an average price, which reads better in a test than a
    total. The stored field is the total, so this converts on the way in."""
    size = Quantity.from_int(quantity)
    return Position(
        account_id=ALICE,
        instrument_id=AAPL,
        quantity=size,
        cost_basis=Price.parse(average_cost).notional(abs(size), Rounding.HALF_EVEN, multiplier),
        realized_pnl=Money.parse(realized),
    )


def buy(position: Position, quantity: int, price: str, multiplier: int = 1):
    return apply_fill(
        position,
        side=Side.BUY,
        quantity=Quantity.from_int(quantity),
        price=Price.parse(price),
        multiplier=multiplier,
    )


def sell(position: Position, quantity: int, price: str, multiplier: int = 1):
    return apply_fill(
        position,
        side=Side.SELL,
        quantity=Quantity.from_int(quantity),
        price=Price.parse(price),
        multiplier=multiplier,
    )


class TestOpening:
    def test_a_buy_from_flat_opens_a_long(self) -> None:
        change = buy(flat(), 100, "50")
        assert change.after.quantity == Quantity.from_int(100)
        assert change.after.average_cost() == Price.parse("50")
        assert change.opened_quantity == Quantity.from_int(100)
        assert change.opened_cost == Money.parse("5000")
        assert change.realized_pnl.is_zero

    def test_a_sell_from_flat_opens_a_short(self) -> None:
        """A short is a negative quantity at a *positive* average cost -- the direction
        lives in the quantity, never in the price."""
        change = sell(flat(), 100, "50")
        assert change.after.quantity == Quantity.from_int(-100)
        assert change.after.average_cost() == Price.parse("50")
        assert change.after.is_short

    def test_nothing_closes_when_opening(self) -> None:
        change = buy(flat(), 100, "50")
        assert change.closed_quantity.is_zero
        assert change.closed_cost.is_zero
        assert not change.is_flip


class TestIncreasing:
    def test_average_cost_is_quantity_weighted(self) -> None:
        """100 @ 50 then 100 @ 60 averages to 55, not to the midpoint of the prices."""
        change = buy(held(100, "50"), 100, "60")
        assert change.after.quantity == Quantity.from_int(200)
        assert change.after.average_cost() == Price.parse("55")

    def test_weighting_respects_unequal_sizes(self) -> None:
        """300 @ 50 then 100 @ 70 is 55, not 60."""
        change = buy(held(300, "50"), 100, "70")
        assert change.after.average_cost() == Price.parse("55")

    def test_adding_to_a_short_averages_too(self) -> None:
        change = sell(held(-100, "50"), 100, "60")
        assert change.after.quantity == Quantity.from_int(-200)
        assert change.after.average_cost() == Price.parse("55")

    def test_increasing_realizes_nothing(self) -> None:
        assert buy(held(100, "50"), 100, "60").realized_pnl.is_zero

    def test_a_repeating_average_rounds_half_even(self) -> None:
        """No counterparty to be adverse to, so the accounting rounding applies."""
        change = buy(held(1, "10"), 2, "20")
        # (10 + 40) / 3 = 16.666...
        assert change.after.average_cost() == Price.parse("16.666666667")


class TestReducing:
    def test_selling_a_long_realizes_the_gain(self) -> None:
        change = sell(held(100, "50"), 100, "55")
        assert change.realized_pnl == Money.parse("500")
        assert change.after.is_flat
        assert change.closed_cost == Money.parse("5000")
        assert change.closed_proceeds == Money.parse("5500")

    def test_selling_a_long_realizes_the_loss(self) -> None:
        change = sell(held(100, "50"), 100, "45")
        assert change.realized_pnl == Money.parse("-500")

    def test_covering_a_short_realizes_a_gain_when_price_fell(self) -> None:
        """Shorts profit from a fall, so the sign convention has to invert here."""
        change = buy(held(-100, "50"), 100, "45")
        assert change.realized_pnl == Money.parse("500")

    def test_covering_a_short_realizes_a_loss_when_price_rose(self) -> None:
        change = buy(held(-100, "50"), 100, "55")
        assert change.realized_pnl == Money.parse("-500")

    def test_a_partial_close_leaves_the_average_cost_alone(self) -> None:
        """The units still held were bought at the same prices as before."""
        change = sell(held(100, "50"), 40, "55")
        assert change.after.quantity == Quantity.from_int(60)
        assert change.after.average_cost() == Price.parse("50")
        assert change.realized_pnl == Money.parse("200")

    def test_realized_pnl_accumulates(self) -> None:
        change = sell(held(100, "50", realized="123"), 100, "55")
        assert change.after.realized_pnl == Money.parse("623")
        assert change.realized_pnl == Money.parse("500"), "the change reports only this fill"

    def test_closing_flat_zeroes_the_average_cost(self) -> None:
        """A flat position with a stale cost would poison the next open."""
        assert sell(held(100, "50"), 100, "55").after.average_cost() == Price.zero()

    def test_nothing_opens_on_a_pure_close(self) -> None:
        change = sell(held(100, "50"), 40, "55")
        assert change.opened_quantity.is_zero
        assert not change.is_flip


class TestFlipping:
    """The case that gets written wrong: one fill that closes *and* opens."""

    def test_a_long_flips_to_a_short(self) -> None:
        change = sell(held(50, "40"), 100, "60")
        assert change.after.quantity == Quantity.from_int(-50)
        assert change.is_flip

    def test_the_whole_old_position_realizes(self) -> None:
        change = sell(held(50, "40"), 100, "60")
        assert change.closed_quantity == Quantity.from_int(50)
        assert change.realized_pnl == Money.parse("1000")  # (60 - 40) * 50

    def test_the_new_side_opens_at_the_fill_price(self) -> None:
        """Not at the old average -- the remainder is entirely new exposure."""
        change = sell(held(50, "40"), 100, "60")
        assert change.after.average_cost() == Price.parse("60")
        assert change.opened_quantity == Quantity.from_int(50)
        assert change.opened_cost == Money.parse("3000")

    def test_a_short_flips_to_a_long(self) -> None:
        change = buy(held(-50, "60"), 100, "40")
        assert change.after.quantity == Quantity.from_int(50)
        assert change.after.average_cost() == Price.parse("40")
        assert change.realized_pnl == Money.parse("1000")  # shorted at 60, covered at 40

    def test_closed_and_opened_sum_to_the_fill(self) -> None:
        change = sell(held(50, "40"), 100, "60")
        assert change.closed_quantity + change.opened_quantity == change.quantity


class TestValuation:
    def test_a_long_gains_when_the_price_rises(self) -> None:
        assert held(100, "50").unrealized_pnl(Price.parse("55")) == Money.parse("500")

    def test_a_short_gains_when_the_price_falls(self) -> None:
        assert held(-100, "50").unrealized_pnl(Price.parse("45")) == Money.parse("500")

    def test_a_short_loses_when_the_price_rises(self) -> None:
        assert held(-100, "50").unrealized_pnl(Price.parse("55")) == Money.parse("-500")

    def test_market_value_is_negative_for_a_short(self) -> None:
        """It is what closing the position would cost, so it is a claim, not a holding."""
        assert held(-100, "50").market_value(Price.parse("55")) == Money.parse("-5500")

    def test_cost_basis_is_never_negative(self) -> None:
        assert held(-100, "50").cost_basis == Money.parse("5000")

    def test_a_flat_position_is_worth_nothing(self) -> None:
        assert flat().market_value(Price.parse("50")).is_zero
        assert flat().unrealized_pnl(Price.parse("50")).is_zero


class TestMultiplier:
    """Options carry 100 shares per contract; every cash figure scales, the price does not."""

    def test_cost_scales_with_the_multiplier(self) -> None:
        change = buy(flat(), 2, "3.50", multiplier=100)
        assert change.opened_cost == Money.parse("700")
        assert change.after.average_cost(100) == Price.parse("3.50"), "per-unit price unchanged"

    def test_realized_pnl_scales(self) -> None:
        change = sell(held(2, "3.50", multiplier=100), 2, "4.50", multiplier=100)
        assert change.realized_pnl == Money.parse("200")  # 1.00 * 2 * 100

    def test_the_average_price_is_unaffected_by_the_multiplier(self) -> None:
        """The multiplier scales both sides of the weighted mean, so it cancels."""
        with_multiplier = buy(held(1, "3", multiplier=100), 1, "5", multiplier=100)
        without = buy(held(1, "3"), 1, "5", multiplier=1)
        assert with_multiplier.after.average_cost(100) == without.after.average_cost(1)


class TestGuards:
    @pytest.mark.parametrize(
        ("quantity", "price", "multiplier", "match"),
        [
            (0, "50", 1, "quantity must be positive"),
            (-5, "50", 1, "quantity must be positive"),
            (10, "-1", 1, "price cannot be negative"),
            (10, "50", 0, "multiplier must be at least 1"),
        ],
    )
    def test_incoherent_fills_are_refused(
        self, quantity: int, price: str, multiplier: int, match: str
    ) -> None:
        with pytest.raises(ValueError, match=match):
            apply_fill(
                flat(),
                side=Side.BUY,
                quantity=Quantity.from_int(quantity),
                price=Price.parse(price),
                multiplier=multiplier,
            )

    def test_a_zero_price_is_allowed_because_worthless_expiry_is_real(self) -> None:
        """The one legitimate zero: an option expiring with no value.

        A long releases its whole basis against no proceeds, which realises the full
        premium as a loss. Refusing this would force settlement to duplicate
        ``apply_fill`` rather than reuse it.
        """
        change = sell(held(1, "3.50", multiplier=100), 1, "0", multiplier=100)
        assert change.after.is_flat
        assert change.closed_proceeds == Money.zero()
        assert change.realized_pnl == Money.parse("-350"), "the whole premium is lost"

    def test_positions_are_immutable(self) -> None:
        position = held(100, "50")
        buy(position, 100, "60")
        assert position.quantity == Quantity.from_int(100), "the original must not move"
