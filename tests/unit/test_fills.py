"""The quote-driven fill model.

These are the rules that decide whether the whole project is honest. Each test below
names the optimistic shortcut it exists to prevent.
"""

from __future__ import annotations

import pytest

from tengine.core.events import OrderId, OrderType, Side, TimeInForce
from tengine.core.fixed import Price, Quantity
from tengine.engine.book import OrderBook
from tengine.engine.fills import Fill, FillModel, MatchResult, QuoteDrivenFillModel
from tengine.engine.slippage import NoSlippage, SpreadImpactSlippage
from tengine.oms.order import Order
from tests.support import AAPL, order, quote, trade


@pytest.fixture
def model() -> QuoteDrivenFillModel:
    """Slippage off, so these tests assert matching behaviour rather than pricing."""
    return QuoteDrivenFillModel(slippage=NoSlippage())


def booked(*orders: Order) -> OrderBook:
    book = OrderBook(AAPL)
    for entry in orders:
        book.add(entry)
    return book


def filled(result: MatchResult) -> list[tuple[str, str, str]]:
    return [(str(f.order_id), str(f.price), str(f.quantity)) for f in result.fills]


class TestMarketOrders:
    def test_a_buy_fills_at_the_ask(self, model: QuoteDrivenFillModel) -> None:
        """Never at the last price, never at the mid, never at the bid."""
        book = booked(order("o1", OrderType.MARKET, side=Side.BUY, quantity=10))
        result = model.on_market_event(quote(1, "99.00", "101.00"), book)
        assert filled(result) == [("o1", "101", "10")]

    def test_a_sell_fills_at_the_bid(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.MARKET, side=Side.SELL, quantity=10))
        result = model.on_market_event(quote(1, "99.00", "101.00"), book)
        assert filled(result) == [("o1", "99", "10")]

    def test_a_market_order_never_fills_on_a_bare_print(self, model: QuoteDrivenFillModel) -> None:
        """The headline discipline: a print says where a trade happened, not what is
        offered to *you*. Filling market orders from prints is how simulators lie."""
        book = booked(order("o1", OrderType.MARKET, quantity=10))
        result = model.on_market_event(trade(1, "100.00", 500), book)
        assert result.fills == ()
        assert len(book) == 1, "the order must still be working"

    def test_size_caps_the_fill(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.MARKET, quantity=500))
        result = model.on_market_event(quote(1, "99.00", "101.00", ask_size=120), book)
        assert filled(result) == [("o1", "101", "120")]

    def test_liquidity_is_shared_not_duplicated(self, model: QuoteDrivenFillModel) -> None:
        """Two orders cannot each take the full displayed size."""
        book = booked(
            order("first", OrderType.MARKET, quantity=80, arrival=1),
            order("second", OrderType.MARKET, quantity=80, arrival=2),
        )
        result = model.on_market_event(quote(1, "99.00", "101.00", ask_size=100), book)
        assert filled(result) == [("first", "101", "80"), ("second", "101", "20")]

    def test_impact_for_later_orders_uses_only_remaining_quote_capacity(self) -> None:
        model = QuoteDrivenFillModel(
            slippage=SpreadImpactSlippage(base_bps=0, impact_bps=100, per_unit=Price.zero())
        )
        book = booked(
            order("first", OrderType.MARKET, side=Side.BUY, quantity=50, arrival=1),
            order("second", OrderType.MARKET, side=Side.BUY, quantity=50, arrival=2),
        )
        result = model.on_market_event(
            quote(1, "99", "100", ask_size=100),
            book,
        )
        assert filled(result) == [
            ("first", "100.5", "50"),
            ("second", "101", "50"),
        ]

    def test_buys_and_sells_draw_on_separate_pools(self, model: QuoteDrivenFillModel) -> None:
        """A buy consumes offered size; a sell consumes bid size. They do not compete."""
        book = booked(
            order("buy", OrderType.MARKET, side=Side.BUY, quantity=100),
            order("sell", OrderType.MARKET, side=Side.SELL, quantity=100),
        )
        result = model.on_market_event(
            quote(1, "99.00", "101.00", bid_size=100, ask_size=100), book
        )
        assert filled(result) == [("buy", "101", "100"), ("sell", "99", "100")]

    def test_market_orders_take_priority_over_limits(self, model: QuoteDrivenFillModel) -> None:
        """Crossing unconditionally beats naming a price, as at a real venue."""
        book = booked(
            order("limit", OrderType.LIMIT, limit="105.00", arrival=1),
            order("market", OrderType.MARKET, arrival=2),
        )
        result = model.on_market_event(quote(1, "99.00", "101.00", ask_size=10), book)
        assert [name for name, _, _ in filled(result)] == ["market"]


