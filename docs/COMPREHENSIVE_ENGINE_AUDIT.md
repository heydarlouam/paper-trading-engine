# Comprehensive engine audit

Phase 1 of the production-hardening mission. This document records what the backend
**actually does**, what it only claims, and what is missing, with the evidence behind
each statement.

Audit date: 2026-12-10. Upstream branch: `master` at `6c348c1` (latest commit on
GitHub: "Delete docs/legal directory").

## How this audit was run

| Step | Command | Result |
|---|---|---|
| Install | `pip install -e .` + dev tools from `pyproject.toml` | OK (no lockfile exists, so latest versions resolve) |
| Collection | `pytest --collect-only -q` | 1617 tests collected **after** a config fix; collection failed before it |
| Unit | `pytest tests/unit -q` | 1353 passed, 3 failed |
| Golden | `pytest tests/golden -q` | 30 passed |
| Property | `pytest tests/property -q` | 41 passed |
| Integration | `pytest tests/integration -q` | ≥61 failed out of 187 collected; the run **hung** before finishing and was stopped |
| Lint / types | not run in this phase | — |

Resolved dependency versions in this environment: fastapi 0.167.0, starlette 1.10.0,
sqlalchemy 2.1.10, pydantic 2.14.4, pytest 9.2.0, pytest-asyncio 1.5.0, mypy 2.4.1,
ruff 0.17.7.

Observed CI state on `master` (`6c348c1`): the `web` job completed `success`; the `check`
job — lint, format, mypy, PostgreSQL setup and the full pytest run — was still
`in_progress` 24 minutes after it started, which is the same hang the local integration
run reproduced.

Environment limits, stated so nothing below is read as stronger than it is:

- **Docker is not installed** in this audit environment → no image build, no Compose
  deployment, no container healthcheck was executed.
- **No PostgreSQL server is available** → `tests/integration/test_postgres_rls.py` was
  not executed against a real database. Its result is `NOT VERIFIED`.
- **No GitHub credentials** → CI runs were not observed; push was not attempted.
- The frontend (`clients/web`) is out of scope.

## Test baseline after this phase's fixes

| Suite | Before | After |
|---|---|---|
| collection | `INTERNALERROR` (pytest-asyncio 1.x + warnings-as-errors) | collects 1617 |
| unit | 1353 passed / 3 failed | 1358 passed / 1 failed |
| golden | 30 passed | 30 passed |
| property | 41 passed | 41 passed |
| integration | ≥61 failed of 187, run hangs | unchanged — see F-01 |

The one remaining unit failure is a real finding (F-02), not a stale test.

## Finding register

Severity: **critical** = wrong money or a security hole in normal operation;
**high** = a promised capability is missing or the release gate is broken;
**medium** = correct today but fragile, or a contract drift; **low** = hygiene.

