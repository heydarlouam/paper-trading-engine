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
    OrderStatus,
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


async def _admin_credit_message(
    app: FastAPI, client: httpx.AsyncClient, reason: str = "projection drift fixture"
) -> str:
    """Promote a fresh user to admin and credit another account, returning the key.

    The adjustment goes through the real endpoint, so the journal holds a real
    ``AdminBalanceAdjusted`` event and the audit row is whatever production wrote.
    """
    admin = await Trader(client, f"projection-admin-{uuid4()}@example.com").register()
    async with app.state.session_factory() as session:
        mark_unscoped(session)
        user = (
            await session.execute(select(models.User).where(models.User.email == admin.email))
        ).scalar_one()
        user.is_admin = True
        await session.commit()
    target = await Trader(client, f"projection-target-{uuid4()}@example.com").register()
    key = f"adjust-{uuid4()}"
    response = await client.post(
        f"/admin/accounts/{target.account_id}/adjustments",
        headers={**admin.headers, "Idempotency-Key": key},
        json={"direction": "CREDIT", "amount": "12.34", "reason": reason},
    )
    assert response.status_code == 201, response.text
    return key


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


class TestFieldLevelDetection:
    """Every derived table, corrupted one field at a time.

    The point of these is the *message* as much as the verdict: a drift report that says
    "does not match" sends someone to read a rebuild log, while one that names the field
    and both values is usually the whole investigation.
    """

    async def test_a_missing_hedge_position_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            rows = (await session.execute(select(models.HedgePositionRecord))).scalars().all()
            assert rows, "the fill must have produced a hedge position row"
            for row in rows:
                if row.account_id == trader.account_id:
                    await session.delete(row)

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "hedge position" in problem and "missing" in problem for problem in report.problems
        )

    async def test_a_corrupted_hedge_position_value_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (
                (
                    await session.execute(
                        select(models.HedgePositionRecord).where(
                            models.HedgePositionRecord.account_id == trader.account_id
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None
            row.quantity = Quantity.parse("9")

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "hedge position" in problem and "quantity" in problem for problem in report.problems
        )

    async def test_a_hedge_positions_identity_cannot_change(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        """A hedge leg that moved instrument is a different position, not an edit."""
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (
                (
                    await session.execute(
                        select(models.HedgePositionRecord).where(
                            models.HedgePositionRecord.account_id == trader.account_id
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None
            row.instrument_id = "ETHUSD"

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "hedge position" in problem and "instrument_id" in problem
            for problem in report.problems
        )

    async def test_an_unexpected_hedge_position_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            session.add(
                models.HedgePositionRecord(
                    position_id="unexpected-hedge-leg",
                    account_id=trader.account_id,
                    instrument_id="BTCUSD",
                    quantity=Quantity.zero(),
                    cost_basis=Money.zero(),
                    realized_pnl=Money.zero(),
                    updated_at_ns=1,
                )
            )

        report = await _drift(app)

        assert not report.consistent
        assert any("unexpected-hedge-leg" in problem for problem in report.problems)

    async def test_an_order_status_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        _trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = await session.get(models.Order, order_id)
            assert row is not None
            row.status = OrderStatus.CANCELED

        report = await _drift(app)

        assert not report.consistent
        assert any(order_id in problem and "status" in problem for problem in report.problems)

    async def test_an_order_term_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        _trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = await session.get(models.Order, order_id)
            assert row is not None
            row.quantity = Quantity.parse("0.2")

        report = await _drift(app)

        assert not report.consistent
        assert any(order_id in problem and "quantity" in problem for problem in report.problems)

    async def test_a_fill_price_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.Fill))).scalars().first()
            assert row is not None
            row.price = Price.parse("123")

        report = await _drift(app)

        assert not report.consistent
        assert any("fill" in problem and "price" in problem for problem in report.problems)

    async def test_a_ledger_field_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.LedgerEntry))).scalars().first()
            assert row is not None
            # A valid but wrong account type: the enum CHECK allows it, and the journal
            # still says the original one. Editing `credit` instead would trip the
            # single-sided CHECK before the corruption ever reached the table.
            row.account_type = "FEES" if row.account_type != "FEES" else "CASH"

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "ledger entry" in problem and "account_type" in problem for problem in report.problems
        )

    async def test_an_unexpected_position_row_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            session.add(
                models.Position(
                    account_id=trader.account_id,
                    instrument_id="ETHUSD",
                    quantity=Quantity.parse("1"),
                    cost_basis=Money.parse("100"),
                    realized_pnl=Money.zero(),
                    updated_at_ns=1,
                )
            )

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "position" in problem and "not in the journal" in problem for problem in report.problems
        )

    async def test_an_unexpected_balance_row_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        trader, _ = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            session.add(
                models.Balance(
                    account_id=trader.account_id,
                    currency="EUR",
                    amount=Money.parse("5"),
                    updated_at_ns=1,
                )
            )

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "balance" in problem and "not in the journal" in problem for problem in report.problems
        )

    async def test_an_order_position_id_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        _trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = await session.get(models.Order, order_id)
            assert row is not None
            row.position_id = "ghost-position"

        report = await _drift(app)

        assert not report.consistent
        assert any(order_id in problem and "position_id" in problem for problem in report.problems)

    async def test_a_fill_position_id_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.Fill))).scalars().first()
            assert row is not None
            row.position_id = "ghost-leg"

        report = await _drift(app)

        assert not report.consistent
        assert any("fill" in problem and "position_id" in problem for problem in report.problems)
        assert any("ghost-leg" in problem for problem in report.problems)

    async def test_a_ledger_idempotency_key_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.LedgerEntry))).scalars().first()
            assert row is not None
            row.idempotency_key = "corrupted-key"

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "ledger entry" in problem and "idempotency_key" in problem
            for problem in report.problems
        )

    async def test_a_missing_admin_adjustment_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _admin_credit_message(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.AdminAdjustment))).scalars().one()
            adjustment_id = row.id
            await session.delete(row)

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "admin adjustment" in problem and "missing" in problem for problem in report.problems
        )

        # A deleted audit row is restored from the journal by a rebuild.
        await rebuild_projections(
            journal=app.state.journal,
            session_factory=app.state.session_factory,
            fee_model=PerLotFees(),
            multipliers=await _multipliers(app),
        )

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            restored = await session.get(models.AdminAdjustment, adjustment_id)
            assert restored is not None
        assert (await _drift(app)).consistent

    async def test_an_admin_adjustment_field_mismatch_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _admin_credit_message(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.AdminAdjustment))).scalars().one()
            row.reason = "edited after the fact"

        report = await _drift(app)

        assert not report.consistent
        assert any(
            "admin adjustment" in problem and "reason" in problem for problem in report.problems
        )
        assert any(
            "edited after the fact" in problem and "projection drift fixture" in problem
            for problem in report.problems
        )

    async def test_an_unexpected_admin_adjustment_is_detected(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        await _admin_credit_message(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            existing = (await session.execute(select(models.AdminAdjustment))).scalars().one()
            session.add(
                models.AdminAdjustment(
                    id="adjustment-not-in-the-journal",
                    account_id=existing.account_id,
                    actor_user_id=existing.actor_user_id,
                    direction="CREDIT",
                    amount=Money.parse("1"),
                    reason="never happened",
                    idempotency_key=f"unexpected-{uuid4()}",
                    created_at_ns=1,
                )
            )

        report = await _drift(app)

        assert not report.consistent
        assert any("adjustment-not-in-the-journal" in problem for problem in report.problems)

    async def test_a_corrupted_admin_adjustment_stops_a_rebuild(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        """The audit table is append-only, so a rebuild refuses rather than rewrites it.

        ``clear_read_model`` does not delete ``admin_adjustments`` (it is an audit log,
        not a cache), so a corrupted row cannot be repaired by replay: the writer
        compares the event with the row and raises. This test pins that behaviour so the
        limitation stays visible instead of becoming a silent inconsistency.
        """
        await _admin_credit_message(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            row = (await session.execute(select(models.AdminAdjustment))).scalars().one()
            row.reason = "edited after the fact"

        with pytest.raises(ValueError, match="idempotency key reused"):
            await rebuild_projections(
                journal=app.state.journal,
                session_factory=app.state.session_factory,
                fee_model=PerLotFees(),
                multipliers=await _multipliers(app),
            )

        # The refused rebuild rolled back, so the rest of the read model is intact and
        # the corruption is still reported rather than half-repaired.
        report = await _drift(app)
        assert any("reason" in problem for problem in report.problems)

    async def test_a_rebuild_restores_position_ids_and_entry_keys(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        _trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            order = await session.get(models.Order, order_id)
            assert order is not None
            order.position_id = "ghost-position"
            fill = (await session.execute(select(models.Fill))).scalars().first()
            assert fill is not None
            original_fill_position = fill.position_id
            fill.position_id = "ghost-leg"
            entry = (await session.execute(select(models.LedgerEntry))).scalars().first()
            assert entry is not None
            entry.idempotency_key = "corrupted-key"

        assert not (await _drift(app)).consistent

        await rebuild_projections(
            journal=app.state.journal,
            session_factory=app.state.session_factory,
            fee_model=PerLotFees(),
            multipliers=await _multipliers(app),
        )

        report = await _drift(app)
        assert report.consistent, report.problems

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            rebuilt_order = await session.get(models.Order, order_id)
            assert rebuilt_order is not None
            # This order has no target position, so the journal says None -- and the
            # rebuild must produce exactly that, not "ghost-position".
            assert rebuilt_order.position_id is None
            rebuilt_fill = (await session.execute(select(models.Fill))).scalars().first()
            assert rebuilt_fill is not None
            # The check above already proved this value is the journal's; here we only
            # show the rebuild wrote that same value back over the corrupted one.
            assert rebuilt_fill.position_id == original_fill_position
            assert rebuilt_fill.position_id != "ghost-leg"
            rebuilt_entry = (await session.execute(select(models.LedgerEntry))).scalars().first()
            assert rebuilt_entry is not None
            assert rebuilt_entry.idempotency_key.endswith("#0")

    async def test_a_rebuild_repairs_every_covered_projection(
        self, app: FastAPI, client: httpx.AsyncClient
    ) -> None:
        _trader, order_id = await _filled_order(app, client)

        async with session_scope(app.state.session_factory) as session:
            mark_unscoped(session)
            order = await session.get(models.Order, order_id)
            assert order is not None
            order.status = OrderStatus.REJECTED
            fill = (await session.execute(select(models.Fill))).scalars().first()
            assert fill is not None
            fill.fees = Money.parse("99")
            hedge = (await session.execute(select(models.HedgePositionRecord))).scalars().first()
            assert hedge is not None
            await session.delete(hedge)

        assert not (await _drift(app)).consistent

        await rebuild_projections(
            journal=app.state.journal,
            session_factory=app.state.session_factory,
            fee_model=PerLotFees(),
            multipliers=await _multipliers(app),
        )

        report = await _drift(app)
        assert report.consistent, report.problems
