"""Positions across every account and instrument.

A projection over fills, in the same style as the ledger: synchronous, in memory, and
rebuildable by replaying the journal. The ``positions`` table in Phase 3 is a cache of
what this computes, never the source of truth.

Marks
-----
Unrealised PnL needs a current price, and a price is not something the portfolio can
know on its own -- it belongs to market data. So every valuation method takes a
``marks`` mapping from the caller. That keeps this module free of any dependency on the
feed, and it makes the awkward case explicit rather than silent: an instrument with no
mark is *excluded* from the valuation and reported by ``unmarked``, instead of being
quietly valued at zero, which would show a total loss on any position whose feed
dropped.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from tengine.core.events import AccountId, InstrumentId, OrderFilled
from tengine.core.fixed import Money, Price
from tengine.portfolio.positions import Position, PositionChange, apply_fill

__all__ = ["Marks", "PortfolioState", "QuoteMark", "mark_for_position"]

_ZERO: Money = Money(0)

type _Key = tuple[AccountId, InstrumentId]


@dataclass(frozen=True, slots=True)
class QuoteMark:
    """Two-sided executable valuation for a CFD instrument."""

    bid: Price
    ask: Price

    def __post_init__(self) -> None:
        if not self.bid.is_positive or not self.ask.is_positive or self.ask < self.bid:
            raise ValueError("quote mark must contain a valid positive bid/ask market")


type Marks = Mapping[InstrumentId, Price | QuoteMark]


def mark_for_position(marks: Marks, instrument_id: InstrumentId, *, is_long: bool) -> Price | None:
    """Return the executable close price; legacy scalar marks remain supported."""
    mark = marks.get(instrument_id)
    if isinstance(mark, QuoteMark):
        return mark.bid if is_long else mark.ask
    return mark


class PortfolioState:
    """Every account's positions, updated fill by fill."""

    __slots__ = ("_multipliers", "_positions")

    def __init__(self, multipliers: Mapping[InstrumentId, int] | None = None) -> None:
        """Map each instrument to underlying units represented by one standard lot.

        Live runtime and recovery inject the active database-backed mapping. The
        one-unit fallback is retained only for isolated unit-contract domain fixtures;
        every configured production instrument is seeded with its own contract_size.
        """
        self._positions: dict[_Key, Position] = {}
        self._multipliers: dict[InstrumentId, int] = dict(multipliers or {})

    def multiplier(self, instrument_id: InstrumentId) -> int:
        return self._multipliers.get(instrument_id, 1)

    # ---- updating -----------------------------------------------------------

    def apply(self, fill: OrderFilled) -> PositionChange:
        """Apply a fill and return the decomposition the ledger needs to post it."""
        key = (fill.account_id, fill.instrument_id)
        current = self._positions.get(key) or Position.flat(fill.account_id, fill.instrument_id)

        change = apply_fill(
            current,
            side=fill.side,
            quantity=fill.quantity,
            price=fill.price,
            multiplier=self.multiplier(fill.instrument_id),
        )
        self._positions[key] = change.after
        return change

    # ---- reading ------------------------------------------------------------

    def position(self, account_id: AccountId, instrument_id: InstrumentId) -> Position:
        """The position, or a flat one. Never None: 'no position' is a position of zero."""
        key = (account_id, instrument_id)
        return self._positions.get(key) or Position.flat(account_id, instrument_id)

    def positions(
        self, account_id: AccountId, *, include_flat: bool = False
    ) -> tuple[Position, ...]:
        """An account's positions, ordered by instrument for determinism.

        Flat positions are excluded by default: a closed position is not a holding, and
        listing it in a portfolio view is noise. They are retained internally because
        their ``realized_pnl`` is still part of the account's history.
        """
        found = [
            position
            for (owner, _), position in self._positions.items()
            if owner == account_id and (include_flat or not position.is_flat)
        ]
        return tuple(sorted(found, key=lambda p: p.instrument_id))

    def positions_for_migration(self) -> tuple[Position, ...]:
        """All legacy rows, including flat rows, for the one-time Hedge Mode cutover."""
        return tuple(self._positions.values())

    def account_ids(self) -> tuple[AccountId, ...]:
        return tuple(sorted({owner for owner, _ in self._positions}))

    # ---- valuation ----------------------------------------------------------

    def unmarked(self, account_id: AccountId, marks: Marks) -> tuple[InstrumentId, ...]:
        """Open positions with no price available.

        Surfaced rather than swallowed: a valuation missing a leg is worth flagging to
        the user, and Phase 5's staleness indicator reports exactly this.
        """
        return tuple(
            position.instrument_id
            for position in self.positions(account_id)
            if position.instrument_id not in marks
        )

    def market_value(self, account_id: AccountId, marks: Marks) -> Money:
        """Signed value of all marked positions: negative for a net short book."""
        return sum(
            (
                position.market_value(mark, self.multiplier(position.instrument_id))
                for position in self.positions(account_id)
                if (
                    mark := mark_for_position(
                        marks, position.instrument_id, is_long=position.is_long
                    )
                )
                is not None
            ),
            _ZERO,
        )

    def unrealized_pnl(self, account_id: AccountId, marks: Marks) -> Money:
        return sum(
            (
                position.unrealized_pnl(mark, self.multiplier(position.instrument_id))
                for position in self.positions(account_id)
                if (
                    mark := mark_for_position(
                        marks, position.instrument_id, is_long=position.is_long
                    )
                )
                is not None
            ),
            _ZERO,
        )

    def realized_pnl(self, account_id: AccountId) -> Money:
        """Cumulative realised PnL, including instruments now flat."""
        return sum(
            (position.realized_pnl for position in self.positions(account_id, include_flat=True)),
            _ZERO,
        )

    def cost_basis(self, account_id: AccountId) -> Money:
        """Total cost of open positions, both directions, always non-negative."""
        return sum((position.cost_basis for position in self.positions(account_id)), _ZERO)

    def signed_basis(self, account_id: AccountId) -> Money:
        """Cost basis with shorts carried negative, matching the balance sheet.

        Equals ``SECURITIES - SECURITIES_SOLD_SHORT`` in the ledger, exactly. A property
        test asserts that, which is the cross-check that the two projections have not
        drifted.
        """
        return sum((position.signed_basis for position in self.positions(account_id)), _ZERO)

    def apply_all(self, fills: Iterable[OrderFilled]) -> list[PositionChange]:
        return [self.apply(fill) for fill in fills]
