"""Hedge Mode domain invariants before runtime integration."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tengine.core.events import HedgeModeActivated, Side
from tengine.core.fixed import Money, Price, Quantity
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.portfolio.hedge import HedgePortfolioState, PositionId
from tengine.portfolio.state import PortfolioState, QuoteMark
from tengine.risk.snapshot import snapshot_of
from tests.support import AAPL, ALICE, fill


def test_same_account_can_hold_independent_long_and_short_legs() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("long-1", Side.BUY, 10, "100", order_id="open-long"))
    portfolio.apply(fill("short-1", Side.SELL, 7, "101", order_id="open-short"))

    positions = portfolio.positions(ALICE, AAPL)
    assert len(positions) == 2
    assert {position.position.quantity for position in positions} == {
        Quantity.from_int(10),
        Quantity.from_int(-7),
    }


def test_separate_opening_orders_create_separate_long_positions() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("buy-1", Side.BUY, 2, "100", order_id="order-1"))
    portfolio.apply(fill("buy-2", Side.BUY, 3, "105", order_id="order-2"))

    positions = portfolio.positions(ALICE, AAPL)
    assert len(positions) == 2
    assert [item.position.quantity for item in positions] == [
        Quantity.from_int(2),
        Quantity.from_int(3),
    ]


def test_partial_fills_from_one_order_accumulate_in_one_position() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("part-1", Side.BUY, 2, "100", order_id="same-order"))
    portfolio.apply(fill("part-2", Side.BUY, 3, "110", order_id="same-order"))

    positions = portfolio.positions(ALICE, AAPL)
    assert len(positions) == 1
    assert positions[0].position.quantity == Quantity.from_int(5)
    assert positions[0].position.average_cost() == Price.parse("106")


def test_close_targets_only_the_selected_position() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("long-open", Side.BUY, 10, "100", order_id="long-order"))
    portfolio.apply(fill("short-open", Side.SELL, 8, "102", order_id="short-order"))

    long_id = PositionId("long-order")
    closing_fill = replace(
        fill("long-close", Side.SELL, 4, "110", order_id="close-long"),
        position_id=long_id,
    )
    portfolio.apply(closing_fill)

    assert portfolio.position(long_id).position.quantity == Quantity.from_int(6)
    assert portfolio.position(PositionId("short-order")).position.quantity == Quantity.from_int(-8)


@pytest.mark.parametrize(
    ("side", "quantity", "message"),
    [
        (Side.BUY, 1, "close side"),
        (Side.SELL, 11, "exceeds"),
    ],
)
def test_invalid_targeted_close_is_rejected(side: Side, quantity: int, message: str) -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("open", Side.BUY, 10, "100", order_id="long-order"))

    with pytest.raises(ValueError, match=message):
        portfolio.apply(
            replace(
                fill("close", side, quantity, "105", order_id="close-order"),
                position_id=PositionId("long-order"),
            ),
        )


def test_closed_position_is_retained_in_history_but_not_open_list() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("open", Side.BUY, 10, "100", order_id="long-order"))
    position_id = PositionId("long-order")
    portfolio.apply(
        replace(
            fill("close", Side.SELL, 10, "105", order_id="close-order"),
            position_id=position_id,
        ),
    )

    assert portfolio.positions(ALICE, AAPL) == ()
    history = portfolio.positions(ALICE, AAPL, include_closed=True)
    assert len(history) == 1
    assert history[0].position.is_flat
    assert history[0].position.realized_pnl.raw > 0


def test_legacy_netted_position_becomes_one_stable_hedge_leg() -> None:
    legacy = PortfolioState()
    legacy.apply(fill("legacy-buy", Side.BUY, 10, "100", order_id="legacy-open"))
    legacy.apply(fill("legacy-sell", Side.SELL, 4, "105", order_id="legacy-close"))

    migrated = HedgePortfolioState.from_legacy(legacy)
    positions = migrated.positions(ALICE, AAPL)
    assert len(positions) == 1
    assert positions[0].position_id == PositionId(f"legacy:{ALICE}:{AAPL}")
    assert positions[0].position.quantity == Quantity.from_int(6)


def test_bookkeeper_switches_from_legacy_netting_at_durable_cutover() -> None:
    books = Bookkeeper()
    books.apply(fill("before-buy", Side.BUY, 10, "100", order_id="before-open"))
    books.apply(fill("before-sell", Side.SELL, 4, "105", order_id="before-close"))
    books.apply(HedgeModeActivated(ts_ns=3, mode_version=1))

    books.apply(fill("after-buy", Side.BUY, 2, "101", order_id="after-long"))
    books.apply(fill("after-sell", Side.SELL, 3, "102", order_id="after-short"))

    positions = books.hedge_positions(ALICE)
    assert {str(item.position_id) for item in positions} == {
        f"legacy:{ALICE}:{AAPL}",
        "after-long",
        "after-short",
    }
    assert {item.position.quantity for item in positions} == {
        Quantity.from_int(6),
        Quantity.from_int(2),
        Quantity.from_int(-3),
    }



def test_hedged_positions_use_bid_for_long_and_ask_for_short_valuation() -> None:
    portfolio = HedgePortfolioState()
    portfolio.apply(fill("long-open", Side.BUY, 1, "100", order_id="long-leg"))
    portfolio.apply(fill("short-open", Side.SELL, 1, "100", order_id="short-leg"))
    marks = {AAPL: QuoteMark(bid=Price.parse("98"), ask=Price.parse("102"))}

    assert portfolio.market_value(ALICE, marks) == Money.parse("-4")
    assert portfolio.unrealized_pnl(ALICE, marks) == Money.parse("-4")


def test_account_snapshot_uses_executable_close_side_for_each_hedge_leg() -> None:
    books = Bookkeeper()
    books.apply(HedgeModeActivated(ts_ns=1, mode_version=1))
    books.apply(fill("long-open", Side.BUY, 1, "100", order_id="long-leg"))
    books.apply(fill("short-open", Side.SELL, 1, "100", order_id="short-leg"))

    snapshot = snapshot_of(
        books,
        ALICE,
        {AAPL: QuoteMark(bid=Price.parse("98"), ask=Price.parse("102"))},
    )

    assert snapshot.long_market_value == Money.parse("98")
    assert snapshot.short_market_value == Money.parse("102")
    assert snapshot.equity == Money.parse("-4")
    assert not snapshot.has_stale_marks
