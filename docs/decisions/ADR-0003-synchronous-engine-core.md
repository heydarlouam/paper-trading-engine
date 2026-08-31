# ADR-0003: The engine core is synchronous and I/O-free

**Status:** Accepted · Phase 0

## Context

The application is async end to end — FastAPI, WebSocket market-data feeds, WebSocket
fan-out to clients. The obvious move is to make the engine async as well. That would
be a mistake.

## Decision

`EngineState.apply(event) -> list[Event]` is **plain synchronous Python**: no `async`,
no `await`, no I/O, no clock reads, no database access. Exactly one asyncio task drains
a queue and calls it.

## Consequences

- **Deterministic.** No scheduling nondeterminism can reorder anything inside the core,
  so golden fill fixtures can assert exact equality rather than approximate.
- **Trivially testable.** Feed a list, assert a list. No event loop, no mocks, no
  database.
- **Single-writer by construction.** One task calls `apply()`, so there are no locks
  and no data races — the LMAX Disruptor's central argument, and the reason its
  business-logic processor runs on one thread.
- **Replayable.** Because the core is a pure fold over events, replaying the journal
  reconstructs state exactly. That is what makes an in-memory design safe.
- The cost: anything the core needs must be passed in rather than fetched. In practice
  this is a feature — it forces every I/O boundary to be explicit.

This is "functional core, imperative shell" arriving at the same destination as the
LMAX architecture from a different direction.

## Rule with no exceptions

Never `await` inside the core. If it needs the time, pass it in. If it needs data,
pass it in.
