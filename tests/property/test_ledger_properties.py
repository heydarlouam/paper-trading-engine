"""The Phase 2 acceptance criterion, and the invariants around it.

> for any random valid sequence of orders and fills, ``sum(debits) == sum(credits)``,
> and balances derived from ``ledger_entries`` equal the ``balances`` cache

This is the strongest correctness signal in the project. A fill engine can be subtly
wrong and still look plausible; a ledger that fails to balance is unambiguously broken,
and it fails on the *first* sequence that reaches the broken path. Randomised sequences
find position flips, closes into shorts, and fee interactions that hand-written
examples reliably miss.

Several properties here check the same number by two independent routes -- realised PnL
from postings versus from cost basis, cash from the ledger versus recomputed from the
fills. Agreement between two derivations is much stronger evidence than either being
"the value the code produced".

Note that no solvency check appears here. Cash is allowed to go arbitrarily negative:
the ledger records what happened, and refusing an unaffordable order is a *pre-trade*
concern that arrives with buying power in Phase 4.
"""

from __future__ import annotations

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tengine.core.events import (
    AccountId,
    Event,
    FillId,
    FundsDeposited,
    InstrumentId,
    OrderFilled,
    OrderId,
    Side,
)
from tengine.core.fixed import Money, Price, Quantity, Rounding
from tengine.ledger.accounts import LedgerAccount
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.ledger.entries import Transaction

ALICE = AccountId("acct-alice")
BOB = AccountId("acct-bob")
ACCOUNTS = (ALICE, BOB)
INSTRUMENTS = (InstrumentId("AAPL"), InstrumentId("MSFT"))

_CENT = 10_000_000  # 0.01 at scale 9

# Prices carry two decimal places, like a real venue. Whole-number prices would hide
# rounding entirely; sub-nanodollar ones would test nothing but the clamp.
prices = st.integers(min_value=1, max_value=20_000).map(lambda cents: Price(cents * _CENT))
quantities = st.integers(min_value=1, max_value=500).map(Quantity.from_int)
fees = st.integers(min_value=0, max_value=500).map(lambda cents: Money(cents * _CENT))

CONFIGURED = settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)


@st.composite
def sessions(draw: st.DrawFn) -> list[Event]:
    """Deposits into both accounts, then a random run of fills across them."""
    events: list[Event] = [
        FundsDeposited(
            ts_ns=index,
            account_id=account,
            amount=Money.from_int(draw(st.integers(min_value=1, max_value=1_000_000))),
            reference="opening",
        )
        for index, account in enumerate(ACCOUNTS, start=1)
    ]

    count = draw(st.integers(min_value=1, max_value=25))
    for index in range(count):
        account = draw(st.sampled_from(ACCOUNTS))
        instrument = draw(st.sampled_from(INSTRUMENTS))
        events.append(
            OrderFilled(
                ts_ns=1_000 + index,
                account_id=account,
                order_id=OrderId(f"order-{index}"),
                fill_id=FillId(f"fill-{index}"),
                instrument_id=instrument,
                side=draw(st.sampled_from(Side)),
                price=draw(prices),
                quantity=draw(quantities),
                fees=draw(fees),
                leaves_quantity=Quantity.zero(),
            )
        )
    return events


def run(events: list[Event]) -> Bookkeeper:
    books = Bookkeeper()
    books.apply_all(events)
    return books


class TestTheDoubleEntryInvariant:
    """The headline property."""

    @CONFIGURED
    @given(sessions())
    def test_debits_equal_credits(self, events: list[Event]) -> None:
        books = run(events)
        assert books.ledger.total_debits == books.ledger.total_credits

    @CONFIGURED
    @given(sessions())
    def test_every_transaction_balances_individually(self, events: list[Event]) -> None:
        """A global total could balance by two errors cancelling out."""
        for transaction in run(events).ledger.transactions():
            assert transaction.total_debits == transaction.total_credits

    @CONFIGURED
    @given(sessions())
    def test_every_entry_is_single_sided_and_non_negative(self, events: list[Event]) -> None:
        for transaction in run(events).ledger.transactions():
            for entry in transaction.entries:
                assert not entry.debit.is_negative
                assert not entry.credit.is_negative
                assert entry.debit.is_zero != entry.credit.is_zero

    @CONFIGURED
    @given(sessions())
    def test_the_accounting_equation_holds_per_account(self, events: list[Event]) -> None:
        books = run(events)
        for account in ACCOUNTS:
            assets, claims = books.ledger.accounting_equation(account)
            assert assets == claims, f"{account}: assets {assets} != claims {claims}"


class TestTheBalanceCache:
    @CONFIGURED
    @given(sessions())
    def test_the_cache_matches_a_full_recomputation(self, events: list[Event]) -> None:
        """The second half of the acceptance criterion: the incremental update path
        must agree with the definition it implements."""
        books = run(events)
        for account in ACCOUNTS:
            assert books.ledger.balances(account) == books.ledger.recomputed_balances(account)

    @CONFIGURED
    @given(sessions())
    def test_cash_matches_an_independent_recomputation(self, events: list[Event]) -> None:
        """Cash derived from the fills directly, with no reference to posting logic.

        This is the check that would catch the posting rules being wrong in a way that
        still balances -- a debit and a credit both aimed at the wrong account.
        """
        books = run(events)
        for account in ACCOUNTS:
            expected = Money.zero()
            for event in events:
                if isinstance(event, FundsDeposited) and event.account_id == account:
                    expected = expected + event.amount
                elif isinstance(event, OrderFilled) and event.account_id == account:
                    notional = event.price.notional(event.quantity, Rounding.HALF_EVEN)
                    expected = expected + (notional if event.side is Side.SELL else -notional)
                    expected = expected - event.fees
            assert books.cash(account) == expected


