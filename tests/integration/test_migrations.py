"""Alembic migrations must stay in step with the models.

The failure this prevents is mundane and near-certain without a test: someone edits
``models.py``, tests pass (because they use ``create_all``), and the deployed database
is silently missing the column. Comparing the migrated schema against the model
metadata turns that into a red build.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine

from tengine.persistence.models import Base
from tengine.persistence.session import expected_postgres_revision

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def alembic_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    database = tmp_path / "migrated.db"
    monkeypatch.setenv("TENGINE_DATABASE_URL", f"sqlite+aiosqlite:///{database}")
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option(
        "script_location", str(PROJECT_ROOT / "src/tengine/persistence/migrations")
    )
    return config


def _database_path() -> Path:
    url = os.environ["TENGINE_DATABASE_URL"]
    return Path(url.replace("sqlite+aiosqlite:///", ""))


def test_migrations_produce_the_current_model_schema(alembic_config: Config) -> None:
    """Upgrading to head must leave zero differences against the models."""
    command.upgrade(alembic_config, "head")

    engine = create_engine(f"sqlite:///{_database_path()}")
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(
                connection,
                opts={"compare_type": True, "target_metadata": Base.metadata},
            )
            differences = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()

    assert differences == [], (
        "the models and the migrations have drifted apart; "
        "run `alembic revision --autogenerate` and commit the result"
    )


def test_downgrade_removes_every_table(alembic_config: Config) -> None:
    """A migration that cannot be undone is a migration you cannot safely deploy."""
    command.upgrade(alembic_config, "head")
    command.downgrade(alembic_config, "base")

    engine = create_engine(f"sqlite:///{_database_path()}")
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(connection)
            assert context.get_current_revision() is None
            remaining = {
                row[0]
                for row in connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
    finally:
        engine.dispose()

    assert remaining <= {"alembic_version"}, f"tables survived downgrade: {remaining}"


def test_the_startup_gate_expects_the_current_head() -> None:
    """The startup check compares against a constant, so the constant must be head.

    Without this, a new migration deploys and every PostgreSQL start refuses traffic with
    "schema revision is not current". The failure would only appear on a real server.
    """
    config = Config(str(PROJECT_ROOT / "alembic.ini"))
    config.set_main_option(
        "script_location", str(PROJECT_ROOT / "src/tengine/persistence/migrations")
    )
    script = ScriptDirectory.from_config(config)
    assert script.get_current_head() == expected_postgres_revision()