class TestLimitOrders:
    def test_a_print_at_the_limit_does_not_fill(self, model: QuoteDrivenFillModel) -> None:
        """At your own price you are behind the queue, and nothing here simulates
        queue position. Filling would be an unearned assumption."""
        book = booked(order("o1", OrderType.LIMIT, side=Side.BUY, limit="100.00"))
        assert model.on_market_event(trade(1, "100.00", 500), book).fills == ()

    def test_a_print_through_the_limit_does_not_fill(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.LIMIT, side=Side.BUY, limit="100.00", quantity=10))
        result = model.on_market_event(trade(1, "99.99", 500), book)
        assert result.is_empty
        assert len(book) == 1

    def test_a_sell_limit_never_fills_from_a_trade_print(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.LIMIT, side=Side.SELL, limit="100.00", quantity=10))
        assert model.on_market_event(trade(1, "100.00", 500), book).is_empty
        assert model.on_market_event(trade(2, "100.01", 500), book).is_empty
        assert len(book) == 1

    def test_a_marketable_limit_fills_against_the_quote(self, model: QuoteDrivenFillModel) -> None:
        """A buy limit above the ask is crossing the spread and fills at the ask."""
        book = booked(order("o1", OrderType.LIMIT, limit="102.00", quantity=10))
        result = model.on_market_event(quote(1, "99.00", "101.00"), book)
        assert filled(result) == [("o1", "101", "10")]

    def test_an_unmarketable_limit_rests(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.LIMIT, limit="98.00", quantity=10))
        assert model.on_market_event(quote(1, "99.00", "101.00"), book).fills == ()

    def test_trade_print_does_not_fill_or_consume_size_from_resting_limits(
        self, model: QuoteDrivenFillModel
    ) -> None:
        book = booked(
            order("a", OrderType.LIMIT, limit="101.00", quantity=80, arrival=1),
            order("b", OrderType.LIMIT, limit="101.00", quantity=80, arrival=2),
        )
        result = model.on_market_event(trade(1, "100.00", 100), book)
        assert result.is_empty
        assert len(book) == 2

    def test_the_more_aggressive_limit_is_filled_first_on_a_quote(
        self, model: QuoteDrivenFillModel
    ) -> None:
        book = booked(
            order("near", OrderType.LIMIT, limit="100.50", quantity=100, arrival=1),
            order("far", OrderType.LIMIT, limit="105.00", quantity=100, arrival=2),
        )
        result = model.on_market_event(quote(1, "99.00", "100.00", ask_size=100), book)
        assert filled(result) == [("far", "100", "100")]

    def test_slippage_never_breaches_the_limit(self) -> None:
        """The limit is a hard contract: a fill through it would be a fabricated price."""
        aggressive = QuoteDrivenFillModel(
            slippage=SpreadImpactSlippage(base_bps=500, impact_bps=0, per_unit=Price.zero())
        )
        book = booked(order("o1", OrderType.LIMIT, limit="101.00", quantity=10))
        result = aggressive.on_market_event(quote(1, "99.00", "101.00"), book)
        assert filled(result) == [("o1", "101", "10")]

    def test_unfilled_fok_does_not_block_an_eligible_protection_sibling(
        self, model: QuoteDrivenFillModel
    ) -> None:
        from dataclasses import replace

        from tengine.core.events import PositionId

        position_id = PositionId("oco-position")
        group_id = "oco-group"
        book = booked(
            replace(
                order(
                    "large-fok",
                    OrderType.LIMIT,
                    side=Side.SELL,
                    limit="90",
                    quantity=100,
                    tif=TimeInForce.FOK,
                    arrival=1,
                ),
                position_id=position_id,
                protection_group_id=group_id,
            ),
            replace(
                order(
                    "small-tp",
                    OrderType.LIMIT,
                    side=Side.SELL,
                    limit="95",
                    quantity=10,
                    arrival=2,
                ),
                position_id=position_id,
                protection_group_id=group_id,
            ),
        )
        result = model.on_market_event(
            quote(1, "100", "101", bid_size=10),
            book,
        )
        assert filled(result) == [("small-tp", "100", "10")]

    def test_an_untriggered_stop_limit_does_not_fill_as_a_limit(
        self, model: QuoteDrivenFillModel
    ) -> None:
        """This buy stop-limit's limit of 97 is through a print at 96, so treating it
        as a plain limit order would fill it. It must not: its stop of 98 has not been
        reached, so the order is not live at all."""
        book = booked(order("o1", OrderType.STOP_LIMIT, stop="98.00", limit="97.00"))
        result = model.on_market_event(trade(1, "96.00", 500), book)
        assert result.triggers == ()
        assert result.fills == ()


