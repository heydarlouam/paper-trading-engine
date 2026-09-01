"""Quote-driven fill simulation.

This is where the project's credibility lives. A paper-trading engine is only worth
anything if its fills are ones the market would plausibly have given you, and the
failure mode is always the same direction: fill too eagerly, fill at the wrong side of
the spread, ignore available size, and every strategy looks profitable.

The rules below are the spec's non-negotiables, each stated as the concrete thing the
code refuses to do:

* **Market orders fill at the far touch** -- the ask when buying, the bid when selling.
  Never at the last trade price. A print tells you where a transaction happened, not
  what is currently offered to you, and the two differ by at least the spread.
* **Market orders do not fill on a bare print at all.** With no live quote there is no
  price to take, so they stay queued for the next one.
* **Limit orders fill only when the market trades *through* their price.** A print
  exactly at your limit does not fill you, because at that price you are behind
  everyone already queued there and there is no evidence the queue cleared. Set
  ``fill_at_limit`` to relax this; the default is the pessimistic reading.
* **Volume is finite.** Fills are capped by the displayed size, allocated in
  price-time priority, and a single print is one shared pool -- not one pool per
  resting order.
* **Slippage is adverse**, always. See ``tengine.engine.slippage``.

The model is a pure function of (event, book). It reads the book and returns what
*should* happen; it never mutates anything. ``EngineState`` owns applying the result.
That split is what makes the golden tests possible: feed a fixture, compare the
returned structure, no setup or teardown.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from tengine.core.events import (
    MarketQuote,
    MarketTrade,
    OrderId,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Price, Quantity
from tengine.engine.book import OrderBook
from tengine.engine.slippage import SlippageModel, SpreadImpactSlippage
from tengine.marketdata.canonical import MarketEvent
from tengine.oms.order import Order

__all__ = ["Fill", "FillModel", "MatchResult", "QuoteDrivenFillModel", "Trigger"]


@dataclass(frozen=True, slots=True)
class Fill:
    """An execution the model says should happen. ``EngineState`` turns it into an event."""

    order_id: OrderId
    price: Price
    quantity: Quantity


@dataclass(frozen=True, slots=True)
class Trigger:
    """A stop whose trigger price was crossed."""

    order_id: OrderId
    trigger_price: Price
    """The market price that crossed the stop, which is what actually happened -- it may
    be well through the stop price on a gap, and the difference is the trader's loss."""


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Everything one market event causes. Triggers are applied before fills."""

    triggers: tuple[Trigger, ...] = ()
    fills: tuple[Fill, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.triggers and not self.fills


@runtime_checkable
class FillModel(Protocol):
    """The seam between quote-driven simulation (Phase 1) and a true LOB (Phase 7)."""

    def on_market_event(self, event: MarketEvent, book: OrderBook) -> MatchResult: ...


@dataclass(frozen=True, slots=True)
class QuoteDrivenFillModel:
    """Fills resting orders against incoming quotes and prints.

    Mirrors how Alpaca and QuantConnect paper trading actually behave, which makes it
    the right first model: results are comparable to the platforms a reviewer already
    knows, and it needs no synthetic counterparty liquidity to work.
    """

    slippage: SlippageModel = field(default_factory=SpreadImpactSlippage)

    fill_at_limit: bool = False
    """Allow prints exactly at a limit price to fill it.

    Off by default. Leaving it off models being at the back of the queue at your own
    price level, which is the honest assumption when nothing simulates queue position.
    Phase 7's matching engine replaces this approximation with a real queue.
    """

    # ---- entry point --------------------------------------------------------

    def on_market_event(self, event: MarketEvent, book: OrderBook) -> MatchResult:
        if isinstance(event, MarketQuote):
            return self._on_quote(event, book)
        if isinstance(event, MarketTrade):
            return self._on_trade(event, book)
        raise TypeError(f"unsupported market event {type(event).__name__}")

    # ---- quotes -------------------------------------------------------------

    def _on_quote(self, quote: MarketQuote, book: OrderBook) -> MatchResult:
        """Fill against a live two-sided market.

        Buys and sells draw on *separate* pools -- a buy consumes offered size, a sell
        consumes bid size -- so the two sides are allocated independently.
        """
        triggers = self._triggers(book, buy_reference=quote.ask, sell_reference=quote.bid)
        newly_triggered = frozenset(trigger.order_id for trigger in triggers)

        fills: list[Fill] = []
        for side in (Side.BUY, Side.SELL):
            reference = quote.ask if side.is_buy else quote.bid
            displayed = quote.ask_size if side.is_buy else quote.bid_size
            remaining = displayed

            for order in self._live_for_side(book, side, newly_triggered):
                if not remaining.is_positive:
                    break
                fill = self._fill_against(
                    order,
                    reference=reference,
                    remaining=remaining,
                    displayed=displayed,
                )
                if fill is not None:
                    fills.append(fill)
                    remaining = remaining - fill.quantity

        return MatchResult(triggers=tuple(triggers), fills=tuple(fills))

    def _live_for_side(
        self,
        book: OrderBook,
        side: Side,
        newly_triggered: frozenset[OrderId],
    ) -> list[Order]:
        """Every order on ``side`` eligible to fill on this quote, in allocation order."""
        live = [order for order in book.takers() if order.side is side]
        live.extend(
            order.as_triggered()
            for order in book.pending_stops()
            if order.side is side and order.order_id in newly_triggered
        )
        live.extend(book.resting(side))
        live.sort(key=lambda order: self._quote_priority(order, side))
        return live

    @staticmethod
    def _quote_priority(order: Order, side: Side) -> tuple[int, int, int]:
        """Market orders first (FIFO), then limits by price then arrival.

        Orders with no price cap are crossing the spread unconditionally, so they take
        liquidity ahead of anyone who set a price -- the same reason a market order
        jumps the book at a real venue.
        """
        limit = order.effective_limit
        if limit is None:
            return (0, 0, order.arrival)
        aggression = -limit.raw if side.is_buy else limit.raw
        return (1, aggression, order.arrival)

    # ---- prints -------------------------------------------------------------

    def _on_trade(self, trade: MarketTrade, book: OrderBook) -> MatchResult:
        """Fill resting limit orders that the print traded through.

        Market orders are deliberately absent: a print carries no bid/ask, so there is
        nothing for them to fill against. They wait for the next quote.

        One print is one transaction, so both sides draw on a **single shared pool**.
        Giving each side its own copy of the printed size would conjure volume that
        never existed.
        """
        triggers = self._triggers(book, buy_reference=trade.price, sell_reference=trade.price)
        newly_triggered = frozenset(trigger.order_id for trigger in triggers)

        candidates = [*book.resting(Side.BUY), *book.resting(Side.SELL)]
        candidates.extend(
            order.as_triggered()
            for order in book.pending_stops()
            if order.order_id in newly_triggered and order.order_type is OrderType.STOP_LIMIT
        )
        candidates.sort(key=lambda order: self._trade_priority(order, trade.price))

        fills: list[Fill] = []
        remaining = trade.size
        for order in candidates:
            if not remaining.is_positive:
                break
            limit = order.effective_limit
            if limit is None or not self._traded_through(order.side, trade.price, limit):
                continue
            fill = self._fill_against(
                order,
                reference=trade.price,
                remaining=remaining,
                displayed=trade.size,
            )
            if fill is not None:
                fills.append(fill)
                remaining = remaining - fill.quantity

        return MatchResult(triggers=tuple(triggers), fills=tuple(fills))

    @staticmethod
    def _trade_priority(order: Order, printed: Price) -> tuple[int, int]:
        """Most aggressive first, ties broken by arrival.

        Aggression is distance from the print: a bid at 105 against a print at 100 is
        further in the money than a bid at 101, and would have been at a better price
        level in a real book -- ahead of the 101 regardless of who arrived first. Using
        distance rather than raw price makes buys and sells rank symmetrically, which
        matters because both draw on the same pool here.
        """
        limit = order.effective_limit
        if limit is None:  # pragma: no cover - callers filter these out
            return (0, order.arrival)
        return (-abs(limit.raw - printed.raw), order.arrival)

    def _traded_through(self, side: Side, printed: Price, limit: Price) -> bool:
        """Whether a print at ``printed`` is evidence a limit at ``limit`` would fill."""
        if side.is_buy:
            return printed <= limit if self.fill_at_limit else printed < limit
        return printed >= limit if self.fill_at_limit else printed > limit

    # ---- shared ------------------------------------------------------------

    @staticmethod
    def _triggers(
        book: OrderBook,
        *,
        buy_reference: Price,
        sell_reference: Price,
    ) -> list[Trigger]:
        """Stops whose trigger price the market has reached.

        A buy stop is protective of a short and fires when the market rises to it; a
        sell stop protects a long and fires when the market falls to it. Each is checked
        against the price that side would actually pay, so a buy stop watches the ask.
        """
        triggered: list[Trigger] = []
        for order in book.pending_stops():
            stop = order.stop_price
            if stop is None:  # pragma: no cover - rejected at submission
                continue
            reference = buy_reference if order.side.is_buy else sell_reference
            crossed = reference >= stop if order.side.is_buy else reference <= stop
            if crossed:
                triggered.append(Trigger(order_id=order.order_id, trigger_price=reference))
        return triggered

    def _fill_against(
        self,
        order: Order,
        *,
        reference: Price,
        remaining: Quantity,
        displayed: Quantity,
    ) -> Fill | None:
        """Size and price one fill, or None if the order cannot fill here."""
        limit = order.effective_limit

        # Marketability: a limit only fills if the touch is at or better than its price.
        if limit is not None:
            if order.side.is_buy and reference > limit:
                return None
            if not order.side.is_buy and reference < limit:
                return None

        quantity = min(order.leaves_quantity, remaining)
        if not quantity.is_positive:
            return None

        # Fill-or-kill is all or nothing: a partial is not a smaller success, it is a
        # failure, and must not reach the book as one.
        if order.time_in_force is TimeInForce.FOK and quantity < order.leaves_quantity:
            return None

        price = self.slippage.apply(
            side=order.side,
            reference=reference,
            quantity=quantity,
            available=displayed,
        )

        # The limit is a hard contract: slippage may never carry a fill through it.
        if limit is not None:
            price = min(price, limit) if order.side.is_buy else max(price, limit)

        return Fill(order_id=order.order_id, price=price, quantity=quantity)
