"""Async SQLite/PostgreSQL engine and session factory.

SQLite pragmas
--------------
Defaults are tuned for a single-user CLI, not a server, so all four of these matter:

* ``journal_mode=WAL`` -- readers no longer block the writer. Without it the API would
  serialise behind every engine write. Persistent once set, but set on each connect
  because a fresh database file starts in rollback-journal mode.
* ``foreign_keys=ON`` -- SQLite ignores foreign keys unless asked, **per connection**.
  Off by default, so the constraints in ``models.py`` would be decorative.
* ``synchronous=NORMAL`` -- with WAL this is durable across process crashes (the case
  that matters here) while avoiding an fsync per commit. The event journal, not the
  database, is the durability backstop.
* ``busy_timeout`` -- wait rather than immediately raising "database is locked".

The single-writer story
-----------------------
SQLite permits one writer at a time. That reads like a limitation until you notice the
engine is deliberately single-threaded: it *is* the only writer, which is the LMAX
single-writer principle. The database constraint and the architecture agree. PostgreSQL uses a session-level advisory lock to preserve the same single-writer rule across processes.

Async and blocking
------------------
``aiosqlite`` runs the driver in a worker thread, so awaiting a query does not block
the event loop. The engine core never touches this module at all -- it is synchronous
and I/O-free by design; persistence happens at the boundary around it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from tengine.persistence.models import Base

# Importing this registers the global tenant-scoping hook as a side effect. The import
# lives here, next to the session factory, rather than being left to callers: a control
# that only protects you when some other module happened to be imported first is not a
# control at all. Anything holding a session has necessarily imported this module.
from tengine.tenancy import scoping as _scoping  # noqa: F401  (imported for its side effect)

__all__ = [
    "acquire_postgres_writer_lock",
    "create_engine",
    "create_session_factory",
    "release_postgres_writer_lock",
    "session_scope",
    "verify_schema",
]

_POSTGRES_SCHEMA_REVISION = "b7c8d9e0f1a2"
"""The Alembic revision a PostgreSQL deployment must be on before it serves traffic."""


def expected_postgres_revision() -> str:
    """The revision ``verify_schema`` requires, read by the test that keeps it at head."""
    return _POSTGRES_SCHEMA_REVISION


_PRAGMAS: tuple[tuple[str, str], ...] = (
    ("journal_mode", "WAL"),
    ("foreign_keys", "ON"),
    ("synchronous", "NORMAL"),
    ("busy_timeout", "5000"),
)


def create_engine(database_path: Path | str, *, echo: bool = False) -> AsyncEngine:
    """Build an async engine for SQLite paths or PostgreSQL/SQLite URLs."""
    raw = str(database_path)
    if raw == ":memory:":
        url = "sqlite+aiosqlite:///:memory:"
    elif "://" in raw:
        if raw.startswith("postgres://"):
            url = raw.replace("postgres://", "postgresql+asyncpg://", 1)
        elif raw.startswith("postgresql://"):
            url = raw.replace("postgresql://", "postgresql+asyncpg://", 1)
        elif raw.startswith("sqlite://"):
            url = raw.replace("sqlite://", "sqlite+aiosqlite://", 1)
        else:
            url = raw
    else:
        path = Path(raw)
        path.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite+aiosqlite:///{path}"

    engine = create_async_engine(url, echo=echo, future=True, pool_pre_ping=True)

    if engine.dialect.name == "sqlite":

        @event.listens_for(engine.sync_engine, "connect")
        def _apply_pragmas(dbapi_connection: Any, _record: Any) -> None:
            cursor = dbapi_connection.cursor()
            try:
                for pragma, value in _PRAGMAS:
                    cursor.execute(f"PRAGMA {pragma}={value}")
            finally:
                cursor.close()

    return engine


async def verify_schema(engine: AsyncEngine) -> None:
    """Require the current Alembic head before a PostgreSQL app accepts traffic."""
    if engine.dialect.name != "postgresql":
        return
    async with engine.connect() as connection:
        try:
            result = await connection.execute(text("SELECT version_num FROM alembic_version"))
            revision = result.scalar_one_or_none()
        except Exception as error:
            raise RuntimeError(
                "PostgreSQL schema is not migrated; run alembic upgrade head before startup"
            ) from error
    if revision != _POSTGRES_SCHEMA_REVISION:
        raise RuntimeError(
            f"PostgreSQL schema revision {revision!r} is not current; "
            f"expected {_POSTGRES_SCHEMA_REVISION!r}. Run alembic upgrade head."
        )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Session factory. ``expire_on_commit=False`` so objects stay usable after commit.

    A FastAPI dependency yields one session per request; sessions are never shared
    across tasks, because an ``AsyncSession`` is not concurrency-safe.
    """
    return async_sessionmaker(engine, expire_on_commit=False, autoflush=False)


@asynccontextmanager
async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """Transaction boundary: commit on success, roll back on any exception."""
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except BaseException:
            await session.rollback()
            raise


async def create_all(engine: AsyncEngine) -> None:
    """Create every table directly from the models.

    For tests and first-run bootstrapping only. Real schema changes go through Alembic
    so that a deployed database can be migrated rather than recreated.
    """
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)


async def verify_pragmas(engine: AsyncEngine) -> dict[str, str]:
    """Read back the pragmas actually in force. Used by the health check and by tests.

    Worth asserting rather than assuming: a silently-ignored ``foreign_keys=ON`` turns
    every foreign key in the schema into a comment.
    """
    results: dict[str, str] = {}
    async with engine.connect() as connection:
        for pragma, _ in _PRAGMAS:
            row = await connection.execute(text(f"PRAGMA {pragma}"))
            value = row.scalar()
            results[pragma] = str(value)
    return results


_POSTGRES_WRITER_LOCK_ID = 9042026121001


async def acquire_postgres_writer_lock(engine: AsyncEngine) -> AsyncConnection | None:
    """Hold a session-level advisory lock so only one PostgreSQL engine writer runs."""
    if engine.dialect.name != "postgresql":
        return None
    connection = await engine.connect()
    try:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": _POSTGRES_WRITER_LOCK_ID},
        )
    except Exception:
        await connection.close()
        raise
    if not acquired:
        await connection.close()
        raise RuntimeError(
            "another TEngine process already holds the PostgreSQL single-writer lock"
        )
    return connection


async def release_postgres_writer_lock(connection: AsyncConnection | None) -> None:
    """Release the PostgreSQL single-writer lock and return its connection to the pool."""
    if connection is None:
        return
    try:
        await connection.execute(
            text("SELECT pg_advisory_unlock(:lock_id)"),
            {"lock_id": _POSTGRES_WRITER_LOCK_ID},
        )
    finally:
        await connection.close()
