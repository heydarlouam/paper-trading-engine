"""Posting rules: turning what happened into what the books say.

Four shapes, one per thing a fill can do to a position. Worked examples use round
numbers; the code handles the general case.

**Open or increase a long** -- buy 100 @ $50, $1 fee::

    Dr SECURITIES  5000      Cr CASH  5000
    Dr FEES           1      Cr CASH     1

**Reduce a long** -- sell 100 @ $55 against a $50 basis::

    Dr CASH        5500      Cr SECURITIES     5000
                             Cr REALIZED_PNL    500

The proceeds split into the basis coming back out of ``SECURITIES`` and the gain. A
*loss* moves ``REALIZED_PNL`` to the debit side instead, and the entry still balances
because the basis released is then larger than the proceeds.

**Open or increase a short** -- sell 100 @ $50 with no position::

    Dr CASH        5000      Cr SECURITIES_SOLD_SHORT  5000

The cash is real and arrives immediately; the liability is the obligation to give the
stock back. This is why shorts are not just negative ``SECURITIES``: you owe something.

**Reduce a short** -- buy back 100 @ $45 against a $50 short::

    Dr SECURITIES_SOLD_SHORT  5000      Cr CASH             4500
                                        Cr REALIZED_PNL      500

**Flip** -- a fill larger than the position it opposes is a close *and* an open, and
emits the entries for both in one transaction. Nothing special is needed here because
``PositionChange`` already reports the two portions separately.

Why realised PnL is never rounded on its own
--------------------------------------------
It is always ``proceeds - cost``, both of which are computed once and reused as entry
amounts. Rounding it independently would let the two sides of the transaction disagree
by a nanodollar, and a ledger that fails to balance by a nanodollar is exactly as
broken as one that fails by a million.
"""

from __future__ import annotations

from tengine.core.events import (
    AdminBalanceAdjusted,
    FillId,
    FinancialDirection,
    FundsDeposited,
    FundsWithdrawn,
    OrderFilled,
)
from tengine.core.fixed import Money
from tengine.ledger.accounts import LedgerAccount
from tengine.ledger.entries import Entry, Transaction, fill_idempotency_key
from tengine.portfolio.positions import PositionChange

__all__ = ["post_admin_adjustment", "post_deposit", "post_fill", "post_withdrawal"]

_ZERO: Money = Money(0)


def _exposure_account(*, long: bool) -> LedgerAccount:
    """Long exposure is an asset; short exposure is a liability."""
    return LedgerAccount.SECURITIES if long else LedgerAccount.SECURITIES_SOLD_SHORT


def post_fill(fill: OrderFilled, change: PositionChange) -> Transaction:
    """Build the balanced posting for one fill.

    ``change`` supplies the decomposition -- how much closed, at what basis, and how
    much opened -- which is why this takes both rather than recomputing position maths
    it would then have to keep in step.
    """
    entries: list[Entry] = []

    if change.closed_quantity.is_positive:
        entries.extend(_closing_entries(change))
    if change.opened_quantity.is_positive:
        entries.extend(_opening_entries(change))
    if fill.fees.is_positive:
        entries.append(Entry.debit_of(LedgerAccount.FEES, fill.fees))
        entries.append(Entry.credit_of(LedgerAccount.CASH, fill.fees))

    return Transaction(
        txn_id=_fill_txn_id(fill.fill_id),
        account_id=fill.account_id,
        idempotency_key=fill_idempotency_key(fill.fill_id),
        ts_ns=fill.ts_ns,
        memo=f"{fill.side.value} {fill.quantity} {fill.instrument_id} @ {fill.price}",
        entries=tuple(entries),
    )


def _debit(account: LedgerAccount, amount: Money) -> list[Entry]:
    """One debit, or none at all when the amount is zero.

    An ``Entry`` must have exactly one non-zero side, so an amount of zero has no valid
    entry to write -- and it needs none, because it moves no value and the transaction
    balances without it. This is not hypothetical: an option expiring worthless closes
    at a price of exactly zero, so its proceeds are zero while its basis and realised
    PnL are not.
    """
    return [Entry.debit_of(account, amount)] if amount.is_positive else []


def _credit(account: LedgerAccount, amount: Money) -> list[Entry]:
    return [Entry.credit_of(account, amount)] if amount.is_positive else []


