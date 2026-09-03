"""Option contracts, OCC symbols, and chains.

The OCC symbol is the identity the rest of the system uses, so the round trip through it
is not a formatting nicety -- a symbol that does not parse back is a position that cannot
be rebuilt from the journal.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tengine.core.events import InstrumentId
from tengine.core.fixed import Money, Price, Quantity
from tengine.options.contracts import (
    ExerciseStyle,
    OptionChain,
    OptionContract,
    OptionRight,
    SettlementStyle,
    parse_occ_symbol,
)

AAPL = InstrumentId("AAPL")


def at(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, tzinfo=UTC).timestamp()) * 1_000_000_000


def contract(
    strike: str = "150",
    right: OptionRight = OptionRight.CALL,
    expiry: int | None = None,
    **kwargs: object,
) -> OptionContract:
    return OptionContract(
        underlying=AAPL,
        expiry_ns=expiry if expiry is not None else at(2023, 6, 16),
        strike=Price.parse(strike),
        right=right,
        **kwargs,  # type: ignore[arg-type]
    )


class TestOccSymbols:
    def test_the_canonical_example(self) -> None:
        """``AAPL230616C00150000`` -- root, YYMMDD, C/P, strike in thousandths."""
        assert contract().occ_symbol == "AAPL230616C00150000"

    def test_a_put(self) -> None:
        assert contract(right=OptionRight.PUT).occ_symbol == "AAPL230616P00150000"

    def test_a_fractional_strike(self) -> None:
        assert contract(strike="152.50").occ_symbol == "AAPL230616C00152500"

    def test_a_strike_under_a_dollar(self) -> None:
        assert contract(strike="0.50").occ_symbol == "AAPL230616C00000500"

    @pytest.mark.parametrize("strike", ["0.50", "7.50", "150", "152.50", "1250"])
    @pytest.mark.parametrize("right", list(OptionRight))
    def test_the_round_trip_is_exact(self, strike: str, right: OptionRight) -> None:
        original = contract(strike=strike, right=right)
        rebuilt = parse_occ_symbol(original.occ_symbol)

        assert rebuilt.underlying == original.underlying
        assert rebuilt.strike == original.strike
        assert rebuilt.right == original.right
        assert rebuilt.expiry_ns == original.expiry_ns
        assert rebuilt.occ_symbol == original.occ_symbol

    @pytest.mark.parametrize(
        ("symbol", "match"),
        [
            ("AAPL", "too short"),
            ("230616C00150000", "no underlying root"),
            ("AAPL230616X00150000", "expected C or P"),
            ("AAPL2306!6C00150000", "well-formed"),
        ],
    )
    def test_malformed_symbols_are_refused(self, symbol: str, match: str) -> None:
        with pytest.raises(ValueError, match=match):
            parse_occ_symbol(symbol)

    def test_the_instrument_id_is_the_symbol(self) -> None:
        """What makes every module from Phase 0 onward work on options unmodified."""
        assert contract().instrument_id == InstrumentId("AAPL230616C00150000")


class TestContractGuards:
    @pytest.mark.parametrize(
        ("kwargs", "match"),
        [
            ({"strike": Price.zero()}, "strike must be positive"),
            ({"multiplier": 0}, "multiplier must be at least 1"),
            ({"expiry_ns": 0}, "expiry must be a positive"),
        ],
    )
    def test_incoherent_contracts_are_refused(self, kwargs: dict[str, object], match: str) -> None:
        base: dict[str, object] = {
            "underlying": AAPL,
            "expiry_ns": at(2023, 6, 16),
            "strike": Price.parse("150"),
            "right": OptionRight.CALL,
        }
        with pytest.raises(ValueError, match=match):
            OptionContract(**{**base, **kwargs})  # type: ignore[arg-type]


class TestTimeToExpiry:
    def test_a_year_out_is_one_year(self) -> None:
        expiry = at(2024, 1, 1)
        now = expiry - 365 * 86_400 * 1_000_000_000
        assert contract(expiry=expiry).year_fraction(now) == pytest.approx(1.0, abs=1e-12)

    def test_it_is_floored_at_zero_rather_than_going_negative(self) -> None:
        """A negative time reaches ``sqrt`` and raises a domain error several frames
        from the cause."""
        expiry = at(2023, 6, 16)
        assert contract(expiry=expiry).year_fraction(expiry + 86_400 * 10**9) == 0.0

    def test_expiry_is_inclusive_of_the_instant_itself(self) -> None:
        expiry = at(2023, 6, 16)
        held = contract(expiry=expiry)
        assert not held.is_expired(expiry - 1)
        assert held.is_expired(expiry)


class TestIntrinsicValue:
    @pytest.mark.parametrize(
        ("right", "spot", "expected"),
        [
            (OptionRight.CALL, "170", "20"),
            (OptionRight.CALL, "150", "0"),
            (OptionRight.CALL, "120", "0"),
            (OptionRight.PUT, "120", "30"),
            (OptionRight.PUT, "150", "0"),
            (OptionRight.PUT, "170", "0"),
        ],
    )
    def test_per_share_intrinsic(self, right: OptionRight, spot: str, expected: str) -> None:
        held = contract(right=right)
        assert held.intrinsic_price(Price.parse(spot)) == Price.parse(expected)

    def test_the_multiplier_scales_the_total(self) -> None:
        held = contract()
        value = held.intrinsic_value(Price.parse("170"), Quantity.from_int(2))
        assert value == Money.parse("4000"), "20 * 2 contracts * 100 shares"

    def test_a_short_position_has_the_same_intrinsic_value(self) -> None:
        """Magnitude, not direction -- the sign lives in the position."""
        held = contract()
        long_value = held.intrinsic_value(Price.parse("170"), Quantity.from_int(2))
        short_value = held.intrinsic_value(Price.parse("170"), Quantity.from_int(-2))
        assert long_value == short_value


class TestOptionChain:
    def build(self) -> OptionChain:
        chain = OptionChain(AAPL)
        for expiry in (at(2023, 6, 16), at(2023, 7, 21)):
            for strike in ("140", "150", "160"):
                for right in OptionRight:
                    chain.add(contract(strike=strike, right=right, expiry=expiry))
        return chain

    def test_it_indexes_by_expiry_strike_and_right(self) -> None:
        chain = self.build()
        found = chain.get(at(2023, 6, 16), Price.parse("150"), OptionRight.PUT)
        assert found is not None
        assert found.occ_symbol == "AAPL230616P00150000"

    def test_a_missing_contract_returns_none(self) -> None:
        assert self.build().get(at(2023, 6, 16), Price.parse("999"), OptionRight.CALL) is None

    def test_a_contract_on_another_underlying_is_refused(self) -> None:
        chain = OptionChain(AAPL)
        other = OptionContract(
            underlying=InstrumentId("MSFT"),
            expiry_ns=at(2023, 6, 16),
            strike=Price.parse("150"),
            right=OptionRight.CALL,
        )
        with pytest.raises(ValueError, match="but this chain is for AAPL"):
            chain.add(other)

    def test_expiries_and_strikes_come_back_sorted(self) -> None:
        chain = self.build()
        assert chain.expiries() == (at(2023, 6, 16), at(2023, 7, 21))
        assert chain.strikes(at(2023, 6, 16)) == (
            Price.parse("140"),
            Price.parse("150"),
            Price.parse("160"),
        )

    def test_a_rendered_expiry_is_stable(self) -> None:
        """A table whose rows move between refreshes reads as broken."""
        chain = self.build()
        first = chain.at_expiry(at(2023, 6, 16))
        assert [c.occ_symbol for c in first] == [c.occ_symbol for c in chain.all()[:6]]
        assert len(first) == 6

    def test_adding_the_same_series_twice_replaces_rather_than_duplicates(self) -> None:
        chain = self.build()
        before = len(chain)
        chain.add(contract(strike="150", right=OptionRight.CALL, expiry=at(2023, 6, 16)))
        assert len(chain) == before


class TestStyleAndSettlement:
    def test_equity_options_default_to_american_and_physical(self) -> None:
        """The US equity convention, and the case that makes assignment interesting."""
        held = contract()
        assert held.style is ExerciseStyle.AMERICAN
        assert held.settlement is SettlementStyle.PHYSICAL
        assert held.multiplier == 100

    def test_a_contract_delivers_its_multiplier_in_shares(self) -> None:
        assert contract().deliverable() == Quantity.from_int(100)

    def test_an_index_option_can_be_european_and_cash_settled(self) -> None:
        held = contract(style=ExerciseStyle.EUROPEAN, settlement=SettlementStyle.CASH)
        assert held.style is ExerciseStyle.EUROPEAN
        assert held.settlement is SettlementStyle.CASH