class TestCrossChecks:
    """The same figure, reached two ways."""

    @CONFIGURED
    @given(sessions())
    def test_realized_pnl_agrees_between_projections(self, events: list[Event]) -> None:
        """The ledger sums postings; the portfolio tracks cost basis. Different routes."""
        books = run(events)
        for account in ACCOUNTS:
            assert books.portfolio.realized_pnl(account) == books.realized_pnl(account)

    @CONFIGURED
    @given(sessions())
    def test_fees_paid_match_the_fills(self, events: list[Event]) -> None:
        books = run(events)
        for account in ACCOUNTS:
            expected = sum(
                (
                    event.fees
                    for event in events
                    if isinstance(event, OrderFilled) and event.account_id == account
                ),
                Money.zero(),
            )
            assert books.fees_paid(account) == expected

    @CONFIGURED
    @given(sessions())
    def test_positions_match_the_signed_fill_totals(self, events: list[Event]) -> None:
        books = run(events)
        for account in ACCOUNTS:
            for instrument in INSTRUMENTS:
                expected = Quantity.zero()
                for event in events:
                    if (
                        isinstance(event, OrderFilled)
                        and event.account_id == account
                        and event.instrument_id == instrument
                    ):
                        expected = expected + (
                            event.quantity if event.side.is_buy else -event.quantity
                        )
                assert books.portfolio.position(account, instrument).quantity == expected

    @CONFIGURED
    @given(sessions())
    def test_exposure_agrees_between_the_ledger_and_the_positions(
        self, events: list[Event]
    ) -> None:
        """``SECURITIES - SECURITIES_SOLD_SHORT`` must equal the portfolio's signed basis.

        These are the same quantity recorded twice: the ledger accumulates it from
        postings, the portfolio from cost basis. They agree *exactly* only because
        positions store a total rather than an average price -- with an average, each
        rounding leaves a nanodollar of drift between the two and this assertion needs a
        tolerance. That is what made the change worth making.
        """
        books = run(events)
        for account in ACCOUNTS:
            held = books.ledger.balances(account)
            exposure = held[LedgerAccount.SECURITIES] - held[LedgerAccount.SECURITIES_SOLD_SHORT]
            assert exposure == books.portfolio.signed_basis(account)

    @CONFIGURED
    @given(sessions())
    def test_cost_basis_is_never_negative(self, events: list[Event]) -> None:
        """Direction lives in the quantity; the basis is always a magnitude."""
        books = run(events)
        for account in ACCOUNTS:
            for position in books.portfolio.positions(account, include_flat=True):
                assert not position.cost_basis.is_negative
                assert position.cost_basis.is_zero == position.is_flat

    @CONFIGURED
    @given(sessions())
    def test_equity_agrees_by_both_derivations(self, events: list[Event]) -> None:
        """``cash + market value`` against ``deposits + realised - fees + unrealised``."""
        books = run(events)
        marks = {instrument: Price.from_int(100) for instrument in INSTRUMENTS}
        for account in ACCOUNTS:
            derived = (
                books.ledger.balance(account, LedgerAccount.OPENING_BALANCE)
                + books.realized_pnl(account)
                - books.fees_paid(account)
                + books.unrealized_pnl(account, marks)
            )
            assert books.equity(account, marks) == derived


class TestIsolationAndReplay:
    @CONFIGURED
    @given(sessions())
    def test_accounts_never_leak_into_each_other(self, events: list[Event]) -> None:
        """Every posted entry belongs to the account its transaction names."""
        books = run(events)
        alice_only = [e for e in events if getattr(e, "account_id", None) != BOB]

        isolated = run(alice_only)
        assert isolated.ledger.balances(ALICE) == books.ledger.balances(ALICE)

    @CONFIGURED
    @given(sessions())
    def test_replaying_the_whole_session_changes_nothing(self, events: list[Event]) -> None:
        """Recovery replays the journal. Doing so twice must be a no-op, in *both*
        projections -- the ledger guard alone is not enough, because the portfolio
        would already have moved."""
        books = run(events)
        before_balances = {a: books.ledger.balances(a) for a in ACCOUNTS}
        before_positions = {a: books.portfolio.positions(a, include_flat=True) for a in ACCOUNTS}

        books.apply_all(events)

        for account in ACCOUNTS:
            assert books.ledger.balances(account) == before_balances[account]
            assert (
                books.portfolio.positions(account, include_flat=True) == (before_positions[account])
            )

    @CONFIGURED
    @given(sessions())
    def test_rebuilding_from_scratch_reproduces_the_books(self, events: list[Event]) -> None:
        first = run(events)
        second = run(events)
        for account in ACCOUNTS:
            assert first.ledger.balances(account) == second.ledger.balances(account)
            assert first.portfolio.positions(account) == second.portfolio.positions(account)

    @CONFIGURED
    @given(sessions())
    def test_idempotency_keys_are_unique_per_transaction(self, events: list[Event]) -> None:
        transactions: tuple[Transaction, ...] = run(events).ledger.transactions()
        keys = [transaction.idempotency_key for transaction in transactions]
        assert len(keys) == len(set(keys))
