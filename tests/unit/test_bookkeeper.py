"""The bookkeeper: keeping the ledger and the portfolio in step.

Two projections updated from one event stream will drift unless something owns the
ordering and the guards. These tests are mostly about that seam rather than about
either projection on its own.
"""

from __future__ import annotations

from tengine.core.events import InstrumentId, OrderType, Side
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import PerUnitFees
from tengine.engine.state import EngineState
from tengine.ledger.accounts import LedgerAccount
from tengine.ledger.bookkeeper import Bookkeeper
from tests.support import AAPL, ALICE, BOB, MSFT, deposit, fill, quote, submit

MARKS = {AAPL: Price.parse("55")}


def funded(amount: str = "100000") -> Bookkeeper:
    books = Bookkeeper()
    books.apply(deposit(amount))
    return books


class TestEventHandling:
    def test_a_deposit_is_posted(self) -> None:
        books = funded("10000")
        assert books.cash(ALICE) == Money.parse("10000")

    def test_a_fill_updates_both_projections(self) -> None:
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50"))
        assert books.cash(ALICE) == Money.parse("95000")
        assert books.portfolio.position(ALICE, AAPL).quantity == Quantity.from_int(100)

    def test_events_with_no_accounting_meaning_are_ignored(self) -> None:
        """An order that was merely accepted has no consequence for the books."""
        books = funded()
        before = books.ledger.balances(ALICE)
        assert books.apply(submit(1, "o1", OrderType.MARKET)) == []
        assert books.ledger.balances(ALICE) == before

    def test_a_whole_journal_can_be_replayed_through(self) -> None:
        engine = EngineState()
        journal = [deposit("100000")]
        for event in (submit(1, "o1", OrderType.MARKET, quantity=100), quote(2, "49", "50")):
            journal.append(event)
            journal.extend(engine.apply(event))

        books = Bookkeeper()
        books.apply_all(journal)
        assert books.portfolio.position(ALICE, AAPL).quantity == Quantity.from_int(100)
        assert books.ledger.is_balanced


class TestIdempotency:
    def test_replaying_a_fill_posts_nothing(self) -> None:
        books = funded()
        execution = fill("f1", Side.BUY, 100, "50")
        assert len(books.apply(execution)) == 1
        assert books.apply(execution) == []

    def test_replaying_a_fill_does_not_move_the_position(self) -> None:
        """The regression that matters: the idempotency guard has to run *before* the
        portfolio is touched. Guarding only inside the ledger leaves the position
        double-counted while the books stay correct, and the two then disagree forever
        with nothing to show when it started."""
        books = funded()
        execution = fill("f1", Side.BUY, 100, "50")
        books.apply(execution)
        books.apply(execution)

        assert books.portfolio.position(ALICE, AAPL).quantity == Quantity.from_int(100)
        assert books.cash(ALICE) == Money.parse("95000")

    def test_replaying_leaves_realized_pnl_agreeing(self) -> None:
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50"))
        closing = fill("f2", Side.SELL, 100, "55", ts_ns=2000)
        books.apply(closing)
        books.apply(closing)

        assert books.portfolio.realized_pnl(ALICE) == books.realized_pnl(ALICE)
        assert books.realized_pnl(ALICE) == Money.parse("500")

    def test_replaying_a_deposit_posts_nothing(self) -> None:
        books = Bookkeeper()
        funding = deposit("10000")
        books.apply(funding)
        books.apply(funding)
        assert books.cash(ALICE) == Money.parse("10000")


class TestInvariants:
    def test_the_books_balance_after_a_full_round_trip(self) -> None:
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50", fees="1"))
        books.apply(fill("f2", Side.SELL, 100, "55", fees="1", ts_ns=2000))
        assert books.ledger.is_balanced
        assets, claims = books.ledger.accounting_equation(ALICE)
        assert assets == claims

    def test_realized_pnl_agrees_between_projections(self) -> None:
        """The ledger derives it from postings, the portfolio from cost basis. They are
        computed by completely different routes and must land on the same number."""
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50"))
        books.apply(fill("f2", Side.SELL, 60, "55", ts_ns=2000))
        books.apply(fill("f3", Side.SELL, 40, "45", ts_ns=3000))
        assert books.portfolio.realized_pnl(ALICE) == books.realized_pnl(ALICE)

    def test_fees_accumulate_separately_from_pnl(self) -> None:
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50", fees="2.50"))
        assert books.fees_paid(ALICE) == Money.parse("2.50")
        assert books.realized_pnl(ALICE).is_zero

    def test_accounts_do_not_leak_into_each_other(self) -> None:
        books = Bookkeeper()
        books.apply(deposit("10000", account=ALICE))
        books.apply(deposit("10000", account=BOB, ts_ns=2))
        books.apply(fill("f1", Side.BUY, 100, "50", account=ALICE))

        assert books.cash(ALICE) == Money.parse("5000")
        assert books.cash(BOB) == Money.parse("10000")
        assert books.portfolio.positions(BOB) == ()


