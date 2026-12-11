"""A point-in-time view of an account, and how to build one.

Every risk calculation takes an ``AccountSnapshot`` and returns a number. Nothing in
``risk`` reads the ledger, the portfolio, or a clock; the snapshot is assembled once at
the boundary and passed in.

That indirection earns its place twice over. It makes every risk function a pure
function of a small value -- so a margin-call scenario is written by constructing four
snapshots, not by driving an engine through forty events -- and it stops risk logic from
growing a dependency on the shape of the books, which is the thing most likely to change
underneath it.

Long and short are tracked separately rather than netted. A book that is long \\$50k and
short \\$50k has zero net exposure and a very real margin requirement; netting them would
report an account one adverse move from liquidation as perfectly flat.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from tengine.core.events import AccountId, InstrumentId, PositionId
from tengine.core.fixed import Money, Price
from tengine.ledger.bookkeeper import Bookkeeper
from tengine.portfolio.state import Marks

__all__ = ["AccountSnapshot", "PositionExposure", "snapshot_of"]


@dataclass(frozen=True, slots=True)
class PositionExposure:
    """One position, valued. Signed quantity, unsigned market value."""

    instrument_id: InstrumentId
    quantity: Money
    """Signed size, carried as Money purely so the arithmetic below stays in one type."""

    market_value: Money
    """Absolute value at the current mark, always non-negative."""

    is_long: bool
    marked: bool
    """Whether a live price was available. An unmarked position falls back to cost."""
    position_id: PositionId = field(default_factory=lambda: PositionId("legacy"))
    position_id: PositionId = PositionId("legacy")


@dataclass(frozen=True, slots=True)
class AccountSnapshot:
    """Everything the risk calculations need, and nothing else."""

    account_id: AccountId
    cash: Money
    long_market_value: Money
    short_market_value: Money
    """Magnitude of short exposure -- what it would cost to buy the position back."""

    is_margin_account: bool = False
    day_trades_used: int = 0
    """Day trades in the rolling five-day window, for the PDT rule."""

    pending_margin: Money = field(default_factory=Money.zero)
    """Initial margin reserved by working orders on a margin account."""

    pending_cash: Money = field(default_factory=Money.zero)
    """Full notional reserved by working orders on a cash account."""

    unmarked: tuple[InstrumentId, ...] = ()
    """Instruments valued at cost because no quote was available. Surfaced, not hidden."""

    positions: tuple[PositionExposure, ...] = field(default_factory=tuple)

    # ---- derived ------------------------------------------------------------

    @property
    def equity(self) -> Money:
        """What the account is worth: cash plus longs, less what it owes on shorts."""
        return self.cash + self.long_market_value - self.short_market_value

    @property
    def gross_exposure(self) -> Money:
        """Total market exposure, both directions. The denominator of the margin ratio."""
        return self.long_market_value + self.short_market_value

    @property
    def net_exposure(self) -> Money:
        return self.long_market_value - self.short_market_value

    @property
    def is_flat(self) -> bool:
        return self.gross_exposure.is_zero

    @property
    def has_stale_marks(self) -> bool:
        return bool(self.unmarked)


def snapshot_of(
    books: Bookkeeper,
    account_id: AccountId,
    marks: Marks,
    *,
    is_margin_account: bool = False,
    day_trades_used: int = 0,
    pending_margin: Money | None = None,
    pending_cash: Money | None = None,
) -> AccountSnapshot:
    """Value an account at the given marks.

    A position with no mark is valued at **cost**, not at zero, and its instrument is
    listed in ``unmarked``. Zero would report a total loss the instant a feed dropped,
    and would trigger a margin call on an account that is perfectly solvent -- the worst
    possible response to missing data. Cost is stale but never wildly wrong, and the
    caller is told which positions it applies to.
    """
    longs = Money.zero()
    shorts = Money.zero()
    stale: list[InstrumentId] = []
    exposures: list[PositionExposure] = []

    for hedge_position in books.hedge_positions(account_id):
        position = hedge_position.position
        multiplier = books.multiplier(position.instrument_id)
        mark: Price | None = marks.get(position.instrument_id)

        if mark is None:
            stale.append(position.instrument_id)
            value = position.cost_basis
        else:
            value = abs(position.market_value(mark, multiplier))

        if position.is_long:
            longs = longs + value
        else:
            shorts = shorts + value

        exposures.append(
            PositionExposure(
                position_id=hedge_position.position_id,
                instrument_id=position.instrument_id,
                quantity=Money(position.quantity.raw),
                market_value=value,
                is_long=position.is_long,
                marked=mark is not None,
            )
        )

    return AccountSnapshot(
        account_id=account_id,
        cash=books.cash(account_id),
        long_market_value=longs,
        short_market_value=shorts,
        is_margin_account=is_margin_account,
        day_trades_used=day_trades_used,
        pending_margin=Money.zero() if pending_margin is None else pending_margin,
        pending_cash=Money.zero() if pending_cash is None else pending_cash,
        unmarked=tuple(stale),
        positions=tuple(exposures),
    )
