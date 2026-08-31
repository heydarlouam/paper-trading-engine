"""Fixed-point arithmetic. The correctness floor for everything money-related."""

from __future__ import annotations

from decimal import Decimal

import pytest

from tengine.core.fixed import (
    INT64_MAX,
    SCALE_FACTOR,
    Money,
    Price,
    Quantity,
    Rounding,
    adverse_rounding,
    div_round,
)


class TestConstruction:
    def test_from_int_scales(self) -> None:
        assert Money.from_int(100).raw == 100 * SCALE_FACTOR

    @pytest.mark.parametrize(
        ("text", "expected_raw"),
        [
            ("0", 0),
            ("1", SCALE_FACTOR),
            ("-1", -SCALE_FACTOR),
            ("50.25", 50_250_000_000),
            ("0.000000001", 1),
            ("-0.000000001", -1),
            ("123.456789012", 123_456_789_012),
        ],
    )
    def test_parse_exact(self, text: str, expected_raw: int) -> None:
        assert Money.parse(text).raw == expected_raw

    def test_parse_rejects_excess_precision(self) -> None:
        # Silent truncation of money is the exact bug class this module prevents.
        with pytest.raises(ValueError, match="more than 9 decimal places"):
            Money.parse("0.0000000001")

    def test_parse_rejects_float(self) -> None:
        with pytest.raises(TypeError, match="float"):
            Money.parse(0.1)  # type: ignore[arg-type]

    def test_parse_accepts_decimal(self) -> None:
        assert Money.parse(Decimal("19.99")) == Money.parse("19.99")

    def test_rejects_bool_disguised_as_int(self) -> None:
        with pytest.raises(TypeError):
            Money.from_int(True)  # type: ignore[arg-type]

    def test_overflow_is_rejected_on_boxing(self) -> None:
        with pytest.raises(OverflowError):
            Money(INT64_MAX + 1)


class TestImmutability:
    def test_cannot_assign(self) -> None:
        money = Money.from_int(5)
        with pytest.raises(AttributeError, match="immutable"):
            money.raw = 6  # type: ignore[misc]

    def test_hashable_and_usable_as_key(self) -> None:
        assert {Money.from_int(5): "five"}[Money.parse("5")] == "five"


class TestUnitSafety:
    """Distinct units must not silently mix -- that is the point of separate classes."""

    def test_cannot_add_price_to_money(self) -> None:
        with pytest.raises(TypeError, match="not interchangeable"):
            Money.from_int(1) + Price.from_int(1)  # type: ignore[operator]

    def test_cannot_compare_across_units(self) -> None:
        with pytest.raises(TypeError, match="not interchangeable"):
            _ = Money.from_int(1) < Price.from_int(2)  # type: ignore[operator]

    def test_equality_across_units_is_false_not_an_error(self) -> None:
        # __eq__ must stay total: containers rely on it never raising.
        assert Money.from_int(1) != Price.from_int(1)


class TestDivRound:
    @pytest.mark.parametrize(
        ("numerator", "rounding", "expected"),
        [
            (7, Rounding.DOWN, 2),
            (7, Rounding.UP, 3),
            (7, Rounding.HALF_EVEN, 2),  # 2.333 -> 2
            (8, Rounding.HALF_EVEN, 3),  # 2.667 -> 3
            (-7, Rounding.DOWN, -3),  # toward -inf
            (-7, Rounding.UP, -2),  # toward +inf
        ],
    )
    def test_modes(self, numerator: int, rounding: Rounding, expected: int) -> None:
        assert div_round(numerator, 3, rounding) == expected

    @pytest.mark.parametrize(
        ("numerator", "expected"),
        [
            (5, 0),  # 0.5 -> 0
            (15, 2),  # 1.5 -> 2
            (25, 2),  # 2.5 -> 2
            (35, 4),  # 3.5 -> 4
            (-5, 0),  # -0.5 -> 0
            (-15, -2),  # -1.5 -> -2
            (-25, -2),  # -2.5 -> -2
        ],
    )
    def test_half_even_ties_go_to_even(self, numerator: int, expected: int) -> None:
        assert div_round(numerator, 10, Rounding.HALF_EVEN) == expected

    def test_exact_division_ignores_mode(self) -> None:
        for mode in Rounding:
            assert div_round(10, 5, mode) == 2

    def test_zero_denominator(self) -> None:
        with pytest.raises(ZeroDivisionError):
            div_round(1, 0, Rounding.DOWN)


