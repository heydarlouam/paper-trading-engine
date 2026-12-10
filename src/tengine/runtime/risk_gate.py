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

from dataclasses import dataclass, field

from tengine.core.events import (
    AccountId,
    MarginStatusChanged,
    OrderFilled,
    OrderRiskRejected,
    OrderSubmitted,
)
from tengine.core.fixed import Money, Price, Rounding
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.oms.order import Order
from tengine.risk.daytrades import DayTradeCounter
from tengine.risk.margin import initial_requirement
from tengine.risk.monitor import MarginAssessment, assess
from tengine.risk.policy import MarginState, RiskPolicy
from tengine.risk.pretrade import evaluate
from tengine.risk.snapshot import AccountSnapshot, snapshot_of
from tengine.runtime.marks import mark_of, marks_for

__all__ = ["RiskGate"]


@dataclass(slots=True)
class RiskGate:
    """Screens orders and tracks each account's margin state."""

    engine: EngineState
    books: Bookkeeper
    policy: RiskPolicy = field(default_factory=RiskPolicy)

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

    def snapshot(self, account_id: AccountId, now_ns: int) -> AccountSnapshot:
        pending_margin = Money.zero()
        pending_cash = Money.zero()
        is_margin = self.is_margin(account_id)
        for order in self.engine.working_orders():
            if order.account_id != account_id:
                continue
            price = self._pending_order_price(order)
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

        return snapshot_of(
            self.books,
            account_id,
            marks_for(self.engine, self.books, account_id),
            is_margin_account=is_margin,
            day_trades_used=self.day_trades.count(account_id, now_ns),
            pending_margin=pending_margin,
            pending_cash=pending_cash,
        )

    def _pending_order_price(self, order: Order) -> Price | None:
        """Conservative price used to reserve buying power for an unfilled order."""
        quote = self.engine.last_quote(order.instrument_id)
        market_price = None
        if quote is not None:
            market_price = quote.ask if order.side.value == "BUY" else quote.bid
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

    def screen(self, order: OrderSubmitted) -> OrderRiskRejected | None:
        """Refuse an order, or return None to let it through to the engine."""
        snapshot = self.snapshot(order.account_id, order.ts_ns)
        assessment = assess(snapshot, self.policy)

        decision = evaluate(
            order,
            snapshot,
            self.policy,
            assessment,
            reference_price=(
                order.limit_price or order.stop_price or mark_of(self.engine, order.instrument_id)
            ),
            multiplier=self.books.portfolio.multiplier(order.instrument_id),
        )
        if decision.allowed:
            return None

        return OrderRiskRejected(
            ts_ns=order.ts_ns,
            account_id=order.account_id,
            order_id=order.order_id,
            instrument_id=order.instrument_id,
            side=order.side,
            order_type=order.order_type,
            quantity=order.quantity,
            reason=decision.reason,
            required=decision.required,
            available=decision.available,
        )
