"""Projection integrity: rollback, idempotent replay, drift detection and rebuild.

These tests run on the default SQLite backend because the logic under test is the
projection writer, not the database. The same behaviour is asserted against PostgreSQL
in ``test_postgres_projection.py``; keeping this file database-agnostic means CI without
a PostgreSQL service still covers the integrity rules.

The invariant behind all of them: the journal is the source of truth, and everything in
these tables is a function of it. A test may therefore delete or corrupt a projection row
freely -- and a rebuild must converge on exactly what the journal says.
"""

from __future__ import annotations

from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from tengine.core.events import (
    AccountId,
    FillId,
    InstrumentId,
    OrderFilled,
    OrderId,
    OrderSubmitted,
    OrderType,
    Side,
    TimeInForce,
)
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import PerLotFees
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence import models
from tengine.persistence.bootstrap import load_instrument_multipliers
from tengine.persistence.projections import ProjectionBatch, ProjectionWriter
from tengine.persistence.session import session_scope
from tengine.runtime.recovery import ProjectionDrift, check_projections, rebuild_projections
from tengine.tenancy.scoping import mark_unscoped
from tests.integration.conftest import ASK, BID, LOT, Trader


async def _multipliers(app: FastAPI) -> dict[InstrumentId, int]:
    async with session_scope(app.state.session_factory) as session:
        return await load_instrument_multipliers(session)


async def _drift(app: FastAPI) -> ProjectionDrift:
    return await check_projections(
        journal=app.state.journal,
        session_factory=app.state.session_factory,
        fee_model=PerLotFees(),
        multipliers=await _multipliers(app),
    )


async def _count(app: FastAPI, model: type[models.Base]) -> int:
    async with session_scope(app.state.session_factory) as session:
        mark_unscoped(session)
        return int((await session.scalar(select(func.count()).select_from(model))) or 0)


async def _filled_order(app: FastAPI, client: httpx.AsyncClient) -> tuple[Trader, str]:
    # A unique address per call: the PostgreSQL variant of these tests shares one
    # database between runs, and a fixed email would fail on the second run.
    trader = await Trader(client, f"projection-{uuid4()}@example.com").register()
    placed = await trader.place(side="BUY", order_type="MARKET", quantity=LOT)
    assert placed.status_code == 201
    quoted = await trader.quote(bid=BID, ask=ASK)
    assert quoted.status_code == 202
    return trader, placed.json()["id"]


class TestHealth:
    async def test_a_consistent_projection_reports_no_problems(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)

        report = await _drift(app)

        assert report.consistent, report.problems
        assert report.journal_last_seq == app.state.journal.last_seq


class TestDetection:
    async def test_a_deleted_projection_row_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            await session.execute(
                delete(models.Fill).where(models.Fill.account_id == trader.account_id)
            )

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "fill" in problem and "missing from the projection" in problem
            for problem in report.problems
        )

    async def test_an_edited_balance_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = await session.get(models.Balance, (trader.account_id, "USD"))
            assert row is not None
            row.amount = Money.parse("1")

        report = await _drift(app)

        assert not report.consistent
        assert any("balance" in problem for problem in report.problems)

    async def test_a_projection_behind_the_journal_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        """The crash window: journalled and applied, never projected.

        Built by hand rather than by crashing a process so the state is exact: the
        journal, the engine and the books all know this order; the tables do not.
        """
        trader, _ = await _filled_order(app, client)
        submitted = OrderSubmitted(
            ts_ns=10**18,
            account_id=AccountId(trader.account_id),
            order_id=OrderId("journal-ahead-order"),
            instrument_id=InstrumentId("BTCUSD"),
            side=Side.BUY,
            order_type=OrderType.LIMIT,
            quantity=Quantity.parse(LOT),
            time_in_force=TimeInForce.GTC,
            limit_price=Price.parse("1"),
        )
        app.state.journal.append(submitted)
        app.state.runner.engine.apply(submitted)
        app.state.runner.books.apply(submitted)

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "journal-ahead-order" in problem and "missing from the projection" in problem
            for problem in report.problems
        )

    async def test_a_projected_row_the_journal_never_produced_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            session.add(
                models.Fill(
                    id="hand-written-fill",
                    order_id=order_id,
                    account_id=trader.account_id,
                    instrument_id="BTCUSD",
                    side=Side.BUY.value,
                    price=Price.parse("1"),
                    quantity=Quantity.parse("1"),
                    fees=Money.zero(),
                    position_id="legacy:hand",
                    executed_at_ns=1,
                )
            )

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "hand-written-fill" in problem and "not in the journal" in problem
            for problem in report.problems
        )


