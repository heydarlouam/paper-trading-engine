"""The engine core: a pure, synchronous state machine over events.

The one architectural rule
--------------------------
``EngineState.apply(event) -> list[Event]`` is plain synchronous Python. No ``async``,
no ``await``, no I/O, no database, and -- critically -- **no clock read**. Every
timestamp on an emitted event is copied from the event that caused it, so causation is
visible in the data and replay reproduces timestamps exactly.

Everything around this class is asyncio: market-data adapters, the API, WebSocket
fan-out, persistence. The boundary between the two worlds is exactly one asyncio task
that drains a queue, calls ``apply`` synchronously, journals the results, and publishes
them. That is "functional core, imperative shell", and it is the LMAX single-writer
principle: one thread owns the state, so there are no locks and no interleaving to
reason about.

The payoff is that this file is testable by feeding it a list and comparing a list.

Replay
------
``apply`` ignores events the engine itself emitted (``OrderAccepted``, ``OrderFilled``,
and friends). Their effects were already folded in when the event that caused them was
applied, so re-applying would double-count. This makes an entire journal safe to feed
straight back in: only commands and market data do anything, and the outputs regenerate
identically. That property *is* the event-sourcing claim, and ``tests/property``
asserts it.

Volume unit contract
--------------------
All order quantities, internal-book depth, external quote sizes, trade-print sizes,
and fills are standard lots. Provider underlying-unit sizes are converted once by
``runtime.feeds.standard_lot_events`` before reaching this state machine. The
instrument contract_size is applied only when converting lots into notional/PnL;
it is never applied to a fill quantity a second time.

Two liquidity sources
---------------------
An order can be filled two ways, and they are deliberately separate objects:

* the **matcher** (``engine.matching``) crosses it against *other users' resting
  orders*, immediately, at the resting order's price;
* the **fill model** (``engine.fills``) fills whatever is left from the *outside
  market*, at the next quote or print, with slippage.

The matcher runs first because a real counterparty is real liquidity, and a venue
matches internally before routing out. Everything the matcher cannot fill is left
working and reaches the fill model unchanged, so the pessimistic external semantics
below are untouched by its presence.

Deliberate simplifications, each pessimistic
--------------------------------------------
* **Orders never fill from the *outside* market at submission time**, only on the next
  market event. Filling against a remembered quote would hand out liquidity that other
  orders already consumed from that same quote, and would let an order fill at a price
  the market may have left long ago. Crossing against the internal book at submission
  is not the same thing and is not restricted: those orders are still there, and their
  size has not been handed to anyone else.
* **IOC and FOK get exactly one executable quote attempt** -- the next two-sided
  quote after submission, or after a stop is triggered. Informational trade prints do not
  consume that attempt, and an untriggered stop cannot expire before it becomes executable.
* **Fees default to USD 40 per standard lot per side**, via ``PerLotFees``. The
  fee is computed on each actual fill, so partial executions pay only for executed
  volume. A zero-fee or alternate model must be selected explicitly by a caller.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from tengine.core.events import (
    AccountId,
    Event,
    FillId,
    ForcedPositionCloseRequested,
    IndexPriceUpdated,
    InstrumentId,
    JsonValue,
    MarketQuote,
    MarketTrade,
    MarkPriceUpdated,
    OrderAccepted,
    OrderAmended,
    OrderAmendRejected,
    OrderAmendRequested,
    OrderCanceled,
    OrderCancelRejected,
    OrderCancelRequested,
    OrderExpired,
    OrderExpirySweep,
    OrderFilled,
    OrderId,
    OrderRejected,
    OrderStatus,
    OrderSubmitted,
    OrderTriggered,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
    TradeExecuted,
    TradeId,
)
from tengine.core.fixed import Price, Quantity, Rounding, div_round
from tengine.engine.book import OrderBook
from tengine.engine.fees import FeeModel, PerLotFees
from tengine.engine.fills import FillModel, MatchResult, QuoteDrivenFillModel
from tengine.engine.matching import Matcher, NoCrossing, Trade
from tengine.marketdata.canonical import MarketEvent
from tengine.oms.order import Order

__all__ = ["BookDepth", "DepthLevel", "EngineState"]

_ONE_SHOT_TIF = frozenset({TimeInForce.IOC, TimeInForce.FOK})
_NANOS_PER_UTC_DAY = 86_400_000_000_000


@dataclass(frozen=True, slots=True)
class DepthLevel:
    """One price level of the internal book, aggregated across the orders resting there.

    ``orders`` is the count, not the identities: depth is public information at every
    venue, but *whose* order is at a price is not, and this structure is handed
    straight to an endpoint anyone may call.
    """

    price: Price
    quantity: Quantity
    orders: int


@dataclass(frozen=True, slots=True)
class BookDepth:
    """Both sides of the internal book, each best-first."""

    bids: tuple[DepthLevel, ...] = ()
    asks: tuple[DepthLevel, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.bids and not self.asks


class EngineState:
    """All engine state for every instrument and account. Single-writer, no I/O."""

    __slots__ = (
        "_arrival_seq",
        "_books",
        "_fill_seq",
        "_index_prices",
        "_last_quote",
        "_last_trade",
        "_last_trade_size",
        "_last_trade_ts",
        "_mark_prices",
        "_multipliers",
        "_seen",
        "_trade_seq",
        "fee_model",
        "fill_model",
        "matcher",
    )

    def __init__(
        self,
        fill_model: FillModel | None = None,
        fee_model: FeeModel | None = None,
        matcher: Matcher | None = None,
        multipliers: Mapping[InstrumentId, int] | None = None,
    ) -> None:
        self.fill_model: FillModel = (
            fill_model if fill_model is not None else QuoteDrivenFillModel()
        )
        self.fee_model: FeeModel = fee_model if fee_model is not None else PerLotFees()
        self.matcher: Matcher = matcher if matcher is not None else NoCrossing()
        self._multipliers = dict(multipliers or {})
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 1
            for value in self._multipliers.values()
        ):
            raise ValueError("instrument multipliers must be positive integers")
        self._books: dict[InstrumentId, OrderBook] = {}
        self._index_prices: dict[InstrumentId, IndexPriceUpdated] = {}
        self._mark_prices: dict[InstrumentId, MarkPriceUpdated] = {}
        self._last_quote: dict[InstrumentId, MarketQuote] = {}
        self._last_trade: dict[InstrumentId, Price] = {}
        self._last_trade_size: dict[InstrumentId, Quantity] = {}
        self._last_trade_ts: dict[InstrumentId, int] = {}
        self._seen: dict[OrderId, InstrumentId] = {}
        self._arrival_seq = 0
        self._fill_seq = 0
        self._trade_seq = 0

    # ---- entry point --------------------------------------------------------

    def apply(self, event: Event) -> list[Event]:
        """Fold one event in and return everything it causes.

        Unrecognised events -- including this engine's own output -- are ignored, which
        is what lets a whole journal be replayed through here safely.
        """
        if isinstance(event, ForcedPositionCloseRequested):
            return self._on_forced_position_close(event)
        if isinstance(event, OrderSubmitted):
            return self._on_submit(event)
        if isinstance(event, OrderCancelRequested):
            return self._on_cancel_request(event)
        if isinstance(event, OrderAmendRequested):
            return self._on_amend_request(event)
        if isinstance(event, OrderExpirySweep):
            return self._on_expiry_sweep(event)
        if isinstance(event, OrderTriggerRejectRequested):
            return self._on_trigger_reject(event)
        if isinstance(event, IndexPriceUpdated):
            return self._on_index_price_updated(event)
        if isinstance(event, MarkPriceUpdated):
            return self._on_mark_price_updated(event)
        if isinstance(event, MarketQuote | MarketTrade):
            return self._on_market(event)
        return []

    def apply_all(self, events: Iterable[Event]) -> list[Event]:
        """Fold a sequence in, returning the concatenated output. Convenience for tests."""
        produced: list[Event] = []
        for event in events:
            produced.extend(self.apply(event))
        return produced

    # ---- forced CFD stop-out -------------------------------------------------

    def _on_forced_position_close(self, event: ForcedPositionCloseRequested) -> list[Event]:
        """Journal and fill a stop-out at the last known close-side quote.

        This path deliberately bypasses ordinary market-event matching: a closed market
        must not delay a negative-equity stop-out. The command is deterministic under
        journal replay and uses the same per-fill commission model as every other fill.
        """
        if event.order_id in self._seen:
            return []
        submitted = OrderSubmitted(
            ts_ns=event.ts_ns,
            account_id=event.account_id,
            order_id=event.order_id,
            instrument_id=event.instrument_id,
            side=event.side,
            order_type=OrderType.MARKET,
            quantity=event.quantity,
            time_in_force=TimeInForce.DAY,
            position_id=event.position_id,
        )
        accepted = self._on_submit(submitted)
        if not any(isinstance(item, OrderAccepted) for item in accepted):
            return accepted

        order = self.order(event.order_id)
        if order is None:
            raise RuntimeError("forced close order was accepted but is missing from the book")
        filled = order.with_fill(event.quantity)
        self._book(event.instrument_id).update(filled)
        self._fill_seq += 1
        # A forced close must finish the position even when displayed size is unknown
        # or smaller than the exposure. Treat that unknown depth as full participation
        # and apply the configured adverse slippage rather than silently filling at touch.
        execution_price = event.price
        if isinstance(self.fill_model, QuoteDrivenFillModel):
            execution_price = self.fill_model.slippage.apply(
                side=event.side,
                reference=event.price,
                quantity=event.quantity,
                available=Quantity.zero(),
            )
        fill = OrderFilled(
            ts_ns=event.ts_ns,
            account_id=event.account_id,
            order_id=event.order_id,
            fill_id=FillId(f"fill-{self._fill_seq}"),
            instrument_id=event.instrument_id,
            side=event.side,
            price=execution_price,
            quantity=event.quantity,
            fees=self.fee_model.compute(
                side=event.side,
                price=execution_price,
                quantity=event.quantity,
                multiplier=self.multiplier(event.instrument_id),
            ),
            leaves_quantity=filled.leaves_quantity,
            position_id=event.position_id,
        )
        return [*accepted, fill]

    # ---- submission ---------------------------------------------------------

    def _on_submit(self, event: OrderSubmitted) -> list[Event]:
        reason = self._rejection_reason(event)
        if reason is not None:
            return [
                OrderRejected(
                    ts_ns=event.ts_ns,
                    account_id=event.account_id,
                    order_id=event.order_id,
                    reason=reason,
                )
            ]

        self._arrival_seq += 1
        is_stop = event.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)
        order = Order(
            account_id=event.account_id,
            order_id=event.order_id,
            instrument_id=event.instrument_id,
            side=event.side,
            order_type=event.order_type,
            quantity=event.quantity,
            time_in_force=event.time_in_force,
            arrival=self._arrival_seq,
            accepted_at_ns=event.ts_ns,
            protection_group_id=event.protection_group_id,
            limit_price=event.limit_price,
            stop_price=event.stop_price,
            position_id=event.position_id,
            triggered=not is_stop,
        ).with_status(OrderStatus.PENDING)

        book = self._book(event.instrument_id)
        book.add(order)
        self._seen[event.order_id] = event.instrument_id

        produced: list[Event] = [
            OrderAccepted(
                ts_ns=event.ts_ns,
                account_id=event.account_id,
                order_id=event.order_id,
            )
        ]
        # Acceptance is emitted before any fill it causes, because that is the order the
        # two things happened in: the order was on the book, and then it traded.
        produced.extend(self._cross(order, book, event.ts_ns))
        return produced

    def _rejection_reason(self, event: OrderSubmitted) -> str | None:
        """Why this order cannot be accepted, or None if it can.

        Order ids are never recycled, even after an order reaches a terminal state: a
        resubmitted id is far more likely to be a client retry bug than a deliberate
        reuse, and accepting it would silently attach fills to the wrong order.
        """
        if event.order_id in self._seen:
            return f"duplicate order id {event.order_id}"
        if not event.quantity.is_positive:
            return f"quantity must be positive, got {event.quantity}"

        needs_limit = event.order_type in (OrderType.LIMIT, OrderType.STOP_LIMIT)
        needs_stop = event.order_type in (OrderType.STOP, OrderType.STOP_LIMIT)

        if needs_limit and event.limit_price is None:
            return f"{event.order_type.value} order requires a limit price"
        if not needs_limit and event.limit_price is not None:
            return f"{event.order_type.value} order must not carry a limit price"
        if needs_stop and event.stop_price is None:
            return f"{event.order_type.value} order requires a stop price"
        if not needs_stop and event.stop_price is not None:
            return f"{event.order_type.value} order must not carry a stop price"

        if event.limit_price is not None and not event.limit_price.is_positive:
            return f"limit price must be positive, got {event.limit_price}"
        if event.stop_price is not None and not event.stop_price.is_positive:
            return f"stop price must be positive, got {event.stop_price}"
        return None

    # ---- cancellation -------------------------------------------------------

    def _on_amend_request(self, event: OrderAmendRequested) -> list[Event]:
        instrument_id = self._seen.get(event.order_id)
        book = self._books.get(instrument_id) if instrument_id is not None else None
        order = book.get(event.order_id) if book is not None else None

        def reject(reason: str) -> list[Event]:
            return [
                OrderAmendRejected(
                    ts_ns=event.ts_ns,
                    account_id=event.account_id,
                    order_id=event.order_id,
                    reason=reason,
                )
            ]

        if order is None or book is None:
            return reject("order is not working and cannot be amended")
        if order.account_id != event.account_id:
            return reject("order belongs to another account")
        if (
            order.quantity != event.expected_quantity
            or order.filled_quantity != event.expected_filled_quantity
            or order.limit_price != event.expected_limit_price
            or order.stop_price != event.expected_stop_price
            or order.time_in_force != event.expected_time_in_force
        ):
            return reject("order changed since it was loaded; refresh and try again")
        loses_priority = (
            event.quantity > order.quantity
            or event.limit_price != order.limit_price
            or event.stop_price != order.stop_price
        )
        arrival = self._arrival_seq + 1 if loses_priority else order.arrival
        try:
            amended = order.with_amendment(
                quantity=event.quantity,
                limit_price=event.limit_price,
                stop_price=event.stop_price,
                time_in_force=event.time_in_force,
                arrival=arrival,
                accepted_at_ns=(
                    event.ts_ns
                    if event.time_in_force is TimeInForce.DAY
                    and order.time_in_force is not TimeInForce.DAY
                    else None
                ),
            )
        except ValueError as error:
            return reject(str(error))
        if (
            amended.quantity == order.quantity
            and amended.limit_price == order.limit_price
            and amended.stop_price == order.stop_price
            and amended.time_in_force == order.time_in_force
        ):
            return reject("no order terms were changed")
        if loses_priority:
            self._arrival_seq += 1
        amendment = OrderAmended(
            ts_ns=event.ts_ns,
            account_id=event.account_id,
            order_id=event.order_id,
            quantity=amended.quantity,
            limit_price=amended.limit_price,
            stop_price=amended.stop_price,
            time_in_force=amended.time_in_force,
        )
        if amended.leaves_quantity.is_zero:
            amended = amended.with_status(OrderStatus.CANCELED)
            book.update(amended)
            return [
                amendment,
                OrderCanceled(
                    ts_ns=event.ts_ns,
                    account_id=event.account_id,
                    order_id=event.order_id,
                    reason="remaining quantity canceled by amendment",
                ),
            ]
        book.update(amended)
        return [amendment]

    def _on_cancel_request(self, event: OrderCancelRequested) -> list[Event]:
        instrument_id = self._seen.get(event.order_id)
        book = self._books.get(instrument_id) if instrument_id is not None else None
        order = book.get(event.order_id) if book is not None else None

        if order is None:
            reason = (
                "order is not working (already filled, cancelled, or rejected)"
                if event.order_id in self._seen
                else f"unknown order id {event.order_id}"
            )
            return [
                OrderCancelRejected(
                    ts_ns=event.ts_ns,
                    account_id=event.account_id,
                    order_id=event.order_id,
                    reason=reason,
                )
            ]

        # Cross-account cancellation is refused here as well as at the API layer.
        # Phase 3 adds tenancy scoping, but the engine should not depend on a caller
        # above it having got the check right.
        if order.account_id != event.account_id:
            return [
                OrderCancelRejected(
                    ts_ns=event.ts_ns,
                    account_id=event.account_id,
                    order_id=event.order_id,
                    reason=f"order {event.order_id} belongs to another account",
                )
            ]

        assert book is not None  # narrowed by `order is not None`
        return self._cancel(book, order, event.ts_ns, "cancelled by request")

    def _cancel(self, book: OrderBook, order: Order, ts_ns: int, reason: str) -> list[Event]:
        book.update(order.with_status(OrderStatus.CANCELED))
        return [
            OrderCanceled(
                ts_ns=ts_ns,
                account_id=order.account_id,
                order_id=order.order_id,
                reason=reason,
            )
        ]

    def _on_trigger_reject(self, event: OrderTriggerRejectRequested) -> list[Event]:
        """Retire a pending order rejected by the runtime's trigger-time risk gate."""
        instrument_id = self._seen.get(event.order_id)
        book = self._books.get(instrument_id) if instrument_id is not None else None
        order = book.get(event.order_id) if book is not None else None
        if order is None or book is None:
            return []
        if order.account_id != event.account_id:
            raise ValueError("trigger rejection account does not own the pending order")
        if order.status is OrderStatus.PARTIALLY_FILLED:
            book.update(order.with_status(OrderStatus.CANCELED))
            return [
                OrderCanceled(
                    ts_ns=event.ts_ns,
                    account_id=order.account_id,
                    order_id=order.order_id,
                    reason=f"remaining quantity canceled after trigger-time risk check: {event.reason}",
                )
            ]
        book.update(order.with_status(OrderStatus.REJECTED))
        return [
            OrderRejected(
                ts_ns=event.ts_ns,
                account_id=order.account_id,
                order_id=order.order_id,
                reason=event.reason,
            )
        ]

    # ---- time-in-force expiry ----------------------------------------------

    def _on_expiry_sweep(self, event: OrderExpirySweep) -> list[Event]:
        """Expire DAY orders at the first UTC midnight strictly after acceptance.

        The sweep is an explicit journal input, so replay and restart reproduce the
        exact same terminal transitions without consulting the machine clock.
        """
        expired: list[Event] = []
        for order in self.working_orders():
            if order.time_in_force is not TimeInForce.DAY:
                continue
            expiry_ns = (order.accepted_at_ns // _NANOS_PER_UTC_DAY + 1) * _NANOS_PER_UTC_DAY
            if event.ts_ns < expiry_ns:
                continue
            book = self._books.get(order.instrument_id)
            if book is None or book.get(order.order_id) is None:
                continue
            book.update(order.with_status(OrderStatus.EXPIRED))
            expired.append(
                OrderExpired(
                    ts_ns=expiry_ns,
                    account_id=order.account_id,
                    order_id=order.order_id,
                    reason="DAY order expired at 00:00 UTC",
                )
            )
        return expired

    # ---- reference prices ---------------------------------------------------

    def _on_index_price_updated(self, event: IndexPriceUpdated) -> list[Event]:
        previous = self._index_prices.get(event.instrument_id)
        if previous is not None:
            if event.ts_ns < previous.ts_ns:
                return []
            if event.ts_ns == previous.ts_ns:
                if event == previous:
                    return []
                raise ValueError(
                    f"conflicting index price update for {event.instrument_id} "
                    f"at timestamp {event.ts_ns}"
                )
        self._index_prices[event.instrument_id] = event
        return []

    def _on_mark_price_updated(self, event: MarkPriceUpdated) -> list[Event]:
        previous = self._mark_prices.get(event.instrument_id)
        if previous is not None:
            if event.ts_ns < previous.ts_ns:
                return []
            if event.ts_ns == previous.ts_ns:
                if event == previous:
                    return []
                raise ValueError(
                    f"conflicting mark price update for {event.instrument_id} "
                    f"at timestamp {event.ts_ns}"
                )
        self._mark_prices[event.instrument_id] = event
        return []

    def index_price(self, instrument_id: InstrumentId) -> IndexPriceUpdated | None:
        """The latest durable Index Price event, or None before one is received."""
        return self._index_prices.get(instrument_id)

    def mark_price(self, instrument_id: InstrumentId) -> MarkPriceUpdated | None:
        """The latest durable Mark Price event, or None before one is received."""
        return self._mark_prices.get(instrument_id)

    # ---- market data --------------------------------------------------------

    def _on_market(self, event: MarketEvent) -> list[Event]:
        if isinstance(event, MarketQuote):
            previous = self._last_quote.get(event.instrument_id)
            if previous is not None and (event.ts_ns < previous.ts_ns or event == previous):
                return []
            self._last_quote[event.instrument_id] = event
        else:
            previous_ts = self._last_trade_ts.get(event.instrument_id)
            previous_price = self._last_trade.get(event.instrument_id)
            previous_size = self._last_trade_size.get(event.instrument_id)
            if previous_ts is not None and (
                event.ts_ns < previous_ts
                or (
                    event.ts_ns == previous_ts
                    and event.price == previous_price
                    and event.size == previous_size
                )
            ):
                return []
            self._last_trade[event.instrument_id] = event.price
            self._last_trade_size[event.instrument_id] = event.size
            self._last_trade_ts[event.instrument_id] = event.ts_ns

        book = self._books.get(event.instrument_id)
        if book is None or len(book) == 0:
            return []

        produced = self._apply_match(
            self.fill_model.on_market_event(event, book), book, event.ts_ns
        )
        # IOC/FOK consume their single attempt only on an executable two-sided quote.
        # Trade prints are informational and cannot fill, trigger, or expire an order.
        if isinstance(event, MarketQuote):
            produced.extend(self._retire_one_shot(book, event.ts_ns))
        return produced

    def _apply_match(self, result: MatchResult, book: OrderBook, ts_ns: int) -> list[Event]:
        """Apply triggers, then fills. Order matters: a fill may belong to a stop that
        this very event triggered, and the book must know it is live first."""
        produced: list[Event] = []
        triggered: list[OrderId] = []

        for trigger in result.triggers:
            order = book.get(trigger.order_id)
            if order is None or not order.needs_trigger:  # pragma: no cover - defensive
                continue
            book.update(order.as_triggered())
            triggered.append(order.order_id)
            produced.append(
                OrderTriggered(
                    ts_ns=ts_ns,
                    account_id=order.account_id,
                    order_id=order.order_id,
                    trigger_price=trigger.trigger_price,
                )
            )

        for fill in result.fills:
            order = book.get(fill.order_id)
            if order is None:  # pragma: no cover - defensive
                continue
            filled = order.with_fill(fill.quantity)
            book.update(filled)

            self._fill_seq += 1
            produced.append(
                OrderFilled(
                    ts_ns=ts_ns,
                    account_id=order.account_id,
                    order_id=order.order_id,
                    fill_id=FillId(f"fill-{self._fill_seq}"),
                    instrument_id=order.instrument_id,
                    side=order.side,
                    price=fill.price,
                    quantity=fill.quantity,
                    fees=self.fee_model.compute(
                        side=order.side,
                        price=fill.price,
                        quantity=fill.quantity,
                        multiplier=self.multiplier(order.instrument_id),
                    ),
                    leaves_quantity=filled.leaves_quantity,
                    position_id=order.position_id or PositionId(str(order.order_id)),
                )
            )

        # A trigger is the only way this event can leave the internal book crossed: the
        # external fills above only *remove* liquidity, and an arriving order was
        # already crossed when it arrived. So a newly live stop is exactly the set of
        # orders worth re-matching, and it is checked last, against the book as it
        # actually now stands rather than against a pre-computed picture of it.
        for order_id in triggered:
            order = book.get(order_id)
            if order is not None:
                produced.extend(self._cross(order, book, ts_ns))

        return produced

    # ---- internal crossing --------------------------------------------------

    def _cross(self, taker: Order, book: OrderBook, ts_ns: int) -> list[Event]:
        """Match ``taker`` against resting liquidity and apply whatever it trades.

        Each cross produces three events, in this order: the public print, the maker's
        fill, then the taker's fill. Maker before taker because the resting order was
        there first, and a fixed order is what makes the journal byte-comparable across
        runs.
        """
        trades = self.matcher.on_arrival(
            taker, book, reference=self.reference_price(taker.instrument_id)
        )
        produced: list[Event] = []

        for trade in trades:
            maker = book.get(trade.maker_order_id)
            current = book.get(trade.taker_order_id)
            if maker is None or current is None:  # pragma: no cover - defensive
                continue

            self._trade_seq += 1
            produced.append(
                TradeExecuted(
                    ts_ns=ts_ns,
                    trade_id=TradeId(f"trade-{self._trade_seq}"),
                    instrument_id=book.instrument_id,
                    price=trade.price,
                    quantity=trade.quantity,
                    aggressor=trade.aggressor,
                )
            )
            produced.append(self._book_fill(maker, trade, book, ts_ns))
            produced.append(self._book_fill(current, trade, book, ts_ns))

        return produced

    def _book_fill(self, order: Order, trade: Trade, book: OrderBook, ts_ns: int) -> OrderFilled:
        """Apply one side of a cross to the book and describe it as a fill."""
        filled = order.with_fill(trade.quantity)
        book.update(filled)

        self._fill_seq += 1
        return OrderFilled(
            ts_ns=ts_ns,
            account_id=order.account_id,
            order_id=order.order_id,
            fill_id=FillId(f"fill-{self._fill_seq}"),
            instrument_id=order.instrument_id,
            side=order.side,
            price=trade.price,
            quantity=trade.quantity,
            fees=self.fee_model.compute(
                side=order.side,
                price=trade.price,
                quantity=trade.quantity,
                multiplier=self.multiplier(order.instrument_id),
            ),
            leaves_quantity=filled.leaves_quantity,
            position_id=order.position_id or PositionId(str(order.order_id)),
        )

    def _retire_one_shot(self, book: OrderBook, ts_ns: int) -> list[Event]:
        """Cancel eligible IOC/FOK remainders after one executable quote attempt.

        Untriggered stops have not yet become executable orders, so they retain their
        one-shot lifetime until a quote actually triggers them. The caller invokes this
        only for MarketQuote events; informational trade prints never consume an attempt.
        """
        produced: list[Event] = []
        for order in book.working():
            if order.time_in_force not in _ONE_SHOT_TIF or order.needs_trigger:
                continue
            reason = (
                "FOK: could not be filled in full"
                if order.time_in_force is TimeInForce.FOK
                else "IOC: unfilled remainder cancelled"
            )
            produced.extend(self._cancel(book, order, ts_ns, reason))
        return produced

    # ---- queries ------------------------------------------------------------

    def _book(self, instrument_id: InstrumentId) -> OrderBook:
        book = self._books.get(instrument_id)
        if book is None:
            book = OrderBook(instrument_id)
            self._books[instrument_id] = book
        return book

    def multiplier(self, instrument_id: InstrumentId) -> int:
        """Underlying units represented by one standard lot for fee notional math."""
        return self._multipliers.get(instrument_id, 1)

    def knows_order(self, order_id: OrderId) -> bool:
        """Whether this id was ever accepted, including orders now terminal.

        Used to refuse a duplicate submission before it reaches the journal. ``order``
        returns None for terminal orders, so it cannot answer this question.
        """
        return order_id in self._seen

    def order(self, order_id: OrderId) -> Order | None:
        """The working order with this id, or None if unknown or already terminal."""
        instrument_id = self._seen.get(order_id)
        if instrument_id is None:
            return None
        book = self._books.get(instrument_id)
        return book.get(order_id) if book is not None else None

    def working_orders(self) -> tuple[Order, ...]:
        """Every live order across every instrument, in a deterministic order."""
        return tuple(
            order
            for instrument_id in sorted(self._books)
            for order in self._books[instrument_id].working()
        )

    def last_quote(self, instrument_id: InstrumentId) -> MarketQuote | None:
        return self._last_quote.get(instrument_id)

    def last_trade(self, instrument_id: InstrumentId) -> Price | None:
        """The most recent print. Includes crosses between this system's own users."""
        return self._last_trade.get(instrument_id)

    def reference_price(self, instrument_id: InstrumentId) -> Price | None:
        """What this engine believes the instrument is worth, or None if it has no idea.

        The quote mid comes first because it is what the market is offering *now*; a
        print is what someone paid at some past moment, which is a weaker claim but a
        real one. With neither, the honest answer is None -- and the matcher treats it
        as such, refusing to cross orders that carry no price of their own rather than
        guessing.
        """
        quote = self._last_quote.get(instrument_id)
        if quote is not None:
            return Price(div_round(quote.bid.raw + quote.ask.raw, 2, Rounding.HALF_EVEN))
        return self._last_trade.get(instrument_id)

    def depth(self, instrument_id: InstrumentId, *, levels: int = 10) -> BookDepth:
        """Aggregated price levels of the internal book, best first.

        This is the resting liquidity another user could actually trade against, which
        is why one-shot orders are excluded: an IOC sitting in the book between market
        events is a queueing artifact of a discrete-event simulator, not an offer, and
        the matcher will not let anyone hit it. Showing it would advertise depth that is
        not there.
        """
        book = self._books.get(instrument_id)
        if book is None:
            return BookDepth()
        return BookDepth(
            bids=self._levels(book, Side.BUY, levels),
            asks=self._levels(book, Side.SELL, levels),
        )

    @staticmethod
    def _levels(book: OrderBook, side: Side, count: int) -> tuple[DepthLevel, ...]:
        collected: list[DepthLevel] = []
        for price, orders in book.price_levels(side):
            if len(collected) >= count:
                break
            resting = [order for order in orders if order.time_in_force not in _ONE_SHOT_TIF]
            if not resting:
                continue
            total = Quantity.zero()
            for order in resting:
                total = total + order.leaves_quantity
            collected.append(DepthLevel(price=price, quantity=total, orders=len(resting)))
        return tuple(collected)

    # ---- snapshots ----------------------------------------------------------

    def to_snapshot(self) -> dict[str, JsonValue]:
        """Serialise the whole state.

        Snapshots are a pure optimisation for recovery: deleting every snapshot must
        still yield identical state from a full journal replay. Nothing may live here
        that is not also derivable from the journal -- if anything were, the
        event-sourcing claim would be false.
        """
        return {
            "arrival_seq": self._arrival_seq,
            "fill_seq": self._fill_seq,
            "trade_seq": self._trade_seq,
            "index_prices": [
                _encode_index_price(self._index_prices[instrument_id])
                for instrument_id in sorted(self._index_prices)
            ],
            "mark_prices": [
                _encode_mark_price(self._mark_prices[instrument_id])
                for instrument_id in sorted(self._mark_prices)
            ],
            "orders": [_encode_order(order) for order in self.working_orders()],
            "quotes": [
                _encode_quote(self._last_quote[instrument_id])
                for instrument_id in sorted(self._last_quote)
            ],
            "prints": [
                [str(instrument_id), str(self._last_trade[instrument_id])]
                for instrument_id in sorted(self._last_trade)
            ],
            "print_timestamps": [
                [str(instrument_id), str(self._last_trade_ts[instrument_id])]
                for instrument_id in sorted(self._last_trade_ts)
            ],
            "print_sizes": [
                [str(instrument_id), str(self._last_trade_size[instrument_id])]
                for instrument_id in sorted(self._last_trade_size)
            ],
            "seen": [[str(order_id), str(self._seen[order_id])] for order_id in sorted(self._seen)],
        }

    def restore(self, snapshot: Mapping[str, JsonValue]) -> None:
        """Rebuild from a snapshot, discarding current state."""
        self._books = {}
        self._index_prices = {}
        self._mark_prices = {}
        self._last_quote = {}
        self._last_trade = {}
        self._last_trade_size = {}
        self._last_trade_ts = {}
        self._seen = {}
        self._arrival_seq = _require_int(snapshot, "arrival_seq")
        self._fill_seq = _require_int(snapshot, "fill_seq")
        self._trade_seq = _require_int(snapshot, "trade_seq")

        for raw in _optional_list(snapshot, "index_prices"):
            index_event = _decode_index_price(raw)
            self._index_prices[index_event.instrument_id] = index_event

        for raw in _optional_list(snapshot, "mark_prices"):
            mark_event = _decode_mark_price(raw)
            self._mark_prices[mark_event.instrument_id] = mark_event

        for raw in _require_list(snapshot, "orders"):
            order = _decode_order(raw)
            self._book(order.instrument_id).add(order)

        for raw in _require_list(snapshot, "quotes"):
            quote = _decode_quote(raw)
            self._last_quote[quote.instrument_id] = quote

        for instrument, price in _require_pairs(snapshot, "prints"):
            self._last_trade[InstrumentId(instrument)] = Price.parse(price)

        for instrument, timestamp in _optional_pairs(snapshot, "print_timestamps"):
            self._last_trade_ts[InstrumentId(instrument)] = int(timestamp)

        for instrument, size in _optional_pairs(snapshot, "print_sizes"):
            self._last_trade_size[InstrumentId(instrument)] = Quantity.parse(size)

        for order_id, instrument_id in _require_pairs(snapshot, "seen"):
            self._seen[OrderId(order_id)] = InstrumentId(instrument_id)


# --------------------------------------------------------------------------------------
# Snapshot codec
# --------------------------------------------------------------------------------------
# Hand-written for the same reason the event codec is: money must be written as a
# canonical decimal string and never as a float, and the output must be byte-stable so
# two runs of the same inputs produce identical snapshot files.


def _encode_order(order: Order) -> dict[str, JsonValue]:
    return {
        "account_id": str(order.account_id),
        "order_id": str(order.order_id),
        "instrument_id": str(order.instrument_id),
        "side": order.side.value,
        "order_type": order.order_type.value,
        "quantity": str(order.quantity),
        "time_in_force": order.time_in_force.value,
        "arrival": order.arrival,
        "accepted_at_ns": order.accepted_at_ns,
        "protection_group_id": order.protection_group_id,
        "limit_price": None if order.limit_price is None else str(order.limit_price),
        "stop_price": None if order.stop_price is None else str(order.stop_price),
        "position_id": None if order.position_id is None else str(order.position_id),
        "status": order.status.value,
        "filled_quantity": str(order.filled_quantity),
        "triggered": order.triggered,
    }


def _decode_order(raw: JsonValue) -> Order:
    fields = _as_mapping(raw, "order")
    limit = _optional_text(fields, "limit_price")
    stop = _optional_text(fields, "stop_price")
    position_id = _optional_text(fields, "position_id")
    return Order(
        account_id=AccountId(_text(fields, "account_id")),
        order_id=OrderId(_text(fields, "order_id")),
        instrument_id=InstrumentId(_text(fields, "instrument_id")),
        side=Side(_text(fields, "side")),
        order_type=OrderType(_text(fields, "order_type")),
        quantity=Quantity.parse(_text(fields, "quantity")),
        time_in_force=TimeInForce(_text(fields, "time_in_force")),
        arrival=_require_int(fields, "arrival"),
        accepted_at_ns=_optional_int(fields, "accepted_at_ns", default=0),
        protection_group_id=_optional_text(fields, "protection_group_id"),
        limit_price=None if limit is None else Price.parse(limit),
        stop_price=None if stop is None else Price.parse(stop),
        position_id=None if position_id is None else PositionId(position_id),
        status=OrderStatus(_text(fields, "status")),
        filled_quantity=Quantity.parse(_text(fields, "filled_quantity")),
        triggered=_flag(fields, "triggered"),
    )


def _encode_index_price(event: IndexPriceUpdated) -> dict[str, JsonValue]:
    return {
        "ts_ns": event.ts_ns,
        "instrument_id": str(event.instrument_id),
        "price": str(event.price),
        "source_count": event.source_count,
    }


def _decode_index_price(raw: JsonValue) -> IndexPriceUpdated:
    fields = _as_mapping(raw, "index price")
    return IndexPriceUpdated(
        ts_ns=_require_int(fields, "ts_ns"),
        instrument_id=InstrumentId(_text(fields, "instrument_id")),
        price=Price.parse(_text(fields, "price")),
        source_count=_require_int(fields, "source_count"),
    )


def _encode_mark_price(event: MarkPriceUpdated) -> dict[str, JsonValue]:
    return {
        "ts_ns": event.ts_ns,
        "instrument_id": str(event.instrument_id),
        "price": str(event.price),
        "index_price": str(event.index_price),
        "premium_bps": event.premium_bps,
    }


def _decode_mark_price(raw: JsonValue) -> MarkPriceUpdated:
    fields = _as_mapping(raw, "mark price")
    return MarkPriceUpdated(
        ts_ns=_require_int(fields, "ts_ns"),
        instrument_id=InstrumentId(_text(fields, "instrument_id")),
        price=Price.parse(_text(fields, "price")),
        index_price=Price.parse(_text(fields, "index_price")),
        premium_bps=_require_int(fields, "premium_bps"),
    )


def _encode_quote(quote: MarketQuote) -> dict[str, JsonValue]:
    return {
        "ts_ns": quote.ts_ns,
        "instrument_id": str(quote.instrument_id),
        "bid": str(quote.bid),
        "ask": str(quote.ask),
        "bid_size": str(quote.bid_size),
        "ask_size": str(quote.ask_size),
    }


def _decode_quote(raw: JsonValue) -> MarketQuote:
    fields = _as_mapping(raw, "quote")
    return MarketQuote(
        ts_ns=_require_int(fields, "ts_ns"),
        instrument_id=InstrumentId(_text(fields, "instrument_id")),
        bid=Price.parse(_text(fields, "bid")),
        ask=Price.parse(_text(fields, "ask")),
        bid_size=Quantity.parse(_text(fields, "bid_size")),
        ask_size=Quantity.parse(_text(fields, "ask_size")),
    )


def _as_mapping(raw: JsonValue, label: str) -> Mapping[str, JsonValue]:
    if not isinstance(raw, dict):
        raise ValueError(f"expected a {label} object in the snapshot, got {type(raw).__name__}")
    return raw


def _require_int(source: Mapping[str, JsonValue], key: str) -> int:
    value = source.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"snapshot field {key!r} must be an int, got {value!r}")
    return value


