"""Decoding vendor payloads.

Every test here feeds a *recorded* payload to a pure function. No socket is opened, so
the suite does not fail when Binance has an outage -- which matters, because a test that
fails for reasons unrelated to the code is a test everyone learns to ignore.

**The fixtures are written from documented formats, not captured from a live session.**
They match what the venues publish, but a venue can change a field without telling
anyone. Before trusting either adapter against real money, capture a few real frames and
paste them in here: if the shape has moved, these tests are where it shows.
"""

from __future__ import annotations

import json

import pytest

from tengine.core.events import MarketQuote, MarketTrade
from tengine.core.fixed import Price, Quantity
from tengine.marketdata.wire import (
    WireError,
    decode_alpaca_frame,
    decode_binance_book_ticker,
    decode_binance_trade,
    loads_exact,
)

BOOK_TICKER = '{"u":400900217,"s":"BTCUSDT","b":"25.35","B":"31.21","a":"25.36","A":"40.66"}'
TRADE = (
    '{"e":"trade","E":1672515782136,"s":"BTCUSDT","t":12345,'
    '"p":"25.35","q":"0.5","T":1672515782136,"m":true}'
)
ALPACA_QUOTE = (
    '[{"T":"q","S":"AMD","bx":"U","bp":87.66,"bs":1,"ax":"Q","ap":87.68,"as":4,'
    '"t":"2021-02-22T15:51:45.335689322Z","c":["R"],"z":"C"}]'
)
ALPACA_TRADE = (
    '[{"T":"t","i":96921,"S":"AAPL","x":"D","p":126.55,"s":100,'
    '"t":"2021-02-22T15:51:44.208Z","c":["@","I"],"z":"C"}]'
)


class TestPrecision:
    """The Phase 5 rule: a vendor's JSON number must never become a Python float."""

    def test_loads_exact_returns_numbers_as_text(self) -> None:
        decoded = loads_exact('{"price": 87.66, "size": 4}')
        assert decoded == {"price": "87.66", "size": "4"}
        assert isinstance(decoded["price"], str)
        assert isinstance(decoded["size"], str)

    def test_a_bare_json_loads_would_produce_a_float(self) -> None:
        """The behaviour being defended against, asserted so the reason stays visible."""
        assert isinstance(json.loads('{"bp": 87.66}')["bp"], float)

    def test_the_float_is_genuinely_wrong_internally(self) -> None:
        """87.66 has no binary representation. ``str()`` hides it; arithmetic does not."""
        assert f"{json.loads('{"bp": 87.66}')['bp']:.20f}" != "87.66000000000000000000"

    @pytest.mark.parametrize("value", ["1.005", "87.66", "0.1", "25.35123456", "1e-9"])
    def test_prices_survive_the_round_trip_exactly(self, value: str) -> None:
        decoded = loads_exact(f'{{"p": {value}}}')["p"]
        assert Price.parse(decoded) == Price.parse(value)

    def test_a_price_with_full_scale_nine_precision_survives(self) -> None:
        """Nine decimal places is more than a float can hold, and is the system's scale."""
        exact = "1234.123456789"
        quote = decode_binance_book_ticker(
            f'{{"u":1,"s":"X","b":"{exact}","B":"1","a":"9999","A":"1"}}', ts_ns=1
        )
        assert quote.bid == Price.parse(exact)
        assert quote.bid.raw == 1234123456789


