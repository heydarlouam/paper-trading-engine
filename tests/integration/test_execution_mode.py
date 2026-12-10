"""The shared demo uses external liquidity unless peer matching is explicitly enabled."""

from __future__ import annotations

from pathlib import Path

import pytest

from tengine.api.app import create_app
from tengine.api.config import Settings
from tengine.engine.matching import NoCrossing, PriceTimeMatcher


def _settings(tmp_path: Path, *, internal_matching: bool = False) -> Settings:
    return Settings(
        secret_key="test-signing-key-not-a-real-one-but-long-enough-for-hs256",
        database_path=tmp_path / "engine.db",
        journal_path=tmp_path / "journal.jsonl",
        market_store_path=tmp_path / "market.duckdb",
        web_root=tmp_path / "no-dashboard",
        feed="none",
        margin_watch=False,
        internal_matching=internal_matching,
    )


@pytest.mark.asyncio
async def test_peer_matching_is_disabled_by_default(tmp_path: Path) -> None:
    application = create_app(_settings(tmp_path))

    async with application.router.lifespan_context(application):
        assert isinstance(application.state.engine.matcher, NoCrossing)


@pytest.mark.asyncio
async def test_peer_matching_requires_explicit_opt_in(tmp_path: Path) -> None:
    application = create_app(_settings(tmp_path, internal_matching=True))

    async with application.router.lifespan_context(application):
        assert isinstance(application.state.engine.matcher, PriceTimeMatcher)
