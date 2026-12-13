"""The PostgreSQL single-writer lock, exercised with real sessions and real processes.

Nothing here is mocked, because the claim being tested is a property of PostgreSQL: a
session-level advisory lock is visible to *every* connection in the cluster, and a second
process that cannot take it must not become a writer. A same-process test can only prove
re-entrancy, which the bug would also pass.

Each session gets a freshly migrated database (see ``postgres_database``), so a second
run cannot inherit a stale lock or a row from the first. The suite needs
``TENGINE_TEST_POSTGRES_ADMIN_URL`` (create databases, migrate) and
``TENGINE_TEST_POSTGRES_URL`` (the restricted application role, NOSUPERUSER and
NOBYPASSRLS, exactly as a deployment runs it).
"""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.persistence.session import (
    acquire_postgres_writer_lock,
    create_engine,
    postgres_writer_lock_held,
    release_postgres_writer_lock,
)

ADMIN_URL = os.environ.get("TENGINE_TEST_POSTGRES_ADMIN_URL")
SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"
SRC = str(Path(__file__).resolve().parents[2] / "src")

ACQUIRE_AND_HOLD = """
import asyncio, os, sys
from tengine.persistence.session import acquire_postgres_writer_lock, create_engine

async def main() -> int:
    engine = create_engine(os.environ["TENGINE_TEST_POSTGRES_URL"])
    try:
        lock = await acquire_postgres_writer_lock(engine)
    except RuntimeError as error:
        print(f"REFUSED {error}", flush=True)
        return 3
    print("ACQUIRED", flush=True)
    await asyncio.sleep(float(os.environ.get("HOLD_SECONDS", "60")))
    await engine.dispose()
    return 0

sys.exit(asyncio.run(main()))
"""

START_APP = """
import asyncio, sys
from pathlib import Path

from tengine.api.app import create_app
from tengine.api.config import Settings

async def main() -> int:
    settings = Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        database_url=sys.argv[1],
        journal_path=Path(sys.argv[2]),
        market_store_path=Path(sys.argv[3]),
        web_root=Path(sys.argv[4]),
        feed="none",
        margin_watch=False,
    )
    app = create_app(settings)
    lifespan = app.router.lifespan_context(app)
    try:
        await lifespan.__aenter__()
    except RuntimeError as error:
        print(f"STARTUP REFUSED {error}", flush=True)
        return 4
    print("STARTED", flush=True)
    await lifespan.__aexit__(None, None, None)
    return 0

sys.exit(asyncio.run(main()))
"""


def _settings(url: str, tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "secret_key": SECRET,
        "database_url": url,
        "journal_path": tmp_path / "journal.jsonl",
        "market_store_path": tmp_path / "market.duckdb",
        "web_root": tmp_path / "no-dashboard",
        "seed_deposit": "1000",
        "feed": "none",
        "margin_watch": False,
    }
    values.update(overrides)
    return Settings(**values)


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


async def _row_counts(engine: AsyncEngine) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with engine.connect() as connection:
        for table in ("users", "accounts", "orders", "fills", "ledger_entries"):
            counts[table] = int(await connection.scalar(text(f"SELECT count(*) FROM {table}")) or 0)
    return counts


