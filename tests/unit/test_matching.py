"""The price-time-priority matcher.

The quote-driven model's tests each name an optimistic shortcut they exist to prevent.
These name something different: a matching engine is a *fairness* mechanism, so most of
these tests pin who gets filled first and at whose price, which are the two questions a
participant would dispute.
"""

from __future__ import annotations

import pytest

from tengine.core.events import AccountId, OrderStatus, OrderType, Side, TimeInForce
from tengine.core.fixed import Price
from tengine.engine.book import OrderBook
from tengine.engine.matching import Matcher, NoCrossing, PriceTimeMatcher, Trade
from tengine.oms.order import Order
from tests.support import AAPL, ALICE, BOB, order

CAROL = AccountId("acct-carol")


@pytest.fixture
def matcher() -> PriceTimeMatcher:
    return PriceTimeMatcher()


def booked(*orders: Order) -> OrderBook:
    book = OrderBook(AAPL)
    for entry in orders:
        book.add(entry)
    return book


def crossed(trades: tuple[Trade, ...]) -> list[tuple[str, str, str, str]]:
    """(maker, taker, price, quantity) -- the four facts a participant would check."""
    return [
        (str(t.maker_order_id), str(t.taker_order_id), str(t.price), str(t.quantity))
        for t in trades
    ]


class TestTheMakerSetsThePrice:
    def test_a_crossing_buy_pays_the_resting_ask(self, matcher: PriceTimeMatcher) -> None:
        """The source of price improvement, and the rule every real venue runs."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="101", quantity=50, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=None)
        assert crossed(trades) == [("maker", "taker", "100", "50")]

    def test_a_crossing_sell_receives_the_resting_bid(self, matcher: PriceTimeMatcher) -> None:
        taker = order("taker", OrderType.LIMIT, side=Side.SELL, limit="99", quantity=50, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.BUY,
                limit="100",
                quantity=50,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=None)
        assert crossed(trades) == [("maker", "taker", "100", "50")]

    def test_no_slippage_is_charged(self, matcher: PriceTimeMatcher) -> None:
        """A specific order, for a specific size, at a specific price. Nothing to
        estimate -- so charging for the estimate would be inventing a cost."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="100", quantity=500, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=500,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        (trade,) = matcher.on_arrival(taker, book, reference=None)
        assert trade.price == Price.parse("100")


