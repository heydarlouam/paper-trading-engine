"""Deterministic Index and Mark Price calculations for linear perpetual contracts.

Last Price remains the latest eligible trade print maintained by the execution engine.
Index Price is a weighted reference across explicitly configured external sources.
Mark Price is derived from a fresh Index Price plus a configured premium basis.

This module is deliberately pure: it performs no I/O, reads no clock, and mutates no
engine state. The runtime supplies observations and the event timestamp. Callers must
not substitute Last Price or entry price when the Index/Mark inputs are stale.
"""

from __future__ import annotations

from dataclasses import dataclass

from tengine.core.events import InstrumentId
from tengine.core.fixed import Price, Rounding, div_round

__all__ = [
    "IndexPriceObservation",
    "IndexPricePolicy",
    "IndexPriceResult",
    "MarkPricePolicy",
    "MarkPriceResult",
    "index_price_from_sources",
    "mark_price_from_index",
]


@dataclass(frozen=True, slots=True)
class IndexPriceObservation:
    """One external source observation, timestamped by the provider adapter."""

    instrument_id: InstrumentId
    source: str
    price: Price
    ts_ns: int

    def __post_init__(self) -> None:
        if not self.source.strip():
            raise ValueError("index source name cannot be empty")
        if not self.price.is_positive:
            raise ValueError("index observation price must be positive")
        if self.ts_ns < 0:
            raise ValueError("index observation timestamp cannot be negative")


@dataclass(frozen=True, slots=True)
class IndexPricePolicy:
    """Configured source weights and freshness requirements for one instrument."""

    source_weights: tuple[tuple[str, int], ...]
    max_age_ns: int
    min_sources: int = 1

    def __post_init__(self) -> None:
        names = [name for name, _ in self.source_weights]
        if not names or any(not name.strip() for name in names):
            raise ValueError("at least one named index source is required")
        if len(names) != len(set(names)):
            raise ValueError("index source names must be unique")
        if any(weight <= 0 for _, weight in self.source_weights):
            raise ValueError("index source weights must be positive")
        if self.max_age_ns <= 0:
            raise ValueError("index max_age_ns must be positive")
        if not 1 <= self.min_sources <= len(names):
            raise ValueError("min_sources must be between one and configured source count")


@dataclass(frozen=True, slots=True)
class IndexPriceResult:
    """Weighted index value and the exact source set used to derive it."""

    instrument_id: InstrumentId
    price: Price
    ts_ns: int
    sources: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MarkPricePolicy:
    """Mark premium and independent freshness limit for the reference index."""

    premium_bps: int = 0
    max_index_age_ns: int = 5_000_000_000

    def __post_init__(self) -> None:
        if self.premium_bps <= -10_000:
            raise ValueError("mark premium must keep the resulting price positive")
        if self.max_index_age_ns <= 0:
            raise ValueError("mark max_index_age_ns must be positive")


@dataclass(frozen=True, slots=True)
class MarkPriceResult:
    """Mark value with its input timestamp and premium configuration."""

    instrument_id: InstrumentId
    price: Price
    ts_ns: int
    index_price: Price
    premium_bps: int


def index_price_from_sources(
    observations: tuple[IndexPriceObservation, ...],
    *,
    instrument_id: InstrumentId,
    policy: IndexPricePolicy,
    now_ns: int,
) -> IndexPriceResult | None:
    """Build a weighted index from fresh configured observations.

    The result timestamp is the oldest contributing observation, making freshness
    conservative. Unknown sources, other instruments, future observations, and stale
    observations do not contribute. Duplicate observations for a source are rejected
    rather than making the outcome depend on input ordering.
    """
    if now_ns < 0:
        raise ValueError("now_ns cannot be negative")

    weights = dict(policy.source_weights)
    seen: set[str] = set()
    eligible: list[tuple[IndexPriceObservation, int]] = []
    for observation in observations:
        if observation.source not in weights or observation.instrument_id != instrument_id:
            continue
        if observation.source in seen:
            raise ValueError(f"duplicate index observation for source {observation.source!r}")
        seen.add(observation.source)
        age_ns = now_ns - observation.ts_ns
        if 0 <= age_ns <= policy.max_age_ns:
            eligible.append((observation, weights[observation.source]))

    if len(eligible) < policy.min_sources:
        return None

    total_weight = sum(weight for _, weight in eligible)
    weighted_raw = sum(item.price.raw * weight for item, weight in eligible)
    price = Price(div_round(weighted_raw, total_weight, Rounding.HALF_EVEN))
    return IndexPriceResult(
        instrument_id=instrument_id,
        price=price,
        ts_ns=min(item.ts_ns for item, _ in eligible),
        sources=tuple(sorted(item.source for item, _ in eligible)),
    )


def mark_price_from_index(
    index: IndexPriceResult | None,
    *,
    policy: MarkPricePolicy,
    now_ns: int,
) -> MarkPriceResult | None:
    """Derive Mark Price from a fresh Index Price and configured premium basis.

    A stale/missing index yields no mark. In particular, this function never falls
    back to Last Price or entry price.
    """
    if now_ns < 0:
        raise ValueError("now_ns cannot be negative")
    if index is None or now_ns - index.ts_ns < 0:
        return None
    if now_ns - index.ts_ns > policy.max_index_age_ns:
        return None

    multiplier = 10_000 + policy.premium_bps
    raw = div_round(index.price.raw * multiplier, 10_000, Rounding.HALF_EVEN)
    price = Price(raw)
    if not price.is_positive:
        raise ValueError("mark calculation produced a non-positive price")
    return MarkPriceResult(
        instrument_id=index.instrument_id,
        price=price,
        ts_ns=index.ts_ns,
        index_price=index.price,
        premium_bps=policy.premium_bps,
    )