class TestBinance:
    def test_a_book_ticker_becomes_a_quote(self) -> None:
        quote = decode_binance_book_ticker(BOOK_TICKER, ts_ns=1_700_000_000_000_000_000)
        assert isinstance(quote, MarketQuote)
        assert str(quote.instrument_id) == "BTCUSDT"
        assert quote.bid == Price.parse("25.35")
        assert quote.ask == Price.parse("25.36")
        assert quote.bid_size == Quantity.parse("31.21")

    def test_the_quote_is_stamped_with_arrival_time(self) -> None:
        """The spot bookTicker stream carries no timestamp, only an update id."""
        quote = decode_binance_book_ticker(BOOK_TICKER, ts_ns=42)
        assert quote.ts_ns == 42

    def test_a_trade_uses_the_exchange_timestamp(self) -> None:
        """Trades *do* carry one, so arrival time would be strictly worse."""
        trade = decode_binance_trade(TRADE)
        assert isinstance(trade, MarketTrade)
        assert trade.ts_ns == 1672515782136 * 1_000_000
        assert trade.price == Price.parse("25.35")
        assert trade.size == Quantity.parse("0.5")

    def test_a_combined_stream_envelope_is_unwrapped(self) -> None:
        wrapped = f'{{"stream":"btcusdt@bookTicker","data":{BOOK_TICKER}}}'
        assert decode_binance_book_ticker(wrapped, ts_ns=1).bid == Price.parse("25.35")

    def test_symbols_are_normalised_to_upper_case(self) -> None:
        lower = '{"u":1,"s":"btcusdt","b":"1","B":"1","a":"2","A":"1"}'
        assert str(decode_binance_book_ticker(lower, ts_ns=1).instrument_id) == "BTCUSDT"

    def test_a_crossed_book_is_refused(self) -> None:
        """Bid above ask is not a quote the fill model can use, and passing it through
        would let a market order fill on both sides at once."""
        crossed = '{"u":1,"s":"X","b":"2.0","B":"1","a":"1.0","A":"1"}'
        with pytest.raises(WireError, match="not below ask"):
            decode_binance_book_ticker(crossed, ts_ns=1)

    @pytest.mark.parametrize(
        ("payload", "match"),
        [
            ('{"u":1,"s":"X","b":"1.0"}', "missing field"),
            ("[1,2,3]", "expected an object"),
            ("not json at all", "Expecting value"),
        ],
    )
    def test_malformed_payloads_are_refused(self, payload: str, match: str) -> None:
        with pytest.raises((WireError, ValueError), match=match):
            decode_binance_book_ticker(payload, ts_ns=1)


class TestAlpaca:
    def test_a_quote_frame_becomes_a_quote(self) -> None:
        events = decode_alpaca_frame(ALPACA_QUOTE)
        assert len(events) == 1
        quote = events[0]
        assert isinstance(quote, MarketQuote)
        assert quote.bid == Price.parse("87.66")
        assert quote.ask == Price.parse("87.68")

    def test_quote_sizes_are_in_round_lots(self) -> None:
        """The venue publishes quote size in hundreds; the engine works in shares."""
        quote = decode_alpaca_frame(ALPACA_QUOTE)[0]
        assert quote.bid_size == Quantity.from_int(100)
        assert quote.ask_size == Quantity.from_int(400)

    def test_a_trade_frame_becomes_a_trade(self) -> None:
        trade = decode_alpaca_frame(ALPACA_TRADE)[0]
        assert isinstance(trade, MarketTrade)
        assert trade.price == Price.parse("126.55")
        assert trade.size == Quantity.from_int(100)

    def test_nanosecond_timestamps_are_not_truncated(self) -> None:
        """``datetime`` holds microseconds; the venue sends nanoseconds, and the engine
        orders events by them."""
        quote = decode_alpaca_frame(ALPACA_QUOTE)[0]
        assert quote.ts_ns % 1_000_000_000 == 335689322

    def test_a_millisecond_timestamp_also_works(self) -> None:
        trade = decode_alpaca_frame(ALPACA_TRADE)[0]
        assert trade.ts_ns % 1_000_000_000 == 208_000_000

    def test_timestamps_are_utc_not_local(self) -> None:
        """A naive datetime's .timestamp() would silently use the machine's timezone,
        so this value would move depending on where the process runs."""
        quote = decode_alpaca_frame(ALPACA_QUOTE)[0]
        assert quote.ts_ns == 1614009105335689322

    def test_control_frames_are_ignored_not_rejected(self) -> None:
        """Authentication and subscription acknowledgements are expected traffic."""
        control = '[{"T":"success","msg":"authenticated"},{"T":"subscription","trades":["AAPL"]}]'
        assert decode_alpaca_frame(control) == []

    def test_one_frame_can_carry_several_messages(self) -> None:
        combined = f"[{ALPACA_QUOTE[1:-1]},{ALPACA_TRADE[1:-1]}]"
        assert len(decode_alpaca_frame(combined)) == 2

    def test_a_crossed_quote_is_refused(self) -> None:
        crossed = '[{"T":"q","S":"X","bp":2.0,"bs":1,"ap":1.0,"as":1,"t":"2021-02-22T15:51:45Z"}]'
        with pytest.raises(WireError, match="not below ask"):
            decode_alpaca_frame(crossed)

    def test_a_non_array_frame_is_refused(self) -> None:
        with pytest.raises(WireError, match="expected an array"):
            decode_alpaca_frame('{"T":"q"}')


class TestTheFixturesAreHonest:
    """A reminder encoded as a test, so it cannot be quietly forgotten."""

    def test_fixtures_are_documented_shapes_not_captured_traffic(self) -> None:
        """These payloads were written from published documentation rather than recorded
        from a live socket. They are the right shape as documented, but a venue can
        change a field without announcing it -- capture real frames and replace these
        before relying on either adapter."""
        assert BOOK_TICKER.startswith("{")
        assert ALPACA_QUOTE.startswith("[")
