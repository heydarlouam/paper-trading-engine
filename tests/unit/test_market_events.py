"""Canonical market events reject impossible prices and negative displayed volume."""

from __future__ import annotations

import pytest

from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity

BTC = InstrumentId("BTCUSD")


def quote(
    *,
    bid: str = "100",
    ask: str = "101",
    bid_size: str = "1",
    ask_size: str = "1",
) -> MarketQuote:
    return MarketQuote(
        ts_ns=1,
        instrument_id=BTC,
        bid=Price.parse(bid),
        ask=Price.parse(ask),
        bid_size=Quantity.parse(bid_size),
        ask_size=Quantity.parse(ask_size),
    )


def trade(*, price: str = "100", size: str = "1") -> MarketTrade:
    return MarketTrade(
        ts_ns=1,
        instrument_id=BTC,
        price=Price.parse(price),
        size=Quantity.parse(size),
    )


class TestMarketQuoteValidation:
    def test_valid_and_locked_quotes_are_accepted(self) -> None:
        assert quote().ask > quote().bid
        assert quote(ask="100").ask == quote(ask="100").bid

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"bid": "0"}, "prices must be positive"),
            ({"ask": "0"}, "prices must be positive"),
            ({"bid": "-1"}, "prices must be positive"),
            ({"ask": "99"}, "ask cannot be below bid"),
            ({"bid_size": "-1"}, "sizes cannot be negative"),
            ({"ask_size": "-1"}, "sizes cannot be negative"),
        ],
    )
    def test_invalid_quote_is_rejected(self, kwargs: dict[str, str], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            quote(**kwargs)


class TestMarketTradeValidation:
    def test_valid_trade_is_accepted(self) -> None:
        assert trade().price == Price.parse("100")

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"price": "0"}, "price must be positive"),
            ({"price": "-1"}, "price must be positive"),
            ({"size": "-1"}, "size cannot be negative"),
        ],
    )
    def test_invalid_trade_is_rejected(self, kwargs: dict[str, str], message: str) -> None:
        with pytest.raises(ValueError, match=message):
            trade(**kwargs)
