"""Margin on option positions.

Worked by hand from the standard broker formula, because the value of these tests is
that the arithmetic is checked against something other than the code that produced it.
"""

from __future__ import annotations

import pytest

from tengine.core.events import InstrumentId
from tengine.core.fixed import Money, Price, Quantity
from tengine.options.contracts import OptionContract, OptionRight
from tengine.risk.options_margin import option_margin

AAPL = InstrumentId("AAPL")
EXPIRY = 1_700_000_000_000_000_000


def contract(strike: str, right: OptionRight = OptionRight.CALL) -> OptionContract:
    return OptionContract(
        underlying=AAPL, expiry_ns=EXPIRY, strike=Price.parse(strike), right=right
    )


def margin(
    strike: str,
    contracts: int,
    *,
    right: OptionRight = OptionRight.CALL,
    spot: str,
    premium: str,
    shares: int = 0,
    cash: str | None = None,
) -> Money:
    return option_margin(
        contract(strike, right),
        Quantity.from_int(contracts),
        spot=Price.parse(spot),
        premium=Price.parse(premium),
        shares_held=Quantity.from_int(shares),
        cash_available=Money.parse(cash) if cash is not None else None,
    ).requirement


class TestLongOptions:
    """Paid for in full, so nothing further is required."""

    @pytest.mark.parametrize("right", list(OptionRight))
    def test_a_long_option_has_no_requirement(self, right: OptionRight) -> None:
        assert margin("120", 1, right=right, spot="170", premium="50") == Money.zero()

    def test_a_flat_position_has_no_requirement(self) -> None:
        assert margin("120", 0, spot="170", premium="50") == Money.zero()


class TestNakedShortCalls:
    def test_at_the_money(self) -> None:
        """Spot 100, strike 100, premium \\$5, one contract.

        20% of \\$10,000 underlying is \\$2,000, nothing is out of the money, and the
        \\$1,000 floor does not bind. Plus \\$500 premium: \\$2,500.
        """
        assert margin("100", -1, spot="100", premium="5") == Money.parse("2500")

    def test_in_the_money_gets_no_relief(self) -> None:
        """Spot 170, strike 120: 20% of \\$17,000 is \\$3,400, plus \\$5,000 premium."""
        assert margin("120", -1, spot="170", premium="50") == Money.parse("8400")

    def test_out_of_the_money_relief_reduces_the_requirement(self) -> None:
        """Spot 100, strike 110: 20% of \\$10,000 is \\$2,000, less \\$1,000 out of the
        money, is \\$1,000 -- which ties the floor. Plus \\$100 premium."""
        assert margin("110", -1, spot="100", premium="1") == Money.parse("1100")

    def test_the_floor_binds_far_out_of_the_money(self) -> None:
        """The case the floor exists for.

        Spot 100, strike 200. Relief of \\$10,000 wipes out the \\$2,000 charge entirely,
        so without a floor this position -- the one a gap opening destroys -- would
        require nothing at all. The floor holds it at 10% of the underlying.
        """
        assert margin("200", -1, spot="100", premium="0.10") == Money.parse("1010")

    def test_it_scales_with_the_number_of_contracts(self) -> None:
        one = margin("100", -1, spot="100", premium="5")
        ten = margin("100", -10, spot="100", premium="5")
        assert ten == one.times_int(10)


class TestNakedShortPuts:
    def test_at_the_money(self) -> None:
        assert margin("100", -1, right=OptionRight.PUT, spot="100", premium="5") == Money.parse(
            "2500"
        )

    def test_the_floor_is_a_percentage_of_the_strike(self) -> None:
        """A put's worst case is the stock at zero, which the strike bounds -- so its
        floor is 10% of the strike, not of the underlying.

        Spot 200, strike 100: relief of \\$10,000 exceeds the \\$4,000 charge, so the
        floor binds at 10% of \\$10,000 strike value = \\$1,000, plus \\$10 premium.
        """
        assert margin("100", -1, right=OptionRight.PUT, spot="200", premium="0.10") == Money.parse(
            "1010"
        )

    def test_the_two_floors_differ_when_spot_and_strike_do(self) -> None:
        """A call floors on the underlying and a put on the strike, so at the same
        spot and strike the two are only equal when spot equals strike."""
        call_charge = margin("100", -1, spot="200", premium="0.10")
        put_charge = margin("100", -1, right=OptionRight.PUT, spot="200", premium="0.10")

        # The call is deep in the money: no relief, so the full 20% of $20,000 applies.
        assert call_charge == Money.parse("4010")
        # The put is deep out of the money: relief exceeds the charge, so its floor of
        # 10% of the $10,000 *strike* value binds -- not 10% of the $20,000 underlying.
        assert put_charge == Money.parse("1010")


