"""Expiry, exercise, and assignment.

The centrepiece is ``TestTheAssignedShortCall``, which is the case the spec asks for
deliberately: short a 120 call with the stock at 170, forced to deliver at 120. It is
run end to end through the Phase 2 bookkeeper rather than against the settlement
functions alone, because the claim being tested is not "settlement produces the right
events" -- it is that the ledger, positions, and risk all handle it *without
modification*. Only the full path can show that.
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from tengine.core.events import (
    AccountId,
    FillId,
    FundsDeposited,
    InstrumentId,
    OptionSettled,
    OrderFilled,
    OrderId,
    SettlementAction,
    Side,
    decode_event,
    encode_event,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.options.contracts import (
    ExerciseStyle,
    OptionContract,
    OptionRight,
    SettlementStyle,
)
from tengine.options.lifecycle import (
    AssignmentMethod,
    assess_expiration_risk,
    select_for_assignment,
    settle_all,
    settle_position,
    settlement_action,
)
from tengine.portfolio.positions import Position

AAPL = InstrumentId("AAPL")
ALICE = AccountId("acct-alice")
BOB = AccountId("acct-bob")
CAROL = AccountId("acct-carol")

EXPIRY = 1_700_000_000_000_000_000


def call(strike: str = "120", **kwargs: object) -> OptionContract:
    return OptionContract(
        underlying=AAPL,
        expiry_ns=EXPIRY,
        strike=Price.parse(strike),
        right=OptionRight.CALL,
        **kwargs,  # type: ignore[arg-type]
    )


def put(strike: str = "120", **kwargs: object) -> OptionContract:
    return OptionContract(
        underlying=AAPL,
        expiry_ns=EXPIRY,
        strike=Price.parse(strike),
        right=OptionRight.PUT,
        **kwargs,  # type: ignore[arg-type]
    )


def position(
    contract: OptionContract, contracts: int, cost: str = "200", account: AccountId = ALICE
) -> Position:
    return Position(
        account_id=account,
        instrument_id=contract.instrument_id,
        quantity=Quantity.from_int(contracts),
        cost_basis=Money.parse(cost),
    )


def fill(
    account: AccountId,
    instrument: InstrumentId,
    side: Side,
    quantity: int,
    price: str,
    *,
    ts_ns: int = 2,
    ident: str = "f",
) -> OrderFilled:
    return OrderFilled(
        ts_ns=ts_ns,
        account_id=account,
        order_id=OrderId(f"o-{ident}"),
        fill_id=FillId(f"fill-{ident}"),
        instrument_id=instrument,
        side=side,
        price=Price.parse(price),
        quantity=Quantity.from_int(quantity),
        fees=Money.zero(),
        leaves_quantity=Quantity.zero(),
    )


class TestTheExerciseDecision:
    @pytest.mark.parametrize(
        ("spot", "expected"),
        [
            ("170", SettlementAction.EXERCISED),
            ("120.02", SettlementAction.EXERCISED),
            ("120.005", SettlementAction.EXPIRED_WORTHLESS),  # under the 1c threshold
            ("120", SettlementAction.EXPIRED_WORTHLESS),
            ("100", SettlementAction.EXPIRED_WORTHLESS),
        ],
    )
    def test_a_call_is_exercised_when_in_the_money_by_a_cent(
        self, spot: str, expected: SettlementAction
    ) -> None:
        assert (
            settlement_action(
                call(),
                spot=Price.parse(spot),
                contracts=Quantity.from_int(1),
                is_short=False,
            )
            is expected
        )

    def test_a_short_position_is_assigned_where_a_long_would_exercise(self) -> None:
        """Same economics, different name -- because it is not our decision."""
        assert (
            settlement_action(
                call(), spot=Price.parse("170"), contracts=Quantity.from_int(1), is_short=True
            )
            is SettlementAction.ASSIGNED
        )

    def test_an_exercise_not_worth_its_fee_is_abandoned(self) -> None:
        """In the money by \\$2 total against a \\$5 fee: exercising loses money."""
        assert (
            settlement_action(
                call(),
                spot=Price.parse("120.02"),
                contracts=Quantity.from_int(1),
                is_short=False,
                exercise_fee=Money.parse("5"),
            )
            is SettlementAction.EXPIRED_WORTHLESS
        )

    def test_the_short_is_assigned_regardless_of_its_own_fee(self) -> None:
        """No fee of ours prevents a holder from exercising against us."""
        assert (
            settlement_action(
                call(),
                spot=Price.parse("170"),
                contracts=Quantity.from_int(1),
                is_short=True,
                exercise_fee=Money.zero(),
            )
            is SettlementAction.ASSIGNED
        )


class TestWorthlessExpiry:
    def test_a_long_option_expiring_worthless_loses_its_whole_premium(self) -> None:
        books = Bookkeeper(multipliers={call().instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("10000"), reference="o")
        )
        books.apply(fill(ALICE, call().instrument_id, Side.BUY, 1, "2.00", ident="opt"))
        assert books.cash(ALICE) == Money.parse("9800")

        settled = settle_position(
            call(),
            books.portfolio.position(ALICE, call().instrument_id),
            spot=Price.parse("100"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        assert settled.action is SettlementAction.EXPIRED_WORTHLESS
        assert len(settled.fills) == 1, "nothing changes hands but the option"

        for event in settled.events:
            books.apply(event)

        assert books.portfolio.position(ALICE, call().instrument_id).is_flat
        assert books.cash(ALICE) == Money.parse("9800"), "no cash moves at expiry"
        assert books.realized_pnl(ALICE) == Money.parse("-200")

    def test_a_short_option_expiring_worthless_keeps_the_whole_premium(self) -> None:
        books = Bookkeeper(multipliers={call().instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("10000"), reference="o")
        )
        books.apply(fill(ALICE, call().instrument_id, Side.SELL, 1, "2.00", ident="opt"))

        settled = settle_position(
            call(),
            books.portfolio.position(ALICE, call().instrument_id),
            spot=Price.parse("100"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        for event in settled.events:
            books.apply(event)

        assert books.realized_pnl(ALICE) == Money.parse("200")
        assert books.cash(ALICE) == Money.parse("10200")

    def test_a_flat_position_settles_to_nothing(self) -> None:
        flat = Position(account_id=ALICE, instrument_id=call().instrument_id)
        assert settle_position(call(), flat, spot=Price.parse("170"), ts_ns=EXPIRY) is None


class TestTheAssignedShortCall:
    """The spec's deliberate edge case, end to end.

    Short a 120 call, stock at 170. Covered, it is an ordinary profitable trade. Naked,
    the account is left short 100 shares at 120 against a 170 market -- and buying them
    back realises exactly \\$50 a share.
    """

    def books_short_a_call(self, *, covered: bool) -> tuple[Bookkeeper, OptionContract]:
        contract = call()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        # Sell one 120 call for $2.00 -> a $200 credit.
        books.apply(fill(ALICE, contract.instrument_id, Side.SELL, 1, "2.00", ident="opt"))
        if covered:
            books.apply(fill(ALICE, AAPL, Side.BUY, 100, "100", ts_ns=3, ident="stk"))
        return books, contract

    def settle(self, books: Bookkeeper, contract: OptionContract) -> None:
        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        assert settled.action is SettlementAction.ASSIGNED
        for event in settled.events:
            books.apply(event)

    def test_the_stock_leg_is_struck_at_the_strike_not_the_market(self) -> None:
        """The entire point of an option, and the source of the loss."""
        books, contract = self.books_short_a_call(covered=False)
        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None

        option_leg, stock_leg = settled.fills
        assert option_leg.instrument_id == contract.instrument_id
        assert option_leg.side is Side.BUY, "closing a short option position"
        assert option_leg.price == Price.zero()

        assert stock_leg.instrument_id == AAPL
        assert stock_leg.side is Side.SELL, "the shares are delivered"
        assert stock_leg.quantity == Quantity.from_int(100), "one contract, 100 shares"
        assert stock_leg.price == Price.parse("120"), "at the strike, not at 170"

    def test_a_covered_call_closes_the_stock_and_ends_flat(self) -> None:
        books, contract = self.books_short_a_call(covered=True)
        self.settle(books, contract)

        assert books.portfolio.position(ALICE, AAPL).is_flat
        assert books.portfolio.position(ALICE, contract.instrument_id).is_flat
        # $200 premium kept, plus $20/share on stock bought at 100 and delivered at 120.
        assert books.realized_pnl(ALICE) == Money.parse("2200")
        assert books.cash(ALICE) == Money.parse("52200")

    def test_a_naked_call_leaves_a_short_stock_position_underwater(self) -> None:
        books, contract = self.books_short_a_call(covered=False)
        self.settle(books, contract)

        stock = books.portfolio.position(ALICE, AAPL)
        assert stock.quantity == Quantity.from_int(-100), "short the shares just delivered"
        assert stock.cost_basis == Money.parse("12000"), "sold at the 120 strike"

        # Cash looks healthy; equity does not. That gap is the whole hazard.
        assert books.cash(ALICE) == Money.parse("62200")
        assert books.equity(ALICE, {AAPL: Price.parse("170")}) == Money.parse("45200")
        assert stock.unrealized_pnl(Price.parse("170")) == Money.parse("-5000")

    def test_buying_the_shares_back_realises_fifty_dollars_a_share(self) -> None:
        """The number the spec names."""
        books, contract = self.books_short_a_call(covered=False)
        self.settle(books, contract)
        books.apply(fill(ALICE, AAPL, Side.BUY, 100, "170", ts_ns=EXPIRY + 1, ident="close"))

        assert books.portfolio.position(ALICE, AAPL).is_flat
        # +$200 premium, -$5,000 on the stock: 100 shares x $50.
        assert books.realized_pnl(ALICE) == Money.parse("-4800")
        assert books.cash(ALICE) == Money.parse("45200")

    def test_the_ledger_still_balances_through_the_whole_episode(self) -> None:
        """Settlement posts through the ordinary fill path, so this must hold -- and if
        the posting rules had needed a special case, this is what would have caught it."""
        books, contract = self.books_short_a_call(covered=False)
        self.settle(books, contract)
        books.apply(fill(ALICE, AAPL, Side.BUY, 100, "170", ts_ns=EXPIRY + 1, ident="close"))

        debits = sum((t.total_debits for t in books.ledger.transactions()), Money.zero())
        credits = sum((t.total_credits for t in books.ledger.transactions()), Money.zero())
        assert debits == credits

    def test_equity_agrees_with_the_ledger_identity(self) -> None:
        """``equity == deposits + realised - fees + unrealised``, asserted across an
        assignment because that is where a bespoke posting path would show up."""
        books, contract = self.books_short_a_call(covered=False)
        self.settle(books, contract)

        marks = {AAPL: Price.parse("170")}
        derived = (
            Money.parse("50000")
            + books.realized_pnl(ALICE)
            - books.fees_paid(ALICE)
            + books.unrealized_pnl(ALICE, marks)
        )
        assert books.equity(ALICE, marks) == derived


class TestExercisingALongOption:
    def test_a_long_call_buys_the_shares_at_the_strike(self) -> None:
        contract = call()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(ALICE, contract.instrument_id, Side.BUY, 1, "2.00", ident="opt"))

        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        assert settled.action is SettlementAction.EXERCISED
        for event in settled.events:
            books.apply(event)

        stock = books.portfolio.position(ALICE, AAPL)
        assert stock.quantity == Quantity.from_int(100)
        assert stock.cost_basis == Money.parse("12000")
        assert books.realized_pnl(ALICE) == Money.parse("-200"), "the premium is spent"
        # Paid $200 for the option and $12,000 for stock now worth $17,000.
        assert books.equity(ALICE, {AAPL: Price.parse("170")}) == Money.parse("54800")

    def test_a_long_put_sells_the_shares_at_the_strike(self) -> None:
        contract = put("120")
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(ALICE, contract.instrument_id, Side.BUY, 1, "2.00", ident="opt"))
        books.apply(fill(ALICE, AAPL, Side.BUY, 100, "100", ts_ns=3, ident="stk"))

        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("90"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        _, stock_leg = settled.fills
        assert stock_leg.side is Side.SELL
        assert stock_leg.price == Price.parse("120")

        for event in settled.events:
            books.apply(event)
        assert books.portfolio.position(ALICE, AAPL).is_flat
        # Sold at 120 stock bought at 100, less the $200 premium.
        assert books.realized_pnl(ALICE) == Money.parse("1800")

    def test_an_assigned_short_put_buys_the_shares(self) -> None:
        contract = put("120")
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(ALICE, contract.instrument_id, Side.SELL, 1, "2.00", ident="opt"))

        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("90"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        for event in settled.events:
            books.apply(event)

        stock = books.portfolio.position(ALICE, AAPL)
        assert stock.quantity == Quantity.from_int(100), "the shares are put to us"
        assert stock.cost_basis == Money.parse("12000"), "at the strike, worth 9000"
        assert stock.unrealized_pnl(Price.parse("90")) == Money.parse("-3000")


class TestCashSettlement:
    """Closing the position at intrinsic value *is* paying out the intrinsic value."""

    def index_contract(self) -> OptionContract:
        return call("120", style=ExerciseStyle.EUROPEAN, settlement=SettlementStyle.CASH)

    def test_no_shares_change_hands(self) -> None:
        contract = self.index_contract()
        settled = settle_position(
            contract, position(contract, 1), spot=Price.parse("170"), ts_ns=EXPIRY
        )
        assert settled is not None
        assert len(settled.fills) == 1
        assert settled.fills[0].price == Price.parse("50"), "the intrinsic value"

    def test_the_holder_receives_the_intrinsic_value(self) -> None:
        contract = self.index_contract()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(ALICE, contract.instrument_id, Side.BUY, 1, "2.00", ident="opt"))

        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        for event in settled.events:
            books.apply(event)

        assert books.portfolio.position(ALICE, AAPL).is_flat, "no stock, ever"
        assert books.cash(ALICE) == Money.parse("54800"), "50000 - 200 premium + 5000"
        assert books.realized_pnl(ALICE) == Money.parse("4800")

    def test_the_writer_pays_it(self) -> None:
        contract = self.index_contract()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=BOB, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(BOB, contract.instrument_id, Side.SELL, 1, "2.00", ident="opt"))

        settled = settle_position(
            contract,
            books.portfolio.position(BOB, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        for event in settled.events:
            books.apply(event)

        assert books.cash(BOB) == Money.parse("45200")
        assert books.realized_pnl(BOB) == Money.parse("-4800")


class TestIdempotency:
    def test_settling_the_same_expiry_twice_changes_nothing(self) -> None:
        """Every id is derived from the contract, account and timestamp, so a replayed
        settlement collides with itself and the bookkeeper absorbs it."""
        contract = call()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        books.apply(
            FundsDeposited(ts_ns=1, account_id=ALICE, amount=Money.parse("50000"), reference="o")
        )
        books.apply(fill(ALICE, contract.instrument_id, Side.SELL, 1, "2.00", ident="opt"))

        settled = settle_position(
            contract,
            books.portfolio.position(ALICE, contract.instrument_id),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert settled is not None
        for event in settled.events:
            books.apply(event)

        cash = books.cash(ALICE)
        stock = books.portfolio.position(ALICE, AAPL)

        for event in settled.events:  # the same events again
            books.apply(event)

        assert books.cash(ALICE) == cash
        assert books.portfolio.position(ALICE, AAPL).quantity == stock.quantity

    def test_the_same_settlement_produces_identical_ids(self) -> None:
        contract = call()
        held = position(contract, -1)
        first = settle_position(contract, held, spot=Price.parse("170"), ts_ns=EXPIRY)
        second = settle_position(contract, held, spot=Price.parse("170"), ts_ns=EXPIRY)
        assert first is not None
        assert second is not None
        assert [f.fill_id for f in first.fills] == [f.fill_id for f in second.fills]


class TestTheSettlementRecord:
    def test_it_explains_what_happened_before_the_fills_that_did_it(self) -> None:
        contract = call()
        settled = settle_position(
            contract, position(contract, -2), spot=Price.parse("170"), ts_ns=EXPIRY
        )
        assert settled is not None

        record = settled.events[0]
        assert isinstance(record, OptionSettled)
        assert record.action is SettlementAction.ASSIGNED
        assert record.was_short
        assert record.contracts == Quantity.from_int(2)
        assert record.strike == Price.parse("120")
        assert record.spot == Price.parse("170")
        assert record.intrinsic == Money.parse("10000"), "50 x 2 contracts x 100"

    def test_it_links_to_the_fills_that_carry_the_money(self) -> None:
        contract = call()
        settled = settle_position(
            contract, position(contract, -1), spot=Price.parse("170"), ts_ns=EXPIRY
        )
        assert settled is not None
        record = settled.events[0]
        assert isinstance(record, OptionSettled)

        ids = {f.fill_id for f in settled.fills}
        assert record.option_fill_id in ids
        assert record.underlying_fill_id in ids

    def test_a_worthless_expiry_has_no_underlying_leg(self) -> None:
        contract = call()
        settled = settle_position(
            contract, position(contract, 1), spot=Price.parse("100"), ts_ns=EXPIRY
        )
        assert settled is not None
        record = settled.events[0]
        assert isinstance(record, OptionSettled)
        assert record.underlying_fill_id is None

    def test_it_survives_the_journal_round_trip(self) -> None:
        """It is an audit record, so it has to replay."""
        contract = call()
        settled = settle_position(
            contract, position(contract, -1), spot=Price.parse("170"), ts_ns=EXPIRY
        )
        assert settled is not None
        for event in settled.events:
            assert decode_event(encode_event(event)) == event

    def test_the_bookkeeper_ignores_the_narrative_record(self) -> None:
        """The money moves through the fills. Posting it twice would double everything."""
        contract = call()
        books = Bookkeeper(multipliers={contract.instrument_id: 100})
        settled = settle_position(
            contract, position(contract, -1), spot=Price.parse("170"), ts_ns=EXPIRY
        )
        assert settled is not None
        assert books.apply(settled.events[0]) == []


class TestPartialSettlement:
    def test_only_the_assigned_contracts_settle(self) -> None:
        """Early assignment often covers part of a position, not all of it."""
        contract = call()
        settled = settle_position(
            contract,
            position(contract, -5, cost="1000"),
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
            contracts=Quantity.from_int(2),
        )
        assert settled is not None
        option_leg, stock_leg = settled.fills
        assert option_leg.quantity == Quantity.from_int(2)
        assert stock_leg.quantity == Quantity.from_int(200), "2 contracts x 100 shares"

    def test_settling_more_than_is_held_is_refused(self) -> None:
        contract = call()
        with pytest.raises(ValueError, match="holds"):
            settle_position(
                contract,
                position(contract, -1),
                spot=Price.parse("170"),
                ts_ns=EXPIRY,
                contracts=Quantity.from_int(5),
            )

    def test_an_early_exercise_overrides_the_expiry_decision(self) -> None:
        """Exercising early is a choice, so it is not subject to the moneyness test."""
        contract = call()
        settled = settle_position(
            contract,
            position(contract, 1),
            spot=Price.parse("100"),  # out of the money
            ts_ns=EXPIRY - 86_400 * 10**9,
            action=SettlementAction.EXERCISED,
        )
        assert settled is not None
        assert settled.action is SettlementAction.EXERCISED
        assert len(settled.fills) == 2


class TestAssignmentSelection:
    SHORTS: ClassVar[list[tuple[AccountId, Quantity]]] = [
        (ALICE, Quantity.from_int(10)),
        (BOB, Quantity.from_int(30)),
        (CAROL, Quantity.from_int(60)),
    ]

    def test_fifo_takes_the_oldest_shorts_first(self) -> None:
        allocated = select_for_assignment(
            self.SHORTS, Quantity.from_int(25), method=AssignmentMethod.FIFO
        )
        assert allocated == {ALICE: Quantity.from_int(10), BOB: Quantity.from_int(15)}

    def test_every_method_allocates_exactly_what_was_assigned(self) -> None:
        for method in AssignmentMethod:
            allocated = select_for_assignment(
                self.SHORTS, Quantity.from_int(37), method=method, seed="expiry"
            )
            total = sum(allocated.values(), Quantity.zero())
            assert total == Quantity.from_int(37)

    def test_nobody_is_assigned_more_than_they_are_short(self) -> None:
        for method in AssignmentMethod:
            allocated = select_for_assignment(
                self.SHORTS, Quantity.from_int(95), method=method, seed="expiry"
            )
            for account_id, short in self.SHORTS:
                assert allocated.get(account_id, Quantity.zero()) <= short

    def test_random_selection_is_reproducible_from_its_seed(self) -> None:
        """Required, not merely nice: a journal replay that assigned different accounts
        than the original run would rebuild a different set of books."""
        first = select_for_assignment(self.SHORTS, Quantity.from_int(40), seed="AAPL-231114")
        second = select_for_assignment(self.SHORTS, Quantity.from_int(40), seed="AAPL-231114")
        assert first == second

    def test_the_seed_actually_influences_the_draw(self) -> None:
        """Across many seeds the allocation must vary.

        Deliberately not "two seeds differ": drawing 40 contracts from a 10/30/60 pool
        concentrates so tightly that two arbitrary seeds often produce the *same*
        totals from genuinely different shuffles. That is a property of the
        distribution, not evidence the seed was ignored, and asserting on a single pair
        would make this test fail for a correct implementation.
        """
        outcomes = {
            tuple(
                sorted(
                    (str(k), str(v))
                    for k, v in select_for_assignment(
                        self.SHORTS, Quantity.from_int(40), seed=f"seed-{n}"
                    ).items()
                )
            )
            for n in range(20)
        }
        assert len(outcomes) > 1

    def test_selection_is_by_contract_not_by_account(self) -> None:
        """An account short sixty should be picked far more often than one short ten.
        Drawing accounts uniformly would be the easy mistake and is unfair."""
        totals = {ALICE: 0, BOB: 0, CAROL: 0}
        for trial in range(200):
            allocated = select_for_assignment(
                self.SHORTS, Quantity.from_int(10), seed=f"trial-{trial}"
            )
            for account_id, count in allocated.items():
                totals[account_id] += int(count.to_decimal())

        assert totals[CAROL] > totals[BOB] > totals[ALICE]

    def test_assigning_more_than_the_open_interest_is_refused(self) -> None:
        with pytest.raises(ValueError, match="only"):
            select_for_assignment(self.SHORTS, Quantity.from_int(101))

    def test_assigning_nothing_allocates_nothing(self) -> None:
        assert select_for_assignment(self.SHORTS, Quantity.zero()) == {}


class TestExpirationRisk:
    """The pre-expiration check a broker runs on expiry afternoon."""

    def test_a_covered_call_owes_nothing(self) -> None:
        contract = call()
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1, account=ALICE)},
            spot=Price.parse("170"),
            cash={ALICE: Money.parse("1000")},
            stock={ALICE: Quantity.from_int(100)},
        )
        assert len(exposures) == 1
        assert exposures[0].is_covered
        assert exposures[0].cash_required == Money.parse("-12000"), "it receives the strike"

    def test_a_naked_short_call_shows_the_shortfall(self) -> None:
        """It must buy 100 shares at 170 and sell them at 120: a \\$5,000 hole."""
        contract = call()
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1)},
            spot=Price.parse("170"),
            cash={ALICE: Money.parse("1000")},
        )
        assert exposures[0].cash_required == Money.parse("5000")
        assert not exposures[0].is_covered
        assert exposures[0].shortfall == Money.parse("4000")

    def test_a_long_call_must_fund_the_strike(self) -> None:
        contract = call()
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, 1)},
            spot=Price.parse("170"),
            cash={ALICE: Money.parse("5000")},
        )
        assert exposures[0].cash_required == Money.parse("12000")
        assert exposures[0].shortfall == Money.parse("7000")

    def test_an_assigned_short_put_must_fund_the_purchase(self) -> None:
        contract = put("120")
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1)},
            spot=Price.parse("90"),
            cash={ALICE: Money.parse("20000")},
        )
        assert exposures[0].cash_required == Money.parse("12000")
        assert exposures[0].is_covered

    def test_an_option_expiring_worthless_owes_nothing(self) -> None:
        contract = call()
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1)},
            spot=Price.parse("100"),
            cash={ALICE: Money.zero()},
        )
        assert exposures[0].projected is SettlementAction.EXPIRED_WORTHLESS
        assert exposures[0].cash_required == Money.zero()
        assert exposures[0].is_covered

    def test_a_cash_settled_writer_owes_the_intrinsic_value(self) -> None:
        contract = call("120", style=ExerciseStyle.EUROPEAN, settlement=SettlementStyle.CASH)
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1)},
            spot=Price.parse("170"),
            cash={ALICE: Money.parse("1000")},
        )
        assert exposures[0].cash_required == Money.parse("5000")

    def test_flat_positions_are_left_out(self) -> None:
        contract = call()
        flat = Position(account_id=BOB, instrument_id=contract.instrument_id)
        exposures = assess_expiration_risk(
            contract,
            {ALICE: position(contract, -1), BOB: flat},
            spot=Price.parse("170"),
            cash={},
        )
        assert [e.account_id for e in exposures] == [ALICE]

    def test_the_result_is_ordered_by_account(self) -> None:
        contract = call()
        exposures = assess_expiration_risk(
            contract,
            {
                CAROL: position(contract, -1, account=CAROL),
                ALICE: position(contract, -1, account=ALICE),
                BOB: position(contract, -1, account=BOB),
            },
            spot=Price.parse("170"),
            cash={},
        )
        assert [e.account_id for e in exposures] == [ALICE, BOB, CAROL]


class TestSettlingEveryHolder:
    def test_it_settles_each_account_in_a_stable_order(self) -> None:
        contract = call()
        settlements = settle_all(
            contract,
            [
                position(contract, -1, account=CAROL),
                position(contract, 2, account=ALICE),
                position(contract, -3, account=BOB),
            ],
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert [s.account_id for s in settlements] == [ALICE, BOB, CAROL]
        assert [s.action for s in settlements] == [
            SettlementAction.EXERCISED,
            SettlementAction.ASSIGNED,
            SettlementAction.ASSIGNED,
        ]

    def test_flat_holders_are_skipped(self) -> None:
        contract = call()
        settlements = settle_all(
            contract,
            [
                Position(account_id=ALICE, instrument_id=contract.instrument_id),
                position(contract, -1, account=BOB),
            ],
            spot=Price.parse("170"),
            ts_ns=EXPIRY,
        )
        assert [s.account_id for s in settlements] == [BOB]