def _optional_int(source: Mapping[str, JsonValue], key: str, *, default: int) -> int:
    value = source.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"snapshot field {key!r} must be an int or null, got {value!r}")
    return value


def _require_list(source: Mapping[str, JsonValue], key: str) -> list[JsonValue]:
    value = source.get(key)
    if not isinstance(value, list):
        raise ValueError(f"snapshot field {key!r} must be a list, got {value!r}")
    return value


def _optional_list(source: Mapping[str, JsonValue], key: str) -> list[JsonValue]:
    value = source.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"snapshot field {key!r} must be a list")
    return value


def _optional_pairs(source: Mapping[str, JsonValue], key: str) -> list[tuple[str, str]]:
    value = source.get(key, [])
    if not isinstance(value, list):
        raise ValueError(f"snapshot field {key!r} must be a list")
    pairs: list[tuple[str, str]] = []
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            raise ValueError(f"snapshot field {key!r} must contain pairs")
        first, second = item
        if not isinstance(first, str) or not isinstance(second, str):
            raise ValueError(f"snapshot field {key!r} pairs must contain strings")
        pairs.append((first, second))
    return pairs


def _require_pairs(source: Mapping[str, JsonValue], key: str) -> list[tuple[str, str]]:
    """A list of two-string entries, which is how the snapshot writes its small maps."""
    pairs: list[tuple[str, str]] = []
    for raw in _require_list(source, key):
        if not isinstance(raw, list) or len(raw) != 2:
            raise ValueError(f"malformed {key!r} entry in snapshot: {raw!r}")
        first, second = raw
        if not isinstance(first, str) or not isinstance(second, str):
            raise ValueError(f"malformed {key!r} entry in snapshot: {raw!r}")
        pairs.append((first, second))
    return pairs


def _text(source: Mapping[str, JsonValue], key: str) -> str:
    value = source.get(key)
    if not isinstance(value, str):
        raise ValueError(f"snapshot field {key!r} must be a string, got {value!r}")
    return value


def _optional_text(source: Mapping[str, JsonValue], key: str) -> str | None:
    value = source.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"snapshot field {key!r} must be a string or null, got {value!r}")
    return value


def _flag(source: Mapping[str, JsonValue], key: str) -> bool:
    value = source.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"snapshot field {key!r} must be a bool, got {value!r}")
    return value
