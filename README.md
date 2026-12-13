# Paper Trading Engine (`tengine`)

A multi-tenant CFD demo-broker platform in active product conversion, built around a deterministic,
event-sourced trading core. External market quotes drive simulated execution; all account capital is virtual.

Python 3.12 · FastAPI · SQLite + DuckDB · React + TypeScript · fully embedded, zero
infrastructure.

## Contents

- [Status](#status)
- [Quick start](#quick-start)
- [Run it](#run-it)
- [The one thing to know before reading the code](#the-one-thing-to-know-before-reading-the-code)
- [Fills are deliberately pessimistic](#fills-are-deliberately-pessimistic)
- [Users trade with each other, and the maker sets the price](#users-trade-with-each-other-and-the-maker-sets-the-price)
- [The dashboard](#the-dashboard)
- [The books balance, and that is tested rather than asserted](#the-books-balance-and-that-is-tested-rather-than-asserted)
- [Productization work](#productization-work)
- [Design decisions](#design-decisions)
- [The same code path runs live and replay](#the-same-code-path-runs-live-and-replay)
- [Risk is a pure function of a snapshot](#risk-is-a-pure-function-of-a-snapshot)
- [Tenant isolation without row-level security](#tenant-isolation-without-row-level-security)
- [Honest limitations](#honest-limitations)
- [Demo trading contract](#demo-trading-contract)
- [PostgreSQL in production](#postgresql-in-production)
- [Licence](#licence)

## Product direction

**The accepted product is a CFD demo broker, not an exchange.** Users trade against simulated
executions derived from external Bid/Ask quotes; users never match with one another. All balances,
credits, positions and P&L are virtual. The platform does not accept real deposits or withdrawals,
custody funds, or route orders to an external broker.

The binding product decision and migration sequence are in
[ADR-0018: CFD Demo Broker Product Model](docs/decisions/ADR-0018-cfd-demo-broker-model.md).
Existing exchange-oriented components described later in this README are legacy prototype
capabilities under audit; their presence does not make them supported product behavior.

## Status

The event-sourced engine, ledger, API, authentication, market-data adapters, and React client
are existing foundations. **CFD product conversion is in progress and the platform is not yet
validated as a production CFD demo broker.** Execution pricing, account valuation, margin/Stop Out,
API contracts, and broker-style web/mobile workflows must pass the acceptance tests defined by
ADR-0018 before the product can be called complete.

See [docs/architecture.md](docs/architecture.md) for the current technical design and
[docs/decisions/](docs/decisions/) for the accepted decisions.

| Phase | Scope | Status |
|---|---|---|
| 0 | Fixed-point money, clocks, events, bus, journal, SQLite + migrations, CI | ✅ Done |
| 1 | Order book, fill models, OMS state machine, synthetic feed | ✅ Done |
| 2 | Double-entry ledger, positions, PnL | ✅ Done |
| 3 | FastAPI, JWT auth, tenant scoping, WebSockets — first end-to-end demo | ✅ Done |
| 4 | Stop/stop-limit, leveraged demo margin, margin-call FSM, Sharpe/Sortino, leaderboard | ✅ Done |
| 5 | Live adapters (Alpaca, Binance), DuckDB market-data store | ✅ Done |
| 6 | Options: chains, Black-Scholes, CRR binomial, IV solve, Greeks, margin, assignment | ✅ Done |
| 7 | Price-time-priority matching engine, React dashboard, single-image deploy | ✅ Done |

## Quick start

Requires [uv](https://docs.astral.sh/uv/), and Node 22+ for the dashboard. No database
server, no Docker, no API keys.

```bash
uv sync --extra dev
```

Apply migrations before starting against an existing database:

```bash
uv run alembic upgrade head
```

**Hedge Mode cutover note:** on the first startup after this release, the engine replays
legacy journal history, carries each surviving net position forward as one legacy hedge
leg, and durably cancels legacy working orders that have no explicit position target.
Existing order/fill/ledger history is retained. Back up your local `data/` files before
trying the cutover on a database you care about.

Run the checks:

```bash
uv run pytest -q
```

Lint and type-check exactly as CI does:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

## Administrator access

The dashboard has a separate administrator entry at `/?admin=1`. Set
`TENGINE_ADMIN_REGISTRATION_KEY` in the server environment before creating the first
administrator. The registration screen requires this server-side secret; it is never
embedded in the frontend bundle. Administrator sign-in uses `/auth/admin/login` and
rejects ordinary user accounts. Keep the key private and rotate it after administrator
onboarding; leaving it unset disables administrator registration.

Example for a local shell (choose your own long random value):

```bash
export TENGINE_ADMIN_REGISTRATION_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
```

## Run it

Build the dashboard once, then start one process that serves both it and the API:

```bash
npm --prefix clients/web ci && npm --prefix clients/web run build
```

```bash
TENGINE_FEED=synthetic uv run uvicorn tengine.api.app:app --reload
```

`http://localhost:8000` is the terminal; `http://localhost:8000/docs` is Swagger UI, and
still the fastest way to poke at an endpoint directly. Open an account in the UI, or:

```bash
curl -sX POST localhost:8000/auth/register -H 'content-type: application/json' -d '{"email":"you@example.com","password":"correct horse battery","mode":"MARGIN"}'
```

For frontend work, run Vite instead and let it proxy to the API — same origin, hot reload:

```bash
npm --prefix clients/web run dev
```

New accounts start with a **zero USD balance** by default. Set `TENGINE_SEED_DEPOSIT` only when an explicitly funded development/demo environment is intended; zero does not create a funding ledger entry.

Set `TENGINE_SECRET_KEY` to a random 32+ byte string before deploying — without it the
app generates one at startup, so every restart invalidates every token. That is
deliberately annoying rather than insecure. `TENGINE_FEED=synthetic` runs a background
market so a deployed demo is alive without anyone poking it; `TENGINE_FEED=binance`
connects to a real one, needs no credentials, and works at any hour.

`docker compose up` builds and runs the whole thing — one image, one container, one
port. The image builds the dashboard in a Node stage and copies the bundle into a runtime
that carries no Node and no Python toolchain; the entire persistent state is three files
on the `data` volume. The `backup` profile adds Litestream, which streams the SQLite WAL
to object storage.

## Health, readiness and request limits

Two operational endpoints, answering two different questions:

* `GET /health` — liveness plus diagnostics: process up, events processed, journal
  sequence, working orders, feed state. Unchanged, so existing consumers keep working.
* `GET /readyz` — readiness: a real database round trip, a writable journal, and a live
  writer task. `200` when this process can serve an order, `503` with a per-check body
  when it cannot. The Dockerfile and Compose healthchecks use this one.

A market feed is reported but never required, because `TENGINE_FEED=none` is a supported
deployment and a venue outage is not a failure of this service.

The HTTP edge also applies configurable rate limits, a request body ceiling, and
defensive response headers (including a CSP written for this bundle). Defaults are in
`.env.example`; an internet-facing deployment should lower
`TENGINE_RATE_LIMIT_AUTH_PER_MINUTE` to the 20–60 range. The reasoning, and the limits
of the design, are in [ADR-0016](docs/decisions/ADR-0016-request-hardening-and-readiness.md).

## The one thing to know before reading the code

**The engine core is synchronous; everything around it is asyncio.**

`EngineState.apply(event) -> list[Event]` performs no I/O, takes no clock reading, and
never awaits. Exactly one asyncio task drains a queue and calls it. That single
constraint is what makes the engine deterministic, unit-testable without mocks,
single-writer without locks, and reconstructible by replaying the journal.

Full rationale in [ADR-0003](docs/decisions/ADR-0003-synchronous-engine-core.md).

## Fills are deliberately pessimistic

Market orders fill at the far touch and never from a trade print. Limit orders fill
only when the market trades *through* their price. Volume is finite and shared, so one
100-share print cannot fill three 100-share orders. Slippage is always adverse.

Every one of those rules is the *harder* answer, chosen because the easy answer
flatters the trader — a simulator reporting positive slippage has told its user a
strategy works when it does not. Reasoning in
[ADR-0007](docs/decisions/ADR-0007-pessimistic-fill-semantics.md).

`tests/golden/` pins the exact output of recorded event sequences for all four order
types. After a deliberate behaviour change, regenerate them and **read the diff** —
that review is the whole value of the suite:

```bash
uv run python -m tests.golden.regenerate
```

## Legacy exchange prototype: peer matching (not part of the CFD product)

**Legacy implementation note — this behavior is not the accepted product model and must not be enabled for CFD customer trading.** The current prototype adds an optional internal limit order book: when `TENGINE_INTERNAL_MATCHING=1`, an
arriving order is matched against other accounts' resting orders in strict price-then-arrival
order, before anything touches the outside market. It **composes with** the quote-driven
model rather than replacing it. This option is **disabled by default**, so a shared demo
uses outside-market liquidity and users do not depend on other users being online —
whatever the book cannot fill stays working and is filled from the quote stream exactly
as before. The evidence that it is genuinely additive is that every pre-existing golden
fixture is byte-identical after the change.

Replacing would have been the obvious move and is wrong. With a handful of paper users
there is almost never a counterparty, so a pure order book would leave nearly every order
unfilled — trading an honest simulation of retail fills for a book that is empty most of
the time.

A trade prints at the **resting** order's price. Cross a bid of 101 into a resting ask of
100 and you pay 100, because the maker was there first; the alternative makes the printed
price depend on which of two orders happened to arrive second. Internal crosses pay no
slippage, because slippage estimates the cost of liquidity whose far side you cannot see,
and here the far side is a specific order for a specific size.

The rules that cost something to get right:

- **Self-matches are skipped, and the walk continues** — so you can trade *through* your
  own price at a worse one. A wash trade is no economic change, two sets of fees, and a
  volume figure that flatters whoever did it, which in a system with a leaderboard is an
  exploit rather than a curiosity.
- **A market order needs a reference price to cross at all**, and is collared 5% through
  it. Otherwise resting an ask at 500 in a 100 market is a way to take another user's
  money, and the fix is the same market-order collar NYSE and Nasdaq apply.
- **IOC and FOK never provide liquidity.** They are in the book only because this
  simulator observes the outside market at discrete events, and treating that queueing
  artifact as a standing offer would let one fill after the moment it declared it would
  not wait.

A cross emits a public `TradeExecuted` print carrying **no account and no order ids**,
followed by the two private fills. That is what makes it safe to broadcast to every
socket, and `api/ws.py` decides exactly on that basis. Reasoning in
[ADR-0013](docs/decisions/ADR-0013-matching-engine.md).

## The dashboard

`clients/web/` — React + TypeScript + Vite + Tailwind, with TradingView Lightweight
Charts. It is served by the API itself from the same origin: one process, no CORS to
configure, and no second deployment that can be pointed at the wrong backend.

The panel that earns its place is the **order book**, because without it a cross between
two users is indistinguishable from any other fill in a blotter. It shows the two
liquidity sources side by side and deliberately does not merge them — resting user orders
in the ladder, the outside quote below it — and the tape marks every print as `cross` or
`market`.

Two details worth calling out:

**Colour never carries meaning alone.** The conventional green/red pair fails
colour-vision separation badly: run the pair through a deuteranopia simulation and it
measures ΔE 4.1, where 8 is the floor. So every direction cue has a second channel — a
signed number, an arrow glyph, bids and asks on opposite labelled sides of the ladder —
and a one-click toggle in the header swaps to a blue/red pair that measures ΔE 19.2.

**The client never recomputes the books.** Prices and the tape are pushed over the
WebSocket; orders, fills, positions and balances are *invalidated* by an event and
re-read from the server. Reimplementing the engine's bookkeeping in TypeScript to save a
round trip is how two systems end up disagreeing about a position, and only one of them
has a ledger behind it.

**Account valuation is pushed on every relevant quote.** After the engine applies a
market quote and any fills it caused, it publishes an account-private
`account.valuation_updated` message for each account holding that instrument. Cash,
equity, unrealised and realised PnL, fees, and margin figures are calculated by the
server from the ledger, portfolio and current marks; the browser applies those exact
decimal strings without doing financial arithmetic. The event is derived and is not
journalled. Order and position details continue to refresh after structural order events,
rather than being reloaded on every price tick.

## The books balance, and that is tested rather than asserted

Fills post to a real double-entry ledger. Every transaction balances *by construction* —
an unbalanced one cannot be built — entries are append-only, balances are a cache that
can be recomputed and compared, and each posting carries an idempotency key derived from
its fill so a replay after a crash is a no-op rather than a doubling.

The Hypothesis suite in `tests/property/` checks several figures by two independent
routes: realised PnL from postings against realised PnL from cost basis, cash from the
ledger against cash recomputed from the fills, and equity as `cash + market value`
against `deposits + realised − fees + unrealised`. Those assert exact equality, not a
tolerance — see [ADR-0008](docs/decisions/ADR-0008-double-entry-ledger.md) for why
positions store total cost rather than an average price, which is what makes exactness
possible.

## Futures/Perpetual direction

The target product is a linear, USD-settled perpetual paper exchange with Hedge Mode,
server-owned Mark/Index pricing, Cross and Isolated margin, periodic funding settlement,
and a virtual wallet reconciled to the double-entry ledger. The accepted domain contract
and delivery sequence are in [ADR-0017](docs/decisions/ADR-0017-linear-usd-perpetual-contracts.md).
These capabilities are being delivered incrementally; the ADR is a target specification,
not a claim that every Futures feature is already implemented.

## Productization work

The API includes durable administrator-approved demo deposit and withdrawal requests,
append-only administrator status audit, PostgreSQL tenant isolation, and an opt-in
peer-matching mode. The shared demo keeps peer matching disabled by default.

See [the load-test guide](docs/load-testing.md) for the 1,000-tenant acceptance profile.
The repository currently has no license grant and no `LICENSE` file, so all rights are
reserved. Ask the author before commercial use or redistribution.

## Design decisions

| ADR | Decision |
|---|---|
| [0001](docs/decisions/ADR-0001-embedded-storage.md) | SQLite + DuckDB instead of Postgres + Timescale + Redis + NATS |
| [0002](docs/decisions/ADR-0002-fixed-point-money.md) | Money as fixed-point int64 at scale 9 — never a float |
| [0003](docs/decisions/ADR-0003-synchronous-engine-core.md) | Synchronous, I/O-free engine core |
| [0004](docs/decisions/ADR-0004-tenancy-without-rls.md) | Tenant isolation without Row-Level Security |
| [0005](docs/decisions/ADR-0005-in-process-bus.md) | In-process bus; durability from the event journal |
| [0006](docs/decisions/ADR-0006-replay-first-market-data.md) | Replay-first market data, live adapters behind one interface |
| [0007](docs/decisions/ADR-0007-pessimistic-fill-semantics.md) | Fills biased against the trader wherever the honest answer is ambiguous |
| [0008](docs/decisions/ADR-0008-double-entry-ledger.md) | Real double-entry bookkeeping; positions store total cost, not average price |
| [0009](docs/decisions/ADR-0009-api-and-the-single-writer.md) | An HTTP/WebSocket surface over a single-writer engine; tenant scoping that fails closed |
| [0010](docs/decisions/ADR-0010-risk-and-margin.md) | Risk as pure functions of a snapshot; the margin machine; the one float exemption |
| [0011](docs/decisions/ADR-0011-live-market-data.md) | One pump for live and replay; exact decoding at the wire; DuckDB for history |
| [0012](docs/decisions/ADR-0012-options.md) | Floats are correct in `options/`, with exactly one sanctioned crossing back to money |
| [0013](docs/decisions/ADR-0013-matching-engine.md) | A real order book *alongside* the quote-driven model, not instead of it |
| [0014](docs/decisions/ADR-0014-postgresql-production-storage.md) | PostgreSQL for production, SQLite for development; RLS and one writer |

## The same code path runs live and replay

There is no `if live:` anywhere in the pump, and no second driver for the live case. A
synthetic generator, a recorded journal, and a Binance socket all become the same
`AsyncIterator[MarketEvent]` before anything downstream sees them. A test drives a
scripted Binance session into a real engine, journals it, replays that journal into a
fresh engine, and asserts the two states are identical.

**No test in the suite opens a socket.** Vendor payloads are decoded by pure functions
over recorded frames; reconnection is tested against a fake transport. A suite that fails
when Binance has an outage is a suite everyone learns to ignore.

One detail worth knowing before reading `marketdata/wire.py`: Alpaca sends prices as JSON
*numbers*, so a bare `json.loads` would hand you a float — and 87.66 is stored as
87.65999999999999658939. `loads_exact` passes `parse_float=str`, which gives the raw text
straight to `Price.parse`, and an architecture test fails the build if anything in
`marketdata` calls `json.loads` without it. Reasoning in
[ADR-0011](docs/decisions/ADR-0011-live-market-data.md).

Set `TENGINE_INTERNAL_MATCHING=1` only when peer-to-peer paper matching is wanted; it
is off by default. Set `TENGINE_FEED` to `none`, `synthetic`, `binance`, or `alpaca`. Binance needs no
credentials and runs 24/7, which makes it the one to develop against from any timezone.

## Risk is a pure function of a snapshot

Every calculation in `risk/` takes an `AccountSnapshot` and returns a number — no
database, no clock, no books. A margin-call scenario is four constructed snapshots
rather than forty events through an engine, which is why the boundary cases that matter
(a flipped position, a hedged book, an account with no marks) are three lines each.

The demo margin policy uses fixed 1:300 leverage by default. Initial margin is
calculated as exact notional divided by configured leverage and rounded upward.
Maintenance is configured separately at 0.17% of long market value and 0.20% of
short market value. These are simulator risk settings, not a representation of
regulatory margin rules. Long and short exposure are never netted — a book long
\$50k and short \$50k
has zero net exposure and a very real margin requirement.

The margin machine runs `HEALTHY → AT_RISK → MARGIN_CALL → LIQUIDATING` on a 500 ms
heartbeat rather than on fills, because an account can be liquidated by a price it never
traded at. Liquidating orders go through the runner like any other order: journalled,
screened, and filled by the same machinery. See
[ADR-0010](docs/decisions/ADR-0010-risk-and-margin.md).

**The pattern-day-trader rule is a config flag, not a hardcoded rule.** The source
material claims FINRA ended the \$25,000 minimum on 4 June 2026; that is after the
assistant's knowledge cutoff and is unverified. Both regimes are implemented and the
default is the one that can be confirmed — verify the current regulation before
presenting either as current.

## Tenant isolation without row-level security

SQLite has no RLS, so the predicate moves up a layer — and the design problem is making
it something that *cannot* be forgotten. Four controls, described in
[ADR-0004](docs/decisions/ADR-0004-tenancy-without-rls.md) and
[ADR-0009](docs/decisions/ADR-0009-api-and-the-single-writer.md):

1. A global `do_orm_execute` hook appends `account_id IN (...)` to every ORM SELECT,
   reaching relationship loads and aliased joins — the places a hand-written filter is
   most often missed.
2. A session that has declared **no** scope raises rather than running unfiltered.
   Defaulting to "no filter when nobody said otherwise" would turn a one-line omission
   into a silent cross-account leak.
3. Repositories filter explicitly as well, so the predicate is also visible to a
   reviewer. The two mechanisms fail independently.
4. A test fails the build if raw session access appears outside `persistence/`, and a
   Hypothesis property asserts over randomised data that no repository method ever
   returns a row the caller does not own.

## Honest limitations

Free market data is delayed or partial-volume, simulated fills systematically differ
from live ones, the internal book is only as deep as its users make it, buying power is
not reserved against working orders, and the compliance-flavoured features are simulations
rather than regulatory compliance. All of this is documented in full in
[docs/data-caveats.md](docs/data-caveats.md) — including one regulatory claim that is
explicitly flagged as unverified.

## Demo trading contract

The active instrument universe is BTCUSD, ETHUSD, UKOIL, USOIL, US30, XAGUSD,
and XAUUSD. Every instrument accepts lot sizes from 0.01 through 1.00 inclusive,
in exact 0.01 increments. API order quantities, internal matching quantities, fills,
portfolio positions, and margin inputs are all standard lots.

| Instrument | Underlying units per standard lot |
|---|---:|
| BTCUSD | 1 |
| ETHUSD | 1 |
| UKOIL | 1,000 |
| US30 | 1 |
| USOIL | 1,000 |
| XAGUSD | 100 |
| XAUUSD | 100 |

Provider quote and trade sizes arrive in underlying market units. The runtime feed
boundary converts them to standard lots using the active instrument contract_size,
rounding down so displayed liquidity is never overstated. The normalized event is what
the engine, journal, and market-data store receive; replay preserves it verbatim and
must not convert it again. Manually injected POST /market/quote sizes are already
standard lots. The contract size is applied exactly once when calculating notional,
position value, PnL, and margin; it is not applied to order/fill quantities or matching.

Commission is USD 40 per full lot per executed side (USD 0.40 per 0.01 lot).
Opening and closing fills are charged independently. The linear fixed-point fee
means partial-fill fees sum exactly to the fee on the cumulative filled quantity.
Pending orders incur no fee while resting; cancellation before execution incurs no
fee. A triggered pending order is charged only for the quantity actually filled.

All demo accounts use margin mode with fixed 1:300 leverage. Initial margin is
calculated by exact division by 300 and rounded upward. Maintenance requirements
are 0.17% for long exposure and 0.20% for short exposure. The existing margin
state machine and its recovery/liquidation transitions are preserved.

## Hedge Mode and position identity

The trader runtime uses Hedge Mode: each opening order creates an independent position
identified by its opening order ID. Opposite-side orders open separate legs; they do not
net or close an existing leg. A reduction/close must explicitly target a position_id.
The server validates the target direction and remaining quantity, reserves working close
volume per position, and routes fills through the same journal, ledger, and risk pipeline.
Margin and liquidation use gross long and short exposure across independent positions;
no hedge-offset discount is assumed.

On the first startup after this migration, the journal is replayed through the legacy
netted model up to a durable HedgeModeActivated event. Each surviving net holding is
carried forward as one legacy:{account_id}:{instrument_id} position. Historical fills
and ledger entries remain unchanged. Legacy working orders are cancelled at this
one-time cutover because their old commands do not identify whether they were intended
to reduce a particular position. Apply the current Alembic migrations before starting
an existing database; the web UI now closes by position ID.

## PostgreSQL in production

SQLite stays the default for development and tests. For production, start the Compose
overlay and set the three required secrets first:

```sh
export TENGINE_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export TENGINE_POSTGRES_ADMIN_PASSWORD="<strong-url-safe-admin-password>"
export TENGINE_POSTGRES_APP_PASSWORD="<strong-url-safe-app-password>"
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up --build
```

Startup requires the current Alembic head, and a PostgreSQL advisory lock rejects a
second API process. Keep one API worker and one replica: PostgreSQL does not make the
in-process engine horizontally scalable. Full setup, RLS policy and operational
constraints are in [docs/deployment/postgresql.md](docs/deployment/postgresql.md).

