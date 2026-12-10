"""The chart of accounts.

Six accounts, which is the smallest set that can express everything a paper-trading
account does without special cases:

* ``CASH`` -- settled cash. An asset.
* ``SECURITIES`` -- long positions **at cost**, not at market. An asset. Holding it at
  cost is what makes unrealised PnL a derived figure rather than something the ledger
  has to be told about, and it is why the books need no revaluation entry when a price
  moves.
* ``SECURITIES_SOLD_SHORT`` -- the obligation to return borrowed stock, at the price it
  was sold for. A liability, and the reason shorts do not simply appear as negative
  ``SECURITIES``: a short is something you *owe*, not something you own less of.
* ``REALIZED_PNL`` -- gains and losses crystallised by closing a position. Revenue.
* ``FEES`` -- commissions and charges. An expense.
* ``OPENING_BALANCE`` -- the contra account funding deposits. Equity.

Normal balances
---------------
Every account has a side on which its balance naturally sits, and getting one wrong
inverts a number somewhere far away. Rather than let each call site remember, the rule
lives in ``normal_side`` and ``balance_of`` derives from it -- so a new account type is
one enum member plus one table entry, and cannot be half-added.

The accounting equation this produces, asserted in the property tests:

    CASH + SECURITIES = SECURITIES_SOLD_SHORT + OPENING_BALANCE + REALIZED_PNL - FEES
"""

from __future__ import annotations

from enum import Enum
from typing import Final

from tengine.core.fixed import Money

__all__ = ["LedgerAccount", "NormalSide", "balance_of"]


class NormalSide(Enum):
    """Which side of the ledger an account's balance naturally sits on.

    Named ``NormalSide`` rather than ``Side`` because ``tengine.core.events.Side`` is
    BUY/SELL, and two enums called ``Side`` in one codebase is a bug waiting to happen.
    """

    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


class LedgerAccount(Enum):
    """The chart of accounts. Values are what land in the database."""

    CASH = "CASH"
    SECURITIES = "SECURITIES"
    SECURITIES_SOLD_SHORT = "SECURITIES_SOLD_SHORT"
    REALIZED_PNL = "REALIZED_PNL"
    FEES = "FEES"
    OPENING_BALANCE = "OPENING_BALANCE"
    ADMIN_ADJUSTMENTS = "ADMIN_ADJUSTMENTS"
    WITHDRAWALS = "WITHDRAWALS"

    @property
    def normal_side(self) -> NormalSide:
        return _NORMAL_SIDE[self]

    @property
    def is_asset(self) -> bool:
        return self in _ASSETS


_NORMAL_SIDE: Final[dict[LedgerAccount, NormalSide]] = {
    LedgerAccount.CASH: NormalSide.DEBIT,
    LedgerAccount.SECURITIES: NormalSide.DEBIT,
    LedgerAccount.FEES: NormalSide.DEBIT,
    LedgerAccount.SECURITIES_SOLD_SHORT: NormalSide.CREDIT,
    LedgerAccount.REALIZED_PNL: NormalSide.CREDIT,
    LedgerAccount.OPENING_BALANCE: NormalSide.CREDIT,
    LedgerAccount.ADMIN_ADJUSTMENTS: NormalSide.CREDIT,
    LedgerAccount.WITHDRAWALS: NormalSide.DEBIT,
}

_ASSETS: Final = frozenset({LedgerAccount.CASH, LedgerAccount.SECURITIES})


def balance_of(account: LedgerAccount, *, debits: Money, credits: Money) -> Money:
    """Net balance in the account's natural direction, so it reads positive when normal.

    A debit-normal account (cash, securities held, fees paid) grows with debits; a
    credit-normal one (short obligations, realised gains, deposits) grows with credits.
    Returning the balance already signed the right way means no caller has to remember
    which is which -- the single most common source of a sign error in a hand-rolled
    ledger.
    """
    if account.normal_side is NormalSide.DEBIT:
        return debits - credits
    return credits - debits
