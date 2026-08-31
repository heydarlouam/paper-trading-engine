# ADR-0005: In-process event bus, durability from the journal

**Status:** Accepted · Phase 0

## Context

The source architecture suggested NATS/JetStream, Redis Streams, or Redpanda for
decoupling market-data ingestion from the engine, and order flow from downstream
consumers.

## Decision

An in-process bus over `asyncio` queues, behind a `Bus` protocol. Durability comes
from the append-only event journal, not from the bus.

## Consequences

- A broker's value is **inter-process** delivery. There is one process, so a broker
  would buy nothing while adding an operational surface, an extra failure mode, and
  nondeterminism in tests.
- The durability a broker would have provided comes from the journal instead — which
  is the stronger property anyway, since it survives a broker outage and doubles as
  the audit trail (ADR-0003).
- **Delivery is ordered and awaited**, not concurrent fan-out. Concurrency here would
  make the order of side effects nondeterministic, contradicting ADR-0003.
- A failing subscriber does not deprive the others of the event: every handler runs and
  failures are raised together as an `ExceptionGroup`. Silently swallowing a handler
  error in a trading system is how a fill goes unrecorded.
- The `Bus` protocol is the seam. Swapping in NATS later is one adapter class — which
  is the actual substance of the claim "a modular monolith that could be split into
  services", as opposed to just asserting it.

## When to revisit

A second process that must consume the event stream: a separate market-data ingester,
a horizontally scaled API, or an external consumer. Redis Streams would be the first
step up, since Redis is the thing most likely to be wanted for other reasons first.
