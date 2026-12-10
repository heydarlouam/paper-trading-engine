"""Fixed-point arithmetic for money, prices, and quantities.

Why this exists
---------------
SQLite has no ``NUMERIC``/``DECIMAL`` type: it stores ``REAL`` (IEEE-754 float64) or
integers. Floats are unusable for money -- accumulated error over thousands of PnL
updates makes threshold logic misfire (a margin check reading 24_999.9999 instead of
25_000.00). So every monetary value in this system is an **integer** at a fixed scale,
the same representation NautilusTrader uses.

Scale
-----
One scale for the entire system: 9 decimal places. That covers crypto's 8dp
(satoshis) and any equity or option price. ``SCALE_FACTOR`` is 1_000_000_000.

Overflow
--------
Python ints are arbitrary precision, so *intermediate* products can never overflow --
a price times a quantity is computed at scale 18 and rescaled with no risk. Only
values that get boxed into a ``Fixed`` (and therefore stored in an int64 column) are
range-checked, which happens in ``__init__``.

Rounding policy
---------------
Defined exactly once, in ``adverse_rounding``: money rounds *against* the trader.
A buyer pays a little more, a seller receives a little less. This is the concrete
expression of the "bias toward pessimistic fills" rule -- naive simulators that round
favourably show fake positive slippage. Accounting averages (average cost) use
``HALF_EVEN`` instead, because there is no counterparty to be adverse to.
"""

from __future__ import annotations

import math
from decimal import Decimal
from enum import Enum
from typing import Final, Self

__all__ = [
    "INT64_MAX",
    "INT64_MIN",
    "SCALE",
    "SCALE_FACTOR",
    "Fixed",
    "Money",
    "Price",
    "Quantity",
    "Rounding",
    "adverse_rounding",
    "div_round",
]

SCALE: Final = 9
SCALE_FACTOR: Final = 10**SCALE

INT64_MIN: Final = -(2**63)
INT64_MAX: Final = 2**63 - 1


class Rounding(Enum):
    """Rounding modes for rescaling a fixed-point value."""

    DOWN = "down"
    """Toward negative infinity (floor)."""

    UP = "up"
    """Toward positive infinity (ceil)."""

    HALF_EVEN = "half_even"
    """Nearest, ties to even. Banker's rounding -- unbiased over many operations."""


def adverse_rounding(*, buying: bool) -> Rounding:
    """The system's single fill-rounding policy: round against the trader.

    Buying rounds the price up, selling rounds it down. Taking a bool rather than a
    ``Side`` keeps this module free of any dependency on the engine's domain types.
    """
    return Rounding.UP if buying else Rounding.DOWN


def div_round(numerator: int, denominator: int, rounding: Rounding) -> int:
    """Integer division with an explicit rounding mode. Exact, no floats involved."""
    if denominator == 0:
        raise ZeroDivisionError("fixed-point division by zero")
    if denominator < 0:
        numerator, denominator = -numerator, -denominator

    # Python's divmod floors, so for a positive denominator 0 <= remainder < denominator.
    quotient, remainder = divmod(numerator, denominator)
    if remainder == 0:
        return quotient

    match rounding:
        case Rounding.DOWN:
            return quotient
        case Rounding.UP:
            return quotient + 1
        case Rounding.HALF_EVEN:
            doubled = 2 * remainder
            if doubled > denominator:
                return quotient + 1
            if doubled < denominator:
                return quotient
            return quotient if quotient % 2 == 0 else quotient + 1


def _require_same_type(left: Fixed, right: Fixed) -> None:
    if type(left) is not type(right):
        raise TypeError(
            f"cannot combine {type(left).__name__} with {type(right).__name__}; "
            "fixed-point units are deliberately not interchangeable"
        )


