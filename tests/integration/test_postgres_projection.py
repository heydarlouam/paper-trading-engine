"""Projection integrity against a real PostgreSQL database.

The rules are the same ones ``test_projection_integrity.py`` checks on SQLite; they are
repeated here because the failure modes differ. PostgreSQL has real foreign keys,
transactional DDL and a statement cache, and a batch that relied on SQLite's permissive
typing would pass there and fail here. Each session runs against a freshly migrated
database from the ``postgres_database`` fixture.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import delete
from sqlalchemy.exc import IntegrityError

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.core.events import AccountId, FillId, InstrumentId, OrderFilled, OrderId, Side
from tengine.core.fixed import Money, Price, Quantity
from tengine.engine.fees import PerLotFees
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.persistence import models
from tengine.persistence.bootstrap import load_instrument_multipliers
from tengine.persistence.projections import ProjectionBatch, ProjectionWriter
from tengine.persistence.session import session_scope
from tengine.runtime.recovery import check_projections, rebuild_projections
from tengine.tenancy.scoping import mark_unscoped
from tests.integration.test_projection_integrity import _count, _drift, _filled_order

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"


def _settings(url: str, tmp_path: Path) -> Settings:
    return Settings(
        secret_key=SECRET,
        database_url=url,
        journal_path=tmp_path / "journal.jsonl",
        market_store_path=tmp_path / "market.duckdb",
        web_root=tmp_path / "no-dashboard",
        seed_deposit="1000",
        feed="none",
        quotes_require_admin=False,
        margin_watch=False,
    )


@asynccontextmanager
async def _running(
    settings: Settings,
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    application = create_app(settings)
    async with (
        application.router.lifespan_context(application),
        httpx.AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testserver"
        ) as client,
    ):
        yield application, client


class TestPostgresAtomicity:
    async def test_a_batch_that_fails_commits_nothing(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """The foreign key rejects the fill, and the whole batch goes with it."""
        async with _running(_settings(postgres_database, tmp_path)) as (app, client):
            trader, order_id = await _filled_order(app, client)
            fills_before = await _count(app, models.Fill)
            entries_before = await _count(app, models.LedgerEntry)

            broken = OrderFilled(
                ts_ns=10**18,
                account_id=AccountId(trader.account_id),
                order_id=OrderId("order-that-does-not-exist"),
                fill_id=FillId("broken-postgres-fill"),
                instrument_id=InstrumentId("BTCUSD"),
                side=Side.BUY,
                price=Price.parse("100"),
                quantity=Quantity.parse("0.1"),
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
            assert await _count(app, models.LedgerEntry) == entries_before
            assert order_id

            assert (await _drift(app)).consistent


class TestPostgresReplay:
    async def test_replaying_applied_events_does_not_duplicate_them(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        async with _running(_settings(postgres_database, tmp_path)) as (app, client):
            await _filled_order(app, client)
            assert (await _drift(app)).consistent

            tracked = (models.Order, models.Fill, models.LedgerEntry, models.Balance)
            counts_before = {model.__name__: await _count(app, model) for model in tracked}

            async with session_scope(app.state.session_factory) as session:
                multipliers = await load_instrument_multipliers(session)
            engine = EngineState(fee_model=PerLotFees())
            books = Bookkeeper(multipliers)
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
            assert (await _drift(app)).consistent


class TestPostgresRecovery:
    async def test_drift_is_detected_and_a_rebuild_repairs_it(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        async with _running(_settings(postgres_database, tmp_path)) as (app, client):
            trader, _ = await _filled_order(app, client)
            assert (await _drift(app)).consistent

            async with session_scope(app.state.session_factory) as session:
                mark_unscoped(session)
                await session.execute(
                    delete(models.Fill).where(models.Fill.account_id == trader.account_id)
                )

            report = await check_projections(
                journal=app.state.journal,
                session_factory=app.state.session_factory,
                fee_model=PerLotFees(),
                multipliers={InstrumentId("BTCUSD"): 1},
            )
            assert not report.consistent
            assert any("fill" in problem for problem in report.problems)

            async with session_scope(app.state.session_factory) as session:
                multipliers = await load_instrument_multipliers(session)
            await rebuild_projections(
                journal=app.state.journal,
                session_factory=app.state.session_factory,
                fee_model=PerLotFees(),
                multipliers=multipliers,
            )
            assert (await _drift(app)).consistent
