"""Option contracts and chains.

A contract is (underlying, expiry, strike, right, style), and the identity that matters
downstream is its **OCC symbol** -- ``AAPL230616C00150000``. Using that as the
``InstrumentId`` means every part of the system built in Phases 0--5 works on options
without modification: the journal records a readable symbol, the ledger posts against it,
the position tracker nets it, and the tenancy predicate scopes it. Nothing needed a new
concept of "instrument" because an option *is* one.

The multiplier is where options stop being like equities. A contract on 100 shares means
every cash figure is 100x the quoted price, and the plumbing for that has been threaded
through ``Position``, the ledger, and the risk snapshot since Phase 2 -- unused until now,
which is why this phase adds no arithmetic to those modules.

Style and settlement are separate, and both matter
---------------------------------------------------
* **Style** is when it can be exercised. US equity and ETF options are *American* --
  exercisable any day -- which is why Black-Scholes alone misprices them and why the
  binomial model exists in this package.
* **Settlement** is what changes hands. Equity options settle *physically*: exercising a
  call delivers 100 actual shares, which is what makes the short-call assignment case in
  ``lifecycle`` genuinely interesting. Index options settle in *cash*.

Conflating the two is a common mistake and produces an engine that thinks exercising an
index option should deliver shares of an index.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from typing import Final

from tengine.core.events import InstrumentId
from tengine.core.fixed import Money, Price, Quantity, Rounding

__all__ = [
    "DAYS_PER_YEAR",
    "ExerciseStyle",
    "OptionChain",
    "OptionContract",
    "OptionRight",
    "SettlementStyle",
    "parse_occ_symbol",
]

DAYS_PER_YEAR: Final = 365.0
"""ACT/365 for time to expiry.

The choice is a convention, not a fact: 365, 365.25 and 252 (trading days) are all in
use, and they disagree about a one-week option by a fraction of a percent of implied
vol. Stated here so the number is a decision rather than an accident.
"""

_SECONDS_PER_DAY: Final = 86_400
_NANOS_PER_SECOND: Final = 1_000_000_000
_OCC_STRIKE_SCALE: Final = 1_000
"""OCC encodes the strike as thousandths, zero-padded to eight digits."""


class OptionRight(Enum):
    CALL = "CALL"
    PUT = "PUT"

    @property
    def occ_code(self) -> str:
        return "C" if self is OptionRight.CALL else "P"

    def opposite(self) -> OptionRight:
        return OptionRight.PUT if self is OptionRight.CALL else OptionRight.CALL


class ExerciseStyle(Enum):
    """When the holder may exercise."""

    AMERICAN = "AMERICAN"
    """Any time up to expiry. US equity and ETF options -- and the reason Black-Scholes
    alone is not sufficient for them."""

    EUROPEAN = "EUROPEAN"
    """At expiry only. Index options, and the case Black-Scholes solves exactly."""


class SettlementStyle(Enum):
    """What changes hands on exercise."""

    PHYSICAL = "PHYSICAL"
    """Shares are delivered. Equity and ETF options."""

    CASH = "CASH"
    """The intrinsic value is paid. Index options."""


@dataclass(frozen=True, slots=True)
class OptionContract:
    """One option series."""

    underlying: InstrumentId
    expiry_ns: int
    """The expiration instant, in epoch nanoseconds. No exchange calendar is modelled;
    the caller supplies the exact moment the contract dies."""

    strike: Price
    right: OptionRight
    style: ExerciseStyle = ExerciseStyle.AMERICAN
    settlement: SettlementStyle = SettlementStyle.PHYSICAL
    multiplier: int = 100

    def __post_init__(self) -> None:
        if not self.strike.is_positive:
            raise ValueError(f"strike must be positive, got {self.strike}")
        if self.multiplier < 1:
            raise ValueError(f"multiplier must be at least 1, got {self.multiplier}")
        if self.expiry_ns <= 0:
            raise ValueError("expiry must be a positive epoch timestamp")

    # ---- identity -----------------------------------------------------------

    @property
    def occ_symbol(self) -> str:
        """The OCC option symbol: root, YYMMDD, C/P, strike in thousandths.

        ``AAPL230616C00150000`` is a 16 June 2023 AAPL 150 call. Using the industry
        format rather than inventing one means a symbol pasted from a broker statement
        resolves, and a journal entry is readable by anyone who has seen an option chain.
        """
        expiry = datetime.fromtimestamp(self.expiry_ns / _NANOS_PER_SECOND, tz=UTC)
        strike_thousandths = self.strike.raw * _OCC_STRIKE_SCALE // 10**9
        return f"{self.underlying}{expiry:%y%m%d}{self.right.occ_code}{strike_thousandths:08d}"

    @property
    def instrument_id(self) -> InstrumentId:
        """The contract's identity everywhere else in the system."""
        return InstrumentId(self.occ_symbol)

    # ---- time ---------------------------------------------------------------

    def year_fraction(self, now_ns: int) -> float:
        """Time to expiry in years, floored at zero.

        Floored rather than allowed negative: an expired option is worth its intrinsic
        value, and a negative time to expiry fed into ``sqrt`` produces a domain error
        several call frames away from the cause.
        """
        remaining_ns = max(self.expiry_ns - now_ns, 0)
        return remaining_ns / (_NANOS_PER_SECOND * _SECONDS_PER_DAY * DAYS_PER_YEAR)

    def is_expired(self, now_ns: int) -> bool:
        return now_ns >= self.expiry_ns

    # ---- moneyness ----------------------------------------------------------

    def intrinsic_price(self, spot: Price) -> Price:
        """Per-share intrinsic value. Exact: this is subtraction, not modelling."""
        if self.right is OptionRight.CALL:
            difference = spot.raw - self.strike.raw
        else:
            difference = self.strike.raw - spot.raw
        return Price(max(difference, 0))

    def intrinsic_value(self, spot: Price, contracts: Quantity) -> Money:
        """Total intrinsic value of a position, including the multiplier."""
        return self.intrinsic_price(spot).notional(
            abs(contracts), Rounding.HALF_EVEN, self.multiplier
        )

    def is_in_the_money(self, spot: Price) -> bool:
        return self.intrinsic_price(spot).is_positive

    def deliverable(self) -> Quantity:
        """Shares delivered per contract on physical exercise."""
        return Quantity.from_int(self.multiplier)


