"""Startup reference-data seeding and recovery helpers."""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from typing import TypedDict

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from tengine.core.events import AccountId, InstrumentId
from tengine.persistence import models
from tengine.tenancy.scoping import mark_unscoped

__all__ = [
    "clear_read_model",
    "load_instrument_multipliers",
    "load_margin_accounts",
    "seed_instruments",
]

_READ_MODEL: Sequence[type[models.Base]] = (
    models.Balance,
    models.Position,
    models.HedgePositionRecord,
    models.LedgerEntry,
    models.Fill,
    models.Order,
)


class _InstrumentSpec(TypedDict):
    display_name: str
    kind: str
    contract_size: int
    price_precision: int


# contract_size is underlying asset units represented by one standard lot.
_INSTRUMENTS: dict[str, _InstrumentSpec] = {
    "BTCUSD": {
        "display_name": "Bitcoin",
        "kind": "crypto",
        "contract_size": 1,
        "price_precision": 2,
    },
    "ETHUSD": {
        "display_name": "Ethereum",
        "kind": "crypto",
        "contract_size": 1,
        "price_precision": 2,
    },
    "UKOIL": {
        "display_name": "UK Oil",
        "kind": "oil",
        "contract_size": 1000,
        "price_precision": 3,
    },
    "US30": {
        "display_name": "Dow Jones 30",
        "kind": "index",
        "contract_size": 1,
        "price_precision": 2,
    },
    "USOIL": {
        "display_name": "US Oil",
        "kind": "oil",
        "contract_size": 1000,
        "price_precision": 3,
    },
    "XAGUSD": {
        "display_name": "Silver",
        "kind": "metal",
        "contract_size": 100,
        "price_precision": 3,
    },
    "XAUUSD": {
        "display_name": "Gold",
        "kind": "metal",
        "contract_size": 100,
        "price_precision": 2,
    },
}


async def seed_instruments(session: AsyncSession, symbols: Iterable[str]) -> int:
    """Upsert exactly seven instruments and deactivate every other symbol."""
    mark_unscoped(session)
    requested = tuple(dict.fromkeys(symbols))
    if set(requested) != set(_INSTRUMENTS):
        raise ValueError(
            "the demo universe must contain exactly BTCUSD, ETHUSD, UKOIL, US30, USOIL, XAGUSD, XAUUSD"
        )

    rows = (await session.execute(select(models.Instrument))).scalars().all()
    by_symbol = {row.symbol: row for row in rows}
    added = 0
    for symbol, spec in _INSTRUMENTS.items():
        contract_size = spec["contract_size"]
        specs = json.dumps(
            {
                "display_name": spec["display_name"],
                "kind": spec["kind"],
                "min_size": "0.01",
                "max_size": "1.00",
                "step_size": "0.01",
                "price_precision": spec["price_precision"],
                "contract_size": str(contract_size),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        row = by_symbol.get(symbol)
        if row is None:
            session.add(
                models.Instrument(
                    id=symbol,
                    symbol=symbol,
                    asset_class=spec["kind"],
                    contract_specs=specs,
                    multiplier=contract_size,
                    is_active=True,
                )
            )
            added += 1
        else:
            row.asset_class = spec["kind"]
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
    """Load and cross-check contract_size before recovery and engine startup.

    The legacy database column is named multiplier; contract_specs exposes the same
    value as contract_size. Both are written together by seed_instruments. Refuse to
    start if they ever drift, rather than letting risk, API validation, and accounting
    use different contract definitions.
    """
    mark_unscoped(session)
    rows = await session.execute(
        select(
            models.Instrument.id,
            models.Instrument.multiplier,
            models.Instrument.contract_specs,
        ).where(models.Instrument.is_active.is_(True))
    )
    contract_sizes: dict[InstrumentId, int] = {}
    for key, multiplier, raw_specs in rows:
        try:
            specs = json.loads(raw_specs)
            raw_contract_size = specs["contract_size"]
            if isinstance(raw_contract_size, bool) or not isinstance(raw_contract_size, str | int):
                raise TypeError("contract_size must be decimal text or an integer")
            contract_size = int(raw_contract_size)
        except (TypeError, ValueError, KeyError) as error:
            raise ValueError(
                f"instrument {key} has invalid contract_size reference data"
            ) from error
        if isinstance(multiplier, bool) or not isinstance(multiplier, int):
            raise ValueError(f"instrument {key} has invalid stored multiplier {multiplier!r}")
        if contract_size < 1 or contract_size != multiplier:
            raise ValueError(
                f"instrument {key} contract_size {contract_size} does not match "
                f"stored multiplier {multiplier}"
            )
        contract_sizes[InstrumentId(key)] = contract_size
    return contract_sizes


async def clear_read_model(session: AsyncSession) -> None:
    mark_unscoped(session)
    for table in _READ_MODEL:
        await session.execute(delete(table))


async def load_margin_accounts(session: AsyncSession) -> list[AccountId]:
    mark_unscoped(session)
    rows = await session.execute(select(models.Account.id).where(models.Account.mode == "MARGIN"))
    return [AccountId(row) for row in rows.scalars()]
