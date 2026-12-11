"""Independent long/short legs for the Hedge Mode portfolio.

This is the position-identity layer used by the staged Hedge Mode migration. The
existing netted PortfolioState remains available until event, risk, persistence and API
consumers have all migrated; do not silently route production fills through this class
without carrying an explicit target position on closing orders.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.events import AccountId, InstrumentId, OrderFilled, PositionId
from tengine.portfolio.positions import Position, PositionChange, apply_fill
from tengine.portfolio.state import Marks, PortfolioState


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

    @classmethod
    def from_legacy(cls, legacy: PortfolioState) -> HedgePortfolioState:
        """Carry each legacy netted holding forward as one explicitly identified leg."""
        result = cls(dict(legacy._multipliers))
        for position in legacy.positions_for_migration():
            key = PositionId(f"legacy:{position.account_id}:{position.instrument_id}")
            result._positions[key] = position
        return result

    def position_for(self, position_id: PositionId) -> Position | None:
        return self._positions.get(position_id)

    def position(self, account_id: AccountId, instrument_id: InstrumentId) -> Position:
        """Compatibility net view; new close/risk paths must use position_for()."""
        legs = [
            value for value in self._positions.values()
            if value.account_id == account_id and value.instrument_id == instrument_id
        ]
        if not legs:
            return Position.flat(account_id, instrument_id)
        quantity = sum((leg.quantity for leg in legs), start=legs[0].quantity.zero())
        cost_basis = sum((leg.cost_basis for leg in legs), start=legs[0].cost_basis.zero())
        realized = sum((leg.realized_pnl for leg in legs), start=legs[0].realized_pnl.zero())
        return Position(
            account_id=account_id,
            instrument_id=instrument_id,
            quantity=quantity,
            cost_basis=cost_basis,
            realized_pnl=realized,
        )

    def positions_for_migration(self) -> tuple[Position, ...]:
        return tuple(self._positions.values())

    def unmarked(self, account_id: AccountId, marks: Marks) -> tuple[InstrumentId, ...]:
        return tuple(sorted({
            leg.position.instrument_id
            for leg in self.positions(account_id)
            if leg.position.instrument_id not in marks
        }))

    def market_value(self, account_id: AccountId, marks: Marks):
        from tengine.core.fixed import Money
        return sum(
            (leg.position.market_value(marks[leg.position.instrument_id], self.multiplier(leg.position.instrument_id))
             for leg in self.positions(account_id) if leg.position.instrument_id in marks),
            Money.zero(),
        )

    def unrealized_pnl(self, account_id: AccountId, marks: Marks):
        from tengine.core.fixed import Money
        return sum(
            (leg.position.unrealized_pnl(marks[leg.position.instrument_id], self.multiplier(leg.position.instrument_id))
             for leg in self.positions(account_id) if leg.position.instrument_id in marks),
            Money.zero(),
        )

    def realized_pnl(self, account_id: AccountId):
        from tengine.core.fixed import Money
        return sum((leg.position.realized_pnl for leg in self.positions(account_id, include_closed=True)), Money.zero())

    def cost_basis(self, account_id: AccountId):
        from tengine.core.fixed import Money
        return sum((leg.position.cost_basis for leg in self.positions(account_id)), Money.zero())

    def signed_basis(self, account_id: AccountId):
        from tengine.core.fixed import Money
        return sum((leg.position.signed_basis for leg in self.positions(account_id)), Money.zero())

    def multiplier(self, instrument_id: InstrumentId) -> int:
        return self._multipliers.get(instrument_id, 1)

    def hedge_position(self, position_id: PositionId) -> HedgePosition | None:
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

        An absent target (or an ID equal to the opening order ID) opens/increases the
        independent leg created by that order. A different target ID is an explicit
        close/reduction; it cannot flip or cross into a new leg.
        """
        requested_target = target_position_id or fill.position_id
        is_opening_fill = requested_target is None or str(requested_target) == str(fill.order_id)
        position_id = requested_target or PositionId(str(fill.order_id))
        current = self._positions.get(position_id)

        if is_opening_fill:
            if current is None:
                current = Position.flat(fill.account_id, fill.instrument_id)
            elif (
                current.account_id != fill.account_id or current.instrument_id != fill.instrument_id
            ):
                raise ValueError("opening order position identity conflicts with its owner")
        else:
            if current is None:
                raise ValueError(f"unknown hedge position {position_id}")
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