class TestPriority:
    def test_price_beats_time(self, matcher: PriceTimeMatcher) -> None:
        """A better price is taken first even though it arrived later."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="102", quantity=30, arrival=3)
        book = booked(
            order(
                "worse",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="101",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "better",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=None)
        assert crossed(trades) == [
            ("better", "taker", "100", "20"),
            ("worse", "taker", "101", "10"),
        ]

    def test_time_breaks_ties_within_a_level(self, matcher: PriceTimeMatcher) -> None:
        """The whole point of a FIFO queue: at one price, first in is first filled."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="100", quantity=30, arrival=3)
        book = booked(
            order(
                "first",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "second",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=None)
        assert crossed(trades) == [
            ("first", "taker", "100", "20"),
            ("second", "taker", "100", "10"),
        ]

    def test_a_queued_market_order_is_taken_before_priced_liquidity(
        self, matcher: PriceTimeMatcher
    ) -> None:
        """It has no price to be ranked by, and it asked for whatever the market gives."""
        taker = order("taker", OrderType.LIMIT, side=Side.SELL, limit="100", quantity=30, arrival=3)
        book = booked(
            order(
                "resting-bid",
                OrderType.LIMIT,
                side=Side.BUY,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order("mkt", OrderType.MARKET, side=Side.BUY, quantity=20, arrival=2, account=BOB),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=Price.parse("100"))
        assert crossed(trades) == [
            ("mkt", "taker", "100", "20"),
            ("resting-bid", "taker", "100", "10"),
        ]


class TestMarketability:
    def test_an_unmarketable_limit_does_not_cross(self, matcher: PriceTimeMatcher) -> None:
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="99", quantity=50, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=None) == ()

    def test_the_walk_stops_at_the_limit(self, matcher: PriceTimeMatcher) -> None:
        """Liquidity beyond the taker's price is not liquidity the taker can have."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="100", quantity=50, arrival=3)
        book = booked(
            order(
                "at",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "through",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="101",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=None)) == [
            ("at", "taker", "100", "20")
        ]

    def test_an_untriggered_stop_never_crosses(self, matcher: PriceTimeMatcher) -> None:
        """An untriggered stop is not a live order, and treating it as one is how stops
        end up filling before they fire."""
        taker = order(
            "stop",
            OrderType.STOP,
            side=Side.BUY,
            stop="105",
            quantity=50,
            arrival=2,
            triggered=False,
        )
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=Price.parse("100")) == ()


class TestSelfMatchPrevention:
    def test_an_account_does_not_trade_with_itself(self, matcher: PriceTimeMatcher) -> None:
        """A wash trade: no economic change, two sets of fees, and inflated volume."""
        taker = order(
            "taker",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="101",
            quantity=50,
            arrival=2,
            account=ALICE,
        )
        book = booked(
            order(
                "mine",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                arrival=1,
                account=ALICE,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=None) == ()

    def test_the_walk_continues_past_ones_own_order(self, matcher: PriceTimeMatcher) -> None:
        """Skipping means trading *through* your own price at a worse one. That is the
        honest penalty, and it is what a real venue's self-match prevention imposes."""
        taker = order(
            "taker",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="102",
            quantity=20,
            arrival=3,
            account=ALICE,
        )
        book = booked(
            order(
                "mine",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=ALICE,
            ),
            order(
                "theirs",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="101",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=None)) == [
            ("theirs", "taker", "101", "20")
        ]


class TestUncappedOrders:
    def test_a_market_order_sweeps_resting_liquidity(self, matcher: PriceTimeMatcher) -> None:
        taker = order("taker", OrderType.MARKET, side=Side.BUY, quantity=30, arrival=3)
        book = booked(
            order(
                "near",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "far",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="101",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=Price.parse("100"))) == [
            ("near", "taker", "100", "20"),
            ("far", "taker", "101", "10"),
        ]

    def test_without_a_reference_price_it_refuses_to_cross(self, matcher: PriceTimeMatcher) -> None:
        """No quote, no print, no idea what fair is -- so a resting ask at 500 in a 100
        market is indistinguishable from a good one. The order waits for the market."""
        taker = order("taker", OrderType.MARKET, side=Side.BUY, quantity=30, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="500",
                quantity=30,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=None) == ()

    def test_the_collar_stops_an_absurd_fill(self, matcher: PriceTimeMatcher) -> None:
        """The one way another user could hand you an arbitrary price, closed the same
        way NYSE and Nasdaq close it."""
        taker = order("taker", OrderType.MARKET, side=Side.BUY, quantity=30, arrival=3)
        book = booked(
            order(
                "sane",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="102",
                quantity=10,
                arrival=1,
                account=BOB,
            ),
            order(
                "absurd",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="500",
                quantity=20,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=Price.parse("100"))) == [
            ("sane", "taker", "102", "10")
        ]

    def test_a_wider_collar_admits_more(self) -> None:
        """The collar is a policy number, not a law of the book."""
        taker = order("taker", OrderType.MARKET, side=Side.BUY, quantity=10, arrival=2)
        book = booked(
            order(
                "far",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="120",
                quantity=10,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        reference = Price.parse("100")
        assert PriceTimeMatcher(collar_bps=500).on_arrival(taker, book, reference=reference) == ()
        assert PriceTimeMatcher(collar_bps=2_500).on_arrival(taker, book, reference=reference)

    def test_a_sell_is_collared_downward(self, matcher: PriceTimeMatcher) -> None:
        taker = order("taker", OrderType.MARKET, side=Side.SELL, quantity=10, arrival=2)
        book = booked(
            order(
                "lowball",
                OrderType.LIMIT,
                side=Side.BUY,
                limit="1",
                quantity=10,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=Price.parse("100")) == ()

    def test_two_uncapped_orders_never_cross(self, matcher: PriceTimeMatcher) -> None:
        """A trade needs a price, and it has to come from an order. Pricing these two
        at the prevailing mid would be the engine executing a trade nobody offered."""
        taker = order("taker", OrderType.MARKET, side=Side.BUY, quantity=10, arrival=2)
        book = booked(
            order("resting", OrderType.MARKET, side=Side.SELL, quantity=10, arrival=1, account=BOB),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=Price.parse("100")) == ()

    def test_a_queued_market_order_is_collared_against_the_arriving_price(
        self, matcher: PriceTimeMatcher
    ) -> None:
        """The resting side is the uncapped one here, so it is the side to protect."""
        taker = order("taker", OrderType.LIMIT, side=Side.SELL, limit="500", quantity=10, arrival=2)
        book = booked(
            order("mkt", OrderType.MARKET, side=Side.BUY, quantity=10, arrival=1, account=BOB),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=Price.parse("100")) == ()


class TestTimeInForce:
    def test_ioc_and_fok_never_provide_liquidity(self, matcher: PriceTimeMatcher) -> None:
        """An order that declared it would not wait must not fill after the moment it
        said so. It is in the book only because this simulator observes the outside
        market at discrete events."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="101", quantity=20, arrival=2)
        book = booked(
            order(
                "ioc",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
                tif=TimeInForce.IOC,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=None) == ()

    def test_fok_takes_everything_or_nothing(self, matcher: PriceTimeMatcher) -> None:
        """A partial cross is not a smaller success. Discarding it leaves the order
        working, so it still gets its single all-or-nothing shot at the outside market."""
        taker = order(
            "fok",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="100",
            quantity=50,
            arrival=2,
            tif=TimeInForce.FOK,
        )
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert matcher.on_arrival(taker, book, reference=None) == ()

    def test_fok_crosses_when_the_book_can_fill_it_whole(self, matcher: PriceTimeMatcher) -> None:
        taker = order(
            "fok",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="100",
            quantity=50,
            arrival=3,
            tif=TimeInForce.FOK,
        )
        book = booked(
            order(
                "a",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "b",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=30,
                arrival=2,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=None)) == [
            ("a", "fok", "100", "20"),
            ("b", "fok", "100", "30"),
        ]

    def test_ioc_keeps_what_it_can_get(self, matcher: PriceTimeMatcher) -> None:
        taker = order(
            "ioc",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="100",
            quantity=50,
            arrival=2,
            tif=TimeInForce.IOC,
        )
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=None)) == [
            ("maker", "ioc", "100", "20")
        ]


class TestVolumeIsFinite:
    def test_one_maker_is_not_handed_out_twice(self, matcher: PriceTimeMatcher) -> None:
        """The same failure the quote-driven model guards against, in the other
        direction: a taker walking a level must not take one order's size repeatedly."""
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="100", quantity=90, arrival=3)
        book = booked(
            order(
                "a",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=1,
                account=BOB,
            ),
            order(
                "b",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=20,
                arrival=2,
                account=CAROL,
            ),
            taker,
        )
        trades = matcher.on_arrival(taker, book, reference=None)
        assert sum(int(t.quantity.raw) for t in trades) == 40 * 10**9

    def test_a_partly_filled_maker_offers_only_what_is_left(
        self, matcher: PriceTimeMatcher
    ) -> None:
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="100", quantity=50, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                filled=30,
                arrival=1,
                account=BOB,
                status=OrderStatus.PARTIALLY_FILLED,
            ),
            taker,
        )
        assert crossed(matcher.on_arrival(taker, book, reference=None)) == [
            ("maker", "taker", "100", "20")
        ]


class TestNoCrossing:
    def test_it_satisfies_the_protocol(self) -> None:
        assert isinstance(NoCrossing(), Matcher)
        assert isinstance(PriceTimeMatcher(), Matcher)

    def test_it_never_trades(self) -> None:
        taker = order("taker", OrderType.LIMIT, side=Side.BUY, limit="101", quantity=50, arrival=2)
        book = booked(
            order(
                "maker",
                OrderType.LIMIT,
                side=Side.SELL,
                limit="100",
                quantity=50,
                arrival=1,
                account=BOB,
            ),
            taker,
        )
        assert NoCrossing().on_arrival(taker, book, reference=None) == ()


class TestConfiguration:
    def test_a_negative_collar_is_refused(self) -> None:
        with pytest.raises(ValueError, match="collar"):
            PriceTimeMatcher(collar_bps=-1)
