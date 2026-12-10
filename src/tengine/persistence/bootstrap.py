"""Startup reference-data seeding and recovery helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.core.events import AccountId, InstrumentId
from tengine.persistence import models
from tengine.tenancy.scoping import mark_unscoped

__all__ = ["clear_read_model", "load_instrument_multipliers", "load_margin_accounts", "seed_instruments"]

_READ_MODEL: Sequence[type[models.Base]] = (
    models.Balance, models.Position, models.LedgerEntry, models.Fill, models.Order,
)

# contract_size is underlying asset units represented by one standard lot.
_INSTRUMENTS: dict[str, dict[str, object]] = {
    "BTCUSD": {"display_name": "Bitcoin", "kind": "crypto", "contract_size": 1, "price_precision": 2},
    "ETHUSD": {"display_name": "Ethereum", "kind": "crypto", "contract_size": 1, "price_precision": 2},
    "UKOIL": {"display_name": "UK Oil", "kind": "oil", "contract_size": 1000, "price_precision": 3},
    "US30": {"display_name": "Dow Jones 30", "kind": "index", "contract_size": 1, "price_precision": 2},
    "USOIL": {"display_name": "US Oil", "kind": "oil", "contract_size": 1000, "price_precision": 3},
    "XAGUSD": {"display_name": "Silver", "kind": "metal", "contract_size": 100, "price_precision": 3},
    "XAUUSD": {"display_name": "Gold", "kind": "metal", "contract_size": 100, "price_precision": 2},
}


async def seed_instruments(session: AsyncSession, symbols: Iterable[str]) -> int:
    """Upsert exactly seven instruments and deactivate every other symbol."""
    mark_unscoped(session)
    requested = tuple(dict.fromkeys(symbols))
    if set(requested) != set(_INSTRUMENTS):
        raise ValueError("the demo universe must contain exactly BTCUSD, ETHUSD, UKOIL, US30, USOIL, XAGUSD, XAUUSD")

    rows = (await session.execute(select(models.Instrument))).scalars().all()
    by_symbol = {row.symbol: row for row in rows}
    added = 0
    for symbol, spec in _INSTRUMENTS.items():
        contract_size = int(spec["contract_size"])
        specs = json.dumps({
            "display_name": spec["display_name"], "kind": spec["kind"],
            "min_size": "0.01", "max_size": "1.00", "step_size": "0.01",
            "price_precision": int(spec["price_precision"]),
            "contract_size": str(contract_size),
        }, sort_keys=True, separators=(",", ":"))
        row = by_symbol.get(symbol)
        if row is None:
            session.add(models.Instrument(
                id=symbol, symbol=symbol, asset_class=str(spec["kind"]),
                contract_specs=specs, multiplier=contract_size, is_active=True,
            ))
            added += 1
        else:
            row.asset_class = str(spec["kind"])
            row.contract_specs = specs
            row.multiplier = contract_size
            row.is_active = True

    for row in rows:
        if row.symbol not in _INSTRUMENTS:
            row.is_active = False

    # This demo deployment has one leverage policy for every account.
    await session.execute(update(models.Account).values(mode="MARGIN"))
    await session.flush()
    return added


async def load_instrument_multipliers(session: AsyncSession) -> dict[InstrumentId, int]:
    """Load contract multipliers before recovery and engine startup."""
    mark_unscoped(session)
    rows = await session.execute(
        select(models.Instrument.id, models.Instrument.multiplier).where(models.Instrument.is_active.is_(True))
    )
    return {InstrumentId(key): int(value) for key, value in rows}


async def clear_read_model(session: AsyncSession) -> None:
    mark_unscoped(session)
    for table in _READ_MODEL:
        await session.execute(delete(table))


async def load_margin_accounts(session: AsyncSession) -> list[AccountId]:
    mark_unscoped(session)
    rows = await session.execute(select(models.Account.id).where(models.Account.mode == "MARGIN"))
    return [AccountId(row) for row in rows.scalars()]
