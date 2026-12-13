"""A startup that fails half way must not leave anything running.

Each test fails the startup at a chosen point -- after the runner, after the expiry
watch, after the margin watch, after the market pump -- and then checks two things: no
background task survives, and the journal is closed. A second application is then started
on the same settings, which is the real proof that the database engine and the writer
lock were released: a leaked one would refuse the restart.

The failure is injected through the classes the application itself constructs, so the
cleanup path under test is the production one, not a copy of it. The injection is undone
before the restart, otherwise the test would be measuring its own patch.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import ClassVar

import httpx
import pytest
from httpx import ASGITransport

import tengine.api.app as app_module
from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.core.journal import EventJournal
from tengine.runtime.feed import MarketDataPump
from tengine.runtime.margin_watch import MarginWatch
from tengine.runtime.order_expiry import OrderExpiryWatch
from tengine.runtime.runner import EngineRunner

SECRET = "test-signing-key-not-a-real-one-but-long-enough-for-hs256"
BACKGROUND_TASKS = {"engine-boundary", "order-expiry-watch", "margin-watch", "market-data-pump"}


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "secret_key": SECRET,
        "database_path": tmp_path / "cleanup.db",
        "journal_path": tmp_path / "cleanup.jsonl",
        "market_store_path": tmp_path / "cleanup.duckdb",
        "web_root": tmp_path / "no-dashboard",
        "seed_deposit": "0",
        "feed": "none",
        "margin_watch": False,
    }
    values.update(overrides)
    return Settings(**values)


class RecordingJournal(EventJournal):
    """Records every journal the application opens, so its state can be checked later."""

    opened: ClassVar[list[RecordingJournal]] = []

    def __init__(self, path: Path, *, sync_on_append: bool = False) -> None:
        super().__init__(path, sync_on_append=sync_on_append)
        RecordingJournal.opened.append(self)


def _record(monkeypatch: pytest.MonkeyPatch, cls: type, collected: list[object]) -> None:
    """Record each successful ``start`` by appending the instance."""
    real_start = cls.start  # type: ignore[attr-defined]

    async def start(self: object) -> None:
        await real_start(self)  # type: ignore[operator]
        collected.append(self)

    monkeypatch.setattr(cls, "start", start)


def _fail_on(monkeypatch: pytest.MonkeyPatch, cls: type, *, after_start: bool = False) -> None:
    """Make this component's ``start`` raise, optionally after it has started."""
    real_start = cls.start  # type: ignore[attr-defined]

    async def start(self: object) -> None:
        if after_start:
            await real_start(self)  # type: ignore[operator]
            raise RuntimeError("injected failure after start")
        raise RuntimeError("injected failure before start")

    monkeypatch.setattr(cls, "start", start)


def _record_journals(monkeypatch: pytest.MonkeyPatch) -> list[RecordingJournal]:
    RecordingJournal.opened = []
    monkeypatch.setattr(app_module, "EventJournal", RecordingJournal)
    return RecordingJournal.opened


def _journal_of(opened: list[RecordingJournal], path: Path) -> RecordingJournal:
    journals = [journal for journal in opened if journal.path == path]
    assert journals, "the application did not open the journal this test expected"
    return journals[-1]


def _assert_no_background_tasks(running_task: str | None = None) -> None:
    """No task from the application's own set is still alive."""
    expected = BACKGROUND_TASKS - ({running_task} if running_task else set())
    names = {task.get_name() for task in asyncio.all_tasks()}
    assert not (names & expected), f"these tasks survived cleanup: {names & expected}"