class TestStops:
    def test_a_sell_stop_fires_when_the_bid_falls_to_it(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.STOP, side=Side.SELL, stop="98.00"))
        result = model.on_market_event(quote(1, "98.00", "98.10"), book)
        assert [(str(t.order_id), str(t.trigger_price)) for t in result.triggers] == [("o1", "98")]

    def test_a_buy_stop_fires_when_the_ask_rises_to_it(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.STOP, side=Side.BUY, stop="102.00"))
        result = model.on_market_event(quote(1, "101.90", "102.00"), book)
        assert [str(t.order_id) for t in result.triggers] == ["o1"]

    def test_a_stop_does_not_fire_short_of_its_price(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.STOP, side=Side.SELL, stop="98.00"))
        assert model.on_market_event(quote(1, "98.01", "98.10"), book).triggers == ()

    def test_a_gap_reports_the_price_that_actually_crossed(
        self, model: QuoteDrivenFillModel
    ) -> None:
        """On a gap the trigger price is well through the stop, and that gap is the
        trader's loss. Reporting the stop price instead would hide it."""
        book = booked(order("o1", OrderType.STOP, side=Side.SELL, stop="98.00"))
        result = model.on_market_event(quote(1, "90.00", "90.10"), book)
        assert str(result.triggers[0].trigger_price) == "90"

    def test_a_triggered_stop_fills_on_the_same_quote(self, model: QuoteDrivenFillModel) -> None:
        """Trigger and fill are one event: the quote that fires the stop is also the
        quote it takes liquidity from."""
        book = booked(order("o1", OrderType.STOP, side=Side.SELL, stop="98.00", quantity=10))
        result = model.on_market_event(quote(1, "97.00", "97.10"), book)
        assert len(result.triggers) == 1
        assert filled(result) == [("o1", "97", "10")]

    def test_a_stop_triggered_by_a_print_waits_for_a_quote(
        self, model: QuoteDrivenFillModel
    ) -> None:
        """It becomes a market order, and market orders do not fill on prints."""
        book = booked(order("o1", OrderType.STOP, side=Side.SELL, stop="98.00"))
        result = model.on_market_event(trade(1, "97.00", 500), book)
        assert result.triggers == ()
        assert result.fills == ()
        assert len(book) == 1, "a print cannot supply the executable quote needed by a stop"

    def test_a_stop_limit_does_not_trigger_from_a_trade_print(
        self, model: QuoteDrivenFillModel
    ) -> None:
        book = booked(
            order(
                "o1",
                OrderType.STOP_LIMIT,
                side=Side.SELL,
                stop="98.00",
                limit="96.00",
                quantity=10,
            )
        )
        result = model.on_market_event(trade(1, "97.00", 500), book)
        assert result.triggers == ()
        assert result.fills == ()
        assert len(book) == 1, "a stop-limit remains pending until a two-sided quote triggers it"

    def test_a_stop_limit_that_gaps_past_its_limit_does_not_fill(
        self, model: QuoteDrivenFillModel
    ) -> None:
        """The protection a stop-limit buys, and the risk it carries: no fill at all."""
        book = booked(
            order("o1", OrderType.STOP_LIMIT, side=Side.SELL, stop="98.00", limit="97.00")
        )
        result = model.on_market_event(quote(1, "90.00", "90.10"), book)
        assert len(result.triggers) == 1
        assert result.fills == ()


class TestTimeInForce:
    def test_fill_or_kill_refuses_a_partial(self, model: QuoteDrivenFillModel) -> None:
        """A partial is not a smaller success -- it is a failure, and must not reach
        the book as one."""
        book = booked(order("o1", OrderType.MARKET, quantity=500, tif=TimeInForce.FOK))
        assert model.on_market_event(quote(1, "99.00", "101.00", ask_size=100), book).fills == ()

    def test_fill_or_kill_takes_a_complete_fill(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.MARKET, quantity=100, tif=TimeInForce.FOK))
        result = model.on_market_event(quote(1, "99.00", "101.00", ask_size=100), book)
        assert filled(result) == [("o1", "101", "100")]

    def test_immediate_or_cancel_accepts_a_partial(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.MARKET, quantity=500, tif=TimeInForce.IOC))
        result = model.on_market_event(quote(1, "99.00", "101.00", ask_size=100), book)
        assert filled(result) == [("o1", "101", "100")]


class TestModelContract:
    def test_the_model_does_not_mutate_the_book(self, model: QuoteDrivenFillModel) -> None:
        """Purity is what makes the golden fixtures possible: no setup, no teardown."""
        book = booked(order("o1", OrderType.MARKET, quantity=10))
        before = book.working()
        model.on_market_event(quote(1, "99.00", "101.00"), book)
        assert book.working() == before

    def test_repeated_calls_return_the_same_answer(self, model: QuoteDrivenFillModel) -> None:
        book = booked(order("o1", OrderType.MARKET, quantity=10))
        event = quote(1, "99.00", "101.00")
        assert model.on_market_event(event, book) == model.on_market_event(event, book)

    def test_an_empty_book_produces_nothing(self, model: QuoteDrivenFillModel) -> None:
        result = model.on_market_event(quote(1, "99.00", "101.00"), OrderBook(AAPL))
        assert result.is_empty

    def test_unsupported_events_are_rejected_loudly(self, model: QuoteDrivenFillModel) -> None:
        with pytest.raises(TypeError, match="unsupported market event"):
            model.on_market_event("not an event", OrderBook(AAPL))  # type: ignore[arg-type]

    def test_it_satisfies_the_protocol(self, model: QuoteDrivenFillModel) -> None:
        assert isinstance(model, FillModel)

    def test_results_are_value_objects(self) -> None:
        one = Fill(order_id=OrderId("o1"), price=Price.parse("1"), quantity=Quantity.from_int(1))
        two = Fill(order_id=OrderId("o1"), price=Price.parse("1"), quantity=Quantity.from_int(1))
        assert one == two
