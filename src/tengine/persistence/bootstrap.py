"""Startup and repair operations on the database.

These are the two writes that belong to neither a request nor the engine: seeding
reference data, and clearing the read model so it can be rebuilt. Both cross every
account by nature.

They live here for the same reason the repositories do. The architecture guard forbids
raw session access outside ``persistence``, so putting these anywhere else would mean
weakening the rule to accommodate two functions -- and a rule with exceptions scattered
through the codebase stops being checkable. Keeping them here means every query that
can see every account is in one package, which is exactly the claim ADR-0004 makes.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.persistence import models
from tengine.tenancy.scoping import mark_unscoped

__all__ = ["clear_read_model", "seed_instruments"]

_READ_MODEL: Sequence[type[models.Base]] = (
    # Ordered so that children go before the rows they reference.
    models.Balance,
    models.Position,
    models.LedgerEntry,
    models.Fill,
    models.Order,
)


async def seed_instruments(session: AsyncSession, symbols: Iterable[str]) -> int:
    """Insert any missing instruments. Returns how many were added.

    The instrument id *is* the symbol. That keeps journal records readable -- an event
    naming ``AAPL`` rather than a UUID is worth a great deal when reading a replay --
    and it stays workable for options, whose OCC symbol is itself a unique string.
    """
    mark_unscoped(session)
    existing = set((await session.execute(select(models.Instrument.symbol))).scalars().all())

    added = 0
    for symbol in symbols:
        if symbol in existing:
            continue
        session.add(
            models.Instrument(
                id=symbol,
                symbol=symbol,
                asset_class="CRYPTO" if symbol.endswith("-USD") else "EQUITY",
                contract_specs="{}",
                multiplier=1,
                is_active=True,
            )
        )
        added += 1
    return added


async def clear_read_model(session: AsyncSession) -> None:
    """Empty the derived tables so they can be rebuilt from the journal.

    Reference tables (``users``, ``accounts``, ``instruments``) are deliberately left
    alone: those are *entered*, not derived, so the database is authoritative for them
    and replaying events would not bring them back.
    """
    mark_unscoped(session)
    for table in _READ_MODEL:
        await session.execute(delete(table))
