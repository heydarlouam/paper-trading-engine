"""The ledger: chart of accounts, entry validation, posting rules, and balances."""

from __future__ import annotations

import pytest

from tengine.core.events import FundsDeposited, FundsWithdrawn, Side
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.ledger.accounts import LedgerAccount, NormalSide, balance_of
from tengine.ledger.entries import Entry, Transaction, fill_idempotency_key
from tengine.ledger.posting import post_deposit, post_fill, post_withdrawal
from tengine.ledger.state import LedgerState
from tengine.portfolio.positions import Position, apply_fill
from tests.support import AAPL, ALICE, BOB, deposit, fill

ZERO = Money.zero()


def entry(account: LedgerAccount, debit: str = "0", credit: str = "0") -> Entry:
    return Entry(account=account, debit=Money.parse(debit), credit=Money.parse(credit))


def txn(*entries: Entry, key: str = "k1", account: str = str(ALICE)) -> Transaction:
    from tengine.core.events import AccountId

    return Transaction(
        txn_id="t1",
        account_id=AccountId(account),
        idempotency_key=key,
        ts_ns=1,
        memo="test",
        entries=entries,
    )


class TestChartOfAccounts:
    def test_every_account_has_a_normal_side(self) -> None:
        """A missing entry would KeyError at runtime rather than fail a check."""
        for account in LedgerAccount:
            assert account.normal_side in (NormalSide.DEBIT, NormalSide.CREDIT)

    @pytest.mark.parametrize(
        ("account", "side"),
        [
            (LedgerAccount.CASH, NormalSide.DEBIT),
            (LedgerAccount.SECURITIES, NormalSide.DEBIT),
            (LedgerAccount.FEES, NormalSide.DEBIT),
            (LedgerAccount.SECURITIES_SOLD_SHORT, NormalSide.CREDIT),
            (LedgerAccount.REALIZED_PNL, NormalSide.CREDIT),
            (LedgerAccount.OPENING_BALANCE, NormalSide.CREDIT),
            (LedgerAccount.WITHDRAWALS, NormalSide.DEBIT),
        ],
    )
    def test_normal_sides(self, account: LedgerAccount, side: NormalSide) -> None:
        assert account.normal_side is side

    def test_a_short_is_a_liability_not_a_negative_asset(self) -> None:
        """You *owe* borrowed stock; you do not own less of it."""
        assert not LedgerAccount.SECURITIES_SOLD_SHORT.is_asset
        assert LedgerAccount.SECURITIES.is_asset

    def test_debit_normal_accounts_grow_with_debits(self) -> None:
        assert balance_of(
            LedgerAccount.CASH, debits=Money.parse("100"), credits=Money.parse("40")
        ) == Money.parse("60")

    def test_credit_normal_accounts_grow_with_credits(self) -> None:
        assert balance_of(
            LedgerAccount.REALIZED_PNL, debits=Money.parse("40"), credits=Money.parse("100")
        ) == Money.parse("60")


class TestEntryValidation:
    def test_an_entry_must_have_exactly_one_side(self) -> None:
        with pytest.raises(ValueError, match="exactly one side"):
            entry(LedgerAccount.CASH, debit="10", credit="10")

    def test_an_empty_entry_is_refused(self) -> None:
        with pytest.raises(ValueError, match="exactly one side"):
            entry(LedgerAccount.CASH)

    def test_negative_amounts_are_refused(self) -> None:
        """Amounts are magnitudes; direction is which side they sit on."""
        with pytest.raises(ValueError, match="cannot be negative"):
            entry(LedgerAccount.CASH, debit="-10")

    def test_amount_reports_the_populated_side(self) -> None:
        assert Entry.debit_of(LedgerAccount.CASH, Money.parse("10")).amount == Money.parse("10")
        assert Entry.credit_of(LedgerAccount.CASH, Money.parse("7")).amount == Money.parse("7")