| ID | Area | Severity | Finding | Evidence | Status |
|---|---|---|---|---|---|
| F-01 | Tests | high | The integration corpus still trades a single US equity: `tests/support.py` defines `AAPL` and 85 test files use it (473 references), with quantities such as `"100"`. The shipped universe is the seven instruments in `persistence/bootstrap.py` with 0.01–1.00 standard-lot volume. `POST /orders` therefore answers **404 unknown instrument**, and the suite cannot gate a release. One integration test also hangs (no timeout guard). | `pytest tests/integration` → `404 != 201` in `test_api.py::test_a_market_order_fills_on_the_next_quote`; `seed_instruments` refuses any universe other than the seven | **OPEN** |
| F-02 | Tenancy | high | `api/routers/admin.py` runs 9 statements through `session.execute(...)` directly, outside `persistence/`, which the architecture guard forbids because the tenant predicate is applied by the ORM hook. Admin paths are the ones most likely to read across accounts. | `tests/unit/test_architecture.py::test_no_raw_session_execution[admin.py]` fails, listing lines 154–704 | **OPEN** |
| F-03 | Config | high | `.env.example` shipped `TENGINE_ACCOUNT_MODE=CASH`, but `Settings.__post_init__` raises `ValueError: demo accounts use MARGIN mode with fixed 1:300 leverage`. Any deployment that copied the example file fails to boot. | reproduced with `TENGINE_ACCOUNT_MODE=CASH` → `ValueError` | **FIXED** |
| F-04 | Build | medium | No `uv.lock`/`requirements.txt` and only lower bounds in `pyproject.toml`, so CI resolves whatever is newest. With pytest-asyncio 1.x, collection dies under `filterwarnings = ["error"]` because `asyncio_default_fixture_loop_scope` was unset. A green CI on master is therefore not reproducible. | `INTERNALERROR: PytestDeprecationWarning: ... asyncio_default_fixture_loop_scope is unset` | **PARTIALLY FIXED** (option pinned; lockfile still missing) |
| F-05 | Tests | medium | `test_withdrawal_is_replay_idempotent` asserted cash is zero after a 125.50 withdrawal from a zero balance; the correct figure is −125.50. The sibling test in the same class already asserts −125.50, so the assertion was simply wrong. | `assert ledger.cash(ALICE).is_zero` → `Money('-125.5')` | **FIXED** |
| F-06 | Tests | low | `scoped_models()` now returns `AdminAdjustment`, `DepositRequest` and `WithdrawalRequest` as well; the test listing expected only the five trading tables. More scoping is the safe direction, so the expectation was stale. | `test_every_model_with_an_account_id_is_scoped` | **FIXED** |
| F-07 | Orders | high | **No stop-loss or take-profit exists anywhere.** `PlaceOrder` accepts `account_id, symbol, side, order_type, quantity, time_in_force, limit_price, stop_price` and nothing else; `Order` has no SL/TP fields; no code path references `stop_loss`/`take_profit`. | full-tree search returns no match outside docs | **NOT IMPLEMENTED** |
| F-08 | Orders | high | No close-position or partial-close endpoint. `orders.py` and `portfolio.py` contain no close operation; closing is only possible by placing the opposite order yourself, which the risk layer does allow as risk-reducing. | no `close` route in either router | **NOT IMPLEMENTED** |
| F-09 | API | high | No rate limiting of any kind (no middleware, no dependency, no counter). Authentication and order placement are unbounded. | no `rate_limit`/`RateLimit` matches in `src/` | **NOT IMPLEMENTED** |
| F-10 | Ops | medium | Only `/health` exists. It mixes liveness with feed stats and database dialect, and there is no readiness endpoint that answers "can this instance serve traffic now" (database reachable, journal writable, feed connected). | `api/app.py` defines `/health` only | **PARTIALLY IMPLEMENTED** |
| F-11 | Market data | medium | The Alpaca feed can never select an instrument: every configured symbol is in `_NON_EQUITY_SYMBOLS`, so `build_feed("alpaca", ...)` always raises. The adapter is present, documented and dead for this universe. | `runtime/feeds.py`: `wanted = [s for s in symbols if s not in _NON_EQUITY_SYMBOLS]` | **NOT VERIFIED** (no live credentials) |
| F-12 | Instruments | medium | Instruments are not data-driven. The universe is hardcoded twice (`Settings.symbols`, `_INSTRUMENTS`), seeding **refuses** any other set, and specs carry no tick size, base/quote currency, trading session, provider mapping or volume unit. `min/max/step = 0.01/1.00/0.01` is written inline for all seven. No Forex instrument exists. | `persistence/bootstrap.py`, `api/config.py` | **PARTIALLY IMPLEMENTED** |
| F-13 | Fees | medium | `EngineState` defaults to `ZeroFees`; commission is only correct because `api/app.py` and `runtime/recovery.py` are passed `PerLotFees()`. Unit tests rely on the zero default (`test_fees.py` asserts `isinstance(EngineState().fee_model, ZeroFees)`), so a new construction path that forgets the argument silently trades without the 40 USD/lot commission. | `engine/state.py:159`, `api/app.py:89` | **OPEN** |
| F-14 | Orders | medium | Order submission has no client-supplied idempotency key. A retried `POST /orders` after a timeout creates a second order. Deposit, withdrawal, admin adjustment and status change do take `Idempotency-Key`; order placement does not. | `admin.py` headers vs `PlaceOrder` schema | **NOT IMPLEMENTED** |
| F-15 | Liquidation | low | Liquidation orders are created with `OrderId(f"liq-{uuid.uuid4().hex[:16]}")`, so order ids differ between a live run and any regeneration. Replay is still correct (the journal holds the ids), but ids are not reproducible outside it. | `runtime/margin_watch.py` | **OPEN** (accepted, documented) |
| F-16 | Docker | high | `docker-compose.yml` runs SQLite only, has no PostgreSQL service, no healthcheck on the API, and no migration ordering. Docker cannot be executed here. | compose file; docker missing in environment | **BLOCKED** |
| F-17 | PostgreSQL | high | PostgreSQL support is implemented in code (asyncpg, Alembic head check, advisory writer lock, RLS), and `ADR-0014` itself says "implementation is in progress and requires the final PostgreSQL integration test pass". No real database was available to confirm it. | `ADR-0014`, `persistence/session.py`, `tests/integration/test_postgres_rls.py` | **NOT VERIFIED** |
| F-18 | CI/CD | high | The workflow does trigger on `master`, and the observed run on `6c348c1` is **not green**: the `web` job finished `success` in 14 s, while the `check` job (lint, types, PostgreSQL setup, full pytest) was still `in_progress` 24 minutes after it started. A hung `check` job matches the hanging integration run reproduced locally (F-01). | GitHub check runs for `6c348c1`: `check` status `in_progress`, `started_at 2026-12-10T19:36:17Z`; `web` conclusion `success` | **CONFIRMED RED / HUNG** |
| F-19 | Licence | high | No `LICENSE` file. No grant, so commercial use and redistribution are not permitted as the repository stands. | repository root; README §Licence | **OPEN** (owner decision) |
| F-21 | Tests | medium | `test_withdrawal_cannot_consume_reserved_pending_margin` approves a withdrawal using the **trader's** own token and expects `409`. The request is refused with `403` first, which is the correct answer — a non-admin may not approve withdrawals. The test never reaches the margin check it is named for. | `pytest tests/integration/test_withdrawal_requests.py::test_withdrawal_cannot_consume_reserved_pending_margin` → `assert 403 == 409` | **OPEN** (test needs an admin fixture) |
| F-20 | Load | medium | No executed load test. `docs/load-testing.md` describes a 1,000-tenant profile; nothing in this environment exercised it. | — | **NOT VERIFIED** |

