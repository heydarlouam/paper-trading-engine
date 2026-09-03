"""Positions and weighted-average cost.

A position is a signed quantity plus the average price paid (or received, when short)
for the units currently held. Every fill does one of four things to it, and the fourth
is the one that gets written wrong:

1. **Open** -- from flat. Average cost becomes the fill price.
2. **Increase** -- same direction. Average cost becomes the quantity-weighted mean.
3. **Reduce** -- opposite direction, no larger than the position. Realises PnL on the
   closed portion; average cost is *unchanged*, because the units still held were
   bought at the same prices as before.
4. **Flip** -- opposite direction, larger than the position. This is a close **and** an
   open in one fill: the entire old position realises, and the remainder opens fresh at
   the fill price. Treating it as a simple reduce leaves a position with a negative
   quantity and a stale average cost, and every downstream number is then wrong.

Sign convention: ``quantity`` is positive long, negative short. Cost is stored as a
non-negative total -- the direction lives in the quantity, so a short of 100 at $50 has
``quantity=-100, cost_basis=5000``, not a negative cost.

Why the stored figure is total cost, not average price
-------------------------------------------------------
``cost_basis`` is a ``Money`` total and ``average_cost`` is derived from it on demand.
The obvious alternative -- store the average price, multiply when you need the total --
is subtly wrong, and the failure is worth spelling out because it looks harmless.

Buy one unit at $0.02 and two more at $0.01. The average is $0.04/3, which has no exact
representation and rounds to 0.013333333. Multiply back by three and you get
0.039999999, but the cash that actually left the account was 0.04. The position now
disagrees with the ledger's ``SECURITIES`` balance by a nanodollar, and every
subsequent valuation inherits the error.

Storing the total removes it at the source. Additions are exact. A partial close takes
a rounded proportional slice, but the remainder is computed by *subtraction*, so the
residue cannot accumulate, and a full close releases the whole basis exactly. The two
projections then agree to the nanodollar, which is what lets the property tests assert
equality rather than a tolerance.

Rounding is ``HALF_EVEN`` throughout, deliberately unlike fills. The adverse rounding
policy exists to model a counterparty taking the better side of a half-cent; a cost
basis has no counterparty, so biasing it would be inventing a loss rather than
modelling one. Realised PnL is always computed as *proceeds minus basis released*,
never rounded independently, which is what keeps debits and credits exactly equal.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from tengine.core.events import AccountId, InstrumentId, Side
from tengine.core.fixed import Money, Price, Quantity, Rounding, div_round

__all__ = ["Position", "PositionChange", "apply_fill"]

_ACCOUNTING: Final = Rounding.HALF_EVEN

# Module-level zeros: dataclass defaults may not be constructor calls, and these are
# immutable so a single shared instance is safe.
_NO_QUANTITY: Final = Quantity(0)
_NO_PRICE: Final = Price(0)
_NO_MONEY: Final = Money(0)


@dataclass(frozen=True, slots=True, kw_only=True)
class Position:
    """Holdings in one instrument for one account."""

    account_id: AccountId
    instrument_id: InstrumentId
    quantity: Quantity = _NO_QUANTITY
    """Signed: positive long, negative short."""

    cost_basis: Money = _NO_MONEY
    """Total cost of the units held, always non-negative. Zero when flat.

    For a long this is cash paid; for a short it is cash received. The stored truth --
    see the module docstring for why this is not an average price.
    """

    realized_pnl: Money = _NO_MONEY
    """Cumulative realised PnL for this instrument, gross of fees."""

    @classmethod
    def flat(cls, account_id: AccountId, instrument_id: InstrumentId) -> Position:
        return cls(account_id=account_id, instrument_id=instrument_id)

    @property
    def is_flat(self) -> bool:
        return self.quantity.is_zero

    @property
    def is_long(self) -> bool:
        return self.quantity.is_positive

    @property
    def is_short(self) -> bool:
        return self.quantity.is_negative

    @property
    def signed_basis(self) -> Money:
        """Cost basis signed the way the balance sheet carries it.

        Positive for a long (an asset held at cost), negative for a short (a liability),
        which lets valuation work without branching on direction.
        """
        return -self.cost_basis if self.is_short else self.cost_basis

    def average_cost(self, multiplier: int = 1) -> Price:
        """Cost per unit, derived. For display and for margin maths, not for accounting."""
        if self.quantity.is_zero:
            return _NO_PRICE
        units = abs(self.quantity).times_int(multiplier)
        return self.cost_basis.per_unit(units, _ACCOUNTING)

    def market_value(self, mark: Price, multiplier: int = 1) -> Money:
        """Signed value at ``mark``: negative for a short, which is what it costs to close."""
        return mark.notional(self.quantity, _ACCOUNTING, multiplier)

    def unrealized_pnl(self, mark: Price, multiplier: int = 1) -> Money:
        """Gain if the position were closed at ``mark``, gross of fees and slippage.

        Both directions in one expression: a long gains when market value exceeds what
        was paid, a short gains when what was received exceeds what it now costs to buy
        back -- and signing the basis makes those the same subtraction.
        """
        return self.market_value(mark, multiplier) - self.signed_basis


@dataclass(frozen=True, slots=True, kw_only=True)
class PositionChange:
    """What one fill did to a position.

    The ledger needs this decomposition, not just the resulting position: posting a
    fill requires knowing how much cost basis was *released* separately from how much
    new exposure was *opened*, and a flip does both at once.
    """

    before: Position
    after: Position
    side: Side
    price: Price
    quantity: Quantity
    multiplier: int

    closed_quantity: Quantity = _NO_QUANTITY
    """How much of the existing position this fill closed. Unsigned."""

    closed_cost: Money = _NO_MONEY
    """Cost basis released by the close -- what leaves SECURITIES or SECURITIES_SOLD_SHORT."""

    closed_proceeds: Money = _NO_MONEY
    """Cash value of the closing portion at the fill price."""

    opened_quantity: Quantity = _NO_QUANTITY
    """How much new exposure this fill opened. Unsigned."""

    opened_cost: Money = _NO_MONEY
    """Cash value of the opening portion at the fill price."""

    realized_pnl: Money = _NO_MONEY
    """Gain or loss crystallised by the close. Gross of fees."""

    @property
    def is_flip(self) -> bool:
        return self.closed_quantity.is_positive and self.opened_quantity.is_positive


def apply_fill(
    position: Position,
    *,
    side: Side,
    quantity: Quantity,
    price: Price,
    multiplier: int = 1,
) -> PositionChange:
    """Apply a fill, returning the new position and the decomposition the ledger needs."""
    if not quantity.is_positive:
        raise ValueError(f"fill quantity must be positive, got {quantity}")
    if price.is_negative:
        # Zero is permitted, and only one thing produces it: an option expiring
        # worthless. That is a real settlement at a real price of exactly $0.00, and the
        # arithmetic below is already right for it -- a long releases its whole basis
        # against no proceeds and realises the full premium as a loss, a short releases
        # its liability and realises the full premium as a gain.
        #
        # Nothing on the trading path can reach here with a zero: fills are struck
        # against quotes, and a quote of zero is rejected upstream. So allowing it costs
        # no safety and saves duplicating this function for settlement.
        raise ValueError(f"fill price cannot be negative, got {price}")
    if multiplier < 1:
        raise ValueError(f"multiplier must be at least 1, got {multiplier}")

    signed = quantity if side.is_buy else -quantity
    existing = position.quantity

    # Same direction (or opening from flat): nothing closes.
    if existing.is_zero or (existing.is_positive == signed.is_positive):
        return _opening(position, side, quantity, price, multiplier, signed)

    closing = min(quantity, abs(existing))
    opening = quantity - closing
    return _reducing(position, side, quantity, price, multiplier, signed, closing, opening)


def _opening(
    position: Position,
    side: Side,
    quantity: Quantity,
    price: Price,
    multiplier: int,
    signed: Quantity,
) -> PositionChange:
    """Open from flat or add in the same direction.

    Addition is exact: the new basis is the old basis plus the cash this fill moved,
    with no division and therefore no rounding. That exactness is the whole reason the
    total is stored rather than the average.
    """
    new_quantity = position.quantity + signed
    added_cost = price.notional(quantity, _ACCOUNTING, multiplier)

    return PositionChange(
        before=position,
        after=Position(
            account_id=position.account_id,
            instrument_id=position.instrument_id,
            quantity=new_quantity,
            cost_basis=position.cost_basis + added_cost,
            realized_pnl=position.realized_pnl,
        ),
        side=side,
        price=price,
        quantity=quantity,
        multiplier=multiplier,
        opened_quantity=quantity,
        opened_cost=added_cost,
    )


def _reducing(
    position: Position,
    side: Side,
    quantity: Quantity,
    price: Price,
    multiplier: int,
    signed: Quantity,
    closing: Quantity,
    opening: Quantity,
) -> PositionChange:
    """Close against an existing position, opening the remainder if the fill overshoots."""
    held = abs(position.quantity)

    # The proportional slice of basis this close releases. This is the only division in
    # the module, and it is exact whenever the close is total (closing == held), which
    # is the common case. What remains is computed by *subtraction* below rather than by
    # a second division, so a rounded slice can never accumulate into drift.
    closed_cost = Money(div_round(position.cost_basis.raw * closing.raw, held.raw, _ACCOUNTING))
    closed_proceeds = price.notional(closing, _ACCOUNTING, multiplier)

    # Closing a long: we sell for proceeds what we bought for cost.
    # Closing a short: we buy back for proceeds what we sold for cost.
    realized = closed_proceeds - closed_cost if position.is_long else closed_cost - closed_proceeds

    new_quantity = position.quantity + signed
    opened_cost = price.notional(opening, _ACCOUNTING, multiplier)

    if new_quantity.is_zero:
        new_basis = _NO_MONEY
    elif opening.is_positive:
        new_basis = opened_cost  # flipped: the remainder is entirely new, at this price
    else:
        new_basis = position.cost_basis - closed_cost  # exact, by subtraction

    return PositionChange(
        before=position,
        after=Position(
            account_id=position.account_id,
            instrument_id=position.instrument_id,
            quantity=new_quantity,
            cost_basis=new_basis,
            realized_pnl=position.realized_pnl + realized,
        ),
        side=side,
        price=price,
        quantity=quantity,
        multiplier=multiplier,
        closed_quantity=closing,
        closed_cost=closed_cost,
        closed_proceeds=closed_proceeds,
        opened_quantity=opening,
        opened_cost=opened_cost,
        realized_pnl=realized,
    )
