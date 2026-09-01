"""Ledger entries and transactions.

The central invariant of double-entry bookkeeping -- that debits equal credits -- is
enforced in ``Transaction.__post_init__``, which means **an unbalanced transaction
cannot be constructed**. That is a deliberately stronger position than checking
balances after the fact: a validation pass can be forgotten at one call site, whereas
a constructor cannot be bypassed. By the time anything else in the system sees a
``Transaction``, it is already known to balance.

Entries are single-sided by the same reasoning. A row carrying both a debit and a
credit is either a mistake or a netting that hides what actually happened, and the
database has a matching CHECK constraint, so allowing it here would only defer the
error to the moment of persistence.

Idempotency
-----------
Every transaction carries a key derived from what caused it -- for a fill, the fill id.
Posting is therefore safe to retry: a duplicate is rejected by ``LedgerState`` and by a
unique index in the database. This is the difference between a system that survives a
crash between "fill written" and "posting written", and one that quietly doubles
somebody's cash.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tengine.core.events import AccountId, FillId
from tengine.core.fixed import Money
from tengine.ledger.accounts import LedgerAccount, balance_of

__all__ = ["Entry", "Transaction", "fill_idempotency_key"]

_ZERO: Money = Money(0)


def fill_idempotency_key(fill_id: FillId) -> str:
    """The key under which a fill's posting is recorded, exactly once."""
    return f"fill:{fill_id}"


@dataclass(frozen=True, slots=True, kw_only=True)
class Entry:
    """One side of a posting. Exactly one of ``debit``/``credit`` is non-zero."""

    account: LedgerAccount
    debit: Money = _ZERO
    credit: Money = _ZERO

    def __post_init__(self) -> None:
        if self.debit.is_negative or self.credit.is_negative:
            raise ValueError(
                f"entry amounts are magnitudes and cannot be negative: "
                f"{self.account.value} debit={self.debit} credit={self.credit}. "
                f"To move value the other way, put it on the other side."
            )
        if self.debit.is_zero == self.credit.is_zero:
            raise ValueError(
                f"entry on {self.account.value} must have exactly one side: "
                f"debit={self.debit} credit={self.credit}"
            )

    @classmethod
    def debit_of(cls, account: LedgerAccount, amount: Money) -> Entry:
        return cls(account=account, debit=amount)

    @classmethod
    def credit_of(cls, account: LedgerAccount, amount: Money) -> Entry:
        return cls(account=account, credit=amount)

    @property
    def amount(self) -> Money:
        """The non-zero side, as a magnitude."""
        return self.debit if self.credit.is_zero else self.credit


@dataclass(frozen=True, slots=True, kw_only=True)
class Transaction:
    """A balanced set of entries, posted atomically against one account."""

    txn_id: str
    account_id: AccountId
    idempotency_key: str
    ts_ns: int
    memo: str
    entries: tuple[Entry, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if len(self.entries) < 2:
            raise ValueError(
                f"transaction {self.txn_id} has {len(self.entries)} entries; double-entry "
                f"needs at least two"
            )
        if self.total_debits != self.total_credits:
            raise ValueError(
                f"transaction {self.txn_id} does not balance: debits {self.total_debits} "
                f"!= credits {self.total_credits}. Every posting must conserve value."
            )
        if not self.idempotency_key:
            raise ValueError(f"transaction {self.txn_id} has no idempotency key")

    @property
    def total_debits(self) -> Money:
        return sum((entry.debit for entry in self.entries), _ZERO)

    @property
    def total_credits(self) -> Money:
        return sum((entry.credit for entry in self.entries), _ZERO)

    def net(self, account: LedgerAccount) -> Money:
        """Signed movement in ``account``, in its natural direction."""
        debits = sum((e.debit for e in self.entries if e.account is account), _ZERO)
        credits = sum((e.credit for e in self.entries if e.account is account), _ZERO)
        return balance_of(account, debits=debits, credits=credits)
