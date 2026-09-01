# tengine

A multi-asset, multi-tenant paper-trading engine built around a deterministic,
event-sourced fill core.

Python 3.12 · FastAPI · SQLite + DuckDB · fully embedded, zero infrastructure.

## Status

**Phase 1 complete** — the deterministic fill engine. See
[docs/architecture.md](docs/architecture.md) for the design and
[docs/decisions/](docs/decisions/) for the reasoning behind each choice.

| Phase | Scope | Status |
|---|---|---|
| 0 | Fixed-point money, clocks, events, bus, journal, SQLite + migrations, CI | ✅ Done |
| 1 | Order book, fill models, OMS state machine, synthetic feed | ✅ Done |
| 2 | Double-entry ledger, positions, PnL | |
| 3 | FastAPI, JWT auth, tenant scoping, WebSockets — first end-to-end demo | |
| 4 | Stop/stop-limit, TIF, Reg-T margin, margin-call FSM, Sharpe/Sortino, leaderboard | |
| 5 | Live adapters (Alpaca, Binance), DuckDB market-data store | |
| 6 | Options: chains, Black-Scholes, CRR binomial, IV solve, Greeks, assignment | |
| 7 | True price-time-priority matching engine, React dashboard, deploy | |

## Quick start

Requires [uv](https://docs.astral.sh/uv/). No database server, no Docker, no API keys.

```bash
uv sync --extra dev
```

Apply migrations:

```bash
uv run alembic upgrade head
```

Run the checks:

```bash
uv run pytest -q
```

Lint and type-check exactly as CI does:

```bash
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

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

## Honest limitations

Free market data is delayed or partial-volume, simulated fills systematically differ
from live ones, and the compliance-flavoured features are simulations rather than
regulatory compliance. All of this is documented in full in
[docs/data-caveats.md](docs/data-caveats.md) — including one regulatory claim that is
explicitly flagged as unverified.

## Licence

Personal portfolio project.