class TestTransactionValidation:
    def test_an_unbalanced_transaction_cannot_be_constructed(self) -> None:
        """The central invariant, enforced where it cannot be bypassed."""
        with pytest.raises(ValueError, match="does not balance"):
            txn(
                entry(LedgerAccount.CASH, debit="100"),
                entry(LedgerAccount.OPENING_BALANCE, credit="99"),
            )

    def test_a_single_entry_is_not_double_entry(self) -> None:
        with pytest.raises(ValueError, match="needs at least two"):
            txn(entry(LedgerAccount.CASH, debit="100"))

    def test_a_transaction_needs_an_idempotency_key(self) -> None:
        with pytest.raises(ValueError, match="no idempotency key"):
            txn(
                entry(LedgerAccount.CASH, debit="100"),
                entry(LedgerAccount.OPENING_BALANCE, credit="100"),
                key="",
            )

    def test_totals_are_reported(self) -> None:
        transaction = txn(
            entry(LedgerAccount.CASH, debit="100"),
            entry(LedgerAccount.OPENING_BALANCE, credit="100"),
        )
        assert transaction.total_debits == Money.parse("100")
        assert transaction.total_credits == Money.parse("100")

    def test_net_reports_movement_in_the_natural_direction(self) -> None:
        transaction = txn(
            entry(LedgerAccount.CASH, debit="100"),
            entry(LedgerAccount.OPENING_BALANCE, credit="100"),
        )
        assert transaction.net(LedgerAccount.CASH) == Money.parse("100")
        assert transaction.net(LedgerAccount.OPENING_BALANCE) == Money.parse("100")
        assert transaction.net(LedgerAccount.FEES).is_zero


class TestWithdrawalPosting:
    def test_withdrawal_debits_withdrawals_and_credits_cash(self) -> None:
        event = FundsWithdrawn(
            ts_ns=6,
            withdrawal_id="withdrawal-1",
            idempotency_key="withdrawal-request-1",
            account_id=ALICE,
            actor_user_id="admin-1",
            amount=Money.parse("125.50"),
            reason="approved demo withdrawal",
        )
        transaction = post_withdrawal(event)
        assert transaction.net(LedgerAccount.WITHDRAWALS) == Money.parse("125.50")
        assert transaction.net(LedgerAccount.CASH) == Money.parse("-125.50")
        assert transaction.idempotency_key == "withdrawal:withdrawal-request-1"

    def test_withdrawal_is_replay_idempotent(self) -> None:
        event = FundsWithdrawn(
            ts_ns=6,
            withdrawal_id="withdrawal-1",
            idempotency_key="withdrawal-request-1",
            account_id=ALICE,
            actor_user_id="admin-1",
            amount=Money.parse("125.50"),
            reason="approved demo withdrawal",
        )
        ledger = LedgerState()
        transaction = post_withdrawal(event)
        assert ledger.post(transaction) is True
        assert ledger.post(post_withdrawal(event)) is False
        # One withdrawal of 125.50 from a zero balance: cash is -125.50, and the
        # replayed post must not move it a second time.
        assert ledger.cash(ALICE) == Money.parse("-125.50")
        assert ledger.balance(ALICE, LedgerAccount.WITHDRAWALS) == Money.parse("125.50")


class TestDepositPosting:
    def test_a_deposit_debits_cash_and_credits_opening_balance(self) -> None:
        transaction = post_deposit(deposit("10000"))
        assert transaction.net(LedgerAccount.CASH) == Money.parse("10000")
        assert transaction.net(LedgerAccount.OPENING_BALANCE) == Money.parse("10000")

    def test_a_non_positive_deposit_is_refused(self) -> None:
        with pytest.raises(ValueError, match="must be positive"):
            post_deposit(deposit("0"))

    def test_the_idempotency_key_is_deterministic(self) -> None:
        """A random key would make replay post the money a second time."""
        event = FundsDeposited(
            ts_ns=5, account_id=ALICE, amount=Money.parse("100"), reference="seed"
        )
        assert post_deposit(event).idempotency_key == post_deposit(event).idempotency_key