class Fixed:
    """Immutable fixed-point value at ``SCALE`` decimal places.

    Subclasses are distinct units (``Money``, ``Price``, ``Quantity``) that deliberately
    do not mix: adding a Price to a Money is a type error, not a silent bug. Cross-unit
    operations that *are* meaningful are spelled out explicitly (``Price.notional``,
    ``Money.per_unit``).
    """

    __slots__ = ("raw",)

    raw: int
    """The underlying integer at scale 9. This is what lands in the database."""

    def __init__(self, raw: int) -> None:
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise TypeError(f"raw must be an int, got {type(raw).__name__}")
        if not INT64_MIN <= raw <= INT64_MAX:
            raise OverflowError(
                f"{type(self).__name__} raw value {raw} does not fit in int64; "
                "intermediate arithmetic is unbounded but stored values must fit"
            )
        object.__setattr__(self, "raw", raw)

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    # ---- construction -------------------------------------------------------

    @classmethod
    def zero(cls) -> Self:
        return cls(0)

    @classmethod
    def from_int(cls, whole: int) -> Self:
        """Build from a whole number of units: ``Money.from_int(100)`` is $100.00."""
        if isinstance(whole, bool) or not isinstance(whole, int):
            raise TypeError(f"expected int, got {type(whole).__name__}")
        return cls(whole * SCALE_FACTOR)

    @classmethod
    def parse(cls, value: str | Decimal | int) -> Self:
        """Parse from a decimal string, Decimal, or int -- never from a float.

        Decimal is used only here, at the I/O boundary. Anything with more precision
        than ``SCALE`` raises rather than silently truncating, because silent
        truncation of money is exactly the class of bug this module exists to prevent.
        """
        if isinstance(value, float):  # pragma: no cover - defensive, unreachable by types
            raise TypeError("refusing to build a fixed-point value from a float")
        if isinstance(value, bool):
            raise TypeError("refusing to build a fixed-point value from a bool")
        if isinstance(value, int):
            return cls.from_int(value)

        decimal_value = Decimal(value) if isinstance(value, str) else value
        if not decimal_value.is_finite():
            raise ValueError(f"cannot represent non-finite value {value!r}")

        scaled = decimal_value * SCALE_FACTOR
        rounded = scaled.to_integral_value()
        if scaled != rounded:
            raise ValueError(
                f"{value!r} has more than {SCALE} decimal places and would lose precision"
            )
        return cls(int(rounded))

    @classmethod
    def from_float(cls, value: float, rounding: Rounding = Rounding.HALF_EVEN) -> Self:
        """The single sanctioned crossing from floating point into money.

        ``parse`` refuses floats, and that refusal is right for every value that has an
        exact decimal form: a price on the wire, a quantity a user typed, a figure read
        from a database. Converting those through a float can only lose something.

        Some quantities, though, are **born approximate**. A Black-Scholes price is the
        output of ``exp``, ``log`` and ``sqrt`` over an implied volatility that is itself
        an estimate; there is no exact decimal being discarded, because there was never
        an exact value to begin with. Refusing the conversion would not preserve
        precision that exists -- it would only push the rounding somewhere less visible,
        typically an ad-hoc ``Price(int(x * 10**9))`` at a call site with no stated policy.

        So this exists, it is named, it takes an explicit rounding mode, and it is the
        only way in. ``tests/unit/test_architecture.py`` bans bare constructors over
        computed values precisely so that a float which becomes money has to come
        through here, where the decision is visible in a stack trace.

        The conversion goes via ``Decimal(repr(value))`` rather than
        ``int(value * SCALE_FACTOR)``. ``repr`` gives the shortest decimal that
        round-trips to the same float, which is the number the value is *meant* to be;
        multiplying first would compound the float's error by a billion before rounding.
        """
        if isinstance(value, bool):
            raise TypeError("refusing to build a fixed-point value from a bool")
        if isinstance(value, int):
            return cls.from_int(value)
        if not isinstance(value, float):
            raise TypeError(f"expected float, got {type(value).__name__}")
        if not math.isfinite(value):
            raise ValueError(
                f"cannot represent {value!r} as money; a non-finite price is a bug in "
                "whatever produced it, not a value to round"
            )

        numerator, denominator = (Decimal(repr(value)) * SCALE_FACTOR).as_integer_ratio()
        return cls(div_round(numerator, denominator, rounding))

    # ---- conversion ---------------------------------------------------------

    def to_float(self) -> float:
        """Approximate float, for feeding a pricing model.

        The counterpart to ``from_float`` and equally deliberate: pricing maths needs a
        float, and doing the conversion through a named method keeps the crossing
        greppable in both directions.
        """
        return self.raw / SCALE_FACTOR

    def to_decimal(self) -> Decimal:
        """Exact Decimal, for JSON/report boundaries only."""
        return Decimal(self.raw) / SCALE_FACTOR

    def __str__(self) -> str:
        """Canonical decimal text: minimal digits, no exponent, deterministic."""
        negative = self.raw < 0
        magnitude = -self.raw if negative else self.raw
        whole, fraction = divmod(magnitude, SCALE_FACTOR)
        text = str(whole)
        if fraction:
            text += "." + f"{fraction:0{SCALE}d}".rstrip("0")
        return "-" + text if negative else text

    def __repr__(self) -> str:
        return f"{type(self).__name__}('{self}')"

    # ---- comparison ---------------------------------------------------------

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return NotImplemented
        return self.raw == other.raw

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.raw))

    def __lt__(self, other: Self) -> bool:
        _require_same_type(self, other)
        return self.raw < other.raw

    def __le__(self, other: Self) -> bool:
        _require_same_type(self, other)
        return self.raw <= other.raw

    def __gt__(self, other: Self) -> bool:
        _require_same_type(self, other)
        return self.raw > other.raw

    def __ge__(self, other: Self) -> bool:
        _require_same_type(self, other)
        return self.raw >= other.raw

    def __bool__(self) -> bool:
        return self.raw != 0

    @property
    def is_zero(self) -> bool:
        return self.raw == 0

    @property
    def is_positive(self) -> bool:
        return self.raw > 0

    @property
    def is_negative(self) -> bool:
        return self.raw < 0

    # ---- arithmetic within a unit -------------------------------------------

    def __add__(self, other: Self) -> Self:
        _require_same_type(self, other)
        return type(self)(self.raw + other.raw)

    def __sub__(self, other: Self) -> Self:
        _require_same_type(self, other)
        return type(self)(self.raw - other.raw)

    def __neg__(self) -> Self:
        return type(self)(-self.raw)

    def __abs__(self) -> Self:
        return type(self)(abs(self.raw))

    def times_int(self, factor: int) -> Self:
        """Scale by a whole number. Exact -- no rounding is possible."""
        if isinstance(factor, bool) or not isinstance(factor, int):
            raise TypeError(f"expected int factor, got {type(factor).__name__}")
        return type(self)(self.raw * factor)

    def scale_bps(self, bps: int, rounding: Rounding) -> Self:
        """Take ``bps`` basis points of this value (1 bp = 0.01%).

        Used for slippage and percentage-based fees. Rounding must be explicit at
        every call site: there is no sensible default for "which way does the
        remainder go", and picking one silently is how bias creeps in.
        """
        return type(self)(div_round(self.raw * bps, 10_000, rounding))


