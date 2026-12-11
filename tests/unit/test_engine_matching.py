"""The engine's half of the matching engine: applying what the matcher describes.

``test_matching.py`` pins the matcher's arithmetic against a hand-built book. These
drive whole events through ``EngineState`` instead, because the questions here are
about the seam: what gets emitted, in what order, and whether a journal containing
crosses still replays into an identical engine.
"""

from __future__ import annotations

import pytest

from tengine.core.events import (
    Event,
    OrderFilled,
    OrderId,
    OrderType,
    Side,
    TimeInForce,
    TradeExecuted,
)
from tengine.core.fixed import Price, Quantity
from tengine.engine.fees import ZeroFees
from tengine.engine.fills import QuoteDrivenFillModel
from tengine.engine.matching import NoCrossing, PriceTimeMatcher
from tengine.engine.slippage import NoSlippage
from tengine.engine.state import EngineState
from tests.support import AAPL, ALICE, BOB, MSFT, quote, submit, trade


@pytest.fixture
def engine() -> EngineState:
    """Slippage off, so a price in an assertion below came from a maker, not a model."""
    return EngineState(
        QuoteDrivenFillModel(slippage=NoSlippage()),
        fee_model=ZeroFees(),
        matcher=PriceTimeMatcher(),
    )


def kinds(events: list[Event]) -> list[str]:
    return [type(e).__name__ for e in events]


def only[E: Event](events: list[Event], kind: type[E]) -> E:
    matches = [e for e in events if isinstance(e, kind)]
    assert len(matches) == 1, f"expected exactly one {kind.__name__}, got {kinds(events)}"
    return matches[0]


def rest(order_id: str, side: Side, price: str, quantity: int, *, ts: int, account: str) -> Event:
    return submit(
        ts,
        order_id,
        OrderType.LIMIT,
        side=side,
        limit=price,
        quantity=quantity,
        account=account,  # type: ignore[arg-type]
    )