## What is genuinely implemented (verified by reading the code)

These are the parts the audit found to be real, not aspirational:

- **Fixed-point money.** `core/fixed.py` stores int64 at scale 9, refuses floats except
  through one named entry point (`from_float`), and keeps `Money`/`Price`/`Quantity` as
  distinct types that cannot be mixed. Rounding is explicit at every call site.
- **Single-writer engine.** `EngineState.apply` is synchronous, I/O-free and clock-free;
  `runtime/runner.py` is the only caller, and it journals the input **before** applying
  it, then journals the output, then projects, then publishes. A refused order is
  journaled as a single `OrderRiskRejected` and the submission is never written — which
  is what keeps replay honest.
- **Pessimistic fills.** Market orders fill at the far touch and never from a print;
  limits fill only on trade-through; volume is a single shared pool per print; slippage
  is adverse. 30 golden fixtures and 41 properties cover this and pass.
- **Double-entry ledger.** `ledger/posting.py` builds four balanced shapes (open long,
  reduce long, open short, reduce short) plus fees, deposits, withdrawals and admin
  adjustments. Transactions carry an idempotency key derived from the fill id;
  `LedgerState.post` returns `False` instead of double-posting.
- **Commission.** `PerLotFees` charges 40 USD per standard lot linearly, so partial-fill
  fees sum exactly to the fee on the cumulative quantity; the runtime wires it in.
- **Risk.** `risk/` is pure functions over an `AccountSnapshot`; initial margin is
  notional / 300 rounded up, maintenance is 0.17% long / 0.20% short, pending orders
  reserve margin from a conservative price, and the margin state machine runs on a
  500 ms heartbeat outside any request. Liquidation orders go through the runner like
  any other order.
- **Auth.** Argon2id hashes, access/refresh tokens with a checked `type` claim, a
  minimum 32-byte signing key enforced at startup, and an ephemeral random key when the
  environment does not set one.
- **Tenancy.** A session that declares no scope raises; repositories filter explicitly;
  an ORM hook appends `account_id IN (...)`; a property test asserts no repository
  returns a foreign row.

## Blockers for a "production ready" claim

1. F-01 — the release gate (integration suite) is red, so nothing can be certified.
2. F-02 — an admin router bypasses the tenant-filtered access path.
3. F-07, F-08 — stop-loss/take-profit and close-position are part of the product
   contract and do not exist.
4. F-16, F-17 — Docker and real PostgreSQL are unproven.
5. F-19 — no licence grant.

