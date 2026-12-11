"""Invariants the matching engine must hold for sequences nobody thought of.

The engine's existing property suite drives a *single* account, so nothing in it ever
crosses. These sessions draw from three accounts specifically so orders meet each
other, and then assert the four things a participant in a real venue is entitled to
assume: that a trade has two equal sides, that nobody trades with themselves, that no
order is filled beyond its size, and that the book is never left in a state where two
different accounts could have traded and did not.

The last one is the real prize. A matching engine that quietly leaves a crossed book is
one whose fills depend on the order events happened to arrive in, which is exactly the
class of bug that is impossible to reproduce from a bug report.
"""

from __future__ import annotations

from collections import defaultdict

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tengine.core.events import (
    AccountId,
    Event,
    FundsDeposited,
    InstrumentId,
    MarketQuote,
    MarketTrade,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
    TradeExecuted,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import ZeroFees
from tengine.engine.matching import PriceTimeMatcher
from tengine.engine.state import EngineState
from tengine.ledger.accounts import LedgerAccount
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.ledger.entries import fill_idempotency_key
from tengine.oms.order import Order

AAPL = InstrumentId("AAPL")
ACCOUNTS = [AccountId("acct-a"), AccountId("acct-b"), AccountId("acct-c")]
TICK = 10_000_000  # 0.01 at scale 9
ONE_SHOT = frozenset({TimeInForce.IOC, TimeInForce.FOK})

# A narrow band, on tick boundaries, so orders genuinely meet. Uniformly random money
# would put every order out of reach of every other and the suite would pass by doing
# nothing at all.
raw_prices = st.integers(min_value=9_900, max_value=10_100).map(lambda ticks: ticks * TICK)
prices = raw_prices.map(Price)
quantities = st.integers(min_value=1, max_value=200).map(Quantity.from_int)

CONFIGURED = settings(
    max_examples=200,
    deadline=None,  # CI machines stall; a slow example is not a failing one.
    suppress_health_check=[HealthCheck.too_slow],
)


@st.composite
def submissions(draw: st.DrawFn, order_id: str) -> OrderSubmitted:
    order_type = draw(st.sampled_from(OrderType))
    needs_limit = order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
    needs_stop = order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
    return OrderSubmitted(
        ts_ns=draw(st.integers(min_value=0, max_value=1_000)),
        account_id=draw(st.sampled_from(ACCOUNTS)),
        order_id=OrderId(order_id),
        instrument_id=AAPL,
        side=draw(st.sampled_from(Side)),
        order_type=order_type,
        quantity=draw(quantities),
        time_in_force=draw(st.sampled_from(TimeInForce)),
        limit_price=draw(prices) if needs_limit else None,
        stop_price=draw(prices) if needs_stop else None,
    )


@st.composite
def market_events(draw: st.DrawFn) -> MarketQuote | MarketTrade:
    ts_ns = draw(st.integers(min_value=1_000, max_value=100_000))
    if draw(st.booleans()):
        bid_raw = draw(raw_prices)
        spread = draw(st.integers(min_value=1, max_value=10)) * TICK
        return MarketQuote(
            ts_ns=ts_ns,
            instrument_id=AAPL,
            bid=Price(bid_raw),
            ask=Price(bid_raw + spread),
            bid_size=draw(quantities),
            ask_size=draw(quantities),
        )
    return MarketTrade(ts_ns=ts_ns, instrument_id=AAPL, price=draw(prices), size=draw(quantities))


@st.composite
def sessions(draw: st.DrawFn) -> list[Event]:
    """Orders from several accounts, interleaved with market events."""
    count = draw(st.integers(min_value=2, max_value=8))
    events: list[Event] = [draw(submissions(f"o{i}")) for i in range(count)]
    events.extend(draw(st.lists(market_events(), max_size=8)))
    return events


def run(events: list[Event]) -> tuple[EngineState, list[Event]]:
    # This property suite verifies the internal matcher, so opt in explicitly.
    engine = EngineState(fee_model=ZeroFees(), matcher=PriceTimeMatcher())
    produced: list[Event] = []
    for event in events:
        produced.extend(engine.apply(event))
    return engine, produced


def crosses(produced: list[Event]) -> list[tuple[TradeExecuted, OrderFilled, OrderFilled]]:
    """Every print with the two fills that belong to it.

    Grouping by position is legitimate rather than fragile: the engine emits exactly
    ``(print, maker fill, taker fill)`` per cross and a test in ``test_engine_matching``
    pins that. Reconstructing the pairing any other way would be reimplementing the
    thing under test.
    """
    found: list[tuple[TradeExecuted, OrderFilled, OrderFilled]] = []
    for index, event in enumerate(produced):
        if not isinstance(event, TradeExecuted):
            continue
        maker, taker = produced[index + 1], produced[index + 2]
        assert isinstance(maker, OrderFilled), "a print must be followed by two fills"
        assert isinstance(taker, OrderFilled)
        found.append((event, maker, taker))
    return found


class TestATradeHasTwoEqualSides:
    @CONFIGURED
    @given(sessions())
    def test_both_fills_match_the_print(self, events: list[Event]) -> None:
        """If these could disagree, one account would book a size or a price the other
        never traded at, and the ledger would be wrong on one side only."""
        _, produced = run(events)
        for printed, maker, taker in crosses(produced):
            assert maker.price == printed.price == taker.price
            assert maker.quantity == printed.quantity == taker.quantity
            assert {maker.side, taker.side} == {Side.BUY, Side.SELL}
            assert taker.side is printed.aggressor

    @CONFIGURED
    @given(sessions())
    def test_internal_crosses_net_to_zero(self, events: list[Event]) -> None:
        """Users trading with each other create no net position. Only the outside
        market can, because only it is a counterparty outside the system."""
        _, produced = run(events)
        net = Quantity.zero()
        for _, maker, taker in crosses(produced):
            for fill in (maker, taker):
                net = net + fill.quantity if fill.side.is_buy else net - fill.quantity
        assert net == Quantity.zero()


class TestNobodyTradesWithThemselves:
    @CONFIGURED
    @given(sessions())
    def test_no_cross_joins_one_account_to_itself(self, events: list[Event]) -> None:
        """A wash trade: no economic change, two sets of fees, inflated volume."""
        _, produced = run(events)
        for _, maker, taker in crosses(produced):
            assert maker.account_id != taker.account_id


class TestNoOrderIsOverfilled:
    @CONFIGURED
    @given(sessions())
    def test_fills_never_exceed_the_order(self, events: list[Event]) -> None:
        submitted = {str(e.order_id): e.quantity for e in events if isinstance(e, OrderSubmitted)}
        totals: defaultdict[str, Quantity] = defaultdict(Quantity.zero)

        _, produced = run(events)
        for fill in produced:
            if isinstance(fill, OrderFilled):
                totals[str(fill.order_id)] = totals[str(fill.order_id)] + fill.quantity

        for order_id, filled in totals.items():
            assert filled <= submitted[order_id]


class TestTheBookIsNeverLeftCrossed:
    @CONFIGURED
    @given(sessions())
    def test_no_two_accounts_are_left_able_to_trade(self, events: list[Event]) -> None:
        """The invariant that makes fills independent of arrival order.

        Two exclusions, both deliberate. One-shot orders are skipped because the matcher
        refuses to let anyone hit them -- they sit in the book only because this
        simulator observes the outside market at discrete events. Same-account pairs are
        skipped because self-match prevention is *supposed* to leave that cross standing;
        resolving it would be the wash trade the rule exists to prevent.
        """
        engine, _ = run(events)
        resting = [
            order
            for order in engine.working_orders()
            if order.rests_on_book and order.time_in_force not in ONE_SHOT
        ]
        bids = [o for o in resting if o.side.is_buy]
        asks = [o for o in resting if not o.side.is_buy]

        for bid in bids:
            for ask in asks:
                if bid.account_id == ask.account_id:
                    continue
                assert not _would_trade(bid, ask), (
                    f"{bid.order_id} bids {bid.limit_price} while {ask.order_id} offers "
                    f"{ask.limit_price}: these two should already have traded"
                )


def _would_trade(bid: Order, ask: Order) -> bool:
    bid_price, ask_price = bid.effective_limit, ask.effective_limit
    assert bid_price is not None and ask_price is not None  # both rest on the book
    return bid_price >= ask_price


class TestIdentifiersStayUnique:
    @CONFIGURED
    @given(sessions())
    def test_fill_and_trade_ids_are_never_reused(self, events: list[Event]) -> None:
        """A reused fill id is silently absorbed by the ledger's idempotency key, so the
        second fill would simply never post and the books would drift with no error."""
        _, produced = run(events)
        fill_ids = [str(e.fill_id) for e in produced if isinstance(e, OrderFilled)]
        trade_ids = [str(e.trade_id) for e in produced if isinstance(e, TradeExecuted)]
        assert len(fill_ids) == len(set(fill_ids))
        assert len(trade_ids) == len(set(trade_ids))


class TestTheBooksSurviveCrossing:
    @CONFIGURED
    @given(sessions())
    def test_cash_moves_from_one_user_to_the_other_and_nowhere_else(
        self, events: list[Event]
    ) -> None:
        """The property that makes an internal cross different from an external fill.

        When the counterparty is the outside market, cash leaves the system and there is
        nothing to compare it against. When it is another user, the two cash movements
        must be exactly equal and opposite -- the buyer's debit is the seller's credit,
        to the last unit at scale 9. Anything else is money created or destroyed between
        two accounts of the same ledger, which is the one failure a double-entry system
        exists to make impossible.
        """
        engine = EngineState(fee_model=ZeroFees(), matcher=PriceTimeMatcher())
        books = Bookkeeper()
        for account in ACCOUNTS:
            books.apply(
                FundsDeposited(
                    ts_ns=0, account_id=account, amount=Money.parse("1000000"), reference="opening"
                )
            )

        posted: dict[str, Money] = {}
        produced: list[Event] = []
        for event in events:
            outcome = engine.apply(event)
            produced.extend(outcome)
            for transaction in [*books.apply(event), *books.apply_all(outcome)]:
                posted[transaction.idempotency_key] = transaction.net(LedgerAccount.CASH)

        for _, maker, taker in crosses(produced):
            maker_cash = posted[fill_idempotency_key(maker.fill_id)]
            taker_cash = posted[fill_idempotency_key(taker.fill_id)]
            assert maker_cash == -taker_cash, (
                f"a cross moved {maker_cash} out of one account and {taker_cash} into "
                f"the other; the two sides of one trade must agree exactly"
            )
