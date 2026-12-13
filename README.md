# Paper Trading Engine (`tengine`)

A multi-tenant CFD demo-broker platform in active product conversion, built around a deterministic,
event-sourced trading core. External market quotes drive simulated execution; all account capital is virtual.

Python 3.12 · FastAPI · SQLite + DuckDB · PostgreSQL deployment path · React + TypeScript

## Contents

- [Status](#status)
- [Quick start](#quick-start)
- [Run it](#run-it)
- [The one thing to know before reading the code](#the-one-thing-to-know-before-reading-the-code)
- [CFD execution model](#cfd-execution-model)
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
Older ADRs and legacy implementation code remain as design history or compatibility
scaffolding; they do not define supported CFD customer behavior.

## Status

The event-sourced engine, ledger, API, authentication, market-data adapters, and React client
are existing foundations. Quote-side execution, no-peer-matching runtime, account valuation,
stale-quote safeguards and the compact web terminal now have CI-backed coverage. **The platform
is still not validated as a production CFD demo broker.** A configurable pre-trade margin policy,
a broker-selected Stop Out level, mobile client, load testing and operational sign-off remain.

The phase table below records historical implementation work. It is not a statement that
exchange matching, options, or perpetual products belong to the accepted CFD customer scope.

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
curl -sX POST localhost:8000/auth/register -H 'content-type: application/json' -d '{"email":"you@example.com","password":"correct horse battery"}'
```

For frontend work, run Vite instead and let it proxy to the API — same origin, hot reload:

```bash
npm --prefix clients/web run dev
```

New accounts start with a **zero USD balance** by default. Set `TENGINE_SEED_DEPOSIT` only when an explicitly funded development/demo environment is intended; zero does not create a funding ledger entry.

Set `TENGINE_SECRET_KEY` to a random 32+ byte string before deploying — without it the
app generates one at startup, so every restart invalidates every token. That is
deliberately annoying rather than insecure. `TENGINE_FEED=synthetic` runs a background
market so a deployed demo is alive without anyone poking it; `TENGINE_FEED=biquote`
selects the product's live Bid/Ask feed. Other adapters remain in the repository for legacy/testing use and are not the selected CFD product source.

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

## CFD execution model

Every simulated execution is against the external instrument quote. The platform is the
sole demo broker/counterparty; customer orders never match with one another.

- Market Buy opens at Ask; Market Sell opens at Bid.
- A long position is valued and closed at Bid; a short position is valued and closed at Ask.
- Buy Limit triggers when Ask reaches or improves through its limit; Sell Limit uses Bid.
  Buy Stop triggers on Ask; Sell Stop triggers on Bid. Stop-Limit becomes a limit order
  after its stop condition is reached.
- SL/TP and manual closes reduce the exact target position. Hedge Mode keeps independent
  long and short positions.
- Last-trade prints and midpoint/reference values are informational. They do not replace
  executable Bid/Ask for fills, valuation, margin, or Stop Out.
- BiQuote supplies Bid/Ask but no verified depth. Any configured fill capacity is a
  documented demo execution assumption, not observed provider liquidity.
- Stale or missing quotes are not executable. Stop Out must not manufacture a fill when
  a fresh quote is unavailable.

The detailed contract and migration sequence are in
[ADR-0018](docs/decisions/ADR-0018-cfd-demo-broker-model.md).

## The dashboard

`clients/web/` is the current broker-style CFD terminal: instrument selector, live
market context, price chart, Buy/Sell order ticket, open positions, pending orders,
execution history, and account valuation. The User Center exposes profile, risk and
performance information plus clearly labelled demo funding requests. The separate
administrator console manages users, virtual demo credits, instrument/risk settings,
and audit history.

The customer terminal does **not** present a public order book, depth ladder, peer trade
tape, maker/taker relationship, or real-money payment rails. The legacy book API remains
a compatibility surface; its bids/asks are empty and it does not expose customer orders.

**The client does not calculate financial state.** Orders, fills, positions and balances
are server-owned projections. Account valuation is pushed over the WebSocket after
relevant quote updates; the browser applies exact decimal strings without reimplementing
ledger or risk calculations.

## The books balance, and that is tested rather than asserted

Fills post to a real double-entry ledger. Every transaction balances *by construction* —
an unbalanced one cannot be built — entries are append-only, balances are a cache that
can be recomputed and compared, and each posting carries an idempotency key derived from
its fill so a replay after a crash is a no-op rather than a doubling.

The Hypothesis suite in `tests/property/` checks several figures by two independent
routes: realised PnL from postings against realised PnL from cost basis, cash from the
ledger against cash recomputed from the fills, and equity as `Balance + Floating PnL`
against `opening funding + adjustments + realised − fees − virtual withdrawals + unrealised`. Those assert exact equality, not a
tolerance — see [ADR-0008](docs/decisions/ADR-0008-double-entry-ledger.md) for why
positions store total cost rather than an average price, which is what makes exactness
possible.

## Productization work

The API includes durable administrator-approved demo funding requests, append-only
financial audit history, PostgreSQL tenant isolation, and virtual balance adjustments.
Real-money deposits, withdrawals, custody, payments, broker routing, and customer-to-
customer matching are outside the accepted product scope.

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
| [0012](docs/decisions/ADR-0012-options.md) | Legacy options-pricing design; options are not part of the CFD customer API |
| [0013](docs/decisions/ADR-0013-matching-engine.md) | Legacy peer matcher; not enabled in the CFD runtime |
| [0014](docs/decisions/ADR-0014-postgresql-production-storage.md) | PostgreSQL for production, SQLite for development; RLS and one writer |
| [0015](docs/decisions/ADR-0015-hedge-mode-exchange-account.md) | Superseded where it conflicts with the CFD demo-broker model |
| [0016](docs/decisions/ADR-0016-canonical-market-data-invariants.md) | Canonical market-data invariants |
| [0016](docs/decisions/ADR-0016-request-hardening-and-readiness.md) | HTTP request hardening, liveness and readiness |
| [0017](docs/decisions/ADR-0017-durable-journal-recovery.md) | Durable journal recovery |
| [0018](docs/decisions/ADR-0018-cfd-demo-broker-model.md) | Accepted product model: external-quote CFD demo broker; supersedes conflicting exchange assumptions |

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

The accepted CFD runtime uses the configured external market-data provider; BiQuote is
the selected primary source. Synthetic and other adapters remain useful for deterministic
development and tests, but do not silently switch or add a production backup provider.
Legacy peer-matching configuration is rejected for CFD customer trading.

## CFD account risk

Risk and valuation use the same executable-side market data as order execution. Long
positions are marked for liquidation at Bid; short positions at Ask. Used margin,
free margin, equity and margin level are derived from the account snapshot under the
configured demo-broker policy. Long and short hedge legs remain independent.

Stop Out is a demo-broker policy, not exchange liquidation or a regulatory margin-call
simulation: it is triggered only when equity is negative, closes through the journalled
execution path, and must wait for a fresh executable quote. A stale or missing quote
must never be converted into a fabricated liquidation fill. See
[ADR-0018](docs/decisions/ADR-0018-cfd-demo-broker-model.md).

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

Market-data providers do not supply verified depth for the selected feed; configured
fill capacity is a demo execution assumption. Simulated fills therefore differ from
live broker execution. New orders are not rejected by a pre-trade buying-power check,
and pending orders do not reserve account margin or cash. Stop Out currently uses
negative Equity only. All balances and funding are virtual, there is no mobile client,
and the platform is not a regulated broker or venue.
See [docs/data-caveats.md](docs/data-caveats.md) and
[ADR-0018](docs/decisions/ADR-0018-cfd-demo-broker-model.md).

## Demo trading contract

The seeded instrument universe is BTCUSD, ETHUSD, UKOIL, USOIL, US30, XAGUSD,
and XAUUSD. The current seed uses these quantity bounds for all seven instruments:

| Instrument | Contract size | Minimum size | Maximum size | Step size |
|---|---:|---:|---:|---:|
| BTCUSD | 1 | 0.01 | 1.00 | 0.01 |
| ETHUSD | 1 | 0.01 | 1.00 | 0.01 |
| UKOIL | 1,000 | 0.01 | 1.00 | 0.01 |
| US30 | 1 | 0.01 | 1.00 | 0.01 |
| USOIL | 1,000 | 0.01 | 1.00 | 0.01 |
| XAGUSD | 100 | 0.01 | 1.00 | 0.01 |
| XAUUSD | 100 | 0.01 | 1.00 | 0.01 |

The instruments API remains the runtime source of truth for precision, minimum, maximum
and step size; clients should read it rather than hardcode the current seed values.
Provider quote sizes are normalized at the feed boundary; contract size is applied
exactly once when calculating notional, position value, PnL and margin. Customer orders
execute against external Bid/Ask quotes only; there is no internal customer order matching.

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