class TestNotional:
    def test_basic(self) -> None:
        notional = Price.parse("50.25").notional(Quantity.from_int(100), Rounding.HALF_EVEN)
        assert notional == Money.parse("5025")

    def test_option_multiplier_applied_before_rescaling(self) -> None:
        # One contract at $2.35 with a 100x multiplier is $235, not $2.35.
        notional = Price.parse("2.35").notional(
            Quantity.from_int(1), Rounding.HALF_EVEN, multiplier=100
        )
        assert notional == Money.parse("235")

    def test_fractional_crypto_quantity(self) -> None:
        # 64000.12 * 1e-8 = 0.0006400012, which rounds to 9dp as 0.000640001.
        notional = Price.parse("64000.12").notional(
            Quantity.parse("0.00000001"), Rounding.HALF_EVEN
        )
        assert notional == Money.parse("0.000640001")

    def test_no_overflow_in_intermediate_product(self) -> None:
        # price * qty is computed at scale 18: ~1e24 raw, far past int64. Python's
        # unbounded ints absorb it and only the rescaled result is range-checked.
        big = Price.parse("1000000")
        notional = big.notional(Quantity.parse("1000"), Rounding.HALF_EVEN)
        assert notional == Money.parse("1000000000")


class TestAdverseRounding:
    """The single fill-rounding policy: the trader never gets the favourable half-cent."""

    def test_buying_rounds_up_selling_rounds_down(self) -> None:
        assert adverse_rounding(buying=True) is Rounding.UP
        assert adverse_rounding(buying=False) is Rounding.DOWN

    def test_buyer_never_pays_less_than_seller_receives(self) -> None:
        # A price/quantity pair whose product has a remainder at scale 9.
        price = Price(3)  # 0.000000003
        quantity = Quantity(1)  # 0.000000001

        paid = price.notional(quantity, adverse_rounding(buying=True))
        received = price.notional(quantity, adverse_rounding(buying=False))

        assert paid > received
        assert received.is_zero  # the true product is 3e-18, below representable scale


class TestPerUnit:
    def test_average_cost(self) -> None:
        avg = Money.parse("5025").per_unit(Quantity.from_int(100))
        assert avg == Price.parse("50.25")

    def test_repeating_decimal_uses_banker_rounding(self) -> None:
        avg = Money.from_int(100).per_unit(Quantity.from_int(3))
        assert avg == Price.parse("33.333333333")

    def test_zero_quantity(self) -> None:
        with pytest.raises(ZeroDivisionError):
            Money.from_int(1).per_unit(Quantity.zero())


class TestFormatting:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("0", "0"),
            ("5", "5"),
            ("50.25", "50.25"),
            ("-50.25", "-50.25"),
            ("0.000000001", "0.000000001"),
            ("1.100000000", "1.1"),
        ],
    )
    def test_str_is_canonical_and_minimal(self, text: str, expected: str) -> None:
        assert str(Money.parse(text)) == expected

    def test_roundtrips_through_text(self) -> None:
        for text in ["0", "-0.000000001", "123456.789", "-99999.999999999"]:
            assert Money.parse(str(Money.parse(text))) == Money.parse(text)

    def test_to_decimal_is_exact(self) -> None:
        assert Money.parse("0.1").to_decimal() == Decimal("0.1")


class TestScaleBps:
    def test_ten_bps(self) -> None:
        # 10bp of $100 = $0.10
        assert Money.from_int(100).scale_bps(10, Rounding.HALF_EVEN) == Money.parse("0.1")

    def test_slippage_direction_is_explicit(self) -> None:
        price = Price.parse("100.005")
        assert price.scale_bps(1, Rounding.UP) >= price.scale_bps(1, Rounding.DOWN)


def test_no_float_ever_appears() -> None:
    """A float anywhere in the money path is a bug; make the absence explicit."""
    value = Price.parse("0.1").notional(Quantity.parse("0.2"), Rounding.HALF_EVEN)
    assert isinstance(value.raw, int)
    # 0.1 * 0.2 == 0.02 exactly, which float64 cannot represent.
    assert value == Money.parse("0.02")
    assert value.to_decimal() == Decimal("0.02")
