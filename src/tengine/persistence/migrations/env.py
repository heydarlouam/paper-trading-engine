"""Alembic environment.

Two SQLite-specific settings that are not optional here:

``render_as_batch=True``
    SQLite cannot ``ALTER TABLE ... DROP COLUMN`` or alter a column type. Batch mode
    makes Alembic emulate those by creating a new table, copying rows, and swapping --
    without it, most future migrations simply cannot run. Turning it on now costs
    nothing and avoids discovering the problem mid-migration later.

``compare_type=True``
    Autogenerate otherwise ignores type changes, which matters because every money
    column is a custom ``FixedColumn``.

``render_item``
    Money columns are rendered as plain ``sa.BigInteger()`` rather than as
    ``FixedColumn``. A migration describes *storage*, and at the storage layer a
    ``Money`` simply is an int64. Rendering the application type would make every
    migration import application code, so a later refactor of ``tengine.persistence``
    would break the ability to migrate an existing database -- migrations must stay
    replayable against the schema history, not against today's Python.

The database URL comes from ``TENGINE_DATABASE_URL`` when set, so CI and deployment do
not have to rewrite ``alembic.ini``.
"""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig
from pathlib import Path
from typing import Any, Literal

from alembic import context
from alembic.autogenerate.api import AutogenContext
from sqlalchemy import Connection, pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from tengine.persistence.models import Base
from tengine.persistence.types import FixedColumn

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

_url = os.environ.get("TENGINE_MIGRATION_DATABASE_URL") or os.environ.get(
    "TENGINE_DATABASE_URL"
)
if _url:
    if _url.startswith("postgres://"):
        _url = _url.replace("postgres://", "postgresql+asyncpg://", 1)
    elif _url.startswith("postgresql://"):
        _url = _url.replace("postgresql://", "postgresql+asyncpg://", 1)
    config.set_main_option("sqlalchemy.url", _url)

_SQLITE_PREFIX = "sqlite+aiosqlite:///"


def _ensure_database_directory() -> None:
    """Create the database's parent directory if it does not exist.

    SQLite will not create intermediate directories, so on a fresh clone -- where
    ``data/`` is gitignored and therefore absent -- ``alembic upgrade head`` would
    otherwise fail with a bare "unable to open database file". The README tells people
    to run exactly that command as their first step, so it has to work.
    """
    url = config.get_main_option("sqlalchemy.url") or ""
    if not url.startswith(_SQLITE_PREFIX):
        return
    location = url.removeprefix(_SQLITE_PREFIX)
    if location and location != ":memory:":
        Path(location).parent.mkdir(parents=True, exist_ok=True)


_ensure_database_directory()

target_metadata = Base.metadata


def _render_item(type_: str, obj: Any, autogen_context: AutogenContext) -> str | Literal[False]:
    """Render fixed-point columns as their underlying integer storage type."""
    if type_ == "type" and isinstance(obj, FixedColumn):
        return "sa.BigInteger()"
    return False


def _configure(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        render_as_batch=True,
        compare_type=True,
        render_item=_render_item,
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting -- useful for reviewing a migration."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=True,
        compare_type=True,
        render_item=_render_item,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run(connection: Connection) -> None:
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(_run)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