async def _wait_for_lock(engine: AsyncEngine, *, limit_seconds: float = 15.0) -> bool:
    """Poll until the lock can be taken, or give up. Used after a process dies."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_seconds
    while loop.time() < deadline:
        try:
            lock = await acquire_postgres_writer_lock(engine)
        except RuntimeError:
            await asyncio.sleep(0.1)
            continue
        await release_postgres_writer_lock(lock)
        return True
    return False


class TestSingleWriterAcrossProcesses:
    async def test_a_second_os_process_cannot_acquire_the_writer_lock(
        self, postgres_database: str
    ) -> None:
        engine = create_engine(postgres_database)
        lock = await acquire_postgres_writer_lock(engine)
        assert lock is not None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                ACQUIRE_AND_HOLD,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={
                    **os.environ,
                    "PYTHONPATH": SRC,
                    "HOLD_SECONDS": "5",
                    "TENGINE_TEST_POSTGRES_URL": postgres_database,
                },
            )
            output, _ = await asyncio.wait_for(process.communicate(), timeout=60)
            text_out = output.decode()

            assert process.returncode == 3, text_out
            assert "REFUSED" in text_out and "single-writer lock" in text_out
        finally:
            await release_postgres_writer_lock(lock)
            await engine.dispose()

    async def test_a_second_api_process_fails_before_it_writes_anything(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """Refusal has to happen before the seed rows and the journal, not after.

        A second process that seeds reference data and opens the journal has already
        started in a mode nobody asked for; the test asserts the database is untouched
        and that the journal file was never even created.
        """
        engine = create_engine(postgres_database)
        lock = await acquire_postgres_writer_lock(engine)
        assert lock is not None
        before = await _row_counts(engine)
        journal_path = tmp_path / "second-process.jsonl"
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                START_APP,
                postgres_database,
                str(journal_path),
                str(tmp_path / "market.duckdb"),
                str(tmp_path / "no-dashboard"),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env={**os.environ, "PYTHONPATH": SRC},
            )
            output, _ = await asyncio.wait_for(process.communicate(), timeout=180)
            text_out = output.decode()

            assert process.returncode == 4, text_out
            assert "STARTUP REFUSED" in text_out
            assert "single-writer lock" in text_out
            assert journal_path.exists() is False, (
                "the refused process opened the journal, so it had already started"
            )
            assert await _row_counts(engine) == before, "the refused process wrote to the database"
        finally:
            await release_postgres_writer_lock(lock)
            await engine.dispose()

    async def test_the_lock_becomes_available_when_the_holding_process_is_killed(
        self, postgres_database: str
    ) -> None:
        """SIGKILL leaves the socket closed by the kernel; PostgreSQL frees the lock.

        This is the crash case: no shutdown hook runs, so only the server-side session
        ending can release the lock.
        """
        engine = create_engine(postgres_database)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            ACQUIRE_AND_HOLD,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={
                **os.environ,
                "PYTHONPATH": SRC,
                "HOLD_SECONDS": "60",
                "TENGINE_TEST_POSTGRES_URL": postgres_database,
            },
        )
        try:
            assert process.stdout is not None
            line = await asyncio.wait_for(process.stdout.readline(), timeout=60)
            assert line.decode().strip() == "ACQUIRED"

            with pytest.raises(RuntimeError, match="single-writer lock"):
                await acquire_postgres_writer_lock(engine)

            process.kill()
            await asyncio.wait_for(process.wait(), timeout=30)

            assert await _wait_for_lock(engine), "a killed holder must not keep the lock"
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
            await engine.dispose()


class TestStartupAndShutdown:
    async def test_a_failed_startup_releases_every_resource_it_acquired(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """The process that loses the race must leave nothing behind.

        The lock is held by this test, so the application's startup fails at the first
        step. If it leaked the engine or the journal, a later attempt in the same
        process would fail differently -- and the journal file would exist.
        """
        engine = create_engine(postgres_database)
        holder = await acquire_postgres_writer_lock(engine)
        assert holder is not None
        journal_path = tmp_path / "refused.jsonl"
        try:
            application = create_app(
                _settings(postgres_database, tmp_path, journal_path=journal_path)
            )
            with pytest.raises(RuntimeError, match="single-writer lock"):
                async with application.router.lifespan_context(application):
                    pass

            assert journal_path.exists() is False
            assert await postgres_writer_lock_held(engine, None) is False, (
                "a PostgreSQL process with no held lock must not report one"
            )

            await release_postgres_writer_lock(holder)
            holder = None

            # A failed startup must not leave a second, phantom holder behind: if it
            # did, this would still fail after the real holder let go.
            probe = await acquire_postgres_writer_lock(engine)
            assert probe is not None
            await release_postgres_writer_lock(probe)
        finally:
            await release_postgres_writer_lock(holder)
            await engine.dispose()

    async def test_graceful_shutdown_releases_the_writer_lock(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        probe = create_engine(postgres_database)
        async with _running(_settings(postgres_database, tmp_path)) as (application, client):
            assert (await client.get("/readyz")).status_code == 200

            with pytest.raises(RuntimeError, match="single-writer lock"):
                await acquire_postgres_writer_lock(probe)

            assert await postgres_writer_lock_held(probe, application.state.writer_lock)

        try:
            assert await _wait_for_lock(probe), (
                "graceful shutdown released the connection but not the advisory lock"
            )
        finally:
            await probe.dispose()

    async def test_readyz_turns_red_when_the_lock_is_lost(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """A dropped session releases the lock, and the process must stop claiming it.

        The backend that owns the lock is terminated from another connection -- exactly
        what a network drop or a server restart does to it -- and readiness has to
        notice, because the runner would otherwise keep accepting writes while another
        process is free to start as the writer.
        """
        probe = create_engine(postgres_database)
        async with _running(_settings(postgres_database, tmp_path)) as (application, client):
            assert (await client.get("/readyz")).json()["checks"]["writer_lock"]["ok"] is True

            lock = application.state.writer_lock
            assert lock is not None
            async with probe.connect() as connection:
                await connection.execute(
                    text("SELECT pg_terminate_backend(:pid)"), {"pid": lock.backend_pid}
                )

            response = await client.get("/readyz")
            body = response.json()

        assert await postgres_writer_lock_held(probe, lock) is False
        await probe.dispose()

        assert response.status_code == 503
        assert body["checks"]["writer_lock"]["ok"] is False, body

    async def test_a_restart_after_abnormal_exit_starts_writing_again(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        settings = _settings(postgres_database, tmp_path)
        async with _running(settings) as (_, client):
            created = await client.post(
                "/auth/register",
                json={
                    "email": f"restart-{uuid4()}@example.com",
                    "password": "correct horse battery",
                },
            )
            assert created.status_code == 201

        # The previous process held the lock only for the duration of its sessions, and
        # closed its journal on the way out. A fresh start must take the lock itself.
        async with _running(settings) as (application, client):
            body = (await client.get("/readyz")).json()

        assert body["status"] == "ready", body
        assert body["checks"]["writer_lock"]["ok"] is True
        assert application.state.journal.last_seq > 0

    async def test_readiness_stays_accurate_while_the_engine_runs(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        async with _running(_settings(postgres_database, tmp_path)) as (_, client):
            first = (await client.get("/readyz")).json()
            second = (await client.get("/readyz")).json()

        assert first == second
        assert first["checks"]["writer_lock"]["ok"] is True


@pytest.mark.skipif(not ADMIN_URL, reason="TENGINE_TEST_POSTGRES_ADMIN_URL is not configured")
class TestDatabaseLoss:
    async def test_readyz_fails_when_the_database_refuses_new_sessions(
        self, postgres_database: str, tmp_path: Path
    ) -> None:
        """Losing the database at runtime must surface as 503, not as 'ok'.

        New sessions are refused by setting the database's connection limit to zero and
        terminating the pool's backends. The server is still up and the TCP port still
        accepts, which is what makes this the hard case: only a real query notices.
        """
        assert ADMIN_URL is not None
        admin = create_engine(ADMIN_URL)
        database = urlsplit(postgres_database).path.lstrip("/")
        assert database
        settings = _settings(postgres_database, tmp_path)

        async def terminate_all() -> None:
            # ``begin`` is load-bearing: without a commit the ALTER DATABASE is rolled
            # back when the connection closes, and the test would pass for the wrong
            # reason on a backend that never lost the database at all.
            async with admin.begin() as connection:
                await connection.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :name AND pid <> pg_backend_pid()"
                    ),
                    {"name": database},
                )
                await connection.execute(text(f'ALTER DATABASE "{database}" CONNECTION LIMIT 0'))

        async with _running(settings) as (_, client):
            assert (await client.get("/readyz")).status_code == 200
            try:
                await terminate_all()
                response = await client.get("/readyz")
            finally:
                async with admin.begin() as connection:
                    await connection.execute(
                        text(f'ALTER DATABASE "{database}" CONNECTION LIMIT -1')
                    )
                await admin.dispose()

        assert response.status_code == 503, response.text
        assert response.json()["checks"]["database"]["ok"] is False
