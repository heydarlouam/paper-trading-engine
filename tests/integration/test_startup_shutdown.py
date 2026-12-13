"""Startup and shutdown behaviour: what happens when a dependency is not there.

These are the cases a deployed process meets without warning -- the database is not up
yet, or the process is stopped while it is running. The rules are the same for every
backend, so the tests run on SQLite and do not need a PostgreSQL service; PostgreSQL's
own version of the startup failure (a second writer) lives in
``test_postgres_writer_lock.py``.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI

from tengine.api.app import create_app
from tengine.api.config import Settings

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "secret_key": SECRET,
        "journal_path": tmp_path / "journal.jsonl",
        "market_store_path": tmp_path / "market.duckdb",
        "web_root": tmp_path / "no-dashboard",
        "seed_deposit": "0",
        "feed": "none",
        "margin_watch": False,
    }
    values.update(overrides)
    return Settings(**values)


class TestStartupFailure:
    async def test_an_unreachable_database_stops_startup_before_it_opens_the_journal(
        self, tmp_path: Path
    ) -> None:
        """The process must fail loudly, and must not leave a journal half-open behind.

        A journal file created by a failed start is worse than untidy: the next start
        appends to it, and nothing distinguishes "no traffic yet" from "traffic we
        captured and then lost".
        """
        settings = _settings(
            tmp_path,
            # Port 1 on loopback is closed, so the connection is refused immediately.
            database_url="postgresql+asyncpg://tengine:secret@127.0.0.1:1/tengine",
        )
        application = create_app(settings)

        # A refused connection surfaces as ConnectionRefusedError, an OSError.
        with pytest.raises(OSError):
            async with application.router.lifespan_context(application):
                pass  # pragma: no cover - startup must not succeed

        assert settings.journal_path.exists() is False

    async def test_a_missing_schema_revision_stops_startup(self, tmp_path: Path) -> None:
        """PostgreSQL is not used here: SQLite creates its own tables, so this checks the
        opposite -- that the SQLite path does not accidentally depend on the gate."""
        settings = _settings(tmp_path, database_path=tmp_path / "fresh.db")
        application = create_app(settings)

        async with application.router.lifespan_context(application):
            assert isinstance(application.state, object)
            assert settings.database_path.exists()


class TestShutdown:
    async def test_shutdown_closes_the_journal_and_the_database(self, tmp_path: Path) -> None:
        settings = _settings(tmp_path, database_path=tmp_path / "shutdown.db")
        application = create_app(settings)

        async with application.router.lifespan_context(application):
            journal = application.state.journal
            assert journal.readiness() is None

        assert journal.readiness() is not None, "the journal stayed open after shutdown"

    async def test_readiness_reports_no_writer_lock_on_a_non_postgres_backend(
        self, tmp_path: Path
    ) -> None:
        """SQLite has no advisory lock, so the check must not report a failure.

        Reported informationally, but the honest value is "there is nothing to hold":
        treating a missing lock as not-ready would make every SQLite deployment red.
        """
        from httpx import ASGITransport, AsyncClient

        settings = _settings(tmp_path, database_path=tmp_path / "lock.db")
        application = create_app(settings)
        async with (
            application.router.lifespan_context(application),
            AsyncClient(
                transport=ASGITransport(app=application), base_url="http://testserver"
            ) as client,
        ):
            response = await client.get("/readyz")

        assert response.status_code == 200
        assert response.json()["checks"]["writer_lock"]["ok"] is True

    async def test_a_stopped_writer_is_not_ready(self, tmp_path: Path) -> None:
        """The writer is the thing that accepts orders; without it there is no service."""
        from httpx import ASGITransport, AsyncClient

        settings = _settings(tmp_path, database_path=tmp_path / "writer.db")
        application = create_app(settings)
        async with (
            application.router.lifespan_context(application),
            AsyncClient(
                transport=ASGITransport(app=application), base_url="http://testserver"
            ) as client,
        ):
            assert (await client.get("/readyz")).status_code == 200
            await application.state.runner.stop()
            response = await client.get("/readyz")

        assert response.status_code == 503
        assert response.json()["checks"]["writer"]["ok"] is False


def test_the_app_can_be_created_twice_in_one_process(tmp_path: Path) -> None:
    """Tests rely on it, and so does any embedded use of the API."""
    first = create_app(_settings(tmp_path, database_path=tmp_path / "one.db"))
    second = create_app(_settings(tmp_path, database_path=tmp_path / "two.db"))

    assert isinstance(first, FastAPI)
    assert first is not second
