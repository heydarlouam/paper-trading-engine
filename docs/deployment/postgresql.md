# PostgreSQL production deployment

SQLite remains the zero-configuration development and test backend. For production, the
repository supports PostgreSQL through SQLAlchemy's asyncpg driver and the Compose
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

## Single-writer lifecycle

The engine is one in-memory state machine fed by one event journal. Two API processes
against the same database would each replay the journal, each project their own view, and
each write fills the other never saw. PostgreSQL cannot merge that after the fact, so the
system admits exactly one writer and refuses the rest.

The mechanism is a **session-level advisory lock** (`pg_try_advisory_lock` on a fixed
64-bit key), taken on a dedicated connection held open for the lifetime of the process.

1. **Acquire, first thing.** The lock is taken immediately after the engine connects,
   before the schema check, before reference-data seeding, and before the journal is
   opened. A second process therefore fails with one pooled backend open and nothing
   written -- no seed rows, no journal file, no engine.
2. **Fail loudly.** A refused acquisition raises
   `RuntimeError: another TEngine process already holds the PostgreSQL single-writer lock`
   and startup stops. There is no degraded mode and no retry loop: a process that cannot
   be the writer must not serve traffic at all.
3. **Release on shutdown, explicitly.** Shutdown and a failed startup share one cleanup
   list, run in reverse creation order: the market pump is stopped first, then the
   market store, the margin watch, the expiry watch, the runner, the journal, the
   writer lock, and finally the database engine. Each step is attempted even when an
   earlier one raises -- a stop that throws must not strand the lock. Shutdown runs `pg_advisory_unlock` before
   returning the connection to the pool. Returning a connection to the pool does *not*
   end the server session, so an advisory lock would outlive the checkin if the unlock
   were skipped. If the connection is already gone, the lock is already gone too; the
   release logs that and continues rather than failing the shutdown.
4. **Crash release.** On `SIGKILL` no hook runs, but the kernel closes the socket and
   PostgreSQL ends the session, which drops the lock. A new process can take it as soon
   as the server notices (verified by test, not assumed).
5. **Loss of the lock at runtime.** A dropped session releases the lock even though the
   client object looks fine until the next statement. `/readyz` therefore asks
   `pg_locks` -- from a separate connection, by the lock connection's backend id --
   whether this process still holds it, and reports 503 when it does not.

Keep one API/Uvicorn worker and one API replica. The in-process `EngineState` and the
local event journal are what make the single-writer rule necessary; PostgreSQL does not
make them safe for horizontal scaling.

