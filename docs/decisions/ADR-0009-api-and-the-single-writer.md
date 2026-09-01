# ADR-0009: The API around a single-writer engine

**Status:** Accepted · Phase 3

## Context

Phases 0–2 built a synchronous, deterministic core: an engine that is a pure function of
(state, event), and books that are a projection over the same event stream. Phase 3 has
to put an HTTP and WebSocket surface on it without giving any of that up.

The tension is concrete. FastAPI serves requests concurrently. The engine holds mutable
state and must be touched by exactly one thing at a time. Something has to reconcile
those, and where that seam goes determines whether the determinism survives contact
with a web framework.

## Decision

### One asyncio task owns the engine

Every command — an order, a cancel, a deposit, a market tick — goes onto a queue, and a
single task drains it and calls `EngineState.apply` synchronously. Nothing else may
call it. Handlers may *read* engine state (a coroutine is not pre-empted mid-statement,
so a read sees a consistent snapshot) but never write.

This is why there is not a lock anywhere in the codebase. Every concurrency question
has the same answer: the queue ordered it.

### Submissions await their result

`POST /orders` returns 201 with the accepted order, or 422 with the engine's rejection
reason. It does not return 202 and make the client poll.

The queue exists so there is one writer, not so callers have to model asynchrony. The
engine answers in microseconds; pushing the queue into the API contract would export an
implementation detail for no benefit.

### The journal is written first

Per event, strictly: journal the input → apply → journal the output → update the books →
write the read model → publish. If the process dies after journalling, replay
reconstructs everything. If the order were reversed, there would be nothing to replay
from.

### Tenant scoping fails closed

A session that has declared no tenant scope **raises** rather than running unfiltered.
This is the Phase 3 strengthening of ADR-0004, and it is the difference between a
control and a hope: "no filter unless somebody remembered to set one" turns a
one-line omission in a dependency into a silent cross-account leak that no test would
notice. Failing loudly costs one explicit `mark_unscoped` call on the handful of
internal sessions that genuinely see everything, all of which are in `persistence/`.

The predicate is applied twice — once by a global `do_orm_execute` hook that cannot be
forgotten, once explicitly in each repository where a reviewer can see it. They fail
independently.

### Access and refresh tokens are distinguishable

Both are JWTs, both carry a `type` claim, and `decode_token` requires the caller to say
which it expects. Accepting either interchangeably would let a refresh token be used as
an access token, quietly turning a 30-minute credential into a fortnight-long one.

Passwords are Argon2id at the library's defaults, rehashed on login when the parameters
move.

## Consequences

- **One worker, and that is not a limitation to be fixed.** The Dockerfile pins
  `--workers 1`. A second worker would be a second engine, with its own journal and its
  own idea of the book. Scaling means extracting the engine into its own process, which
  the `Bus` protocol already anticipates — not adding workers.
- **A slow WebSocket client cannot stall trading.** Each socket has a bounded queue and
  the subscriber drops the oldest event on overflow, because that callback runs inside
  the single writer task.
- **Rejected orders are not persisted.** A LIMIT order with no limit price is exactly
  what the schema's CHECK constraints exclude. The journal holds the submission and the
  rejection with its reason, so the audit trail is intact; writing invalid rows to a
  table whose constraints describe valid orders would mean weakening the constraints for
  data nobody queries.
- **Money crosses the HTTP boundary as a string.** A JSON number is a float in every
  browser, so `187.55` would arrive as 187.55000000000001 and undo the fixed-point
  discipline at the last step.
- **Reference data is authoritative in the database; everything else is derived.**
  Users, accounts, and instruments are *entered*. Orders, fills, ledger entries,
  positions, and balances are projections of the journal, and `rebuild_projections`
  discards and replays them.

## Known gaps

- **The read model can lag the journal by one event** if the process dies between
  journalling and the database write. The journal stays authoritative, so nothing is
  lost — the symptom is a stale query result until `rebuild_projections` runs. Closing
  it properly means a transactional outbox, which is a real amount of machinery for a
  window measured in microseconds.
- **The WebSocket token travels in the query string**, because browsers cannot set
  headers on a handshake. Query strings reach server logs and browser history in a way
  an `Authorization` header does not. Acceptable for short-lived access tokens on a
  portfolio project; a first-message auth handshake is the fix.
- **An injected quote is global.** One user can fill another's resting orders, because
  there is one simulated market. `TENGINE_QUOTES_REQUIRE_ADMIN=1` restricts it on a
  shared deployment; Phase 5's real feeds remove the endpoint's reason to exist.