class TestCoveredPositions:
    def test_a_covered_call_requires_nothing(self) -> None:
        """The shares satisfy the delivery obligation; they carry their own margin."""
        assert margin("120", -1, spot="170", premium="50", shares=100) == Money.zero()

    def test_partial_cover_is_not_cover(self) -> None:
        """99 shares against a 100-share obligation leaves a naked short, and treating
        it as covered would understate the requirement to zero."""
        assert margin("120", -1, spot="170", premium="50", shares=99) == Money.parse("8400")

    def test_cover_scales_with_the_contracts_written(self) -> None:
        assert margin("120", -2, spot="170", premium="50", shares=200) == Money.zero()
        assert margin("120", -2, spot="170", premium="50", shares=100).is_positive

    def test_a_cash_secured_put_requires_nothing(self) -> None:
        """\\$12,000 set aside against a 120 put on 100 shares."""
        assert (
            margin("120", -1, right=OptionRight.PUT, spot="100", premium="20", cash="12000")
            == Money.zero()
        )

    def test_insufficient_cash_is_not_secured(self) -> None:
        assert margin(
            "120", -1, right=OptionRight.PUT, spot="100", premium="20", cash="11999"
        ).is_positive

    def test_shares_do_not_cover_a_short_put(self) -> None:
        """Owning stock does not help: a short put obliges you to buy *more*."""
        assert margin(
            "120", -1, right=OptionRight.PUT, spot="100", premium="20", shares=100
        ).is_positive


class TestTheRequirementExplainsItself:
    @pytest.mark.parametrize(
        ("quantity", "shares", "expected"),
        [
            (1, 0, "long option, paid in full"),
            (-1, 100, "covered call"),
            (-1, 0, "naked call"),
            (0, 0, "flat"),
        ],
    )
    def test_the_basis_names_the_rule_applied(
        self, quantity: int, shares: int, expected: str
    ) -> None:
        result = option_margin(
            contract("120"),
            Quantity.from_int(quantity),
            spot=Price.parse("170"),
            premium=Price.parse("50"),
            shares_held=Quantity.from_int(shares),
        )
        assert expected in result.basis

    def test_it_says_which_branch_of_the_maximum_won(self) -> None:
        at_the_money = option_margin(
            contract("100"),
            Quantity.from_int(-1),
            spot=Price.parse("100"),
            premium=Price.parse("5"),
        )
        far_out = option_margin(
            contract("200"),
            Quantity.from_int(-1),
            spot=Price.parse("100"),
            premium=Price.parse("0.10"),
        )
        assert "20% of the underlying" in at_the_money.basis
        assert "10% of the underlying" in far_out.basis


class TestInvariants:
    @pytest.mark.parametrize("spot", ["50", "90", "100", "110", "200"])
    @pytest.mark.parametrize("right", list(OptionRight))
    def test_a_naked_short_always_requires_something(self, spot: str, right: OptionRight) -> None:
        """However far out of the money, relief can never reach zero. That is the floor's
        entire job, and a negative requirement would be worse still."""
        assert margin("100", -1, right=right, spot=spot, premium="0.01").is_positive

    @pytest.mark.parametrize("spot", ["50", "100", "150", "200"])
    def test_the_requirement_rises_with_the_underlying_for_a_short_call(self, spot: str) -> None:
        """A short call gets riskier as the stock rises, so the requirement must not
        fall. Reversing the out-of-the-money subtraction would break exactly this."""
        lower = margin("100", -1, spot=spot, premium="1")
        higher = margin("100", -1, spot=str(int(spot) + 10), premium="1")
        assert higher >= lower

    def test_rounding_is_never_in_the_traders_favour(self) -> None:
        """A requirement rounded down is one the broker cannot actually meet."""
        result = margin("100.005", -1, spot="100.005", premium="0.001")
        assert result == Money.parse("2000.20"), "0.10 premium + 2000.10, rounded up"
