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

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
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

logger = logging.getLogger(__name__)

__all__ = [
    "PostgresWriterLock",
    "acquire_postgres_writer_lock",
    "create_engine",
    "create_session_factory",
    "postgres_writer_lock_held",
    "release_postgres_writer_lock",
    "session_scope",
    "verify_schema",
]

_POSTGRES_SCHEMA_REVISION = "d4e5f6a7b8c9"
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


def _lock_key_parts() -> tuple[int, int]:
    """The advisory lock key split the way ``pg_locks`` stores it (classid, objid)."""
    lock_id = _POSTGRES_WRITER_LOCK_ID
    return lock_id >> 32, lock_id & 0xFFFFFFFF


@dataclass(frozen=True, slots=True)
class PostgresWriterLock:
    """A held single-writer lock: its connection, and that session's backend id.

    The pid is what makes ownership checkable from a *different* connection later. A
    session-level advisory lock disappears with its session, so "is our pid still in
    ``pg_locks``" is the honest answer to "are we still the writer" -- the held
    connection cannot answer it, because a dead server-side session leaves the client
    object looking fine until the next statement.
    """

    connection: AsyncConnection
    backend_pid: int


async def acquire_postgres_writer_lock(engine: AsyncEngine) -> PostgresWriterLock | None:
    """Hold a session-level advisory lock so only one PostgreSQL engine writer runs.

    Non-blocking on purpose. Waiting would mean the second process hangs instead of
    failing, and starting after the first one exits is a deployment decision -- not
    something a request thread should discover by timing.
    """
    if engine.dialect.name != "postgresql":
        return None
    connection = await engine.connect()
    try:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:lock_id)"),
            {"lock_id": _POSTGRES_WRITER_LOCK_ID},
        )
        if not acquired:
            raise RuntimeError(
                "another TEngine process already holds the PostgreSQL single-writer lock"
            )
        backend_pid = await connection.scalar(text("SELECT pg_backend_pid()"))
    except BaseException:
        await connection.close()
        raise
    return PostgresWriterLock(connection=connection, backend_pid=int(backend_pid or 0))


async def postgres_writer_lock_held(engine: AsyncEngine, lock: PostgresWriterLock | None) -> bool:
    """Whether this process still holds the single-writer lock.

    Asked of the catalogue, from a fresh connection, by backend id. A lock acquired on
    a connection that has since died is gone -- PostgreSQL releases session-level
    advisory locks when the session ends -- so this reports ``False`` in the one case
    that matters, and no local flag can hide it.
    """
    if lock is None:
        # SQLite has no cross-process writer mechanism here; the file lock and the
        # single process are the whole guarantee, so there is nothing to check.
        return engine.dialect.name != "postgresql"
    classid, objid = _lock_key_parts()
    try:
        async with engine.connect() as probe:
            held = await probe.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM pg_locks "
                    "WHERE locktype = 'advisory' AND pid = :pid "
                    "AND classid = :classid AND objid = :objid)"
                ),
                {"pid": lock.backend_pid, "classid": classid, "objid": objid},
            )
    except Exception:
        return False
    return bool(held)


async def release_postgres_writer_lock(lock: PostgresWriterLock | None) -> None:
    """Release the PostgreSQL single-writer lock and return its connection to the pool.

    The unlock is explicit rather than left to the pool, because returning the
    connection to the pool does **not** end the server session -- and an advisory lock
    outlives a checkin. A released-then-pooled connection would keep the lock for the
    life of the process, which is the opposite of what shutdown needs.
    """
    if lock is None:
        return
    try:
        await lock.connection.execute(
            text("SELECT pg_advisory_unlock(:lock_id)"),
            {"lock_id": _POSTGRES_WRITER_LOCK_ID},
        )
    except Exception as error:
        # A session that already died released its lock with it, so there is nothing to
        # release and nothing to raise: shutdown must not fail because the connection it
        # was going to unlock had already gone away.
        logger.warning("writer lock connection was already gone during release: %s", error)
    finally:
        await lock.connection.close()
