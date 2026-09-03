"""Price-time priority matching: the users' orders crossing each other.

Phase 1 filled orders against the *outside* market -- a quote arrived, and whoever was
resting got what the venue displayed. That is how Alpaca and QuantConnect paper trading
work, and it is the right first model, but it means two users of this system could sit
on opposite sides of the same price forever without trading. This module is the second
liquidity source: a real limit order book in which an incoming order is matched against
resting orders at their price, in strict price-then-time order.

The two sources compose rather than compete. An arriving order crosses the internal
book first; whatever it cannot get there stays working and is filled from the external
quote stream by ``QuoteDrivenFillModel`` exactly as before. Nothing about the
pessimistic external semantics changes -- this can only help a trader, and only when a
genuine counterparty existed to take the other side.

The rules, and why each is the one chosen
-----------------------------------------
**The maker sets the price.** A trade prints at the *resting* order's limit, never the
incoming one's. That is how every real venue works and it is the source of price
improvement: cross a bid of 101 into a resting ask of 100 and you pay 100, not 101.
Doing it the other way round would quietly hand the aggressor's whole edge to the
passive side, and would make the printed price depend on who happened to arrive second.

**No slippage on an internal cross.** Slippage models the cost of consuming liquidity
whose far side you cannot see. Here the far side is a specific order, for a specific
size, at a specific price, being taken in full or in part -- there is nothing left to
estimate. Charging slippage anyway would be inventing a cost, which is the mirror image
of the sin ``engine.slippage`` exists to prevent.

**Self-matches are skipped, not filled.** Buying from yourself is a wash trade: no
economic change, two sets of fees, two postings, and a volume figure that flatters
whoever did it. So a resting order belonging to the taker's own account is passed over
and the walk continues to the next one -- which can mean trading *through* your own
price and getting a worse fill. That is the honest penalty, and it is the same one a
real venue's self-match prevention imposes.

**IOC and FOK never rest as makers.** An order marked immediate-or-cancel is by
definition not offering liquidity. It queues here only because this simulator observes
the outside market at discrete events (see ``EngineState``), and treating that queueing
artifact as a standing offer would let an order fill after the moment it declared it
would not wait.

**An order with no price cap needs a reference price to cross at all.** A market order
says "whatever the market offers", which is only safe when there is a market to compare
against. Without one -- no quote seen, no print seen -- a resting ask at 500 in a
100 market is indistinguishable from a fair one, so an uncapped order waits instead.
Given a reference, ``collar_bps`` bounds how far through it the order may trade, which
is the protection NYSE and Nasdaq apply to market orders for the same reason.

**Two uncapped orders never cross.** A trade needs a price, and the price has to come
from an order rather than from the market: pricing a market buy against a market sell
at the prevailing mid would be the engine executing a trade neither side offered.

Purity
------
Nothing here mutates. ``on_arrival`` reads the book and returns the trades that *should*
happen; ``EngineState`` applies them. That is the same split ``fills.py`` uses, and it
is what lets a matching scenario be written as a book state and an expected tuple.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Protocol, runtime_checkable

from tengine.core.events import OrderId, Side, TimeInForce
from tengine.core.fixed import Price, Quantity, Rounding
from tengine.engine.book import OrderBook
from tengine.oms.order import Order

__all__ = ["Matcher", "NoCrossing", "PriceTimeMatcher", "Trade"]

_ONE_SHOT: Final = frozenset({TimeInForce.IOC, TimeInForce.FOK})
"""Time-in-force values that decline to provide liquidity."""


@dataclass(frozen=True, slots=True)
class Trade:
    """One cross between two working orders.

    Carries both sides because a cross is a single event with two beneficiaries: the
    engine turns it into one public print and two private fills, and they must agree on
    price and size by construction rather than by two calculations happening to match.
    """

    maker_order_id: OrderId
    """The resting order. Its price is the trade price."""

    taker_order_id: OrderId
    """The order that crossed into it."""

    price: Price
    quantity: Quantity
    aggressor: Side
    """The taker's side -- the direction a tape reader infers pressure from."""


@runtime_checkable
class Matcher(Protocol):
    """Crosses an arriving order against resting liquidity."""

    def on_arrival(
        self,
        taker: Order,
        book: OrderBook,
        *,
        reference: Price | None,
    ) -> tuple[Trade, ...]:
        """The trades this order causes on arrival.

        ``reference`` is the outside market's price, used to collar orders that carry
        no price cap of their own.
        """
        ...


@dataclass(frozen=True, slots=True)
class NoCrossing:
    """A book in which users never trade with each other.

    Phase 1's behaviour, kept selectable rather than deleted: the golden fixtures pin
    the external quote-driven path, and being able to isolate that path from internal
    crossing is what makes a diff in those files attributable to one of the two.
    """

    def on_arrival(
        self,
        taker: Order,
        book: OrderBook,
        *,
        reference: Price | None,
    ) -> tuple[Trade, ...]:
        return ()


