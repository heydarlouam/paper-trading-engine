# Architecture

A multi-asset, multi-tenant CFD demo broker. The centrepiece is a deterministic,
event-sourced quote-driven execution engine; external Bid/Ask quotes are the only
execution source, and every balance, credit, position and P&L value is virtual.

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
                             │        │  quote-side fills         │
                             │        │  OMS FSM · risk policy    │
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
| `engine/` | Quote-driven CFD fills using executable Bid/Ask, configured slippage and finite demo capacity. |
| `oms/` | Market, Limit, Stop and Stop-Limit lifecycle; explicit position/protection ownership. |
| `ledger/` | Double-entry virtual postings and their invariants. |
| `portfolio/` | Independent Hedge Mode positions, executable-side PnL and account valuation. |
| `risk/` | Configured demo leverage/margin policy, quote freshness and negative-equity Stop Out. |
| `options/` | Legacy prototype capability; not part of the accepted CFD customer product. |
| `tenancy/` | Tenant context and scoped repositories — the RLS stand-in. |
| `persistence/` | SQLAlchemy models, session, migrations. |
| `api/` | FastAPI: REST, WebSocket, auth. Also serves the built dashboard. |
| `clients/web/` | React + TypeScript dashboard. Built by Vite, bundled into the image. |

## CFD execution path

Every customer order is simulated against the external instrument quote. There is no
customer-to-customer matching, public order book, maker/taker relationship or internal
liquidity source.

```
                  order arrives
                       │
                       ▼
             ┌──────────────────────┐
             │ CFD order / risk     │  validate order terms and configured policy
             │ policy               │  preserve position/protection identity
             └──────────┬───────────┘
                        │
                        ▼
             ┌──────────────────────┐
             │ quote-driven fills   │  Market Buy → Ask
             │                      │  Market Sell → Bid
             │                      │  adverse slippage only
             └──────────┬───────────┘
                        │
                        ▼
             ┌──────────────────────┐
             │ virtual ledger and   │  journalled fills, fees, PnL
             │ portfolio projections│  independent Hedge Mode positions
             └──────────────────────┘
```

Pending-order triggers use the executable side: Buy Limit when Ask reaches or improves
through the limit; Sell Limit when Bid reaches or improves through the limit; Buy Stop
when Ask reaches the stop; Sell Stop when Bid reaches the stop. Stop-Limit becomes a
limit order after its stop condition. Last-trade prints and midpoint/reference prices
are informational and never replace Bid/Ask for fills or liquidation-side valuation.

BiQuote currently provides Bid/Ask but no verified depth. A configured fill-capacity
assumption may be used for demo execution; it must remain explicitly labelled as a
model assumption, never as observed provider liquidity. Stale, missing, crossed or
invalid quotes are not executable. See
[ADR-0018](decisions/ADR-0018-cfd-demo-broker-model.md).

## The demo universe and standard lots

The seeded universe is fixed, and the seed refuses any other set:

| Symbol | Asset class | Contract size | Price precision | Volume |
|---|---|---|---|---|
| `BTCUSD` | crypto | 1 | 2 | 0.01 – 1.00 lots, step 0.01 |
| `ETHUSD` | crypto | 1 | 2 | same |
| `XAUUSD` | metal | 100 | 2 | same |
| `XAGUSD` | metal | 100 | 3 | same |
| `UKOIL` | oil | 1000 | 3 | same |
| `USOIL` | oil | 1000 | 3 | same |
| `US30` | index | 1 | 2 | same |

**Every quantity in the system is expressed in instrument-defined lots.** Provider
sizes are normalized at the feed boundary. Each instrument has its own minimum and
increment; the instruments API is the source of truth, so callers must not assume a
universal 0.01-lot step. `contract_size` is applied once when calculating notional,
position value, PnL and margin. Commission follows the configured instrument step-size
policy.

## Closing a position

`POST /positions/{symbol}/close` closes all or part of one open position with a market
order. Three rules make it a close rather than a trade:

* the side is **derived** from the position (sell a long, buy a short), never supplied;
* the volume is validated against the open quantity in lots, so over-closing is a 422
  rather than a silent clamp, and a second close while one is working is a 409 — two
  closes would flip the position and charge commission twice;