class TestRecovery:
    async def test_rebuilding_restores_a_consistent_projection(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)
        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            await session.execute(delete(models.LedgerEntry))
        assert not (await _drift(app)).consistent

        written = await rebuild_projections(
            journal=app.state.journal,
            session_factory=app.state.session_factory,
            fee_model=PerLotFees(),
            multipliers=await _multipliers(app),
        )

        assert written == app.state.journal.last_seq
        report = await _drift(app)
        assert report.consistent, report.problems

    async def test_replaying_an_already_applied_journal_changes_nothing(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        """Replay into tables that already hold the rows must be idempotent.

        This is what makes a rebuild safe without clearing the tables, and why the
        writer checks identity instead of inserting blindly: a second pass must
        converge on the same rows, not fail on a duplicate key or double a fill.
        """
        await _filled_order(app, client)
        before = await _drift(app)
        assert before.consistent

        tracked = (models.Order, models.Fill, models.LedgerEntry, models.Balance)
        counts_before = {model.__name__: await _count(app, model) for model in tracked}

        engine = EngineState(fee_model=PerLotFees())
        books = Bookkeeper(await _multipliers(app))
        async with session_scope(app.state.session_factory) as session:
            writer = ProjectionWriter(session)
            for record in app.state.journal.replay():
                produced = engine.apply(record.event)
                transactions = books.apply(record.event)
                transactions.extend(books.apply_all(produced))
                await writer.write(
                    ProjectionBatch(
                        source=record.event,
                        produced=tuple(produced),
                        transactions=tuple(transactions),
                    ),
                    books,
                )

        counts_after = {model.__name__: await _count(app, model) for model in tracked}
        assert counts_after == counts_before

        after = await _drift(app)
        assert after.consistent, after.problems


class TestAtomicity:
    async def test_a_failure_inside_a_batch_commits_nothing(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        """A projection batch is one transaction; a failure halfway leaves no rows.

        The failure is a fill whose order does not exist, which violates a foreign key
        at flush -- after the batch's other rows were added to the same session. A
        writer that committed incrementally would leave those behind.
        """
        trader, _ = await _filled_order(app, client)
        fills_before = await _count(app, models.Fill)
        orders_before = await _count(app, models.Order)

        broken = OrderFilled(
            ts_ns=10**18,
            account_id=AccountId(trader.account_id),
            order_id=OrderId("order-that-does-not-exist"),
            fill_id=FillId("broken-fill"),
            instrument_id=InstrumentId("BTCUSD"),
            side=Side.BUY,
            price=Price.parse("100"),
            quantity=Quantity.parse(LOT),
            leaves_quantity=Quantity.zero(),
            fees=Money.zero(),
        )

        with pytest.raises(IntegrityError):
            async with session_scope(app.state.session_factory) as session:
                await ProjectionWriter(session).write(
                    ProjectionBatch(source=broken, produced=(broken,), transactions=()),
                    app.state.runner.books,
                )

        assert await _count(app, models.Fill) == fills_before
        assert await _count(app, models.Order) == orders_before
        assert (await _drift(app)).consistent, "the rolled-back batch must leave no trace"
