"""Slippage: always adverse, never symmetric, never a float."""

from __future__ import annotations

import pytest

from tengine.core.events import Side
from tengine.core.fixed import Price, Quantity
from tengine.engine.slippage import NoSlippage, SlippageModel, SpreadImpactSlippage

REFERENCE = Price.parse("100")
FULL_SIZE = Quantity.from_int(1000)


def apply(model: SlippageModel, side: Side, *, quantity: int = 100, available: int = 1000) -> Price:
    return model.apply(
        side=side,
        reference=REFERENCE,
        quantity=Quantity.from_int(quantity),
        available=Quantity.from_int(available),
    )


class TestDirection:
    """The property that matters most: slippage never helps the trader."""

    def test_buying_pays_more_than_the_reference(self) -> None:
        assert apply(SpreadImpactSlippage(), Side.BUY) > REFERENCE

    def test_selling_receives_less_than_the_reference(self) -> None:
        assert apply(SpreadImpactSlippage(), Side.SELL) < REFERENCE

    def test_the_penalty_is_symmetric_in_magnitude(self) -> None:
        """Adverse in both directions by the same amount -- no hidden directional edge."""
        model = SpreadImpactSlippage()
        bought = apply(model, Side.BUY)
        sold = apply(model, Side.SELL)
        assert bought.raw - REFERENCE.raw == REFERENCE.raw - sold.raw

    def test_a_round_trip_always_loses(self) -> None:
        """Buy then sell at the same reference must lose money, never make it."""
        model = SpreadImpactSlippage()
        assert apply(model, Side.SELL) < apply(model, Side.BUY)


class TestImpact:
    def test_larger_orders_pay_more(self) -> None:
        model = SpreadImpactSlippage()
        small = apply(model, Side.BUY, quantity=10, available=1000)
        large = apply(model, Side.BUY, quantity=900, available=1000)
        assert large > small

    def test_impact_caps_at_full_participation(self) -> None:
        """Consuming twice the displayed size cannot cost more than consuming all of it."""
        model = SpreadImpactSlippage()
        at_full = apply(model, Side.BUY, quantity=1000, available=1000)
        beyond = apply(model, Side.BUY, quantity=5000, available=1000)
        assert at_full == beyond

    def test_unknown_depth_is_treated_as_full_participation(self) -> None:
        """When depth is unknown, assume the order is large. Pessimism is the house style."""
        model = SpreadImpactSlippage()
        unknown = apply(model, Side.BUY, quantity=1, available=0)
        full = apply(model, Side.BUY, quantity=1000, available=1000)
        assert unknown == full

    def test_impact_can_be_switched_off(self) -> None:
        flat = SpreadImpactSlippage(impact_bps=0)
        small = apply(flat, Side.BUY, quantity=1, available=1000)
        large = apply(flat, Side.BUY, quantity=999, available=1000)
        assert small == large


class TestComposition:
    def test_components_add_up_exactly(self) -> None:
        """10 bps of 100 is 0.10, plus a 0.01 per-unit tick, at full participation."""
        model = SpreadImpactSlippage(base_bps=5, impact_bps=5, per_unit=Price.parse("0.01"))
        result = model.apply(
            side=Side.BUY, reference=REFERENCE, quantity=FULL_SIZE, available=FULL_SIZE
        )
        assert result == Price.parse("100.11")

    def test_per_unit_tick_dominates_for_cheap_instruments(self) -> None:
        """On a penny stock, basis points round to nothing and the flat tick is the cost."""
        model = SpreadImpactSlippage(base_bps=5, impact_bps=0, per_unit=Price.parse("0.01"))
        cheap = model.apply(
            side=Side.BUY,
            reference=Price.parse("0.50"),
            quantity=Quantity.from_int(1),
            available=FULL_SIZE,
        )
        assert cheap == Price.parse("0.51025")

    def test_zero_configuration_still_returns_the_reference(self) -> None:
        model = SpreadImpactSlippage(base_bps=0, impact_bps=0, per_unit=Price.zero())
        assert apply(model, Side.BUY) == REFERENCE

    def test_rounding_favours_the_house(self) -> None:
        """A sub-nanodollar penalty rounds up to 1, never down to 0."""
        model = SpreadImpactSlippage(base_bps=1, impact_bps=0, per_unit=Price.zero())
        result = model.apply(
            side=Side.BUY,
            reference=Price(1),  # one nano-dollar; 1bp of it is 0.0001 raw units
            quantity=Quantity.from_int(1),
            available=FULL_SIZE,
        )
        assert result == Price(2)


class TestGuards:
    def test_a_sell_cannot_be_pushed_below_zero(self) -> None:
        model = SpreadImpactSlippage(base_bps=0, impact_bps=0, per_unit=Price.parse("5"))
        assert (
            model.apply(
                side=Side.SELL,
                reference=Price.parse("1"),
                quantity=Quantity.from_int(1),
                available=FULL_SIZE,
            )
            == Price.zero()
        )

    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"base_bps": -1}, "cannot be negative"),
            ({"impact_bps": -1}, "cannot be negative"),
            ({"per_unit": Price.parse("-0.01")}, "cannot be negative"),
        ],
    )
    def test_negative_configuration_is_refused(self, kwargs: dict[str, object], match: str) -> None:
        """Negative slippage would be a subsidy, and would silently flatter every backtest."""
        with pytest.raises(ValueError, match=match):
            SpreadImpactSlippage(**kwargs)  # type: ignore[arg-type]


class TestNoSlippage:
    def test_returns_the_reference_untouched(self) -> None:
        for side in (Side.BUY, Side.SELL):
            assert apply(NoSlippage(), side) == REFERENCE

    def test_satisfies_the_protocol(self) -> None:
        assert isinstance(NoSlippage(), SlippageModel)
        assert isinstance(SpreadImpactSlippage(), SlippageModel)