* the volume check is **decided twice** and the second decision is the one that counts.
  The handler's check only produces a clear error message. The real check runs inside
  `EngineRunner.submit_checked`, in the same task that journals the order, so it sees
  every earlier fill and every earlier close, and no other submission can run between the
  decision and the action. Two concurrent closes, or a close racing a fill, therefore
  cannot both pass, and the position can never be closed past zero. On SQLite — and in
  any single engine process — this is the whole guarantee. With several API processes
  against one PostgreSQL database, each would have its own writer, and a row-level lock
  on the order rows would be needed; that path is `NOT VERIFIED` (F-17);
* an optional `Idempotency-Key` is stored with a fingerprint of the request
  (account, symbol, quantity, canonical JSON). The same key with the same fingerprint
  returns the original order; the same key with a different one is a **409**, because a
  retry must never silently become a different trade. Keys are unique per account, so a
  key in one account reveals nothing about another. Requests that never became an order
  record nothing, so a refused close does not poison its key.

The execution itself is an ordinary opposite-side market order, which is what keeps the
accounting honest: the far touch (bid for a long, ask for a short), the fee model on the
closed volume, and the ledger's realized PnL, cost basis and released margin all come
from that one fill through the normal path.

## Protective orders and pending orders

A protective order is bound to one exact `position_id` and must reduce it. Triggers are
evaluated on the price that side would actually pay: a long's SL/TP watch the **Bid**, a
short's watch the **Ask**. The same rule drives the four pending types — Buy Limit when
Ask is at or below the limit, Sell Limit when Bid is at or above it, Buy Stop when Ask
is at or above the stop, Sell Stop when Bid is at or below it. A trade print never
triggers a stop, because it carries no executable price.

After a gap the order does not fill at its stop price. `OrderTriggered` records the
market price that crossed the stop, and the fill uses the executable quote with the usual
adverse slippage, so trigger and fill prices are separate facts in the journal.

SL and TP of one position share a `protection_group_id`, and that identity is scoped to
the position: the pair is `(position_id, protection_group_id)`. When one leg triggers or
fills, its sibling is cancelled in the same step; when the position shrinks, the
remaining leg is amended down to the open quantity; when it goes flat, remaining
protection is cancelled. A group id reused by a different position is left alone. A
manual market close retires the pair before the close is admitted.

Pending orders do not reserve cash or margin. Opening-order affordability is not
rechecked at trigger time; the quote-side trigger and configured order policy determine
whether the order can proceed. DAY orders expire at the first 00:00 UTC boundary after
acceptance: a journalled `OrderExpirySweep` plus a runtime watch, and the single writer
sweeps before any later command, so an expired order cannot fill and replay reproduces
the same transitions.

`docs/SL_TP_PENDING_LIFECYCLE.md` is the full contract; `docs/order-idempotency.md`
covers the request side.

## Admin access

Admin routes read across accounts by design. Two rules keep that contained:

* **Authorisation** is `user.is_admin` read from the database on every request, behind
  `get_current_user`, which also refuses a suspended account. The role is never taken
  from a token claim or from the request body.
* **Queries** live in `persistence.repositories.AdminRepository`, which marks its session
  unscoped in the constructor. That is the only place a cross-tenant statement may be
  written; the architecture guard fails the build if a router runs a statement on a
  session itself, and `RequestRepository` handles the tenant-scoped reads of the same
  tables.

Every admin financial operation records the acting administrator with a reason and an
idempotency key, so a retry replays the decision instead of applying it twice.

## Request hardening and health

The HTTP edge is hardened in middleware (`api/middleware.py`), not in routers, so a new
endpoint inherits the rules instead of having to restate them. See
[ADR-0016](decisions/ADR-0016-request-hardening-and-readiness.md).

