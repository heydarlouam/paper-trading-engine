"""The pre-trade gate: assembling state and asking ``risk`` for a verdict.

``risk`` is pure and knows nothing about where an account's numbers come from. This is
the piece that fetches them -- marks from the engine, cash and positions from the books,
account mode from a set populated at startup -- and turns a refusal into an event.

Why a refused order is never journalled as a submission
--------------------------------------------------------
When the gate refuses, it journals a single self-contained ``OrderRiskRejected`` and no
``OrderSubmitted`` at all. That is what keeps replay honest.

The alternative -- journal the submission *and* the rejection -- looks more complete and
is quietly broken: on replay the engine is handed the submission, has no risk logic of
its own, and accepts it. The rebuilt state would then contain a working order that never
existed, and every downstream number would drift from the live run. Re-running the gate
during recovery would fix that but only by making replay depend on reconstructing risk
state in exactly the right order, which is a great deal of fragility to buy back a
property that not journalling the submission gives for free.

The audit trail does not suffer: the refusal event carries the order's full terms, the
reason, and the buying power at the moment it was refused.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from tengine.core.events import (
    AccountId,
    MarginStatusChanged,
    MarketQuote,
    MarketTrade,
    OrderAmendRequested,
    OrderFilled,
    OrderId,
    OrderRiskRejected,
    OrderSubmitted,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.oms.order import Order
from tengine.risk.daytrades import DayTradeCounter
from tengine.risk.margin import initial_requirement
from tengine.risk.monitor import MarginAssessment, assess
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.risk.pretrade import evaluate
from tengine.risk.snapshot import AccountSnapshot, snapshot_of
from tengine.runtime.marks import marks_for

__all__ = ["RiskGate"]

_NANOS_PER_UTC_DAY = 86_400_000_000_000


@dataclass(slots=True)
class RiskGate:
    """Screens orders and tracks each account's margin state."""

    engine: EngineState
    books: Bookkeeper
    policy: RiskPolicy = field(default_factory=RiskPolicy)
    staleness: StalenessTracker | None = None

    margin_accounts: set[AccountId] = field(default_factory=set)
    """Accounts trading on margin. Populated at startup and on registration."""

    day_trades: DayTradeCounter = field(default_factory=DayTradeCounter)
    states: dict[AccountId, MarginState] = field(default_factory=dict)

    # ---- account registry ---------------------------------------------------

    def register_account(self, account_id: AccountId, *, is_margin: bool) -> None:
        if is_margin:
            self.margin_accounts.add(account_id)
        else:
            self.margin_accounts.discard(account_id)

    def is_margin(self, account_id: AccountId) -> bool:
        return account_id in self.margin_accounts

    # ---- state --------------------------------------------------------------

    def snapshot(
        self, account_id: AccountId, now_ns: int, *, include_stale_marks: bool = False
    ) -> AccountSnapshot:
        pending_margin = Money.zero()
        pending_cash = Money.zero()
        is_margin = self.is_margin(account_id)
        for order in self.engine.working_orders():
            if order.account_id != account_id or order.position_id is not None:
                continue
            if (
                order.time_in_force is TimeInForce.DAY
                and now_ns >= (order.accepted_at_ns // _NANOS_PER_UTC_DAY + 1) * _NANOS_PER_UTC_DAY
            ):
                continue
            price = self._pending_order_price(order, now_ns=now_ns)
            if price is None or not order.leaves_quantity.is_positive:
                continue
            notional = price.notional(
                order.leaves_quantity,
                Rounding.UP,
                self.books.portfolio.multiplier(order.instrument_id),
            )
            if is_margin:
                pending_margin = pending_margin + initial_requirement(notional, self.policy)
            else:
                pending_cash = pending_cash + notional

        marks = marks_for(self.engine, self.books, account_id)
        if self.staleness is not None and not include_stale_marks:
            marks = {
                instrument_id: mark
                for instrument_id, mark in marks.items()
                if self.staleness.freshness(instrument_id, now_ns).is_usable
            }

        return snapshot_of(
            self.books,
            account_id,
            marks,
            is_margin_account=is_margin,
            day_trades_used=self.day_trades.count(account_id, now_ns),
            pending_margin=pending_margin,
            pending_cash=pending_cash,
        )

    def _pending_order_price(
        self, order: Order | OrderSubmitted, *, now_ns: int | None = None
    ) -> Price | None:
        """Conservative price used consistently by screening and pending reserves.

        Prefer the executable side of a fresh quote. In the live CFD runtime a stale or
        missing quote is not replaced with a last trade, because a print is not an
        executable price. Legacy isolated tests without a staleness tracker retain the
        last-trade fallback.
        """
        quote = self.engine.last_quote(order.instrument_id)
        market_price: Price | None = None
        quote_is_fresh = (
            self.staleness is None
            or now_ns is None
            or self.staleness.freshness(order.instrument_id, now_ns).is_usable
        )
        if quote is not None and quote_is_fresh:
            market_price = quote.ask if order.side.value == "BUY" else quote.bid
        elif quote is None and self.staleness is None:
            market_price = self.engine.reference_price(order.instrument_id)
        candidates = [
            price
            for price in (order.limit_price, order.stop_price, market_price)
            if price is not None
        ]
        return max(candidates) if candidates else None

    def assess(self, account_id: AccountId, now_ns: int) -> MarginAssessment:
        return assess(self.snapshot(account_id, now_ns), self.policy)

    def observe(self, fill: OrderFilled) -> None:
        """Fold a fill into the day-trade count. Called by the runner after each step."""
        self.day_trades.apply(fill)

    def transition(
        self, account_id: AccountId, assessment: MarginAssessment, ts_ns: int
    ) -> MarginStatusChanged | None:
        """Record a new state, returning an event only if it actually changed.

        A status that has not moved is not news. Emitting one every heartbeat would put
        two events a second into the stream that carries fills.
        """
        previous = self.states.get(account_id, MarginState.HEALTHY)
        if previous is assessment.state:
            return None

        self.states[account_id] = assessment.state
        return MarginStatusChanged(
            ts_ns=ts_ns,
            account_id=account_id,
            previous=previous.value,
            current=assessment.state.value,
            equity=assessment.equity,
            requirement=assessment.requirement.total,
            ratio_bps=assessment.margin_ratio_bps,
        )

    # ---- screening ----------------------------------------------------------

    def _position_reservations(
        self,
        position_id: PositionId,
        *,
        protection_group_id: str | None = None,
        exclude_order_id: OrderId | None = None,
        ignore_protection_groups: bool = False,
    ) -> tuple[Quantity, Quantity]:
        """Return other reservations and the existing reservation for one protection group.

        Ordinary reduce-only orders add together. The SL and TP legs in one protection
        group reserve the maximum leg size, not their sum, because they are alternatives
        for closing the same position quantity.
        """
        other = Quantity.zero()
        same_group = Quantity.zero()
        group_maxima: dict[str, Quantity] = {}
        for item in self.engine.working_orders():
            if item.position_id != position_id or item.order_id == exclude_order_id:
                continue
            if item.protection_group_id is not None and ignore_protection_groups:
                continue
            if protection_group_id is not None and item.protection_group_id == protection_group_id:
                same_group = max(same_group, item.leaves_quantity)
            elif item.protection_group_id is not None:
                group_maxima[item.protection_group_id] = max(
                    group_maxima.get(item.protection_group_id, Quantity.zero()),
                    item.leaves_quantity,
                )
            else:
                other = other + item.leaves_quantity
        for reserved in group_maxima.values():
            other = other + reserved
        return other, same_group

    def screen_amendment(
        self, event: OrderAmendRequested, current: Order
    ) -> OrderRiskRejected | None:
        """Validate only that an amended reduce-only order still targets a real position.

        CFD demo orders are not rejected for buying-power, margin-state, or market-data
        freshness reasons. Ordinary opening orders remain pending until an executable
        quote arrives.
        """
        if current.position_id is None:
            return None
        snapshot = self.snapshot(event.account_id, event.ts_ns, include_stale_marks=True)
        target = next(
            (
                item
                for item in snapshot.positions
                if item.position_id == current.position_id
                and item.instrument_id == current.instrument_id
            ),
            None,
        )
        new_leaves = event.quantity - current.filled_quantity
        other_reserved, group_reserved = self._position_reservations(
            current.position_id,
            protection_group_id=current.protection_group_id,
            exclude_order_id=current.order_id,
        )
        valid_side = target is not None and current.side is (
            Side.SELL if target.is_long else Side.BUY
        )
        valid_size = (
            target is not None
            and new_leaves.is_positive
            and other_reserved + max(new_leaves, group_reserved)
            <= abs(Quantity(target.quantity.raw))
        )
        if valid_side and valid_size:
            return None
        return OrderRiskRejected(
            ts_ns=event.ts_ns,
            account_id=event.account_id,
            order_id=event.order_id,
            instrument_id=current.instrument_id,
            side=current.side,
            order_type=current.order_type,
            quantity=new_leaves,
            reason="amended close order no longer fits its target position",
            required=Money.zero(),
            available=Money.zero(),
        )

    def screen_pending_triggers(
        self, market_event: MarketQuote | MarketTrade
    ) -> list[OrderTriggerRejectRequested]:
        """Retire only invalid reduce-only orders before they can execute.

        Opening orders are not re-screened for affordability or margin state. Their
        execution remains quote-driven by EngineState, so no market event means no fill.
        """
        rejected: list[OrderTriggerRejectRequested] = []
        for order in self.engine.working_orders():
            if order.position_id is None:
                continue
            snapshot = self.snapshot(
                order.account_id, market_event.ts_ns, include_stale_marks=True
            )
            target = next(
                (
                    item
                    for item in snapshot.positions
                    if item.position_id == order.position_id
                    and item.instrument_id == order.instrument_id
                ),
                None,
            )
            valid_side = target is not None and order.side is (
                Side.SELL if target.is_long else Side.BUY
            )
            other_reserved, group_reserved = self._position_reservations(
                order.position_id,
                protection_group_id=order.protection_group_id,
                exclude_order_id=order.order_id,
            )
            valid_size = (
                target is not None
                and other_reserved + max(order.leaves_quantity, group_reserved)
                <= abs(Quantity(target.quantity.raw))
            )
            if not valid_side or not valid_size:
                rejected.append(
                    OrderTriggerRejectRequested(
                        ts_ns=market_event.ts_ns,
                        account_id=order.account_id,
                        order_id=order.order_id,
                        reason="target position no longer has enough unreserved quantity",
                    )
                )
        return rejected

    def screen(self, order: OrderSubmitted) -> OrderRiskRejected | None:
        """Allow CFD orders; validate only explicit position-bound reductions."""
        if order.position_id is None:
            return None

        snapshot = self.snapshot(order.account_id, order.ts_ns, include_stale_marks=True)
        target = next(
            (
                item
                for item in snapshot.positions
                if item.position_id == order.position_id
                and item.instrument_id == order.instrument_id
            ),
            None,
        )
        valid_side = target is not None and order.side is (
            Side.SELL if target.is_long else Side.BUY
        )
        reserved, group_reserved = self._position_reservations(
            order.position_id,
            protection_group_id=order.protection_group_id,
            ignore_protection_groups=(
                order.order_type is OrderType.MARKET and order.protection_group_id is None
            ),
        )
        valid_size = (
            target is not None
            and reserved + max(order.quantity, group_reserved)
            <= abs(Quantity(target.quantity.raw))
        )
        if valid_side and valid_size:
            return None
        return OrderRiskRejected(
            ts_ns=order.ts_ns,
            account_id=order.account_id,
            order_id=order.order_id,
            instrument_id=order.instrument_id,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            reason="target position is missing or close volume exceeds its unreserved quantity",
            required=Money.zero(),
            available=Money.zero(),
        )