The lock key is one fixed constant, not derived from the database name. PostgreSQL
advisory locks are **local to each database** (PostgreSQL 17, `pg_locks`: "Advisory locks
are local to each database, so the `database` column is meaningful for an advisory
lock"), so the exclusion is per database: one Tengine writer per database. Two
deployments with separate databases on the same cluster do not block each other.

**Known limitation:** losing the lock makes the process report *not ready*, which is the
signal to stop routing traffic to it. It does not stop the already-running writer task,
and the process still projects through its own pool. Rolling the pod is the remedy; the
check is deliberately not coupled into the engine loop.

## Tenant enforcement

PostgreSQL row-level security is enabled and forced for users, accounts, orders, fills,
positions, hedge_positions, balances, ledger_entries, admin_adjustments,
withdrawal_requests, deposit_requests, close_requests, and user_status_events. The
application sets transaction-local tenant context from TenantContext on ORM execution
and before flush. Internal projection and
recovery sessions explicitly use the unscoped context; request sessions are bound to a
tenant before accessing account-scoped data.

Verified behaviour (`tests/integration/test_postgres_tenant_isolation.py`), run as the
restricted application role:

- a tenant cannot read, update or delete another tenant's rows: the update and delete
  affect zero rows and the data is unchanged;
- an administrator context sees every account, because it sets the same
  `tengine.unscoped` flag the projection writer uses;
- a session with no tenant context fails closed. Application sessions raise
  `TenantScopeMissing`; a raw connection that never set the context reads zero rows,
  because `current_setting(..., true)` returns NULL and NULL is not `'1'`.

SQLite continues to use the ORM tenant filter because SQLite does not implement RLS.

## Projections and the journal

The journal is the source of truth; the tables are a read model. Every projection batch
is written in **one transaction** per engine step, so a failure part-way through leaves
no partial rows. If the process dies after the journal append and before the projection
commit, the journal is one step ahead -- by design, and recoverable.

Guarantees:

- **Replay is idempotent.** Order and fill inserts check identity instead of inserting
  blindly, filled quantity is computed from the event's cumulative `leaves_quantity`
  rather than added, and ledger entries and requests are matched against their existing
  rows. Replaying an already-applied journal converges on the same state and does not
  double anything. Verified on SQLite and PostgreSQL.
- **Drift is detectable without a second source of truth.**
  `runtime.recovery.check_projections` replays the journal in memory and compares every
  derived table with the result: orders (identity, terms, status and target position),
  fills (amounts and position), ledger entries (amounts and idempotency key), netted
  positions, hedge positions, balances and admin adjustments. It reports missing rows
  (projection behind the journal), field-level mismatches that name the field and both
  values, and rows the journal never produced. Every expected value comes from the
  replay, never from the tables being checked. It writes nothing, so it is safe to run
  while the process serves traffic. Verified by deleting or corrupting one projection
  type at a time, including a hedge leg that changed instrument -- a different position,
  not an edit.
- **Three limits, stated precisely.**
  - `admin_adjustments` is checked column by column except `created_at_ns`, which the
    checker treats as presentation rather than material. Every other column comes
    straight from the `AdminBalanceAdjusted` event.
  - The audit table is append-only: a rebuild re-inserts a deleted adjustment, but it
    does **not** clear or rewrite an existing row. A corrupted audit row therefore
    makes the rebuild refuse (the writer sees the same idempotency key with different
    data) rather than silently correct it. Repair it by hand.
  - Fill `position_id` comes from the `OrderFilled` event itself, but only for fills
    after the hedge-mode cutover. The shapes are:
    - post-cutover with `position_id` set (every engine fill): the stock value is the
      event's value, compared directly.
    - post-cutover with `position_id` absent: the event names no position, so the
      order ID is the writer's rule. The check reports that in the message instead of
      claiming the journal stated it.
    - pre-cutover: the row holds the legacy `legacy:<account>:<instrument>` key. Replay
      with current code regenerates a position ID that the old row never had, so the
      checker keeps the legacy rule for those rows and says so in the message.

    No producer in the current runtime writes a post-cutover fill without a position
    ID. `OrderFilled` allows it and the option-settlement producer emits it that way,
    but settlement is not wired into the journal yet, so that branch is proven by unit
    tests rather than by a projected row.
- **Rebuild repairs it.** `runtime.recovery.rebuild_projections` clears the read model
  and replays the journal with the same fee model and contract multipliers the live
  runtime uses. Those arguments are required: a silent default would produce plausible
  but wrong money. Rebuild is safe because the tables are derived; it cannot repair the
  journal, and nothing can.

**Known limitation:** there is no automatic drift check on startup. A projection that is
behind is not detected until someone runs the check or rebuilds, and a rebuild replays
the whole journal, so its cost grows with history. Running the check from a scheduled
job is the intended use.

## Operational constraints

- Alembic migrations must run before the API starts. Startup fails if the recorded
  PostgreSQL revision is not the current head.
- Timestamps are nanoseconds and are stored as **BIGINT**. Migration
  `d4e5f6a7b8c9` widens the columns the initial schema declared as `INTEGER`; a
  PostgreSQL database created before it will reject every timestamp with
  "value out of int32 range" until the migration runs.
- A PostgreSQL advisory lock rejects a second API process before its EngineRunner starts.
  The key is fixed, and advisory locks are local to each database, so the exclusion
  covers that one database; another database on the same cluster is independent.
- Back up PostgreSQL and the durable event journal. DuckDB market history is a separate
  analytical store and should be backed up according to its retention policy.
- Use a dedicated migration/admin credential for schema changes and a restricted
  non-superuser application credential for normal API traffic.

## Running the PostgreSQL integration tests

The tests that need a real server skip themselves when the variables are missing; they
never fall back to mocks.

```sh
export TENGINE_TEST_POSTGRES_URL="postgresql+asyncpg://tengine_app:<password>@127.0.0.1:5432/postgres"
export TENGINE_TEST_POSTGRES_ADMIN_URL="postgresql+asyncpg://postgres:<password>@127.0.0.1:5432/postgres"
PYTHONPATH=src pytest tests/integration/test_postgres_rls.py \
  tests/integration/test_postgres_tenant_isolation.py \
  tests/integration/test_postgres_writer_lock.py \
  tests/integration/test_postgres_projection.py -q
```

- `TENGINE_TEST_POSTGRES_URL` is the restricted role: NOSUPERUSER **and** NOBYPASSRLS.
  As the table owner or a superuser, row-level security is bypassed and the isolation
  tests would pass without proving anything.
- `TENGINE_TEST_POSTGRES_ADMIN_URL` is only used to create and drop a throwaway database
  per test, run `alembic upgrade head` in it, and grant the restricted role access. Tests
  that must make the server unreachable at runtime (`ALTER DATABASE ... CONNECTION
  LIMIT`) also use it.
- `TENGINE_REQUIRE_POSTGRES=1` turns a missing URL into a collection error instead of a
  skip. CI sets it on the dedicated PostgreSQL step, so the job cannot pass by testing
  nothing.
- `test_postgres_rls.py` uses the database named in `TENGINE_TEST_POSTGRES_URL` as it
  stands, so that database must already be migrated.
- With neither variable set, these files report as skipped and the rest of the suite is
  unaffected.

With a Compose stack, the same database is reachable from the host on port 5432; the
superuser URL is the credential from `TENGINE_POSTGRES_ADMIN_PASSWORD`.