def held(quantity: int, average_cost: str) -> Position:
    """A position stated by average price; the stored field is the total."""
    size = Quantity.from_int(quantity)
    return Position(
        account_id=ALICE,
        instrument_id=AAPL,
        quantity=size,
        cost_basis=Price.parse(average_cost).notional(abs(size), Rounding.HALF_EVEN),
    )


def change_for(position: Position, side: Side, quantity: int, price: str):
    return apply_fill(
        position,
        side=side,
        quantity=Quantity.from_int(quantity),
        price=Price.parse(price),
    )


class TestFillPosting:
    """The four worked examples from the posting rules."""

    def test_buying_moves_cash_into_securities(self) -> None:
        flat = Position.flat(ALICE, AAPL)
        transaction = post_fill(
            fill("f1", Side.BUY, 100, "50", fees="1"),
            change_for(flat, Side.BUY, 100, "50"),
        )
        assert transaction.net(LedgerAccount.SECURITIES) == Money.parse("5000")
        assert transaction.net(LedgerAccount.CASH) == Money.parse("-5001")
        assert transaction.net(LedgerAccount.FEES) == Money.parse("1")

    def test_selling_a_long_splits_proceeds_into_basis_and_gain(self) -> None:
        position = held(100, "50")
        transaction = post_fill(
            fill("f2", Side.SELL, 100, "55", fees="1"),
            change_for(position, Side.SELL, 100, "55"),
        )
        assert transaction.net(LedgerAccount.CASH) == Money.parse("5499")
        assert transaction.net(LedgerAccount.SECURITIES) == Money.parse("-5000")
        assert transaction.net(LedgerAccount.REALIZED_PNL) == Money.parse("500")

    def test_a_loss_puts_realized_pnl_on_the_debit_side(self) -> None:
        position = held(100, "50")
        transaction = post_fill(
            fill("f3", Side.SELL, 100, "45"), change_for(position, Side.SELL, 100, "45")
        )
        assert transaction.net(LedgerAccount.REALIZED_PNL) == Money.parse("-500")

    def test_shorting_creates_a_liability_and_real_cash(self) -> None:
        flat = Position.flat(ALICE, AAPL)
        transaction = post_fill(
            fill("f4", Side.SELL, 100, "50"), change_for(flat, Side.SELL, 100, "50")
        )
        assert transaction.net(LedgerAccount.CASH) == Money.parse("5000")
        assert transaction.net(LedgerAccount.SECURITIES_SOLD_SHORT) == Money.parse("5000")
        assert transaction.net(LedgerAccount.SECURITIES).is_zero

    def test_covering_a_short_releases_the_liability(self) -> None:
        short = held(-100, "50")
        transaction = post_fill(
            fill("f5", Side.BUY, 100, "45"), change_for(short, Side.BUY, 100, "45")
        )
        assert transaction.net(LedgerAccount.SECURITIES_SOLD_SHORT) == Money.parse("-5000")
        assert transaction.net(LedgerAccount.CASH) == Money.parse("-4500")
        assert transaction.net(LedgerAccount.REALIZED_PNL) == Money.parse("500")

    def test_a_flip_posts_both_a_close_and_an_open(self) -> None:
        position = held(50, "40")
        transaction = post_fill(
            fill("f6", Side.SELL, 100, "60"), change_for(position, Side.SELL, 100, "60")
        )
        assert transaction.net(LedgerAccount.SECURITIES) == Money.parse("-2000")
        assert transaction.net(LedgerAccount.SECURITIES_SOLD_SHORT) == Money.parse("3000")
        assert transaction.net(LedgerAccount.REALIZED_PNL) == Money.parse("1000")
        assert transaction.net(LedgerAccount.CASH) == Money.parse("6000")

    def test_a_zero_fee_posts_no_fee_entries(self) -> None:
        flat = Position.flat(ALICE, AAPL)
        transaction = post_fill(
            fill("f7", Side.BUY, 100, "50"), change_for(flat, Side.BUY, 100, "50")
        )
        assert all(e.account is not LedgerAccount.FEES for e in transaction.entries)

    def test_the_idempotency_key_comes_from_the_fill(self) -> None:
        flat = Position.flat(ALICE, AAPL)
        transaction = post_fill(
            fill("f8", Side.BUY, 100, "50"), change_for(flat, Side.BUY, 100, "50")
        )
        assert transaction.idempotency_key == fill_idempotency_key(
            fill("f8", Side.BUY, 100, "50").fill_id
        )


