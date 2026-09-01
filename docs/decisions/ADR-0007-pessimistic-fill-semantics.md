# ADR-0007: Pessimistic fill semantics

**Status:** Accepted · Phase 1 (revisited by the matching engine in Phase 7)

## Context

A paper-trading engine is worth exactly as much as its fills are believable. The
failure mode is never random — it is always in one direction. Naive simulators fill
whenever the price merely *touches* a level, fill market orders at the last trade price,
and ignore how much size was actually available. Every one of those shortcuts flatters
the trader, and a simulator that reports *positive* slippage has told its user their
strategy works when it does not.

Phase 1 had to settle several questions that the architecture spec left as "be
realistic". Each is written down here because each one is a place where the generous
answer is easier to implement and impossible to defend.

## Decision

Six rules, all biased against the trader wherever the honest answer is ambiguous.

### 1. Market orders fill at the far touch, never at the last price

Buying fills at the ask, selling at the bid. This requires a live quote.

### 2. Market orders do not fill on a bare print at all

A trade print records that *someone* transacted; it says nothing about what is
currently offered to us. With no bid/ask there is no price to take, so market orders —
and plain stops, which become market orders when triggered — wait for the next quote.

### 3. Limit orders fill only when the market trades *through* their price

A print exactly at our limit does not fill us. At our own price we are behind whoever
was already queued there, and nothing in Phase 1 simulates queue position, so filling
would be assuming something we have not earned. `fill_at_limit=True` relaxes this for
callers who want it; the default does not.

### 4. Volume is finite and shared

Fills are capped by displayed size and allocated in price-time priority. A single print
is **one** pool shared by every order that could have traded against it, not a pool per
order — otherwise one 100-share transaction fills three 100-share orders.

### 5. Orders never fill at submission time

An order becomes eligible on the *next* market event. Filling against the last
remembered quote would hand out liquidity that other orders already consumed from that
same quote, and would fill at a price the market may have left long ago.

### 6. IOC and FOK get exactly one attempt

They are exposed to the next market event after submission and cancelled immediately
after it. In a discrete-event simulator, "immediately" can only mean "at the next
observation of the market".

Slippage sits on top of all six and is always adverse: a baseline in basis points, an
impact term scaled by how much of the displayed size the order consumes, and a flat
per-unit tick that dominates for cheap instruments. A limit price is nevertheless a
hard contract — slippage may never carry a fill through it.

## Consequences

- **Reported performance is a floor, not a forecast.** A strategy that looks profitable
  here has cleared a deliberately high bar. That is the useful direction for the error
  to point.
- **Some orders never fill that would have filled in reality.** A limit order resting at
  a price the market touches repeatedly but never trades through will sit there. This is
  the cost of not modelling queue position, and it is the right cost to pay until
  Phase 7 models it properly.
- **The rules are testable, and tested.** Each one is a named unit test that says which
  shortcut it prevents, plus a golden fixture pinning the exact output.
- **Phase 7 changes rule 3, not the interface.** A true price-time-priority book knows
  where in the queue an order sits, so "did enough volume trade to clear the orders
  ahead of us" becomes answerable and replaces the strictly-through approximation. Both
  models implement one `FillModel` protocol.

## A related deviation: the synthetic feed is not GBM

The spec asked for seeded geometric Brownian motion. The implementation is a seeded
random walk in integer ticks instead, because GBM needs `exp`/`log` and those are the
one part of IEEE-754 that is **not** bit-reproducible — the basic operators and `sqrt`
are correctly rounded by the standard, but transcendentals are left to each platform's
libm, and glibc, macOS, and MSVC disagree in the last ulp.

One ulp is enough to move a price across a limit and change which orders fill. That
would make the golden fixtures pass on the machine that recorded them and fail in CI —
intermittently, and only near price boundaries, which is the worst possible way to
discover a determinism bug.

Nothing a fill engine is tested on depends on the increments being log-normal: spreads,
sizes, gaps, and the ordering of quotes against prints are what matter, and all survive.
Price paths that must be distributionally faithful — pricing an exotic, in Phase 6 —
should come from recorded data via `ReplaySource`, which is the honest source for that
anyway.