class TestCrossingOnArrival:
    def test_two_accounts_cross(self, engine: EngineState) -> None:
        """The Phase 7 acceptance criterion, in four lines."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        assert kinds(produced) == ["OrderAccepted", "TradeExecuted", "OrderFilled", "OrderFilled"]

    def test_the_taker_gets_price_improvement(self, engine: EngineState) -> None:
        """A bid of 101 crossing a resting ask of 100 pays 100 -- the maker's price,
        which is the whole economic point of having rested an order."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        fills = [e for e in produced if isinstance(e, OrderFilled)]
        assert [str(f.price) for f in fills] == ["100", "100"]

    def test_both_sides_are_filled_for_the_same_size(self, engine: EngineState) -> None:
        """One cross, two beneficiaries. If these could disagree the ledger would too."""
        engine.apply(rest("ask", Side.SELL, "100", 20, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        fills = [e for e in produced if isinstance(e, OrderFilled)]
        assert {str(f.quantity) for f in fills} == {"20"}
        assert {f.side for f in fills} == {Side.BUY, Side.SELL}

    def test_the_print_carries_no_account(self, engine: EngineState) -> None:
        """A tape is public. ``api/ws.py`` broadcasts on exactly this basis, so a trade
        record holding either party would leak one account's activity to every socket."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        printed = only(produced, TradeExecuted)
        assert not hasattr(printed, "account_id")
        assert printed.aggressor is Side.BUY
        assert printed.price == Price.parse("100")
        assert printed.quantity == Quantity.from_int(50)

    def test_the_maker_is_filled_before_the_taker(self, engine: EngineState) -> None:
        """A fixed order is what keeps the journal byte-comparable across runs."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        fills = [e for e in produced if isinstance(e, OrderFilled)]
        assert [str(f.order_id) for f in fills] == ["ask", "bid"]
        assert [str(f.fill_id) for f in fills] == ["fill-1", "fill-2"]

    def test_acceptance_precedes_the_fill(self, engine: EngineState) -> None:
        """The order was on the book, and then it traded. That is the sequence."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        assert kinds(produced)[0] == "OrderAccepted"

    def test_a_partial_cross_leaves_the_remainder_working(self, engine: EngineState) -> None:
        engine.apply(rest("ask", Side.SELL, "100", 20, ts=1, account=BOB))
        engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))

        resting = engine.order(OrderId("bid"))
        assert resting is not None
        assert resting.leaves_quantity == Quantity.from_int(30)
        assert engine.order(OrderId("ask")) is None, "a filled order leaves the book"

    def test_an_account_does_not_cross_with_itself(self, engine: EngineState) -> None:
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=ALICE))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        assert kinds(produced) == ["OrderAccepted"]

    def test_a_market_order_sweeps_the_book_once_a_price_is_known(
        self, engine: EngineState
    ) -> None:
        engine.apply(quote(1, "99", "101"))
        engine.apply(rest("ask", Side.SELL, "100", 30, ts=2, account=BOB))
        produced = engine.apply(
            submit(3, "mkt", OrderType.MARKET, side=Side.BUY, quantity=30, account=ALICE)
        )
        assert only(produced, TradeExecuted).price == Price.parse("100")

    def test_a_market_order_waits_when_nothing_prices_the_instrument(
        self, engine: EngineState
    ) -> None:
        """No quote, no print, no idea what fair is. The collar has nothing to work
        from, so the order waits for the market rather than guessing."""
        engine.apply(rest("ask", Side.SELL, "500", 30, ts=1, account=BOB))
        produced = engine.apply(
            submit(2, "mkt", OrderType.MARKET, side=Side.BUY, quantity=30, account=ALICE)
        )
        assert kinds(produced) == ["OrderAccepted"]


class TestCrossingAfterATrigger:
    def test_a_triggered_stop_limit_crosses_the_book(self, engine: EngineState) -> None:
        """A trigger is the one way a market event can leave the internal book crossed,
        so it is the one place a re-match after the fact is needed."""
        engine.apply(rest("ask", Side.SELL, "103", 50, ts=1, account=BOB))
        engine.apply(
            submit(
                2,
                "stop",
                OrderType.STOP_LIMIT,
                side=Side.BUY,
                stop="102",
                limit="104",
                quantity=50,
                account=ALICE,
            )
        )
        produced = engine.apply(quote(3, "102.40", "102.50", bid_size=0, ask_size=0))

        assert "OrderTriggered" in kinds(produced)
        assert only(produced, TradeExecuted).price == Price.parse("103")

    def test_an_untriggered_stop_stays_invisible(self, engine: EngineState) -> None:
        """Stops filling before they fire is the classic bug this guards."""
        engine.apply(rest("ask", Side.SELL, "103", 50, ts=1, account=BOB))
        produced = engine.apply(
            submit(
                2,
                "stop",
                OrderType.STOP_LIMIT,
                side=Side.BUY,
                stop="200",
                limit="204",
                quantity=50,
                account=ALICE,
            )
        )
        assert kinds(produced) == ["OrderAccepted"]


class TestDeterminism:
    def test_a_journal_with_crosses_replays_identically(self, engine: EngineState) -> None:
        """The event-sourcing claim, extended to the matcher."""
        inputs: list[Event] = [
            rest("ask", Side.SELL, "100", 50, ts=1, account=BOB),
            rest("bid", Side.BUY, "101", 80, ts=2, account=ALICE),
            quote(3, "99", "101"),
        ]
        journal: list[Event] = []
        for event in inputs:
            journal.append(event)
            journal.extend(engine.apply(event))

        replayed = EngineState(
            QuoteDrivenFillModel(slippage=NoSlippage()),
            fee_model=ZeroFees(),
            matcher=PriceTimeMatcher(),
        )
        regenerated = replayed.apply_all(journal)

        assert regenerated == [e for e in journal if e not in inputs]
        assert replayed.to_snapshot() == engine.to_snapshot()

    def test_trade_ids_survive_a_snapshot(self, engine: EngineState) -> None:
        """A reset counter would reissue trade-1 and make the tape ambiguous."""
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))

        restored = EngineState(
            QuoteDrivenFillModel(slippage=NoSlippage()),
            fee_model=ZeroFees(),
            matcher=PriceTimeMatcher(),
        )
        restored.restore(engine.to_snapshot())
        restored.apply(rest("ask2", Side.SELL, "100", 10, ts=3, account=BOB))
        produced = restored.apply(rest("bid2", Side.BUY, "101", 10, ts=4, account=ALICE))
        assert str(only(produced, TradeExecuted).trade_id) == "trade-2"


class TestSelectingTheModel:
    def test_crossing_can_be_switched_off(self) -> None:
        """Phase 1's behaviour stays selectable, which is what lets a golden-fixture
        diff be attributed to one of the two liquidity sources."""
        engine = EngineState(QuoteDrivenFillModel(slippage=NoSlippage()), matcher=NoCrossing())
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        assert kinds(produced) == ["OrderAccepted"]

    def test_the_default_engine_does_not_cross(self) -> None:
        """Internal matching is opt-in; a plain EngineState keeps Phase 1 semantics."""
        engine = EngineState()
        engine.apply(rest("ask", Side.SELL, "100", 50, ts=1, account=BOB))
        produced = engine.apply(rest("bid", Side.BUY, "101", 50, ts=2, account=ALICE))
        assert isinstance(engine.matcher, NoCrossing)
        assert kinds(produced) == ["OrderAccepted"]


class TestDepth:
    def test_a_level_is_aggregated(self, engine: EngineState) -> None:
        engine.apply(rest("a", Side.BUY, "99", 10, ts=1, account=ALICE))
        engine.apply(rest("b", Side.BUY, "99", 15, ts=2, account=BOB))
        engine.apply(rest("c", Side.SELL, "101", 5, ts=3, account=ALICE))

        depth = engine.depth(AAPL)
        assert [(str(x.price), str(x.quantity), x.orders) for x in depth.bids] == [("99", "25", 2)]
        assert [(str(x.price), str(x.quantity), x.orders) for x in depth.asks] == [("101", "5", 1)]

    def test_levels_are_best_first(self, engine: EngineState) -> None:
        engine.apply(rest("low", Side.BUY, "98", 10, ts=1, account=ALICE))
        engine.apply(rest("high", Side.BUY, "99", 10, ts=2, account=ALICE))
        engine.apply(rest("far", Side.SELL, "103", 10, ts=3, account=ALICE))
        engine.apply(rest("near", Side.SELL, "102", 10, ts=4, account=ALICE))

        depth = engine.depth(AAPL)
        assert [str(x.price) for x in depth.bids] == ["99", "98"]
        assert [str(x.price) for x in depth.asks] == ["102", "103"]

    def test_one_shot_orders_are_hidden(self, engine: EngineState) -> None:
        """An IOC in the book is a queueing artifact, not an offer -- the matcher will
        not let anyone hit it, so showing it would advertise depth that is not there."""
        engine.apply(
            submit(
                1,
                "ioc",
                OrderType.LIMIT,
                side=Side.BUY,
                limit="99",
                quantity=10,
                tif=TimeInForce.IOC,
            )
        )
        assert engine.depth(AAPL).is_empty

    def test_only_the_unfilled_remainder_is_shown(self, engine: EngineState) -> None:
        engine.apply(rest("ask", Side.SELL, "100", 20, ts=1, account=BOB))
        engine.apply(rest("bid", Side.BUY, "100", 50, ts=2, account=ALICE))
        assert [str(x.quantity) for x in engine.depth(AAPL).bids] == ["30"]

    def test_the_ladder_is_capped(self, engine: EngineState) -> None:
        for index in range(5):
            engine.apply(rest(f"o{index}", Side.BUY, f"9{index}", 1, ts=index + 1, account=ALICE))
        assert len(engine.depth(AAPL, levels=3).bids) == 3

    def test_an_unknown_instrument_is_empty(self, engine: EngineState) -> None:
        assert engine.depth(MSFT).is_empty


class TestTheReferencePrice:
    def test_the_quote_mid_comes_first(self, engine: EngineState) -> None:
        engine.apply(quote(1, "99", "101"))
        assert engine.reference_price(AAPL) == Price.parse("100")

    def test_a_print_is_the_fallback(self, engine: EngineState) -> None:
        """Weaker evidence than a live quote -- someone paid it at some past moment --
        but real, and better than refusing every market order for want of a bid."""
        engine.apply(trade(1, "100.25", 10))
        assert engine.last_trade(AAPL) == Price.parse("100.25")
        assert engine.reference_price(AAPL) == Price.parse("100.25")

    def test_with_nothing_seen_there_is_none(self, engine: EngineState) -> None:
        assert engine.reference_price(AAPL) is None
        assert engine.last_trade(AAPL) is None

    def test_prints_survive_a_snapshot(self, engine: EngineState) -> None:
        engine.apply(trade(1, "100.25", 10))
        restored = EngineState(fee_model=ZeroFees())
        restored.restore(engine.to_snapshot())
        assert restored.reference_price(AAPL) == Price.parse("100.25")
