"""Assemble the current CFD account snapshot from live quotes and ledger state.

The module is intentionally not an order-acceptance gate. Demo orders are accepted
without a buying-power reservation; the account snapshot exists for live valuation
and negative-equity Stop Out monitoring.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tengine.core.events import AccountId
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.risk.monitor import MarginAssessment, assess
from tengine.risk.policy import RiskPolicy
from tengine.risk.snapshot import AccountSnapshot, snapshot_of
from tengine.runtime.marks import marks_for

__all__ = ["RiskGate"]


@dataclass(slots=True)
class RiskGate:
    """Build fresh CFD account snapshots and classify their margin health."""

    engine: EngineState
    books: Bookkeeper
    policy: RiskPolicy = field(default_factory=RiskPolicy)
    staleness: StalenessTracker | None = None

    margin_accounts: set[AccountId] = field(default_factory=set)
    """Accounts trading on margin. Populated at startup and on registration."""

    def register_account(self, account_id: AccountId, *, is_margin: bool) -> None:
        if is_margin:
            self.margin_accounts.add(account_id)
        else:
            self.margin_accounts.discard(account_id)

    def is_margin(self, account_id: AccountId) -> bool:
        return account_id in self.margin_accounts

    def snapshot(
        self, account_id: AccountId, now_ns: int, *, include_stale_marks: bool = False
    ) -> AccountSnapshot:
        """Build a snapshot; absent or stale quotes are reported as unmarked positions."""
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
