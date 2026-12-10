"""The ledger: posted transactions and the balances derived from them.

Balances are a **cache**. The transactions are the truth. That distinction is the one
thing to hold onto while reading this file, and it is why ``recomputed_balances``
exists alongside ``balance``: the property tests assert the two agree for any sequence
of postings, which is what makes the cache safe to read.

Everything here is synchronous and in memory. Phase 3 writes the same entries to
``ledger_entries`` through a repository; nothing in this module needs to change for
that, because a projection that can be rebuilt by replaying events does not need to be
told how it will eventually be stored.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping

from tengine.core.events import AccountId
from tengine.core.fixed import Money
from tengine.ledger.accounts import LedgerAccount, balance_of
from tengine.ledger.entries import Transaction

__all__ = ["LedgerState"]

_ZERO: Money = Money(0)

type _Key = tuple[AccountId, LedgerAccount]


class LedgerState:
    """Append-only transactions plus the balance cache they imply."""

    __slots__ = ("_credits", "_debits", "_keys", "_transactions")

    def __init__(self) -> None:
        self._transactions: list[Transaction] = []
        self._debits: dict[_Key, Money] = defaultdict(lambda: _ZERO)
        self._credits: dict[_Key, Money] = defaultdict(lambda: _ZERO)
        self._keys: set[str] = set()

    # ---- posting ------------------------------------------------------------

    def post(self, transaction: Transaction) -> bool:
        """Post a transaction. Returns False if it was already posted.

        Returning a flag rather than raising is the right shape for an idempotency
        guard: a retry after a crash is *expected*, not exceptional, and the caller's
        correct response is to carry on rather than to handle an error.
        """
        if transaction.idempotency_key in self._keys:
            return False

        self._keys.add(transaction.idempotency_key)
        self._transactions.append(transaction)
        for entry in transaction.entries:
            key = (transaction.account_id, entry.account)
            if entry.debit.is_positive:
                self._debits[key] = self._debits[key] + entry.debit
            if entry.credit.is_positive:
                self._credits[key] = self._credits[key] + entry.credit
        return True

    def post_all(self, transactions: Iterable[Transaction]) -> int:
        """Post many, returning how many were new."""
        return sum(1 for transaction in transactions if self.post(transaction))

    def was_posted(self, idempotency_key: str) -> bool:
        return idempotency_key in self._keys

    def transaction_for_key(self, idempotency_key: str) -> Transaction | None:
        """Return the original posting so a retried event can repair its SQL projection."""
        return next(
            (
                transaction
                for transaction in self._transactions
                if transaction.idempotency_key == idempotency_key
            ),
            None,
        )

    # ---- reading ------------------------------------------------------------

    def balance(self, account_id: AccountId, account: LedgerAccount) -> Money:
        """Balance in the account's natural direction: positive means normal."""
        key = (account_id, account)
        return balance_of(
            account,
            debits=self._debits.get(key, _ZERO),
            credits=self._credits.get(key, _ZERO),
        )

    def balances(self, account_id: AccountId) -> dict[LedgerAccount, Money]:
        """Every account's balance, including the zeroes, so callers need no defaults."""
        return {account: self.balance(account_id, account) for account in LedgerAccount}

    def cash(self, account_id: AccountId) -> Money:
        return self.balance(account_id, LedgerAccount.CASH)

    def transactions(self, account_id: AccountId | None = None) -> tuple[Transaction, ...]:
        """Posted transactions in order, optionally for one account."""
        if account_id is None:
            return tuple(self._transactions)
        return tuple(t for t in self._transactions if t.account_id == account_id)

    def account_ids(self) -> tuple[AccountId, ...]:
        """Every account that has been posted to, in a deterministic order."""
        return tuple(sorted({transaction.account_id for transaction in self._transactions}))

    # ---- invariants ---------------------------------------------------------

    @property
    def total_debits(self) -> Money:
        return sum(self._debits.values(), _ZERO)

    @property
    def total_credits(self) -> Money:
        return sum(self._credits.values(), _ZERO)

    @property
    def is_balanced(self) -> bool:
        """The trial balance. Should never be False, for any input, ever."""
        return self.total_debits == self.total_credits

    def recomputed_balances(self, account_id: AccountId) -> dict[LedgerAccount, Money]:
        """Balances derived from scratch by walking every entry.

        The cache exists so reads are cheap; this exists so the cache can be proven
        right. A property test asserts they agree over random sequences of postings,
        which is the check that catches an incremental update path drifting from the
        definition it is supposed to implement.
        """
        debits: dict[LedgerAccount, Money] = defaultdict(lambda: _ZERO)
        credits: dict[LedgerAccount, Money] = defaultdict(lambda: _ZERO)

        for transaction in self._transactions:
            if transaction.account_id != account_id:
                continue
            for entry in transaction.entries:
                debits[entry.account] = debits[entry.account] + entry.debit
                credits[entry.account] = credits[entry.account] + entry.credit

        return {
            account: balance_of(account, debits=debits[account], credits=credits[account])
            for account in LedgerAccount
        }

    def accounting_equation(self, account_id: AccountId) -> tuple[Money, Money]:
        """``(assets, liabilities + equity)``. The two must be equal.

        Concretely: ``CASH + SECURITIES`` against
        ``SECURITIES_SOLD_SHORT + OPENING_BALANCE + ADMIN_ADJUSTMENTS + REALIZED_PNL
        - FEES - WITHDRAWALS``.
        Returning both sides rather than a bool makes a failure legible -- the amount
        by which they differ is usually enough to identify which posting was wrong.
        """
        held = self.balances(account_id)
        assets = held[LedgerAccount.CASH] + held[LedgerAccount.SECURITIES]
        claims = (
            held[LedgerAccount.SECURITIES_SOLD_SHORT]
            + held[LedgerAccount.OPENING_BALANCE]
            + held[LedgerAccount.ADMIN_ADJUSTMENTS]
            + held[LedgerAccount.REALIZED_PNL]
            - held[LedgerAccount.FEES]
            - held[LedgerAccount.WITHDRAWALS]
        )
        return assets, claims

    def as_mapping(self, account_id: AccountId) -> Mapping[str, str]:
        """Balances as plain strings, for logging and snapshot comparison."""
        return {account.value: str(amount) for account, amount in self.balances(account_id).items()}