| Control | Behaviour | Configuration |
|---|---|---|
| Rate limiting | Fixed window per `(group, identity)`; `429` with `Retry-After` and `limit_group` | `TENGINE_RATE_LIMIT`, `TENGINE_RATE_LIMIT_*_PER_MINUTE` |
| Body ceiling | Declared `Content-Length` and streamed bytes both counted; `413` | `TENGINE_MAX_REQUEST_BYTES` |
| Security headers | `nosniff`, `Referrer-Policy`, `X-Frame-Options`, CSP, COOP, Permissions-Policy | fixed |
| HSTS | Only when enabled **and** the request arrived over HTTPS; no `includeSubDomains` | `TENGINE_HSTS`, `TENGINE_HSTS_MAX_AGE_SECONDS` |
| Proxy trust | `X-Forwarded-Proto` is believed only when the direct peer is listed | `TENGINE_TRUSTED_PROXIES` |

Identity is the account when the request carries a valid access token, and the client
address otherwise. Anonymous budgets — sign-in, registration, refresh — are therefore
keyed by address, which is the usual arrangement and its usual limitation: everyone
behind one NAT shares that budget. The counters live in this process; that is a complete
answer while there is exactly one process, which the advisory lock guarantees (ADR-0014).

Classification follows the **method**, not a list of known routes: ``auth`` and ``admin``
win by prefix, every other mutating request is ``trade``, and only a read is ``general``.
A deposit request, a withdrawal, an administrator adjustment or a position protection
change therefore lands in the tight budget the day it is registered. A test asserts this
over the application's own OpenAPI document, so a new mutating route that fell into the
read budget would fail the build rather than quietly share it.

The bucket table is **hard-bounded** (`max_keys`, 20,000). When it is full of live
windows and a new identity arrives, that identity is refused with a `Retry-After` —
evicting a live bucket instead would let a caller erase its own usage by rotating
addresses, which is the one bypass this design must not have. Existing clients keep
their budget throughout.

HTTPS detection has two sources, in order of trust: the transport scheme, which the
server set, and `X-Forwarded-Proto`, which any client can send. The header is honoured
only when the direct peer is in `TENGINE_TRUSTED_PROXIES`; the list is empty by default,
so only a TLS termination by this process counts. HSTS is emitted without
`includeSubDomains` because this service cannot know whether every subdomain serves
HTTPS.

The CSP is written for the bundle this API serves: same-origin module scripts, a
Tailwind stylesheet, React inline `style` attributes, and a WebSocket on this same
origin. `script-src` stays at `'self'`; relaxing it is the change that would quietly turn
a stored-XSS into code execution. `connect-src` names the socket by **origin**
(`'self' ws://<host>` or `wss://` when the page was served over TLS), not by scheme: a
bare `ws:` would permit a connection to any WebSocket endpoint on the internet. Browsers
have historically refused to match `ws://` against `'self'`, which is why the origin is
spelled out; the Host header is validated before it reaches a policy, and a proxy that
rewrites Host to an internal name has to be configured to preserve the public one.

### Two questions, two endpoints

`/health` is **liveness plus diagnostics** and keeps its original shape: process up,
`events_processed`, `journal_seq`, working orders, and what the feed is doing. A
supervisor restarting on it learns that the process is alive.

`/readyz` is **readiness**: it asks whether this process can serve an order right now.
It checks a real database round trip, that the journal is open and writable, and that the
writer task is alive. Any failure answers `503` with a per-check body. The distinction is
not cosmetic — a process whose writer has died still answers `/health` with `ok` and
still serves its last projections, while every submission would queue forever.

The market feed is reported under `market_data` with `required: false`. A deployment may
legitimately run with `TENGINE_FEED=none`, and making readiness depend on a venue's
uptime would report their outage as ours.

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

See `docs/decisions/`. In short: fixed-point arithmetic, a deterministic single-writer
engine, append-only virtual ledger, replayable state, external quote-driven CFD execution,
independent Hedge Mode positions, explicit risk policy and tenant isolation.

[ADR-0018](decisions/ADR-0018-cfd-demo-broker-model.md) is the accepted product source
of truth. Older exchange, matching-engine, options and perpetual assumptions are legacy
design history and are superseded wherever they conflict with the CFD demo-broker model.

## Honest limitations

Documented in full in `docs/data-caveats.md`. Briefly: market data has no verified
depth; demo fill capacity is an execution-model assumption; simulated execution differs
from live broker execution; and balances/funding are virtual rather than real money.
