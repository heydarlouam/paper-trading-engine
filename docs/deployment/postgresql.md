# PostgreSQL production deployment

SQLite remains the zero-configuration development and test backend. For production, the
repository now supports PostgreSQL through SQLAlchemy's asyncpg driver and the Compose
overlay. PostgreSQL startup requires the current Alembic migration head; the application
never calls create_all against a production PostgreSQL database.

## Start the PostgreSQL deployment

Set three secrets in the environment. Use URL-safe passwords (or percent-encode reserved
characters in the connection URLs):

```sh
export TENGINE_SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
export TENGINE_POSTGRES_ADMIN_PASSWORD="<strong-url-safe-admin-password>"
export TENGINE_POSTGRES_APP_PASSWORD="<strong-url-safe-app-password>"
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up --build
```

The Compose overlay starts PostgreSQL, creates the tengine_app role, runs Alembic as the
migration role, and starts the API with the separate tengine_app connection. The app role
is NOSUPERUSER and NOBYPASSRLS. Do not configure TENGINE_DATABASE_URL with the postgres
superuser credentials.

## Tenant enforcement

PostgreSQL row-level security is enabled and forced for users, accounts, orders, fills,
positions, balances, ledger_entries, and admin_adjustments, withdrawal_requests, deposit_requests, and user_status_events. The application sets
transaction-local tenant context from TenantContext on ORM execution and before flush.
Internal projection/recovery sessions explicitly use the unscoped context; request
sessions are bound to a tenant before accessing account-scoped data.

SQLite continues to use the ORM tenant filter because SQLite does not implement RLS.

## Operational constraints

- Alembic migrations must run before the API starts. Startup fails if the recorded
  PostgreSQL revision is not the current head.
- A PostgreSQL advisory lock rejects a second API process before its EngineRunner starts.
  Keep one API/Uvicorn worker and one API replica. PostgreSQL does not make the current
  in-process EngineState and local event journal safe for horizontal scaling.
- Back up PostgreSQL and the durable event journal. DuckDB market history is a separate
  analytical store and should be backed up according to its retention policy.
- Use a dedicated migration/admin credential for schema changes and a restricted
  non-superuser application credential for normal API traffic.

PostgreSQL support is implemented in this phase; real PostgreSQL integration and
concurrency tests remain part of the final validation pass.