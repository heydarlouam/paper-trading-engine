# Architecture

A multi-asset, multi-tenant paper-trading engine. The centrepiece is a deterministic,
event-sourced fill engine; everything else is scaffolding around three things: a data
feed, a fill engine, and a ledger.

## The one rule everything else follows

**The engine core is synchronous. Everything around it is asyncio.**

```
   ┌─────────────────────────── asyncio ────────────────────────────┐
   │                                                                │
   │  market-data adapters ──┐                                      │
   │  (replay / synthetic /  │                                      │
   │   alpaca / binance)     │                                      │
   │                         ▼                                      │
   │                    ┌─────────┐      ┌──────────────────────┐   │
   │  FastAPI ─────────▶│  Bus    │─────▶│  asyncio.Queue       │   │
   │  (orders in)       └─────────┘      └──────────┬───────────┘   │
   │                         ▲                      │               │
   │                         │            ┌─────────▼────────────┐  │
   │                         │            │  engine boundary     │  │
   │                         │            │  task (ONE task)     │  │
   │                         │            └─────────┬────────────┘  │
   │                         │                      │               │
   └─────────────────────────┼──────────────────────┼───────────────┘
                             │                      │  (plain calls)
                             │        ┌─────────────▼─────────────┐
                             │        │   SYNCHRONOUS CORE        │
                             │        │                           │
                             │        │  EngineState.apply(event) │
                             │        │    -> list[Event]         │
                             │        │                           │
                             │        │  order book · matching    │
                             │        │  fill model · OMS FSM     │
                             │        │                           │
                             │        │  no await, no I/O,        │
                             │        │  no clock, no database    │
                             │        └─────────────┬─────────────┘
                             │                      │
                             │            ┌─────────▼─────────┐
                             └────────────┤  event journal    │
                              (published)  │  (append-only)    │
                                           └─────────┬─────────┘
                                                     │ projected
                                           ┌─────────▼─────────┐
                                           │ SQLite  ·  DuckDB │
                                           └───────────────────┘
```

The core is a pure function of `(state, event)`. That single constraint buys:

- **Testability.** Feed a list of events, assert a list of events. No mocks, no event
  loop, no database.
- **Determinism.** Same input sequence, same output, every time. Which is what makes
  the golden fill fixtures meaningful and lets any bug be reproduced by replaying its
  event sequence.
- **Single-writer.** Exactly one task calls `apply()`, so no locks and no data races.
  This is the LMAX Disruptor's central principle, and it is also — conveniently —
  exactly what SQLite's one-writer-at-a-time model wants.

The corollary is a rule with no exceptions: **never `await` inside the core**. If the
core needs the time, it is passed in. If it needs data, it is passed in.

## Source of truth

The **event journal** is authoritative for engine state. SQLite tables are
*projections* — rebuildable by replay. Within SQLite, the same split repeats:
`fills` and `ledger_entries` are append-only and authoritative; `positions` and
`balances` are caches derived from them.

This matters practically. A `balances` row is not the truth about an account's cash;
the sum over `ledger_entries` is. Treating the cache as truth is how the
"money appears from nowhere" bug class starts.

## Components

| Module | Responsibility |
|---|---|
| `core/fixed` | Fixed-point money/price/quantity. No floats, ever. |
| `core/clock` | Injectable time. The only place wall time is read. |
| `core/events` | Frozen, versioned domain events + deterministic codec. |
| `core/bus` | Ordered in-process pub/sub behind a swappable protocol. |
| `core/journal` | Append-only JSONL journal + snapshots. Audit trail and recovery. |
| `marketdata/` | Provider adapters normalising into one canonical schema. |
| `engine/` | Order book, price-time matching, fill models, slippage. The signature artifact. |
| `oms/` | Order lifecycle state machine. |
| `ledger/` | Double-entry posting and its invariants. |
| `portfolio/` | Positions, average cost, PnL, performance metrics. |
| `risk/` | Buying power, Reg-T margin, pre-trade checks, margin-call FSM. |
| `options/` | Contracts, Black-Scholes, CRR binomial, IV solve, Greeks, assignment. |
| `tenancy/` | Tenant context and scoped repositories — the RLS stand-in. |
| `persistence/` | SQLAlchemy models, session, migrations. |
| `api/` | FastAPI: REST, WebSocket, auth. Also serves the built dashboard. |
| `clients/web/` | React + TypeScript dashboard. Built by Vite, bundled into the image. |

## Two liquidity sources

An order can be filled two ways, and they are separate objects on purpose:

```
                    an order arrives
                           │
                           ▼
              ┌────────────────────────┐
              │  engine/matching.py    │   other users' resting orders
              │  price-time priority   │   · maker sets the price
              │  crosses immediately   │   · no slippage
              └───────────┬────────────┘   · self-match prevention
                          │                · uncapped orders are collared
                 whatever is left
                          │
                          ▼
              ┌────────────────────────┐
              │  engine/fills.py       │   the outside market
              │  quote-driven          │   · fills at the next quote or print
              │  fills at the touch    │   · far touch only, never last price
              └────────────────────────┘   · slippage is always adverse
```

The matcher runs first because a real counterparty is real liquidity, and a venue matches
internally before routing out. Everything it cannot fill reaches the fill model unchanged,
which is why adding it left every Phase 1 golden fixture byte-identical.

A cross emits three events in a fixed order: a public `TradeExecuted` print carrying no
account, then the **maker's** `OrderFilled`, then the taker's. The tape is broadcast to
every socket; the fills go only to their owners. Reasoning in
[ADR-0013](decisions/ADR-0013-matching-engine.md).

## Recovery

1. Load the newest snapshot (`SnapshotStore.load_latest`).
2. Replay the journal from `snapshot.seq + 1`.
3. State is reconstructed exactly.

Snapshots are strictly an optimisation: deleting every snapshot must yield identical
final state, and a test asserts this. If a snapshot could hold state not derivable
from the journal, the event-sourcing claim would be false.

Crash handling distinguishes two cases that look alike. A **torn tail** — a final line
with no newline, from a process killed mid-write — is truncated, because that record
was never acknowledged to anyone. A **complete but malformed record** is real
corruption; the journal refuses to open rather than destroy committed audit data to
make startup succeed.

## Decisions

See `docs/decisions/`. In short: SQLite + DuckDB (all embedded), fixed-point integer
money, in-process bus, repository-enforced tenancy, replay-first data, synchronous
engine core, and a matching engine that composes with the quote-driven model rather than
replacing it.

## Honest limitations

Documented in full in `docs/data-caveats.md`. Briefly: free market data is delayed or
partial-volume; simulated fills systematically differ from live ones; and the
compliance-flavoured features (Reg-T, margin calls, PDT) are *simulations to
demonstrate understanding*, not regulatory compliance.