class Money(Fixed):
    """A signed cash amount in an account's base currency."""

    __slots__ = ()

    def per_unit(self, quantity: Quantity, rounding: Rounding = Rounding.HALF_EVEN) -> Price:
        """Divide a total by a quantity to get a unit price -- i.e. average cost.

        Defaults to HALF_EVEN: an average cost is an accounting figure with no
        counterparty, so the adverse-rounding policy does not apply.
        """
        if not isinstance(quantity, Quantity):
            raise TypeError(f"expected Quantity, got {type(quantity).__name__}")
        if quantity.is_zero:
            raise ZeroDivisionError("cannot compute a unit price over zero quantity")
        return Price(div_round(self.raw * SCALE_FACTOR, quantity.raw, rounding))


class Price(Fixed):
    """A price per unit of an instrument."""

    __slots__ = ()

    def notional(
        self,
        quantity: Quantity,
        rounding: Rounding,
        multiplier: int = 1,
    ) -> Money:
        """Cash value of ``quantity`` units at this price.

        ``multiplier`` is the instrument contract_size: underlying units represented
        by one standard lot. It is applied before rescaling so no precision is lost in
        between. The product is computed at scale 18 in unbounded Python ints, then
        rescaled once.

        Rounding is mandatory -- callers pass ``adverse_rounding(buying=...)``.
        """
        if not isinstance(quantity, Quantity):
            raise TypeError(f"expected Quantity, got {type(quantity).__name__}")
        if isinstance(multiplier, bool) or not isinstance(multiplier, int):
            raise TypeError(f"expected int multiplier, got {type(multiplier).__name__}")
        return Money(div_round(self.raw * quantity.raw * multiplier, SCALE_FACTOR, rounding))


class Quantity(Fixed):
    """A signed number of units. Fractional to 9dp, so crypto and fractional shares work."""

    __slots__ = ()
