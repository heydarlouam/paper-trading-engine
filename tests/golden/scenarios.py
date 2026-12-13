"""The scripted event sequences behind the golden fixtures.

Each scenario is a named list of *input* events. Running it through a default
``EngineState`` produces the output recorded in ``fixtures/<name>.expected.jsonl``.
Both halves are committed: ``regenerate.py`` writes them, the test suite reads them
back, and a diff in either file is a behaviour change someone has to justify.

Every scenario uses the **default** engine configuration -- ``QuoteDrivenFillModel``
with ``SpreadImpactSlippage`` -- deliberately. Unit tests switch slippage off to isolate
matching logic; these do not, because the point of a golden suite is to pin the whole
fill path including the prices it produces. When a slippage constant changes, these
fixtures are supposed to churn, and reviewing that churn is how the change gets seen.
"""

from __future__ import annotations

from tengine.core.events import Event, OrderType, Side, TimeInForce
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tests.support import AAPL, ALICE, BOB, cancel, quote, submit, trade


def market_orders() -> list[Event]:
    """Market orders take the far touch, capped by displayed size, never on a print."""
    return [
        submit(1_000, "buy-large", OrderType.MARKET, side=Side.BUY, quantity=250),
        # A print alone gives no bid/ask, so nothing fills here.
        trade(1_100, "100.00", 500),
        # Three quotes, each offering less than the order needs.
        quote(2_000, "99.98", "100.02", bid_size=100, ask_size=100),
        quote(3_000, "99.99", "100.03", bid_size=100, ask_size=100),
        quote(4_000, "100.00", "100.04", bid_size=100, ask_size=100),
        # A sell takes the bid.
        submit(5_000, "sell-small", OrderType.MARKET, side=Side.SELL, quantity=40),
        quote(6_000, "100.01", "100.05", bid_size=500, ask_size=500),
    ]


def limit_orders() -> list[Event]:
    """Limit orders fill only when the executable Bid/Ask reaches their price."""
    return [
        submit(1_000, "bid-100", OrderType.LIMIT, side=Side.BUY, limit="100.00", quantity=50),
        submit(1_100, "bid-101", OrderType.LIMIT, side=Side.BUY, limit="101.00", quantity=50),
        submit(1_200, "ask-105", OrderType.LIMIT, side=Side.SELL, limit="105.00", quantity=50),
        # Trade prints at and through the bids are informational, not executable quotes.
        trade(2_000, "100.00", 500),
        trade(3_000, "99.99", 60),
        # The Ask reaches both buy limits; price priority fills the more aggressive first.
        quote(4_000, "99.99", "100.00", bid_size=500, ask_size=500),
        # Neither resting buy is marketable at this higher quote; the sell limit is not yet.
        quote(5_000, "104.00", "104.50", bid_size=500, ask_size=500),
        # A print above the sell limit still cannot execute it.
        trade(6_000, "105.01", 500),
        # The executable Bid reaches the sell limit.
        quote(7_000, "105.01", "105.02", bid_size=500, ask_size=500),
        # A marketable buy limit crosses the spread and fills at the Ask.
        submit(8_000, "cross", OrderType.LIMIT, side=Side.BUY, limit="106.00", quantity=25),
        quote(9_000, "105.00", "105.50", bid_size=500, ask_size=500),
    ]


def stop_orders() -> list[Event]:
    """Stops fire on the price the side would actually pay, then behave as market
    orders -- which means they wait for a quote."""
    return [
        submit(1_000, "sell-stop", OrderType.STOP, side=Side.SELL, stop="98.00", quantity=100),
        submit(1_100, "buy-stop", OrderType.STOP, side=Side.BUY, stop="102.00", quantity=100),
        # Neither stop is reached.
        quote(2_000, "99.50", "100.50", bid_size=500, ask_size=500),
        # A print below the stop is not a Bid/Ask trigger; the next quote triggers at Bid.
        trade(3_000, "97.90", 500),
        # The next quote triggers and fills it at the executable bid.
        quote(4_000, "97.80", "97.90", bid_size=500, ask_size=500),
        # A gap straight through the buy stop: it triggers and fills far above its stop.
        quote(5_000, "108.00", "108.10", bid_size=500, ask_size=500),
    ]


def stop_limit_orders() -> list[Event]:
    """Stop-limits trigger into a resting limit, which is protection that can also
    mean no fill at all."""
    return [
        submit(
            1_000,
            "protected",
            OrderType.STOP_LIMIT,
            side=Side.SELL,
            stop="98.00",
            limit="97.00",
            quantity=100,
        ),
        submit(
            1_100,
            "chaser",
            OrderType.STOP_LIMIT,
            side=Side.BUY,
            stop="102.00",
            limit="102.50",
            quantity=100,
        ),
        # Nothing triggered yet.
        quote(2_000, "99.50", "100.50", bid_size=500, ask_size=500),
        # A gap far below the stop triggers "protected", but the market is well through
        # its limit of 97.00, so it does not fill. This is the whole point of the type.
        quote(3_000, "90.00", "90.10", bid_size=500, ask_size=500),
        # The market recovers to the limit; now it fills.
        quote(4_000, "97.50", "97.60", bid_size=500, ask_size=500),
        # The buy stop-limit triggers and is immediately marketable.
        quote(5_000, "102.00", "102.20", bid_size=500, ask_size=500),
    ]


