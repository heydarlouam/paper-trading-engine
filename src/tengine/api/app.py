"""The application: wiring, startup, and shutdown.

Startup order matters and is not arbitrary:

1. open the database and make sure the schema exists;
2. seed the instrument universe;
3. open the journal and **replay it** into a fresh engine and books;
4. start the single writer;
5. optionally start the synthetic market.

Replay comes before the writer starts, so no request can be served against
half-recovered state. The engine is in memory, so this is the step that makes a restart
invisible rather than catastrophic.

Everything shared lives on ``app.state`` and is reached through the dependencies in
``deps.py``. Module-level globals would be quicker and would make the app impossible to
instantiate twice, which the tests do constantly.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from tengine.api.config import Settings
from tengine.api.routers import auth, market, orders, portfolio, risk
from tengine.api.ws import router as ws_router
from tengine.core.bus import InProcessBus
from tengine.core.events import InstrumentId
from tengine.core.journal import EventJournal
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.adapters.synthetic import SyntheticFeed
from tengine.persistence.bootstrap import load_margin_accounts, seed_instruments
from tengine.persistence.session import (
    create_all,
    create_engine,
    create_session_factory,
    session_scope,
)
from tengine.risk.policy import RiskPolicy
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.feed import MarketDataPump
from tengine.runtime.margin_watch import MarginWatch
from tengine.runtime.recovery import recover
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.scoping import TenantScopeMissing

__all__ = ["create_app"]

logger = logging.getLogger("tengine.api")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application. Safe to call more than once, which the tests rely on."""
    config = settings or Settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine_db = create_engine(config.database_path)
        factory = create_session_factory(engine_db)
        await create_all(engine_db)
        async with session_scope(factory) as session:
            await seed_instruments(session, config.symbols)

        journal = EventJournal(config.journal_path)
        engine = EngineState()
        books = Bookkeeper()

        report = recover(engine=engine, books=books, journal=journal)
        logger.info(
            "recovered %d events (seq %d), %d working orders across %d accounts",
            report.events_replayed,
            report.last_seq,
            report.working_orders,
            report.accounts,
        )
        if config.secret_is_ephemeral:
            logger.warning(
                "TENGINE_SECRET_KEY is unset: using a random signing key, so every "
                "token is invalidated by a restart. Set it before deploying."
            )

        # The gate needs to know which accounts trade on margin before it screens
        # anything, so the set is loaded once here rather than queried per order.
        gate = RiskGate(engine=engine, books=books, policy=RiskPolicy())
        async with session_scope(factory) as session:
            for account_id in await load_margin_accounts(session):
                gate.register_account(account_id, is_margin=True)

        bus = InProcessBus()
        runner = EngineRunner(
            engine=engine,
            books=books,
            journal=journal,
            bus=bus,
            session_factory=factory,
            risk=gate,
        )
        await runner.start()

        equity = EquityRecorder()
        watch = MarginWatch(
            runner,
            gate,
            interval_seconds=config.margin_interval_seconds,
            equity=equity,
        )
        if config.margin_watch:
            await watch.start()

        pump: MarketDataPump | None = None
        if config.synthetic_feed:
            pump = MarketDataPump(
                runner,
                SyntheticFeed(instrument_id=InstrumentId(config.symbols[0]), steps=10_000),
                interval_seconds=config.feed_interval_seconds,
            )
            await pump.start()

        app.state.settings = config
        app.state.db_engine = engine_db
        app.state.session_factory = factory
        app.state.journal = journal
        app.state.engine = engine
        app.state.books = books
        app.state.bus = bus
        app.state.runner = runner
        app.state.pump = pump
        app.state.gate = gate
        app.state.watch = watch
        app.state.equity = equity

        try:
            yield
        finally:
            # Reverse order: stop producing, then stop consuming, then close what they
            # were writing to. Closing the journal first would strand in-flight events.
            if pump is not None:
                await pump.stop()
            await watch.stop()
            await runner.stop()
            journal.close()
            await engine_db.dispose()

    app = FastAPI(
        title="tengine",
        version="0.3.0",
        summary="Multi-asset paper-trading engine with a deterministic event-sourced core",
        lifespan=lifespan,
    )

    @app.exception_handler(TenantScopeMissing)
    async def _scope_missing(request: object, exc: TenantScopeMissing) -> JSONResponse:
        """A query ran without declaring its tenant scope.

        Always a bug in this codebase rather than anything the caller did, so it is a
        500 -- but a *loud* one, named, rather than an anonymous stack trace.
        """
        logger.exception("tenant scope missing on a request path")
        return JSONResponse(
            status_code=500, content={"detail": "internal scoping error", "error": str(exc)}
        )

    @app.get("/health", tags=["ops"])
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "events_processed": app.state.runner.processed,
            "journal_seq": app.state.journal.last_seq,
            "working_orders": len(app.state.engine.working_orders()),
        }

    app.include_router(auth.router)
    app.include_router(orders.router)
    app.include_router(portfolio.router)
    app.include_router(market.router)
    app.include_router(risk.router)
    app.include_router(ws_router)
    return app


app = create_app()
"""Module-level instance for ``uvicorn tengine.api.app:app``."""
