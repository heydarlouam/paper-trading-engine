"""Standard-lot and underlying-market-unit conversion contract."""

from __future__ import annotations

import pytest

from tengine.core.fixed import Quantity
from tengine.core.volume import InstrumentVolumeSpec


@pytest.mark.parametrize(
    ("symbol", "contract_size", "expected_market_units"),
    [
        ("BTCUSD", 1, "0.01"),
        ("ETHUSD", 1, "0.01"),
        ("UKOIL", 1000, "10"),
        ("US30", 1, "0.01"),
        ("USOIL", 1000, "10"),
        ("XAGUSD", 100, "1"),
        ("XAUUSD", 100, "1"),
    ],
)
def test_standard_lot_maps_to_instrument_market_units(
    symbol: str, contract_size: int, expected_market_units: str
) -> None:
    spec = InstrumentVolumeSpec(contract_size=contract_size)
    lots = Quantity.parse("0.01")

    assert spec.lots_to_market_units(lots) == Quantity.parse(expected_market_units)
    assert spec.market_units_to_lots(Quantity.parse(expected_market_units)) == lots


@pytest.mark.parametrize("contract_size", [1, 100, 1000])
def test_market_liquidity_conversion_never_rounds_up(contract_size: int) -> None:
    spec = InstrumentVolumeSpec(contract_size=contract_size)
    raw_market_size = Quantity.parse("1")

    lots = spec.market_units_to_lots(raw_market_size)

    assert spec.lots_to_market_units(lots) <= raw_market_size


def test_market_liquidity_below_one_fixed_point_lot_becomes_zero() -> None:
    spec = InstrumentVolumeSpec(contract_size=1000)

    assert spec.market_units_to_lots(Quantity.parse("0.000000001")).is_zero


@pytest.mark.parametrize("invalid", [0, -1])
def test_contract_size_must_be_positive(invalid: int) -> None:
    with pytest.raises(ValueError, match="at least one"):
        InstrumentVolumeSpec(contract_size=invalid)


def test_contract_size_rejects_bool() -> None:
    with pytest.raises(TypeError, match="integer"):
        InstrumentVolumeSpec(contract_size=True)  # type: ignore[arg-type]


def test_market_size_rejects_negative_values() -> None:
    spec = InstrumentVolumeSpec(contract_size=100)

    with pytest.raises(ValueError, match="cannot be negative"):
        spec.market_units_to_lots(Quantity.parse("-1"))


def test_lots_reject_negative_values() -> None:
    spec = InstrumentVolumeSpec(contract_size=100)

    with pytest.raises(ValueError, match="cannot be negative"):
        spec.lots_to_market_units(Quantity.parse("-0.01"))