@dataclass(frozen=True, slots=True)
class PriceTimeMatcher:
    """A real limit order book: price priority first, then arrival order."""

    collar_bps: int = 500
    """How far through the reference price an uncapped order may trade, in basis points.

    A market order with no bound of its own is the one way a user of this system can be
    handed an arbitrarily bad price by another user, because the resting side chooses
    it. Real venues solve that with market-order collars rather than with trust. The
    number is deliberately generous at 5%: it exists to stop the absurd fill, not to
    second-guess a fast market.
    """

    def __post_init__(self) -> None:
        if self.collar_bps < 0:
            raise ValueError("collar_bps cannot be negative")

    # ---- entry point --------------------------------------------------------

    def on_arrival(
        self,
        taker: Order,
        book: OrderBook,
        *,
        reference: Price | None,
    ) -> tuple[Trade, ...]:
        if not taker.is_working or taker.needs_trigger:
            return ()

        consumed: dict[OrderId, Quantity] = {}
        trades = self._walk(taker, book, consumed, reference)

        # Fill-or-kill is all or nothing, and a partial internal cross is not a smaller
        # success. Discarding the trades leaves the order working, so it still gets its
        # single all-or-nothing attempt against the outside market at the next event --
        # the behaviour Phase 1 documented, which this must not quietly remove.
        if taker.time_in_force is TimeInForce.FOK and not self._is_complete(taker, trades):
            return ()

        return tuple(trades)

    # ---- the walk -----------------------------------------------------------

    def _walk(
        self,
        taker: Order,
        book: OrderBook,
        consumed: dict[OrderId, Quantity],
        reference: Price | None,
    ) -> list[Trade]:
        """Match ``taker`` against the opposite side until it is filled or stops."""
        limit = taker.effective_limit
        if limit is None and reference is None:
            return []

        remaining = taker.leaves_quantity
        trades: list[Trade] = []

        for maker in self._candidates(taker, book):
            if not remaining.is_positive:
                break
            price = self._cross_price(taker, maker, limit, reference)
            if price is None:
                continue

            quantity = min(remaining, self._remaining(maker, consumed))
            if not quantity.is_positive:
                continue

            trades.append(
                Trade(
                    maker_order_id=maker.order_id,
                    taker_order_id=taker.order_id,
                    price=price,
                    quantity=quantity,
                    aggressor=taker.side,
                )
            )
            consumed[maker.order_id] = consumed.get(maker.order_id, Quantity.zero()) + quantity
            remaining = remaining - quantity

        return trades

    @staticmethod
    def _candidates(taker: Order, book: OrderBook) -> list[Order]:
        """Everything on the other side that could trade, in the order it may be taken.

        Queued market orders come first and unconditionally. They have no price to be
        ranked by, and they arrived asking for whatever the market would give them --
        so an order turning up with a price is exactly what they were waiting for, and
        queueing them behind priced orders would rank them by a field they do not have.
        """
        opposite = taker.side.opposite()
        eligible: list[Order] = [
            order
            for order in book.takers()
            if order.side is opposite and order.time_in_force not in _ONE_SHOT
        ]
        eligible.extend(
            order for order in book.resting(opposite) if order.time_in_force not in _ONE_SHOT
        )
        return eligible

    def _cross_price(
        self,
        taker: Order,
        maker: Order,
        limit: Price | None,
        reference: Price | None,
    ) -> Price | None:
        """The price these two would trade at, or None if they must not trade."""
        if maker.account_id == taker.account_id:
            return None  # self-match prevention: skip, and keep walking

        resting = maker.effective_limit
        if resting is None:
            # The maker is a queued market order, so it takes the arriving order's
            # price. If neither side named one there is nothing to trade at.
            if limit is None:
                return None
            return self._collared(maker, limit, reference)

        # The maker named a price, so that is the trade price. The taker still has to be
        # willing to pay it.
        if limit is not None:
            if taker.side.is_buy and resting > limit:
                return None
            if not taker.side.is_buy and resting < limit:
                return None
            return resting

        return self._collared(taker, resting, reference)

    def _collared(self, uncapped: Order, price: Price, reference: Price | None) -> Price | None:
        """``price``, or None if it sits further from ``reference`` than the collar allows.

        Applied to whichever side carries no limit of its own, because that is the side
        with nothing else protecting it.
        """
        if reference is None:  # pragma: no cover - callers check this first
            return None
        # Rounding the band DOWN tightens the protection. A collar is a safety rail, and
        # rounding a safety rail outward to save a fill is the wrong instinct.
        band = Price(abs(reference.raw)).scale_bps(self.collar_bps, Rounding.DOWN)
        if uncapped.side.is_buy:
            return price if price <= reference + band else None
        return price if price >= Price(max(0, reference.raw - band.raw)) else None

    # ---- helpers ------------------------------------------------------------

    @staticmethod
    def _remaining(maker: Order, consumed: dict[OrderId, Quantity]) -> Quantity:
        already = consumed.get(maker.order_id)
        if already is None:
            return maker.leaves_quantity
        return maker.leaves_quantity - already

    @staticmethod
    def _is_complete(taker: Order, trades: list[Trade]) -> bool:
        total = Quantity.zero()
        for trade in trades:
            total = total + trade.quantity
        return total == taker.leaves_quantity
