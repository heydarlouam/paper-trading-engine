# ADR-0014: PostgreSQL for production, SQLite for development

## Status

Accepted; implementation is in progress and requires the final PostgreSQL integration
test pass before production sign-off.

## Context

ADR-0001 selected embedded SQLite for a compact, single-process deployment. That remains
valuable for development and deterministic tests, but production requires a server
database with mature concurrent transactions and database-enforced tenant isolation.
The engine itself remains a single in-process writer; changing the database does not
make the in-memory engine horizontally scalable.

## Decision

1. Keep SQLite as the default development/test backend.
2. Support PostgreSQL through SQLAlchemy's asyncpg dialect and TENGINE_DATABASE_URL.
3. PostgreSQL schema changes are Alembic-only. The API refuses startup unless the
   database is at the current migration head; create_all is reserved for SQLite.
4. PostgreSQL app connections use a dedicated NOSUPERUSER/NOBYPASSRLS role. A separate
   migration role owns schema changes and default grants.
5. Enable and FORCE RLS on users, accounts, orders, fills, positions, balances,
   ledger_entries, and admin_adjustments. Transaction-local settings are populated from
   the session's tenant context for ORM statements and flushes.
6. Acquire a PostgreSQL session-level advisory lock before starting the EngineRunner, so
   a second API process fails startup instead of creating a competing writer.
7. Keep one API worker and one API replica until EngineState and the event journal move
   behind a distributed single-writer boundary.

## Consequences

- SQLite keeps its WAL, foreign-key, busy-timeout, and ORM tenant-scope behavior.
- PostgreSQL adds database-level tenant filtering for scoped tables and uses the same
  application TenantContext as the ORM scope.
- Internal projection, recovery, migration, and authentication-bootstrap paths need
  explicit access context; unscoped access is not a request default.
- PostgreSQL does not remove the need for durable journal backups or a future recovery
  reconciliation pass.
- Horizontal scaling is explicitly not supported by this decision.