def _closing_entries(change: PositionChange) -> list[Entry]:
    """Release basis, take or pay cash, and book the difference to realised PnL."""
    was_long = change.before.is_long
    exposure = _exposure_account(long=was_long)
    entries: list[Entry] = []

    if was_long:
        # Sold what we held: cash in, basis out of SECURITIES.
        entries += _debit(LedgerAccount.CASH, change.closed_proceeds)
        entries += _credit(exposure, change.closed_cost)
    else:
        # Bought back what we owed: liability out, cash paid.
        entries += _debit(exposure, change.closed_cost)
        entries += _credit(LedgerAccount.CASH, change.closed_proceeds)

    realized = change.realized_pnl
    if realized.is_positive:
        entries += _credit(LedgerAccount.REALIZED_PNL, realized)
    elif realized.is_negative:
        entries += _debit(LedgerAccount.REALIZED_PNL, -realized)

    return entries


def _opening_entries(change: PositionChange) -> list[Entry]:
    """Take on exposure: an asset when buying, a liability when selling."""
    buying = change.side.is_buy
    exposure = _exposure_account(long=buying)

    if buying:
        return _debit(exposure, change.opened_cost) + _credit(
            LedgerAccount.CASH, change.opened_cost
        )
    return _debit(LedgerAccount.CASH, change.opened_cost) + _credit(exposure, change.opened_cost)


def post_admin_adjustment(event: AdminBalanceAdjusted) -> Transaction:
    """Post an administrator credit/debit as a balanced equity movement."""
    if event.direction is FinancialDirection.CREDIT:
        entries = (
            Entry.debit_of(LedgerAccount.CASH, event.amount),
            Entry.credit_of(LedgerAccount.ADMIN_ADJUSTMENTS, event.amount),
        )
    else:
        entries = (
            Entry.debit_of(LedgerAccount.ADMIN_ADJUSTMENTS, event.amount),
            Entry.credit_of(LedgerAccount.CASH, event.amount),
        )
    return Transaction(
        txn_id=event.adjustment_id,
        account_id=event.account_id,
        idempotency_key=f"admin-adjustment:{event.idempotency_key}",
        ts_ns=event.ts_ns,
        memo=(
            f"admin {event.direction.value.lower()} {event.amount} "
            f"by {event.actor_user_id}: {event.reason}"
        ),
        entries=entries,
    )


def post_deposit(event: FundsDeposited) -> Transaction:
    """Fund an account: ``Dr CASH / Cr OPENING_BALANCE``.

    Money enters the books through a posting like everything else. A balance conjured
    directly into the cache would be unauditable and would break the property that
    balances are derivable from entries.
    """
    if not event.amount.is_positive:
        raise ValueError(f"a deposit must be positive, got {event.amount}")

    return Transaction(
        txn_id=(
            f"txn-deposit-request-{event.request_id}"
            if event.request_id is not None
            else f"txn-deposit-{event.account_id}-{event.ts_ns}"
        ),
        account_id=event.account_id,
        idempotency_key=(
            f"deposit-request:{event.request_id}"
            if event.request_id is not None
            else f"deposit:{event.account_id}:{event.ts_ns}:{event.reference}"
        ),
        ts_ns=event.ts_ns,
        memo=f"deposit {event.amount}: {event.reference}",
        entries=(
            Entry.debit_of(LedgerAccount.CASH, event.amount),
            Entry.credit_of(LedgerAccount.OPENING_BALANCE, event.amount),
        ),
    )


def post_withdrawal(event: FundsWithdrawn) -> Transaction:
    """Record an approved withdrawal: Dr WITHDRAWALS / Cr CASH."""
    if not event.amount.is_positive:
        raise ValueError(f"a withdrawal must be positive, got {event.amount}")
    return Transaction(
        txn_id=f"txn-withdrawal-{event.withdrawal_id}",
        account_id=event.account_id,
        idempotency_key=f"withdrawal:{event.idempotency_key}",
        ts_ns=event.ts_ns,
        memo=f"withdrawal {event.amount} approved by {event.actor_user_id}: {event.reason}",
        entries=(
            Entry.debit_of(LedgerAccount.WITHDRAWALS, event.amount),
            Entry.credit_of(LedgerAccount.CASH, event.amount),
        ),
    )


def _fill_txn_id(fill_id: FillId) -> str:
    """Derived from the fill, never generated: a random id would break replay."""
    return f"txn-fill-{fill_id}"
