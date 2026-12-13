"""The CFD application never enables customer-to-customer order matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.engine.matching import NoCrossing


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        database_path=tmp_path / "engine.db",
        journal_path=tmp_path / "journal.jsonl",
        market_store_path=tmp_path / "market.duckdb",
        web_root=tmp_path / "no-dashboard",
        feed="none",
        margin_watch=False,
    )


@pytest.mark.asyncio
async def test_legacy_environment_flag_cannot_enable_peer_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TENGINE_INTERNAL_MATCHING", "1")
    application = create_app(_settings(tmp_path))

    async with application.router.lifespan_context(application):
        assert isinstance(application.state.engine.matcher, NoCrossing)
