"""Independent long/short legs for the Hedge Mode portfolio.

This is the position-identity layer used by the staged Hedge Mode migration. The
existing netted PortfolioState remains available until event, risk, persistence and API
consumers have all migrated; do not silently route production fills through this class
without carrying an explicit target position on closing orders.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NewType

from tengine.core.events import AccountId, InstrumentId, OrderFilled, OrderId
from tengine.core.fixed import Quantity
from tengine.portfolio.positions import Position, PositionChange, apply_fill

PositionId = NewType("PositionId", str)


@dataclass(frozen=True, slots=True)
class HedgePosition:
    """One independently managed directional leg."""

    position_id: PositionId
    position: Position

    @property
    def is_open(self) -> bool:
        return not self.position.is_flat


class HedgePortfolioState:
    """Fill projection keyed by independent position identity, never by symbol alone.

    An opening order owns the identity of the position it creates: all partial fills
    from that order accumulate into the same leg. A reduce-only fill must supply the
    target position ID. It is rejected if the target is missing, belongs to another
    account/instrument, points at a flat leg, or would reverse that leg.
    """

    __slots__ = ("_multipliers", "_positions")

    def __init__(self, multipliers: dict[InstrumentId, int] | None = None) -> None:
        self._multipliers = dict(multipliers or {})
        self._positions: dict[PositionId, Position] = {}

    def multiplier(self, instrument_id: InstrumentId) -> int:
        return self._multipliers.get(instrument_id, 1)

    def position(self, position_id: PositionId) -> HedgePosition | None:
        value = self._positions.get(position_id)
        return None if value is None else HedgePosition(position_id, value)

    def positions(
        self,
        account_id: AccountId,
        instrument_id: InstrumentId | None = None,
        *,
        include_closed: bool = False,
    ) -> tuple[HedgePosition, ...]:
        found = [
            HedgePosition(position_id, value)
            for position_id, value in self._positions.items()
            if value.account_id == account_id
            and (instrument_id is None or value.instrument_id == instrument_id)
            and (include_closed or not value.is_flat)
        ]
        return tuple(sorted(found, key=lambda item: str(item.position_id)))

    def apply(
        self, fill: OrderFilled, *, target_position_id: PositionId | None = None
    ) -> PositionChange:
        """Apply one fill to one hedge leg.

        No target means this fill opens/increases the position created by its order.
        A target means this is an explicit close/reduction; it cannot flip or cross into
        a new leg. The caller must persist the target identity on the order/fill event.
        """
        position_id = target_position_id or PositionId(str(fill.order_id))
        current = self._positions.get(position_id)

        if target_position_id is None:
            if current is None:
                current = Position.flat(fill.account_id, fill.instrument_id)
            elif (
                current.account_id != fill.account_id
                or current.instrument_id != fill.instrument_id
            ):
                raise ValueError("opening order position identity conflicts with its owner")
        else:
            if current is None:
                raise ValueError(f"unknown hedge position {target_position_id}")
            if current.account_id != fill.account_id:
                raise ValueError("hedge position belongs to another account")
            if current.instrument_id != fill.instrument_id:
                raise ValueError("hedge position belongs to another instrument")
            if current.is_flat:
                raise ValueError("cannot close a flat hedge position")
            expected_side_is_buy = current.is_short
            if fill.side.is_buy != expected_side_is_buy:
                raise ValueError("close side does not reduce the targeted hedge position")
            if fill.quantity > abs(current.quantity):
                raise ValueError("close fill exceeds the targeted position quantity")

        change = apply_fill(
            current,
            side=fill.side,
            quantity=fill.quantity,
            price=fill.price,
            multiplier=self.multiplier(fill.instrument_id),
        )
        self._positions[position_id] = change.after
        return change

    def account_ids(self) -> tuple[AccountId, ...]:
        return tuple(sorted({position.account_id for position in self._positions.values()}))

    def unrealized_pnl(
        self, account_id: AccountId, marks: dict[InstrumentId, object]
    ):
        """Deliberately omitted here: callers should aggregate typed per-leg valuations
        using PortfolioState's established Marks contract during integration.
        """
        raise NotImplementedError("valuation aggregation is added with risk integration")
