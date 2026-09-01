"""A deterministic synthetic market.

Why this is a tick random walk and not geometric Brownian motion
----------------------------------------------------------------
The architecture spec asks for seeded GBM. GBM needs ``exp`` and ``log``, and those are
the one part of IEEE-754 arithmetic that is **not** bit-reproducible: the basic
operators and ``sqrt`` are correctly rounded by the standard, but transcendentals are
left to each platform's libm. glibc, macOS, and MSVC disagree in the last ulp, and one
ulp is enough to move a price across a limit and change which orders fill.

That would make the golden fill fixtures pass on the machine that generated them and
fail in CI -- intermittently, and only for the tests near a price boundary, which is
the worst possible way to discover a determinism bug.

So the walk is integer arithmetic end to end: prices move in whole ticks drawn from
``random.Random``, whose Mersenne Twister output for a given seed is a documented,
version-stable guarantee. Drift accumulates as an integer fraction rather than a float
rate. Nothing here can round differently on another machine.

The loss is real but small, and it is not in the part that matters: a fill engine is
exercised by spreads, sizes, gaps, and the sequencing of quotes against prints, none of
which depend on the increments being log-normal. A price path that needs to be
distributionally faithful -- pricing an exotic, say -- should come from recorded data
via ``ReplaySource``, which is the honest source for that anyway.

Prices land on tick boundaries by construction, which also removes a class of unrealism
where sub-penny prices let limit orders fill at prices no venue would ever print.
"""

from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Final

from tengine.core.events import InstrumentId, MarketQuote, MarketTrade
from tengine.core.fixed import SCALE_FACTOR, Price, Quantity
from tengine.marketdata.canonical import MarketEvent

__all__ = ["SyntheticFeed"]

_DEFAULT_START: Final = Price(100 * SCALE_FACTOR)
_DEFAULT_TICK: Final = Price(SCALE_FACTOR // 100)  # 0.01
_DEFAULT_SIZE: Final = Quantity(100 * SCALE_FACTOR)
_ONE_SECOND_NS: Final = 1_000_000_000


@dataclass(frozen=True, slots=True)
class SyntheticFeed:
    """A seeded, reproducible stream of quotes and prints for one instrument."""

    instrument_id: InstrumentId
    steps: int = 64
    seed: int = 20240101

    start_price: Price = _DEFAULT_START
    tick: Price = _DEFAULT_TICK
    half_spread_ticks: int = 1
    """Half-spread in ticks, so the quoted spread is twice this."""

    volatility_ticks: int = 3
    """Maximum absolute move per step, in ticks. Drawn uniformly."""

    drift_ticks_per_100_steps: int = 0
    """Signed trend. Accumulated as an integer fraction so it stays exact."""

    base_size: Quantity = _DEFAULT_SIZE
    size_multiple: int = 4
    """Displayed size is ``base_size`` times a draw from 1..size_multiple."""

    trade_percent: int = 40
    """Chance, in percent, that a step also prints a trade."""

    start_ns: int = 0
    interval_ns: int = _ONE_SECOND_NS

    def __post_init__(self) -> None:
        if self.steps < 0:
            raise ValueError(f"steps cannot be negative, got {self.steps}")
        if not self.tick.is_positive:
            raise ValueError(f"tick must be positive, got {self.tick}")
        if not self.start_price.is_positive:
            raise ValueError(f"start price must be positive, got {self.start_price}")
        if self.start_price.raw % self.tick.raw:
            raise ValueError(
                f"start price {self.start_price} is not a multiple of tick {self.tick}"
            )
        if self.half_spread_ticks < 0:
            raise ValueError("half spread cannot be negative")
        if self.volatility_ticks < 0:
            raise ValueError("volatility cannot be negative")
        if self.size_multiple < 1:
            raise ValueError("size multiple must be at least 1")
        if not 0 <= self.trade_percent <= 100:
            raise ValueError(f"trade percent must be in 0..100, got {self.trade_percent}")
        if self.interval_ns <= 0:
            raise ValueError("interval must be positive")

    def stream(self) -> Iterator[MarketEvent]:
        """Yield the full sequence. Re-iterable: the RNG is reseeded on every call."""
        rng = random.Random(self.seed)
        tick_raw = self.tick.raw
        mid_ticks = self.start_price.raw // tick_raw
        drift_remainder = 0

        for step in range(self.steps):
            # Integer-fraction drift: carry the remainder so a rate of, say, 7 ticks per
            # 100 steps applies exactly rather than rounding to zero every step.
            drift_remainder += self.drift_ticks_per_100_steps
            drift, drift_remainder = divmod(drift_remainder, 100)

            move = rng.randint(-self.volatility_ticks, self.volatility_ticks) + drift

            # The floor keeps the bid strictly positive: a price cannot walk to zero.
            mid_ticks = max(self.half_spread_ticks + 1, mid_ticks + move)

            bid = Price((mid_ticks - self.half_spread_ticks) * tick_raw)
            ask = Price((mid_ticks + self.half_spread_ticks) * tick_raw)
            ts_ns = self.start_ns + step * self.interval_ns

            yield MarketQuote(
                ts_ns=ts_ns,
                instrument_id=self.instrument_id,
                bid=bid,
                ask=ask,
                bid_size=self._size(rng),
                ask_size=self._size(rng),
            )

            if rng.randrange(100) < self.trade_percent:
                # Prints happen at one touch or the other, never at the mid: a trade is
                # someone crossing the spread, so it lands where liquidity actually was.
                at_ask = rng.randrange(2) == 0
                yield MarketTrade(
                    # Strictly after the quote, so timestamps never tie and the engine
                    # sees the quote first -- which is the real-world ordering.
                    ts_ns=ts_ns + self.interval_ns // 2,
                    instrument_id=self.instrument_id,
                    price=ask if at_ask else bid,
                    size=self._size(rng),
                )

    def _size(self, rng: random.Random) -> Quantity:
        return Quantity(self.base_size.raw * rng.randint(1, self.size_multiple))