@asynccontextmanager
async def _running(settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    application = create_app(settings)
    async with (
        application.router.lifespan_context(application),
        httpx.AsyncClient(
            transport=ASGITransport(app=application), base_url="http://testserver"
        ) as client,
    ):
        yield client


async def _assert_restart_is_ready(settings: Settings) -> None:
    """The restart is the proof: a leaked engine or writer lock would refuse it."""
    async with _running(settings) as client:
        response = await client.get("/readyz")
        assert response.status_code == 200, response.text
        assert response.json()["checks"]["writer_lock"]["ok"] is True


async def _start_and_expect_failure(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, injected: type
) -> None:
    with monkeypatch.context() as failure:
        _fail_on(failure, injected)
        application = create_app(settings)
        with pytest.raises(RuntimeError, match="injected failure"):
            async with application.router.lifespan_context(application):
                pass


class TestFailureAfterRunner:
    async def test_the_runner_is_stopped_when_the_expiry_watch_fails_to_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(tmp_path)
        journals = _record_journals(monkeypatch)
        runners: list[EngineRunner] = []
        _record(monkeypatch, EngineRunner, runners)

        await _start_and_expect_failure(settings, monkeypatch, OrderExpiryWatch)

        assert runners, "the runner never started, so this test proves nothing"
        assert runners[0].running is False, "the writer task survived a failed startup"
        _assert_no_background_tasks()
        assert _journal_of(journals, settings.journal_path).readiness() is not None
        await _assert_restart_is_ready(settings)


class TestFailureAfterExpiryWatch:
    async def test_the_expiry_watch_is_stopped_when_the_margin_watch_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(tmp_path, margin_watch=True)
        journals = _record_journals(monkeypatch)
        expiries: list[OrderExpiryWatch] = []
        _record(monkeypatch, OrderExpiryWatch, expiries)

        await _start_and_expect_failure(settings, monkeypatch, MarginWatch)

        assert expiries and expiries[0]._task is None, "the expiry watch survived"
        _assert_no_background_tasks()
        assert _journal_of(journals, settings.journal_path).readiness() is not None
        await _assert_restart_is_ready(settings)


class TestFailureAfterMarginWatch:
    async def test_the_margin_watch_is_stopped_when_the_pump_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings = _settings(tmp_path, margin_watch=True, feed="synthetic")
        journals = _record_journals(monkeypatch)
        watches: list[MarginWatch] = []
        _record(monkeypatch, MarginWatch, watches)

        await _start_and_expect_failure(settings, monkeypatch, MarketDataPump)

        assert watches and watches[0]._task is None, "the margin heartbeat survived"
        _assert_no_background_tasks()
        assert _journal_of(journals, settings.journal_path).readiness() is not None
        await _assert_restart_is_ready(settings)


class TestFailureAfterPump:
    async def test_a_pump_that_starts_and_then_fails_is_stopped(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The start itself raises after creating its task; cleanup must still run."""
        settings = _settings(tmp_path, margin_watch=True, feed="synthetic")
        journals = _record_journals(monkeypatch)
        pumps: list[MarketDataPump] = []

        with monkeypatch.context() as failure:
            _record(failure, MarketDataPump, pumps)
            _fail_on(failure, MarketDataPump, after_start=True)
            application = create_app(settings)
            with pytest.raises(RuntimeError, match="injected failure"):
                async with application.router.lifespan_context(application):
                    pass

        assert pumps and pumps[0]._task is None, "the market data pump survived"
        _assert_no_background_tasks()
        assert _journal_of(journals, settings.journal_path).readiness() is not None
        await _assert_restart_is_ready(settings)


class TestShutdownResilience:
    async def test_one_failing_cleanup_step_does_not_skip_the_rest(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Shutdown is a loop, not a chain: a stop that raises must not strand the lock.

        The margin watch's ``stop`` is made to raise after a normal startup. Shutdown
        must still stop the runner, close the journal and release the database, and must
        not propagate -- otherwise a process with one broken task would hold the writer
        lock until it was killed.
        """
        settings = _settings(tmp_path, margin_watch=True)
        journals = _record_journals(monkeypatch)

        async def broken_stop(self: object) -> None:
            raise RuntimeError("injected shutdown failure")

        with monkeypatch.context() as failure:
            failure.setattr(MarginWatch, "stop", broken_stop)
            async with _running(settings) as client:
                assert (await client.get("/readyz")).status_code == 200

        assert _journal_of(journals, settings.journal_path).readiness() is not None
        _assert_no_background_tasks(running_task="margin-watch")
        await _assert_restart_is_ready(settings)
