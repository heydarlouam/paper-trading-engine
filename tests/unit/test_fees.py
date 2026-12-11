"""Commission models."""

from __future__ import annotations

import pytest

from tengine.core.events import Side
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import BasisPointFees, FeeModel, PerLotFees, PerUnitFees, ZeroFees


def charge(model: FeeModel, quantity: int = 100, price: str = "50", multiplier: int = 1) -> Money:
    return model.compute(
        side=Side.BUY,
        price=Price.parse(price),
        quantity=Quantity.from_int(quantity),
        multiplier=multiplier,
    )


class TestZeroFees:
    def test_costs_nothing(self) -> None:
        assert charge(ZeroFees()).is_zero

    def test_zero_fees_requires_explicit_selection(self) -> None:
        from tengine.engine.state import EngineState

        assert isinstance(EngineState(fee_model=ZeroFees()).fee_model, ZeroFees)


class TestEngineDefaultFees:
    def test_the_engine_defaults_to_forty_dollars_per_standard_lot(self) -> None:
        from tengine.engine.state import EngineState

        assert isinstance(EngineState().fee_model, PerLotFees)
        assert EngineState().fee_model.compute(
            side=Side.BUY,
            price=Price.parse("100"),
            quantity=Quantity.parse("0.01"),
        ) == Money.parse("0.40")


class TestPerUnitFees:
    def test_charges_per_unit(self) -> None:
        assert charge(PerUnitFees(per_unit=Money.parse("0.01"))) == Money.parse("1")

    def test_ignores_the_contract_multiplier(self) -> None:
        """Options are priced per *contract*, not per underlying share. Applying the
        multiplier here would overstate an options commission a hundredfold."""
        model = PerUnitFees(per_unit=Money.parse("0.65"))
        assert charge(model, quantity=2, multiplier=100) == Money.parse("1.30")

    def test_applies_a_minimum(self) -> None:
        model = PerUnitFees(per_unit=Money.parse("0.01"), minimum=Money.parse("1"))
        assert charge(model, quantity=1) == Money.parse("1")

    def test_rounds_up(self) -> None:
        """A fee is a cost; rounding it down would be a small gift."""
        model = PerUnitFees(per_unit=Money(1))  # one nanodollar
        assert charge(model, quantity=1).raw == 1

    def test_refuses_negative_configuration(self) -> None:
        with pytest.raises(ValueError, match="cannot be negative"):
            PerUnitFees(per_unit=Money.parse("-0.01"))


class TestBasisPointFees:
    def test_charges_a_percentage_of_notional(self) -> None:
        # 10 bps of 100 shares at $50 = 0.1% of 5000 = 5.
        assert charge(BasisPointFees(bps=10)) == Money.parse("5")

    def test_scales_with_the_multiplier(self) -> None:
        """Unlike a per-contract charge, a percentage applies to the real notional."""
        assert charge(BasisPointFees(bps=10), quantity=1, price="10", multiplier=100) == (
            Money.parse("1")
        )

    def test_applies_a_minimum(self) -> None:
        model = BasisPointFees(bps=1, minimum=Money.parse("1"))
        assert charge(model, quantity=1, price="1") == Money.parse("1")

    def test_rounds_up(self) -> None:
        assert charge(BasisPointFees(bps=1), quantity=1, price="0.01").raw > 0

    def test_refuses_negative_configuration(self) -> None:
        with pytest.raises(ValueError, match="cannot be negative"):
            BasisPointFees(bps=-1)


class TestProtocol:
    @pytest.mark.parametrize(
        "model",
        [ZeroFees(), PerUnitFees(per_unit=Money.parse("0.01")), BasisPointFees(bps=10)],
        ids=lambda m: type(m).__name__,
    )
    def test_models_satisfy_the_protocol(self, model: FeeModel) -> None:
        assert isinstance(model, FeeModel)

    @pytest.mark.parametrize(
        "model",
        [ZeroFees(), PerUnitFees(per_unit=Money.parse("0.01")), BasisPointFees(bps=10)],
        ids=lambda m: type(m).__name__,
    )
    def test_fees_are_never_negative(self, model: FeeModel) -> None:
        for side in (Side.BUY, Side.SELL):
            fee = model.compute(
                side=side,
                price=Price.parse("50"),
                quantity=Quantity.from_int(100),
            )
            assert not fee.is_negative