def parse_occ_symbol(symbol: str) -> OptionContract:
    """Rebuild a contract from its OCC symbol.

    The inverse of ``occ_symbol``, so a symbol read back from the journal or a database
    becomes a contract again without a lookup table. Style and settlement are *not*
    encoded in the symbol -- they are properties of the series, not the identifier -- so
    they default to the American/physical case that covers US equity options.
    """
    if len(symbol) < 15:
        raise ValueError(f"{symbol!r} is too short to be an OCC option symbol")

    strike_digits = symbol[-8:]
    right_code = symbol[-9]
    date_digits = symbol[-15:-9]
    root = symbol[:-15]

    if not root:
        raise ValueError(f"{symbol!r} has no underlying root")
    if right_code not in ("C", "P"):
        raise ValueError(f"{symbol!r} has right {right_code!r}, expected C or P")
    if not (strike_digits.isdigit() and date_digits.isdigit()):
        raise ValueError(f"{symbol!r} is not a well-formed OCC symbol")

    expiry = datetime.strptime(date_digits, "%y%m%d").replace(tzinfo=UTC)
    return OptionContract(
        underlying=InstrumentId(root),
        expiry_ns=int(expiry.timestamp()) * _NANOS_PER_SECOND,
        strike=Price(int(strike_digits) * 10**9 // _OCC_STRIKE_SCALE),
        right=OptionRight.CALL if right_code == "C" else OptionRight.PUT,
    )


class OptionChain:
    """Contracts for one underlying, indexed by (expiry, strike, right)."""

    __slots__ = ("_contracts", "underlying")

    def __init__(self, underlying: InstrumentId) -> None:
        self.underlying = underlying
        self._contracts: dict[tuple[int, int, OptionRight], OptionContract] = {}

    def add(self, contract: OptionContract) -> OptionContract:
        if contract.underlying != self.underlying:
            raise ValueError(
                f"{contract.occ_symbol} is on {contract.underlying}, "
                f"but this chain is for {self.underlying}"
            )
        self._contracts[(contract.expiry_ns, contract.strike.raw, contract.right)] = contract
        return contract

    def get(self, expiry_ns: int, strike: Price, right: OptionRight) -> OptionContract | None:
        return self._contracts.get((expiry_ns, strike.raw, right))

    def expiries(self) -> tuple[int, ...]:
        return tuple(sorted({expiry for expiry, _, _ in self._contracts}))

    def strikes(self, expiry_ns: int) -> tuple[Price, ...]:
        return tuple(
            sorted(
                {Price(strike) for expiry, strike, _ in self._contracts if expiry == expiry_ns},
                key=lambda price: price.raw,
            )
        )

    def at_expiry(self, expiry_ns: int) -> tuple[OptionContract, ...]:
        """Every contract for one expiry, ordered by strike then right.

        Deterministic ordering because a chain is rendered as a table and a table whose
        rows move between refreshes reads as broken.
        """
        found = [
            contract for contract in self._contracts.values() if contract.expiry_ns == expiry_ns
        ]
        return tuple(sorted(found, key=lambda c: (c.strike.raw, c.right.value)))

    def all(self) -> tuple[OptionContract, ...]:
        return tuple(
            sorted(
                self._contracts.values(),
                key=lambda c: (c.expiry_ns, c.strike.raw, c.right.value),
            )
        )

    def __len__(self) -> int:
        return len(self._contracts)
