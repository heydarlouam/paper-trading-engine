# ADR-0001: SQLite + DuckDB instead of PostgreSQL + TimescaleDB

**Status:** Accepted · Phase 0

## Context

The source architecture proposed PostgreSQL (transactional, with Row-Level Security)
plus TimescaleDB (market-data time series) plus Redis (hot state) plus NATS (event
bus). That is four services for a single-process system with a handful of users, built
and operated by one person.

## Decision

**SQLite** for transactional data, **DuckDB** for market-data time series. Both
embedded — no server, no container, no connection pool to tune.

## Consequences

What this costs, stated plainly rather than glossed:

1. **No `NUMERIC` type.** Addressed by ADR-0002 (fixed-point integers), which is what
   NautilusTrader does anyway and is arguably the better answer.
2. **No Row-Level Security.** Addressed by ADR-0004 (repository-enforced scoping).
   This is a genuine reduction in defence-in-depth, not an equivalent substitute.
3. **No hypertables or continuous aggregates.** DuckDB's columnar scans cover the
   query shapes needed (bars over a window, ASOF-style joins) without them.
4. **One writer at a time.** Not a constraint in practice: the engine is deliberately
   single-threaded and *is* the only writer (ADR-0003). The database's limitation and
   the architecture's central principle happen to agree.

What it buys: zero operational surface, a database that is one file to back up
(Litestream to object storage), tests that need no fixtures beyond a temp directory,
and a deployment that fits on the cheapest VPS available.

## When to revisit

Multiple writer processes, a second application instance, or a genuine need for
database-enforced isolation. At that point the SQLAlchemy models port to Postgres
largely unchanged; `FixedColumn` swaps its `impl` to `NUMERIC(38, 9)` and RLS policies
replace the repository layer.