## Phase plan (revised by dependency)

The mission's phase order assumes a green suite. It cannot be green while the test
corpus trades `AAPL`, so the corpus migration moves to the front:

| Phase | Work | Findings closed |
|---|---|---|
| 2 | Migrate the test corpus to the seven-instrument lot universe; add a suite-wide timeout guard | F-01, F-04 |
| 3 | Move admin queries into repositories | F-02 |
| 4 | Order lifecycle: SL/TP, close/partial close, order idempotency | F-07, F-08, F-14 |
| 5 | Make `PerLotFees` the only default and remove the zero-fee fallback | F-13 |
| 6 | Data-driven instrument registry (tick size, sessions, provider mapping, Forex) | F-12, F-11 |
| 7 | Readiness endpoint, rate limiting, structured request ids | F-09, F-10 |
| 8 | Docker + Compose with PostgreSQL, healthchecks, migration service | F-16 |
| 9 | Real PostgreSQL test pass and concurrency tests | F-17 |
| 10 | Load test at the documented profile | F-20 |
| 11 | CI verification and dependency/licence audit | F-18, F-19 |

## Acceptance criteria status

| Criterion | Status |
|---|---|
| Multi-user backend | `IMPLEMENTED`, `TESTED` in unit layer, `NOT VERIFIED` end-to-end (F-01) |
| Authentication / authorization | `IMPLEMENTED`, `TESTED` |
| Tenant isolation | `IMPLEMENTED`, `TESTED`; one admin bypass `OPEN` (F-02) |
| Zero opening balance, USD | `IMPLEMENTED`, `TESTED` |
| Leverage 1:300 | `IMPLEMENTED`, `TESTED` |
| Market orders | `IMPLEMENTED`, `TESTED` (unit, golden) |
| Pending orders (limit/stop) | `IMPLEMENTED`, `TESTED` (unit, golden) |
| SL / TP | `NOT IMPLEMENTED` (F-07) |
| Partial fills | `IMPLEMENTED`, `TESTED` |
| Partial close | `NOT IMPLEMENTED` (F-08) |
| Volume conversion | `IMPLEMENTED`, `TESTED` (unit) |
| Instrument specifications | `PARTIALLY IMPLEMENTED` (F-12) |
| Bid/ask execution sides | `IMPLEMENTED`, `TESTED` |
| PnL | `IMPLEMENTED`, `TESTED` (property) |
| Commission 40 USD/lot/side | `IMPLEMENTED`, `TESTED`; unsafe default `OPEN` (F-13) |
| Pending margin reservation | `IMPLEMENTED`, `TESTED` (unit) |
| Margin level / free margin | `IMPLEMENTED` (cushion multiples, not a NULL margin-level field) |
| Liquidation | `IMPLEMENTED`, `TESTED` (unit); `NOT VERIFIED` end-to-end |
| Double-entry ledger | `IMPLEMENTED`, `TESTED` (property) |
| Admin financial operations | `IMPLEMENTED`; tenant-path bypass `OPEN` (F-02) |
| Idempotency | `IMPLEMENTED` for ledger/admin, `NOT IMPLEMENTED` for orders (F-14) |
| Audit trail | `IMPLEMENTED`, `TESTED` |
| PostgreSQL production support | `IMPLEMENTED`, `NOT VERIFIED` (F-17) |
| Concurrent transaction safety | `PARTIALLY IMPLEMENTED`; single-writer design, no concurrency test executed |
| Restart recovery | `IMPLEMENTED`, `TESTED` (unit) |
| Market data health | `IMPLEMENTED`; readiness endpoint missing (F-10) |
| REST API | `IMPLEMENTED`; integration contract drift (F-01) |
| WebSocket security | `IMPLEMENTED`; `NOT VERIFIED` by a passing run |
| Docker build / Compose | `BLOCKED` (F-16) |
| Health checks | `PARTIALLY IMPLEMENTED` (F-10) |
| CI green | `CONFIRMED RED / HUNG` (F-18) |
| PostgreSQL real tests | `NOT VERIFIED` (F-17) |
| Concurrency tests | `NOT IMPLEMENTED` as a distinct suite |
| Load test | `NOT VERIFIED` (F-20) |
| Licence audit | `BLOCKED` — no grant (F-19) |
| Documentation matches code | `PARTIALLY`; this document plus the Phase 1 fixes |