class TestLedgerState:
    def test_posting_updates_balances(self) -> None:
        ledger = LedgerState()
        assert ledger.post(post_deposit(deposit("10000")))
        assert ledger.cash(ALICE) == Money.parse("10000")

    def test_a_duplicate_posting_is_a_no_op(self) -> None:
        ledger = LedgerState()
        transaction = post_deposit(deposit("10000"))
        assert ledger.post(transaction) is True
        assert ledger.post(transaction) is False
        assert ledger.cash(ALICE) == Money.parse("10000")

    def test_post_all_reports_how_many_were_new(self) -> None:
        ledger = LedgerState()
        transaction = post_deposit(deposit("100"))
        assert ledger.post_all([transaction, transaction]) == 1

    def test_accounts_are_isolated(self) -> None:
        """Cross-account leakage in the books would be the worst possible bug."""
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("10000", account=ALICE)))
        ledger.post(post_deposit(deposit("500", account=BOB, ts_ns=2)))
        assert ledger.cash(ALICE) == Money.parse("10000")
        assert ledger.cash(BOB) == Money.parse("500")

    def test_unposted_accounts_read_as_zero(self) -> None:
        assert LedgerState().cash(ALICE).is_zero

    def test_balances_include_every_account(self) -> None:
        """Callers should never need a default for a missing key."""
        assert set(LedgerState().balances(ALICE)) == set(LedgerAccount)

    def test_the_trial_balance_holds(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("10000")))
        assert ledger.is_balanced
        assert ledger.total_debits == ledger.total_credits

    def test_the_cache_matches_a_full_recomputation(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("10000")))
        flat = Position.flat(ALICE, AAPL)
        ledger.post(
            post_fill(
                fill("f1", Side.BUY, 100, "50", fees="1"), change_for(flat, Side.BUY, 100, "50")
            )
        )
        assert ledger.balances(ALICE) == ledger.recomputed_balances(ALICE)

    def test_withdrawals_reduce_cash_and_equity_in_the_accounting_equation(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("100")))
        withdrawal = FundsWithdrawn(
            ts_ns=10,
            withdrawal_id="wd-1",
            idempotency_key="wd-key-1",
            account_id=ALICE,
            actor_user_id="admin-1",
            amount=Money.parse("40"),
            reason="approved",
        )
        ledger.post(post_withdrawal(withdrawal))
        assets, claims = ledger.accounting_equation(ALICE)
        assert ledger.cash(ALICE) == Money.parse("60")
        assert assets == claims == Money.parse("60")

    def test_the_accounting_equation_holds(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("10000")))
        assets, claims = ledger.accounting_equation(ALICE)
        assert assets == claims == Money.parse("10000")

    def test_transactions_can_be_filtered_by_account(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("100", account=ALICE)))
        ledger.post(post_deposit(deposit("200", account=BOB, ts_ns=2)))
        assert len(ledger.transactions()) == 2
        assert len(ledger.transactions(ALICE)) == 1

    def test_account_ids_are_sorted(self) -> None:
        ledger = LedgerState()
        ledger.post(post_deposit(deposit("200", account=BOB, ts_ns=2)))
        ledger.post(post_deposit(deposit("100", account=ALICE)))
        assert ledger.account_ids() == (ALICE, BOB)

    def test_was_posted_reports_known_keys(self) -> None:
        ledger = LedgerState()
        transaction = post_deposit(deposit("100"))
        assert not ledger.was_posted(transaction.idempotency_key)
        ledger.post(transaction)
        assert ledger.was_posted(transaction.idempotency_key)
