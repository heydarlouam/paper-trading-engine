"""SQLAlchemy column type mapping fixed-point values to SQLite integers.

This is the piece that makes the "SQLite has no NUMERIC" problem disappear at the
application boundary rather than leaking into every query. A ``Money`` goes in, a
plain ``INTEGER`` (the scale-9 raw value) lands on disk, and a ``Money`` comes back.

Storing money as an integer is not a workaround forced by SQLite -- it is what
NautilusTrader does deliberately, and it is exact by construction in a way that a
database ``DECIMAL`` still has to be configured carefully to be. On Postgres this type
would swap its ``impl`` to ``NUMERIC(38, 9)`` and nothing above it would change.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, Dialect
from sqlalchemy.types import TypeDecorator

from tengine.core.fixed import INT64_MAX, INT64_MIN, Fixed, Money, Price, Quantity

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["FixedColumn", "MoneyColumn", "PriceColumn", "QuantityColumn"]


class FixedColumn[F: Fixed](TypeDecorator[F]):
    """Persist a ``Fixed`` subclass as an int64 column."""

    impl = BigInteger
    cache_ok = True

    def __init__(self, fixed_type: type[F]) -> None:
        super().__init__()
        self.fixed_type = fixed_type

    def process_bind_param(self, value: F | None, dialect: Dialect) -> int | None:
        if value is None:
            return None
        if not isinstance(value, self.fixed_type):
            raise TypeError(
                f"expected {self.fixed_type.__name__}, got {type(value).__name__}; "
                "units are not interchangeable at the storage boundary either"
            )
        # Boxing already range-checks, but a column write is the last chance to catch
        # a value that would be silently mangled by the driver.
        if not INT64_MIN <= value.raw <= INT64_MAX:  # pragma: no cover - unreachable
            raise OverflowError(f"{value!r} does not fit in an int64 column")
        return value.raw

    def process_result_value(self, value: int | None, dialect: Dialect) -> F | None:
        if value is None:
            return None
        return self.fixed_type(value)

    @property
    def python_type(self) -> type[F]:
        return self.fixed_type


def _factory[F: Fixed](fixed_type: type[F]) -> Callable[[], FixedColumn[F]]:
    def make() -> FixedColumn[F]:
        return FixedColumn(fixed_type)

    return make


MoneyColumn = _factory(Money)
PriceColumn = _factory(Price)
QuantityColumn = _factory(Quantity)
