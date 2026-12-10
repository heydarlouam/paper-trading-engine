"""Standard-lot conversion and seven-instrument trading economics."""

from __future__ import annotations

from pathlib import Path

import pytest

from tengine.core.events import (
    AccountId,
    InstrumentId,
    MarketQuote,
    MarketTrade,
    OrderId,
    OrderStatus,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.core.volume import InstrumentVolumeSpec
from tengine.engine.book import OrderBook
from tengine.engine.fees import PerLotFees
from tengine.engine.fills import QuoteDrivenFillModel
from tengine.engine.matching import PriceTimeMatcher
from tengine.engine.slippage import NoSlippage
from tengine.marketdata.adapters.replay import ReplaySource, record
from tengine.oms.order import Order
from tengine.risk.margin import initial_requirement
from tengine.risk.policy import RiskPolicy
from tengine.runtime.feeds import standard_lot_events

INSTRUMENTS = (
    ("BTCUSD", 1, "0.01", "1"),
    ("ETHUSD", 1, "0.01", "1"),
    ("UKOIL", 1000, "10", "1000"),
    ("US30", 1, "0.01", "1"),
    ("USOIL", 1000, "10", "1000"),
    ("XAGUSD", 100, "1", "100"),
    ("XAUUSD", 100, "1", "100"),
)


@pytest.mark.parametrize(
    ("symbol", "contract_size", "expected_market_units", "expected_notional"),
    INSTRUMENTS,
)
def test_standard_lot_maps_to_underlying_units_and_financial_values(
    symbol: str,
    contract_size: int,
    expected_market_units: str,
    expected_notional: str,
) -> None:
    spec = InstrumentVolumeSpec(contract_size=contract_size)
    lots = Quantity.parse("0.01")
    price = Price.parse("100")

    market_units = spec.lots_to_market_units(lots)
    assert market_units == Quantity.parse(expected_market_units)
    assert spec.market_units_to_lots(market_units) == lots

    notional = price.notional(lots, Rounding.UP, contract_size)
    assert notional == Money.parse(expected_notional)

    margin = initial_requirement(notional, RiskPolicy())
    expected_margin = {
        "1": "0.003333334",
        "100": "0.333333334",
        "1000": "3.333333334",
    }[expected_notional]
    assert margin == Money.parse(expected_margin)

    fee = PerLotFees().compute(
        side=Side.BUY,
        price=price,
        quantity=lots,
    )
    assert fee == Money.parse("0.40")


@pytest.mark.parametrize(
    ("symbol", "contract_size", "expected_market_units", "expected_notional"),
    INSTRUMENTS,
)
async def test_feed_boundary_normalizes_quote_and_trade_sizes_to_lots(
    symbol: str,
    contract_size: int,
    expected_market_units: str,
    expected_notional: str,
) -> None:
    instrument = InstrumentId(symbol)
    raw_size = Quantity.parse(expected_market_units)

    async def source():
        yield MarketQuote(
            ts_ns=1,
            instrument_id=instrument,
            bid=Price.parse("99"),
            ask=Price.parse("100"),
            bid_size=raw_size,
            ask_size=raw_size,
        )
        yield MarketTrade(
            ts_ns=2,
            instrument_id=instrument,
            price=Price.parse("100"),
            size=raw_size,
        )

    normalized = [
        event async for event in standard_lot_events(source(), {instrument: contract_size})
    ]

    assert isinstance(normalized[0], MarketQuote)
    assert normalized[0].bid_size == Quantity.parse("0.01")
    assert normalized[0].ask_size == Quantity.parse("0.01")
    assert isinstance(normalized[1], MarketTrade)
    assert normalized[1].size == Quantity.parse("0.01")

    # External quote matching consumes the normalized lot amount.
    external_book = OrderBook(instrument)
    external_book.add(
        Order(
            account_id=AccountId("external-test"),
            order_id=OrderId("external-order"),
            instrument_id=instrument,
            side=Side.BUY,
            order_type=OrderType.MARKET,
            quantity=Quantity.parse("0.01"),
            time_in_force=TimeInForce.DAY,
            arrival=1,
            status=OrderStatus.PENDING,
            triggered=True,
        )
    )
    external_result = QuoteDrivenFillModel(slippage=NoSlippage()).on_market_event(
        normalized[0], external_book
    )
    assert [fill.quantity for fill in external_result.fills] == [Quantity.parse("0.01")]

    # Internal user-to-user matching uses the same standard-lot quantity unchanged.
    internal_book = OrderBook(instrument)
    internal_book.add(
        Order(
            account_id=AccountId("maker"),
            order_id=OrderId("maker-order"),
            instrument_id=instrument,
            side=Side.SELL,
            order_type=OrderType.LIMIT,
            quantity=Quantity.parse("0.01"),
            time_in_force=TimeInForce.DAY,
            arrival=1,
            limit_price=Price.parse("100"),
            status=OrderStatus.PENDING,
            triggered=True,
        )
    )
    taker = Order(
        account_id=AccountId("taker"),
        order_id=OrderId("taker-order"),
        instrument_id=instrument,
        side=Side.BUY,
        order_type=OrderType.MARKET,
        quantity=Quantity.parse("0.01"),
        time_in_force=TimeInForce.DAY,
        arrival=2,
        status=OrderStatus.PENDING,
        triggered=True,
    )
    internal_trades = PriceTimeMatcher().on_arrival(
        taker, internal_book, reference=Price.parse("100")
    )
    assert [trade.quantity for trade in internal_trades] == [Quantity.parse("0.01")]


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


async def test_provider_symbol_alias_is_normalized_before_contract_lookup() -> None:
    provider_symbol = InstrumentId("BTCUSDT")
    canonical_symbol = InstrumentId("BTCUSD")

    async def source():
        yield MarketTrade(
            ts_ns=1,
            instrument_id=provider_symbol,
            price=Price.parse("100"),
            size=Quantity.parse("0.01"),
        )

    normalized = [
        event
        async for event in standard_lot_events(
            source(),
            {canonical_symbol: 1},
            aliases={provider_symbol: canonical_symbol},
        )
    ]

    assert normalized[0].instrument_id == canonical_symbol
    assert isinstance(normalized[0], MarketTrade)
    assert normalized[0].size == Quantity.parse("0.01")


async def test_missing_contract_size_fails_closed() -> None:
    instrument = InstrumentId("XAUUSD")

    async def source():
        yield MarketTrade(
            ts_ns=1,
            instrument_id=instrument,
            price=Price.parse("100"),
            size=Quantity.parse("100"),
        )

    with pytest.raises(ValueError, match="no active contract_size"):
        _ = [event async for event in standard_lot_events(source(), {})]



def test_replay_preserves_normalized_lot_sizes_without_reconverting(
    tmp_path: Path,
) -> None:
    quote = MarketQuote(
        ts_ns=1,
        instrument_id=InstrumentId("XAUUSD"),
        bid=Price.parse("99"),
        ask=Price.parse("100"),
        bid_size=Quantity.parse("0.01"),
        ask_size=Quantity.parse("0.02"),
    )
    path = record([quote], tmp_path / "normalized-market.jsonl")

    replayed = list(ReplaySource(path).stream())

    assert len(replayed) == 1
    assert isinstance(replayed[0], MarketQuote)
    assert replayed[0].bid_size == Quantity.parse("0.01")
    assert replayed[0].ask_size == Quantity.parse("0.02")
