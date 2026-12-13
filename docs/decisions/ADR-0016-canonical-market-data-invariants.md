# ADR-0016: Validate canonical market-data events at construction

**Status:** Accepted · Phase 4

## Context

Every market-data provider is normalized into the same journaled `MarketQuote` and
`MarketTrade` events. Those events drive external fills, update reference prices, and
are replayed as part of the engine's deterministic state transition.

Before this decision, the event types carried prices and sizes without enforcing the
minimum invariants required by the fill engine. A zero or negative quote price could
therefore become an executable touch, a negative displayed size could enter allocation,
and an inverted bid/ask could describe an impossible top-of-book.

Validating only inside a provider adapter would leave replay, synthetic feeds, and direct
event submissions with different contracts.

## Decision

Enforce the invariants once, on the canonical event types:

- Both bid and ask prices in a quote must be strictly positive.
- Ask must be greater than or equal to bid. A locked market is valid; a crossed market
  is rejected.
- Bid and ask displayed sizes must be non-negative. Zero is valid and means no displayed
  liquidity on that side.
- A trade print price must be strictly positive.
- Trade size must be non-negative. Zero-size prints are harmless no-liquidity events.

The checks run in the immutable event constructors, so provider adapters, synthetic
streams, direct submissions, journal decoding, and replay share the same contract.

## Consequences

Malformed market data fails at the boundary rather than silently influencing fills or
reference prices. The behavior is covered by unit tests for valid, locked, crossed,
zero-price, negative-price, and negative-size cases.

The feed adapter remains responsible for provider-specific decoding, timestamp
semantics, symbol aliases, and conversion of provider volume into standard lots.