def time_in_force() -> list[Event]:
    """IOC keeps what it can get; FOK takes everything or nothing."""
    return [
        submit(1_000, "ioc", OrderType.MARKET, quantity=250, tif=TimeInForce.IOC),
        quote(2_000, "99.98", "100.02", bid_size=100, ask_size=100),
        submit(3_000, "fok-too-big", OrderType.MARKET, quantity=250, tif=TimeInForce.FOK),
        quote(4_000, "99.98", "100.02", bid_size=100, ask_size=100),
        submit(5_000, "fok-fits", OrderType.MARKET, quantity=100, tif=TimeInForce.FOK),
        quote(6_000, "99.98", "100.02", bid_size=100, ask_size=100),
        submit(7_000, "ioc-unmarketable", OrderType.LIMIT, limit="50.00", tif=TimeInForce.IOC),
        quote(8_000, "99.98", "100.02", bid_size=100, ask_size=100),
    ]


def crossing_book() -> list[Event]:
    """Two users' orders meeting each other, which is what Phase 7 added.

    Every rule the matcher enforces appears here once, in the order a reader can follow:
    a cross at the maker's price, price priority beating time, a walk that stops at the
    taker's limit, a self-match skipped, and a market order swept through the book under
    its collar. The expected file is where those rules are actually pinned -- a change to
    any of them shows up as a diff in the prices below, which is the point.
    """
    return [
        # Alice rests two offers at different prices; Bob rests one in between.
        submit(1_000, "a-ask-101", OrderType.LIMIT, side=Side.SELL, limit="101.00", quantity=40),
        submit(1_100, "a-ask-100", OrderType.LIMIT, side=Side.SELL, limit="100.00", quantity=40),
        submit(
            1_200,
            "b-ask-100",
            OrderType.LIMIT,
            side=Side.SELL,
            limit="100.00",
            quantity=40,
            account=BOB,
        ),
        # Alice buying takes Bob's 100 first (price, then her own is skipped as a
        # self-match), then walks up to her own 101 -- which is skipped too.
        submit(2_000, "a-buy-102", OrderType.LIMIT, side=Side.BUY, limit="102.00", quantity=100),
        # Bob buying takes Alice's 100 before her 101: better price wins over arrival.
        submit(
            3_000,
            "b-buy-101",
            OrderType.LIMIT,
            side=Side.BUY,
            limit="101.00",
            quantity=60,
            account=BOB,
        ),
        # A quote gives the engine a reference price, so uncapped orders may now cross.
        quote(4_000, "100.50", "101.50", bid_size=10, ask_size=10),
        # Bob's market buy sweeps what is left of Alice's 101 offer at her price.
        submit(5_000, "b-mkt", OrderType.MARKET, side=Side.BUY, quantity=30, account=BOB),
    ]


def rejections_and_cancels() -> list[Event]:
    """Every way an order can be refused, and the tenancy check in the core."""
    return [
        submit(1_000, "no-limit", OrderType.LIMIT),
        submit(1_100, "no-stop", OrderType.STOP),
        submit(1_200, "stray-limit", OrderType.MARKET, limit="100"),
        submit(1_300, "zero-qty", OrderType.MARKET, quantity=0),
        submit(2_000, "good", OrderType.LIMIT, limit="50.00", quantity=10, account=ALICE),
        submit(2_100, "good", OrderType.LIMIT, limit="50.00"),
        cancel(3_000, "good", account=BOB),
        cancel(3_100, "ghost"),
        cancel(4_000, "good", account=ALICE),
        cancel(5_000, "good", account=ALICE),
    ]


def synthetic_session() -> list[Event]:
    """A broad regression net: every order type against a generated market.

    The synthetic feed is seeded, so this sequence is fixed; it exists to catch changes
    that the hand-written scenarios above are too tidy to reach.

    The trigger prices below sit inside this seed's realised range of roughly
    [99.83, 100.26] -- deliberately, since an order that never fills exercises nothing.
    Changing the seed, the step count, or the volatility moves that range and will
    quietly hollow the scenario out, so check the fills survive if you touch them.
    """
    feed = SyntheticFeed(
        instrument_id=AAPL,
        steps=120,
        seed=20240101,
        start_ns=1_000_000,
        volatility_ticks=6,
    )
    events: list[Event] = [
        submit(1, "s-market", OrderType.MARKET, side=Side.BUY, quantity=150),
        submit(2, "s-limit-buy", OrderType.LIMIT, side=Side.BUY, limit="99.95", quantity=100),
        submit(3, "s-limit-sell", OrderType.LIMIT, side=Side.SELL, limit="100.10", quantity=100),
        submit(4, "s-stop", OrderType.STOP, side=Side.SELL, stop="99.90", quantity=50),
        submit(
            5,
            "s-stop-limit",
            OrderType.STOP_LIMIT,
            side=Side.BUY,
            stop="100.15",
            limit="100.30",
            quantity=50,
        ),
    ]
    events.extend(feed.stream())
    return events


SCENARIOS = {
    "market_orders": market_orders,
    "limit_orders": limit_orders,
    "stop_orders": stop_orders,
    "stop_limit_orders": stop_limit_orders,
    "time_in_force": time_in_force,
    "crossing_book": crossing_book,
    "rejections_and_cancels": rejections_and_cancels,
    "synthetic_session": synthetic_session,
}