class TestEquity:
    def test_equity_is_balance_plus_floating_pnl(self) -> None:
        books = funded("10000")
        books.apply(fill("f1", Side.BUY, 100, "50"))
        assert books.balance(ALICE) == Money.parse("10000")
        assert books.unrealized_pnl(ALICE, MARKS) == Money.parse("500")
        assert books.equity(ALICE, MARKS) == Money.parse("10500")

    def test_equity_matches_the_other_derivation(self) -> None:
        """``deposits + realised - fees + unrealised`` reaches the same number by a
        completely different route through the books."""
        books = funded("10000")
        books.apply(fill("f1", Side.BUY, 100, "50", fees="1"))
        books.apply(fill("f2", Side.SELL, 40, "60", fees="1", ts_ns=2000))

        derived = books.balance(ALICE) + books.unrealized_pnl(ALICE, MARKS)
        assert books.equity(ALICE, MARKS) == derived

    def test_a_short_reduces_equity_when_the_price_rises(self) -> None:
        books = funded("10000")
        books.apply(fill("f1", Side.SELL, 100, "50"))
        # Cash is 15000, but closing the short costs 5500 at the mark.
        assert books.equity(ALICE, MARKS) == Money.parse("9500")

    def test_unmarked_positions_are_reported_not_valued_at_zero(self) -> None:
        """A dropped feed must not look like a total loss."""
        books = funded()
        books.apply(fill("f1", Side.BUY, 100, "50", instrument=MSFT))
        assert books.portfolio.unmarked(ALICE, MARKS) == (MSFT,)
        assert books.portfolio.market_value(ALICE, MARKS).is_zero


class TestMultipliers:
    def test_contract_multipliers_scale_the_cash(self) -> None:
        options = InstrumentId("AAPL-C-150")
        books = Bookkeeper({options: 100})
        books.apply(deposit("100000"))
        books.apply(fill("f1", Side.BUY, 2, "3.50", instrument=options))
        assert books.cash(ALICE) == Money.parse("99300")  # 2 contracts * 100 * 3.50

    def test_the_default_multiplier_is_one(self) -> None:
        assert Bookkeeper().portfolio.multiplier(AAPL) == 1


class TestWithTheEngine:
    def test_engine_fills_flow_into_the_books(self) -> None:
        """End to end: an order through the engine lands correctly in the ledger."""
        engine = EngineState(fee_model=PerUnitFees(per_unit=Money.parse("0.01")))
        books = funded()

        produced = engine.apply(submit(1, "o1", OrderType.MARKET, quantity=100))
        produced += engine.apply(quote(2, "49.00", "50.00", ask_size=100))
        books.apply_all(produced)

        position = books.portfolio.position(ALICE, AAPL)
        assert position.quantity == Quantity.from_int(100)
        assert books.fees_paid(ALICE) == Money.parse("1")  # 100 shares at a cent
        assert books.ledger.is_balanced
        assets, claims = books.ledger.accounting_equation(ALICE)
        assert assets == claims



class TestCFDBalance:
    def test_opening_long_or_short_changes_cash_not_balance(self) -> None:
        long_books = funded("10000")
        long_books.apply(fill("long-open", Side.BUY, 100, "50", fees="1"))
        assert long_books.cash(ALICE) == Money.parse("4999")
        assert long_books.balance(ALICE) == Money.parse("9999")

        short_books = funded("10000")
        short_books.apply(fill("short-open", Side.SELL, 100, "50", fees="1"))
        assert short_books.cash(ALICE) == Money.parse("14999")
        assert short_books.balance(ALICE) == Money.parse("9999")

    def test_realised_pnl_and_fees_change_balance(self) -> None:
        books = funded("10000")
        books.apply(fill("open", Side.BUY, 100, "50", fees="1"))
        books.apply(fill("close", Side.SELL, 40, "60", fees="1", ts_ns=2000))

        assert books.realized_pnl(ALICE) == Money.parse("400")
        assert books.fees_paid(ALICE) == Money.parse("2")
        assert books.balance(ALICE) == Money.parse("10398")
        assert books.equity(ALICE, MARKS) == Money.parse("10698")
