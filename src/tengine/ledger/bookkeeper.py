"""The bookkeeper: engine events in, books out.

Positions and postings cannot be computed independently, because posting a fill needs
the cost basis the position held *before* that fill. This class owns the ordering: the
portfolio is updated first, and the resulting ``PositionChange`` is what the posting is
built from. Getting that backwards is the classic realised-PnL bug -- the basis has
already moved by the time the posting reads it, so every close books a gain of zero.

Like the engine, this is a synchronous projection with no I/O and no clock read.
Timestamps come from the events. It is rebuilt after a restart by replaying the
journal, which is why it needs no snapshot of its own: everything here is a pure
function of the event sequence.

It consumes the engine's *output* (``OrderFilled``) rather than its input, which is the
right coupling -- the books record what happened, and only a fill is something that
happened. Orders that were rejected, cancelled, or are still resting have no accounting
consequence and are correctly ignored.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from tengine.core.events import (
    AccountId,
    AdminBalanceAdjusted,
    Event,
    FundsDeposited,
    FundsWithdrawn,
    InstrumentId,
    OrderFilled,
)
from tengine.core.fixed import Money
from tengine.ledger.accounts import LedgerAccount
from tengine.ledger.entries import Transaction, fill_idempotency_key
from tengine.ledger.posting import (
    post_admin_adjustment,
    post_deposit,
    post_fill,
    post_withdrawal,
)
from tengine.ledger.state import LedgerState
from tengine.portfolio.state import Marks, PortfolioState

__all__ = ["Bookkeeper"]


class Bookkeeper:
    """Keeps the ledger and the portfolio in step with the engine's fills."""

    __slots__ = ("ledger", "portfolio")

    def __init__(self, multipliers: Mapping[InstrumentId, int] | None = None) -> None:
        self.ledger = LedgerState()
        self.portfolio = PortfolioState(multipliers)

    # ---- consuming events ---------------------------------------------------

    def apply(self, event: Event) -> list[Transaction]:
        """Fold one event into the books, returning what was posted.

        Events with no accounting consequence return an empty list, so an entire
        journal can be replayed through here exactly as it can through the engine.
        """
        if isinstance(event, OrderFilled):
            return self._on_fill(event)
        if isinstance(event, FundsDeposited):
            existing = self.ledger.transaction_for_key(
                f"deposit-request:{event.request_id}"
                if event.request_id is not None
                else f"deposit:{event.account_id}:{event.ts_ns}:{event.reference}"
            )
            if existing is not None:
                self.validate_deposit(event)
                return [existing]
            return self._post(post_deposit(event))
        if isinstance(event, FundsWithdrawn):
            existing = self.ledger.transaction_for_key(f"withdrawal:{event.idempotency_key}")
            if existing is not None:
                self.validate_withdrawal(event)
                return [existing]
            return self._post(post_withdrawal(event))
        if isinstance(event, AdminBalanceAdjusted):
            existing = self.ledger.transaction_for_key(f"admin-adjustment:{event.idempotency_key}")
            if existing is not None:
                self.validate_admin_adjustment(event)
                return [existing]
            return self._post(post_admin_adjustment(event))
        return []

    def validate_deposit(self, event: FundsDeposited) -> None:
        """Reject invalid amounts and conflicting reuse of a durable deposit identity."""
        if not event.amount.is_positive:
            raise ValueError(f"a deposit must be positive, got {event.amount}")
        if event.request_id is None:
            return
        existing = self.ledger.transaction_for_key(f"deposit-request:{event.request_id}")
        if existing is None:
            return
        candidate = post_deposit(event)
        if (
            existing.txn_id != candidate.txn_id
            or existing.account_id != candidate.account_id
            or existing.idempotency_key != candidate.idempotency_key
            or existing.memo != candidate.memo
            or existing.entries != candidate.entries
        ):
            raise ValueError("idempotency key reused with different deposit data")

    def validate_withdrawal(self, event: FundsWithdrawn) -> None:
        """Reject conflicting withdrawal-key reuse before journalling the event."""
        key = f"withdrawal:{event.idempotency_key}"
        existing = self.ledger.transaction_for_key(key)
        if existing is None:
            if self.cash(event.account_id) < event.amount:
                raise ValueError("insufficient available cash for withdrawal")
            return
        candidate = post_withdrawal(event)
        if (
            existing.txn_id != candidate.txn_id
            or existing.account_id != candidate.account_id
            or existing.idempotency_key != candidate.idempotency_key
            or existing.memo != candidate.memo
            or existing.entries != candidate.entries
        ):
            raise ValueError("idempotency key reused with different withdrawal data")

    def validate_admin_adjustment(self, event: AdminBalanceAdjusted) -> None:
        """Reject conflicting reuse before the event is written to the journal."""
        key = f"admin-adjustment:{event.idempotency_key}"
        existing = self.ledger.transaction_for_key(key)
        if existing is None:
            return
        candidate = post_admin_adjustment(event)
        if (
            existing.txn_id != candidate.txn_id
            or existing.account_id != candidate.account_id
            or existing.idempotency_key != candidate.idempotency_key
            or existing.memo != candidate.memo
            or existing.entries != candidate.entries
        ):
            raise ValueError("idempotency key reused with different adjustment data")

    def apply_all(self, events: Iterable[Event]) -> list[Transaction]:
        posted: list[Transaction] = []
        for event in events:
            posted.extend(self.apply(event))
        return posted

    def _on_fill(self, fill: OrderFilled) -> list[Transaction]:
        # The idempotency check has to happen *before* the portfolio is touched.
        # LedgerState.post would reject a duplicate posting on its own, but by then the
        # position has already moved -- so a replayed fill would double the position
        # while the books stayed correct, and the two would disagree from then on with
        # nothing to indicate when it started. Guarding here keeps both projections
        # advancing together or not at all.
        if self.ledger.was_posted(fill_idempotency_key(fill.fill_id)):
            return []

        # Order matters: the posting needs the basis as it stood *before* this fill,
        # which is exactly what the change object carries.
        change = self.portfolio.apply(fill)
        return self._post(post_fill(fill, change))

    @staticmethod
    def _post_guard(posted: bool, transaction: Transaction) -> list[Transaction]:
        return [transaction] if posted else []

    def _post(self, transaction: Transaction) -> list[Transaction]:
        return self._post_guard(self.ledger.post(transaction), transaction)

    # ---- account views ------------------------------------------------------

    def cash(self, account_id: AccountId) -> Money:
        return self.ledger.cash(account_id)

    def realized_pnl(self, account_id: AccountId) -> Money:
        """From the ledger, which is authoritative. The portfolio's per-instrument
        figures must agree, and a property test asserts they do."""
        return self.ledger.balance(account_id, LedgerAccount.REALIZED_PNL)

    def fees_paid(self, account_id: AccountId) -> Money:
        return self.ledger.balance(account_id, LedgerAccount.FEES)

    def unrealized_pnl(self, account_id: AccountId, marks: Marks) -> Money:
        return self.portfolio.unrealized_pnl(account_id, marks)

    def equity(self, account_id: AccountId, marks: Marks) -> Money:
        """Cash plus the market value of open positions.

        Shorts contribute negatively, because their market value is what it would cost
        to close them. Equivalently -- and asserted as a property --
        ``equity == deposits + admin adjustments + realised - fees + unrealised``.
        """
        return self.cash(account_id) + self.portfolio.market_value(account_id, marks)

    def account_ids(self) -> tuple[AccountId, ...]:
        """Every account known to either projection."""
        return tuple(sorted(set(self.ledger.account_ids()) | set(self.portfolio.account_ids())))
