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

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from tengine.api.config import Settings
from tengine.api.middleware import (
    BodySizeLimitMiddleware,
    RateLimiter,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from tengine.api.routers import admin, auth, market, options, orders, portfolio, risk
from tengine.api.ws import router as ws_router
from tengine.core.bus import InProcessBus
from tengine.core.clock import LiveClock
from tengine.core.events import HedgeModeActivated, OrderCancelRequested
from tengine.core.journal import EventJournal
from tengine.engine.fees import PerLotFees
from tengine.engine.matching import NoCrossing, PriceTimeMatcher
from tengine.engine.state import EngineState
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.marketdata.staleness import StalenessTracker
from tengine.marketdata.store import MarketDataStore
from tengine.persistence.bootstrap import (
    load_instrument_multipliers,
    load_margin_accounts,
    seed_instruments,
)
from tengine.persistence.projections import ProjectionBatch, ProjectionWriter
from tengine.persistence.session import (
    acquire_postgres_writer_lock,
    create_all,
    create_engine,
    create_session_factory,
    postgres_writer_lock_held,
    release_postgres_writer_lock,
    session_scope,
    verify_schema,
)
from tengine.risk.policy import RiskPolicy
from tengine.runtime.equity import EquityRecorder
from tengine.runtime.feed import MarketDataPump
from tengine.runtime.feeds import build_feed
from tengine.runtime.margin_watch import MarginWatch
from tengine.runtime.order_expiry import OrderExpiryWatch
from tengine.runtime.recovery import check_projections, rebuild_projections, recover
from tengine.runtime.risk_gate import RiskGate
from tengine.runtime.runner import EngineRunner
from tengine.tenancy.scoping import TenantScopeMissing

__all__ = ["create_app"]

logger = logging.getLogger("tengine.api")


async def _release_all(actions: Sequence[tuple[str, Callable[[], Awaitable[None]]]]) -> None:
    """Run every cleanup action in reverse creation order, even if one fails.

    Reverse creation order *is* the dependency order: a background task that writes
    through the session factory has to stop before the engine is disposed, and the
    journal has to stay open until nothing is appending to it any more.

    A failure in one step is logged and does not skip the rest. The alternative --
    aborting the loop at the first exception -- is how a failed startup leaves the
    writer lock held, which turns one failed deployment into two.
    """
    for name, action in reversed(actions):
        try:
            await action()
        except Exception:
            logger.exception("startup/shutdown cleanup step %r failed", name)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application. Safe to call more than once, which the tests rely on."""
    config = settings or Settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Every resource that exists -- task or handle -- is registered for release the
        # moment it is created or started. The application shutdown path and the
        # failed-startup path then share one list and one ordering, so they cannot
        # disagree about what needs stopping.
        cleanup: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        try:
            engine_db = create_engine(config.database_url or config.database_path)
            factory = create_session_factory(engine_db)

            async def _dispose_engine() -> None:
                await engine_db.dispose()

            cleanup.append(("database engine", _dispose_engine))

            # Taken before anything writes to the database. A second process must fail
            # with one pooled connection open -- not after it has seeded reference rows,
            # opened the journal or started a writer of its own.
            writer_lock = await acquire_postgres_writer_lock(engine_db)

            async def _release_writer_lock() -> None:
                await release_postgres_writer_lock(writer_lock)

            cleanup.append(("writer lock", _release_writer_lock))

            if engine_db.dialect.name == "sqlite":
                await create_all(engine_db)
            else:
                await verify_schema(engine_db)
            async with session_scope(factory) as session:
                await seed_instruments(session, config.symbols)
                multipliers = await load_instrument_multipliers(session)

            journal = EventJournal(
                config.journal_path, sync_on_append=config.journal_sync_on_append
            )

            async def _close_journal() -> None:
                journal.close()

            cleanup.append(("journal", _close_journal))
            engine = EngineState(
                fee_model=PerLotFees(),
                matcher=PriceTimeMatcher() if config.internal_matching else NoCrossing(),
            )
            books = Bookkeeper(multipliers)

            report = recover(engine=engine, books=books, journal=journal)
            if not books.hedge_mode_active:
                # Legacy working orders have no reduce-only position identity. Cancel
                # them durably before cutover rather than guessing whether they were
                # intended to close or open the legacy net position.
                for working in engine.working_orders():
                    cancel = OrderCancelRequested(
                        ts_ns=LiveClock().now_ns(),
                        account_id=working.account_id,
                        order_id=working.order_id,
                    )
                    journal.append(cancel)
                    canceled = engine.apply(cancel)
                    if canceled:
                        journal.append_all(canceled)
                    transactions = books.apply(cancel)
                    transactions.extend(books.apply_all(canceled))
                    async with session_scope(factory) as session:
                        await ProjectionWriter(session).write(
                            ProjectionBatch(
                                source=cancel,
                                produced=tuple(canceled),
                                transactions=tuple(transactions),
                            ),
                            books,
                        )

                # One durable cutover point: legacy journal history is first replayed
                # through the old netted portfolio, then each surviving holding becomes
                # one explicit legacy hedge leg. New fills are position-addressed.
                activation = HedgeModeActivated(ts_ns=LiveClock().now_ns(), mode_version=1)
                journal.append(activation)
                books.apply(activation)
            else:
                # If the process stopped after journalling the cutover but before its SQL
                # projection committed, replay still restores the portfolio. Re-syncing
                # the projection on every boot closes that crash window.
                activation = HedgeModeActivated(ts_ns=LiveClock().now_ns(), mode_version=1)
            async with session_scope(factory) as session:
                await ProjectionWriter(session).write(ProjectionBatch(source=activation), books)

            # The journal may be ahead of SQL if the process stopped after committing
            # an event but before its projection transaction. Verify every derived row
            # against replay and rebuild before the API can serve stale balances/fills.
            drift = await check_projections(
                journal=journal,
                session_factory=factory,
                fee_model=PerLotFees(),
                multipliers=multipliers,
            )
            if not drift.consistent:
                logger.warning(
                    "projection drift at journal seq %d (%d problems); rebuilding read model",
                    drift.journal_last_seq,
                    len(drift.problems),
                )
                rebuilt = await rebuild_projections(
                    journal=journal,
                    session_factory=factory,
                    fee_model=PerLotFees(),
                    multipliers=multipliers,
                )
                logger.info("rebuilt read model from %d journal records", rebuilt)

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
            # Registered *before* the start, not after: a component that raises while
            # starting may already own a task, and a stop that does nothing is free.
            cleanup.append(("engine runner", runner.stop))
            await runner.start()
            expiry_watch = OrderExpiryWatch(runner, interval_seconds=1.0)
            cleanup.append(("order expiry watch", expiry_watch.stop))
            await expiry_watch.start()

            equity = EquityRecorder()
            watch = MarginWatch(
                runner,
                gate,
                interval_seconds=config.margin_interval_seconds,
                equity=equity,
            )
            if config.margin_watch:
                cleanup.append(("margin watch", watch.stop))
                await watch.start()

            # One store and one staleness tracker regardless of which feed is running, so
            # the health endpoint answers the same way whatever is configured.
            market_store = MarketDataStore(config.market_store_path)

            async def _close_market_store() -> None:
                market_store.close()

            cleanup.append(("market store", _close_market_store))
            staleness = StalenessTracker(
                threshold_ns=config.staleness_threshold_seconds * 1_000_000_000
            )

            selection = build_feed(
                config.feed,
                config.symbols,
                interval_seconds=config.feed_interval_seconds,
                alpaca_key=config.alpaca_key,
                alpaca_secret=config.alpaca_secret,
                contract_sizes=multipliers,
            )

            pump: MarketDataPump | None = None
            if selection is not None:
                pump = MarketDataPump(
                    runner,
                    selection.events,
                    staleness=staleness,
                    store=market_store if config.record_market_data else None,
                )
                cleanup.append(("market data pump", pump.stop))
                await pump.start()
                logger.info(
                    "market data: %s feed for %s", selection.name, ", ".join(selection.symbols)
                )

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
            app.state.order_expiry_watch = expiry_watch
            app.state.equity = equity
            app.state.staleness = staleness
            app.state.market_store = market_store
            app.state.feed = selection
            app.state.writer_lock = writer_lock
        except BaseException:
            # A startup that fails half way must leave nothing behind: every started task
            # is stopped before the resources it writes through are closed, and the writer
            # lock is the last thing to go. Each step runs even if an earlier one failed.
            await _release_all(cleanup)
            raise

        try:
            yield
        finally:
            # The same registry and the same order as a failed startup: stop producing,
            # then stop consuming, then close what they were writing to. Closing the
            # journal first would strand in-flight events, and skipping a step because
            # another one raised is how a lock outlives its process.
            await _release_all(cleanup)

    app = FastAPI(
        title="tengine",
        version="0.3.0",
        summary="Multi-asset paper-trading engine with a deterministic event-sourced core",
        lifespan=lifespan,
    )

    # Hardening is installed here rather than inside each router, because a limit that
    # has to be remembered at every endpoint is a limit that will be missing at the one
    # that mattered. Added innermost first: security headers end up outermost so they
    # also cover the 413 and 429 responses produced by the other two.
    limiter = RateLimiter(
        {
            "general": config.rate_limit_general_per_minute if config.rate_limit_enabled else 0,
            "auth": config.rate_limit_auth_per_minute if config.rate_limit_enabled else 0,
            "trade": config.rate_limit_trade_per_minute if config.rate_limit_enabled else 0,
            "admin": config.rate_limit_admin_per_minute if config.rate_limit_enabled else 0,
        }
    )
    app.state.rate_limiter = limiter
    app.add_middleware(RateLimitMiddleware, limiter=limiter, settings=config)
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=config.max_request_bytes)
    app.add_middleware(SecurityHeadersMiddleware, settings=config)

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
        """Liveness, plus enough to tell a healthy system from a quietly broken one.

        The market-data block is the part worth reading: a feed that has silently
        stopped looks identical to a quiet market from every other angle, and every
        valuation downstream keeps using the last price it saw.
        """
        selection = app.state.feed
        now = LiveClock().now_ns()
        return {
            "status": "ok",
            "database": {"dialect": app.state.db_engine.dialect.name},
            "events_processed": app.state.runner.processed,
            "journal_seq": app.state.journal.last_seq,
            "working_orders": len(app.state.engine.working_orders()),
            "market_data": {
                "feed": selection.name if selection is not None else "none",
                "connected": selection.stats.connected if selection is not None else False,
                "frames": selection.stats.frames if selection is not None else 0,
                "reconnects": selection.stats.disconnects if selection is not None else 0,
                "decode_errors": selection.stats.decode_errors if selection is not None else 0,
                "tracked_symbols": app.state.staleness.tracked,
                "stale_symbols": [str(s) for s in app.state.staleness.stale(now)],
            },
        }

    @app.get("/readyz", tags=["ops"])
    async def readiness() -> JSONResponse:
        """Whether this process can serve traffic *now*.

        Deliberately not the same question as ``/health``. A process can be alive, keep
        answering, and be unable to do anything useful -- that is precisely what a dead
        writer task or a dropped database looks like from outside. Reporting that state
        as healthy is how a load balancer keeps sending traffic to a process that cannot
        accept an order, so readiness answers 503 instead.

        A market feed is reported but never required: ``TENGINE_FEED=none`` is a valid
        deployment for replay and for the test suite, and treating a quiet feed as a
        failed dependency would make the check depend on the venue's uptime.
        """
        checks: dict[str, dict[str, object]] = {}
        ready = True

        database = getattr(app.state, "db_engine", None)
        if database is None:
            ready = False
            checks["database"] = {"ok": False, "error": "not initialised"}
        else:
            try:
                async with database.connect() as connection:
                    await asyncio.wait_for(connection.execute(text("SELECT 1")), timeout=5.0)
                checks["database"] = {"ok": True, "dialect": database.dialect.name}
            except Exception as error:
                ready = False
                checks["database"] = {"ok": False, "error": type(error).__name__}

        # The writer lock is a dependency like any other here. A process that has lost
        # its advisory lock -- a dropped session releases it -- is no longer the writer,
        # whatever its runner still believes, and must not be routed traffic.
        lock_held = await postgres_writer_lock_held(
            app.state.db_engine, getattr(app.state, "writer_lock", None)
        )
        checks["writer_lock"] = {"ok": lock_held}
        ready = ready and lock_held

        journal = getattr(app.state, "journal", None)
        if journal is None:
            ready = False
            checks["journal"] = {"ok": False, "error": "not opened"}
        else:
            # Asked of the journal itself, not of the path: a permission bit says
            # nothing about whether this process's open handle can still write, and a
            # closed descriptor is exactly the state a probe must catch.
            try:
                problem = journal.readiness()
                last_seq = journal.last_seq
            except Exception as error:
                problem = type(error).__name__
                last_seq = None
            if problem is not None:
                ready = False
            checks["journal"] = {
                "ok": problem is None,
                "last_seq": last_seq,
                **({"error": problem} if problem is not None else {}),
            }

        runner = getattr(app.state, "runner", None)
        writer_alive = bool(runner is not None and runner.running)
        checks["writer"] = {"ok": writer_alive}
        ready = ready and writer_alive

        selection = getattr(app.state, "feed", None)
        checks["market_data"] = {
            "feed": selection.name if selection is not None else "none",
            "connected": bool(selection.stats.connected) if selection is not None else False,
            "required": False,
        }

        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ready" if ready else "not_ready", "checks": checks},
        )

    app.include_router(auth.router)
    app.include_router(admin.router)
    app.include_router(admin.user_router)
    app.include_router(orders.router)
    app.include_router(portfolio.router)
    app.include_router(market.router)
    app.include_router(options.router)
    app.include_router(risk.router)
    app.include_router(ws_router)

    # The dashboard, mounted **last** so every API route is matched first. A mount at
    # "/" is a catch-all, and a catch-all registered earlier would swallow /orders and
    # answer it with index.html -- which fails as a 200 rather than as a 404, and is
    # therefore the kind of bug that reaches production.
    #
    # Absent in development (Vite serves the app and proxies here) and in the test
    # suite, so its absence is the normal case rather than an error.
    if config.web_root.is_dir():
        app.mount("/", StaticFiles(directory=config.web_root, html=True), name="web")
        logger.info("serving the dashboard from %s", config.web_root)
    else:
        logger.info(
            "no dashboard at %s; the API is available on its own and Swagger UI is at /docs",
            config.web_root,
        )

    return app


app = create_app()
"""Module-level instance for ``uvicorn tengine.api.app:app``."""
