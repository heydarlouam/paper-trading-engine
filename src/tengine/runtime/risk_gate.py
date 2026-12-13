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
    MarketQuote,
    MarketTrade,
    OrderAmendRequested,
    OrderId,
    OrderRiskRejected,
    OrderSubmitted,
    OrderTriggerRejectRequested,
    OrderType,
    PositionId,
    Side,
)
from tengine.core.fixed import Money, Quantity
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.oms.order import Order
from tengine.risk.monitor import MarginAssessment, assess
from tengine.risk.policy import RiskPolicy
from tengine.risk.snapshot import AccountSnapshot, snapshot_of
from tengine.runtime.marks import marks_for

__all__ = ["RiskGate"]


@dataclass(slots=True)
class RiskGate:
    """Screens orders and tracks each account's margin state."""

    engine: EngineState
    books: Bookkeeper
    policy: RiskPolicy = field(default_factory=RiskPolicy)
    staleness: StalenessTracker | None = None

    margin_accounts: set[AccountId] = field(default_factory=set)
    """Accounts trading on margin. Populated at startup and on registration."""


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
        """Build a CFD account snapshot; pending orders reserve no margin or cash."""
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
            is_margin_account=self.is_margin(account_id),
        )

    def assess(self, account_id: AccountId, now_ns: int) -> MarginAssessment:
        return assess(self.snapshot(account_id, now_ns), self.policy)

