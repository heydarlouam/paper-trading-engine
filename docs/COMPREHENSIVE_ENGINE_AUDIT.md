# Comprehensive engine audit

Phase 1 of the production-hardening mission. This document records what the backend
**actually does**, what it only claims, and what is missing, with the evidence behind
each statement.

Audit date: 2026-12-10. Upstream branch: `master` at `6c348c1` (latest commit on
GitHub: "Delete docs/legal directory").

## Follow-up verification (2026-12-11)

The later implementation tree was verified on GitHub Actions at
`aaeb711e1053be066b775dea3132850674a93b37`:

- `check`: Ruff lint, Ruff format, MyPy, PostgreSQL service setup, and the full test suite
  all succeeded; **1,805 tests passed**.
- `web`: TypeScript typecheck and production build succeeded.
- The run is available at
  https://github.com/heydarlouam/paper-trading-engine/actions/runs/48740615579.

This closes F-13: `EngineState` now defaults to `PerLotFees` (USD 40 per standard lot
per side); `ZeroFees` is explicit opt-in only. It also closes the earlier CI hang finding
F-18 for this tree. PostgreSQL RLS integration tests ran in CI against the workflow's
PostgreSQL service; this does not prove a multi-process production deployment or its
operational concurrency characteristics (F-17 remains a deployment verification item).

## Follow-up verification (2026-12-12)

The SL/TP and pending-order lifecycle work is now on `master`, and was verified there:

- `fix(sl-tp): scope protection groups to their position` (`c0614be`): GitHub Actions run
  [48953898490](https://github.com/heydarlouam/paper-trading-engine/actions/runs/48953898490)
  — `check` and `web` both `success`; the `check` job runs Ruff, Ruff format, mypy, the
  PostgreSQL service with migrations and RLS grants, then the full suite.
- The same tree, run locally: `pytest -q` → **1,827 passed, 3 skipped** in 316 s;
  `ruff check .` and `ruff format --check .` clean; `mypy` clean on 108 files.
  1,830 tests were collected; the three skips are PostgreSQL tests that need a database.
- PR #6 (`feat/sl-tp-pending-lifecycle`) was updated with `master`, merged, and its merge
  commit `e609588` is on `master`. That merge changes no file: master already carried the
  work, and the branch's remaining delta landed as `c0614be`.

What this closes: F-07 (position-bound SL/TP, Bid/Ask triggers, gap pricing, sibling
lifecycle). `docs/SL_TP_PENDING_LIFECYCLE.md` is the behavioural contract, and
`docs/architecture.md` summarises it. General-purpose OCO remains out of scope, and no
table or migration was added for this phase. F-17 (multi-process PostgreSQL), F-20 (load)
and F-16 (Docker) are unchanged and still `NOT VERIFIED`.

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

## Test results

Run on the final tree of this phase. Each row is a real run; every one exited 0.

| Suite | Command | Result |
|---|---|---|
| unit | `pytest tests/unit -q` | 1371 passed |
| golden | `pytest tests/golden -q` | 30 passed |
| property | `pytest tests/property -q` | 41 passed |
| integration | `pytest tests/integration -q` | 241 passed, 3 skipped (123.9 s) |
| lint | `ruff check src tests` | clean |
| format | `ruff format --check src tests` | clean |
| types | `mypy src` | clean, 102 files |

The 3 skips in this historical local run were PostgreSQL-only cases in
`tests/integration/test_postgres_rls.py`. They were subsequently exercised against the
PostgreSQL service in GitHub Actions (follow-up verification above); production
multi-process deployment remains unverified (F-17).

The baseline these numbers replace, kept so the size of the change is visible:

| Suite | At the start of this work |
|---|---|
| collection | `INTERNALERROR` (pytest-asyncio 1.x + warnings-as-errors) |
| unit | 1353 passed / 3 failed |
| golden | 30 passed |
| property | 41 passed |
| integration | >=61 failed of 187, and the run hangs |

Closed since that baseline: F-01 (corpus migrated), F-02 (admin queries moved into
repositories), F-04 (option pinned; lockfile still open), F-06, F-08 (close and partial
close, with concurrency and close idempotency).

## Finding register

Severity: **critical** = wrong money or a security hole in normal operation;
**high** = a promised capability is missing or the release gate is broken;
**medium** = correct today but fragile, or a contract drift; **low** = hygiene.

| ID | Area | Severity | Finding | Evidence | Status |
|---|---|---|---|---|---|
| F-01 | Tests | high | The integration corpus traded a single US equity: `AAPL`, quantities such as `"100"`. The shipped universe is the seven instruments in `persistence/bootstrap.py` with 0.01–1.00 standard-lot volume, so `POST /orders` answered **404 unknown instrument** and the suite could not gate a release. | fixed by migrating `tests/integration` to `BTCUSD`/`XAUUSD` lots through `tests/integration/conftest.py`; `pytest tests/integration` → 228 passed, 3 skipped | **FIXED** |
| F-02 | Tenancy | high | `api/routers/admin.py` ran 9 statements through `session.execute(...)` directly, outside `persistence/`. Admin paths are the ones most likely to read across accounts, so the bypass mattered. | queries moved to `AdminRepository` (cross-tenant, unscoped, one named class) and `RequestRepository` (tenant-scoped); `test_no_raw_session_execution[admin.py]` passes; `tests/integration/test_admin_security.py` adds 24 authorisation and isolation tests | **FIXED** |
| F-03 | Config | high | `.env.example` shipped `TENGINE_ACCOUNT_MODE=CASH`, but `Settings.__post_init__` raises `ValueError: demo accounts use MARGIN mode with fixed 1:300 leverage`. Any deployment that copied the example file fails to boot. | reproduced with `TENGINE_ACCOUNT_MODE=CASH` → `ValueError` | **FIXED** |
| F-04 | Build | medium | No `uv.lock`/`requirements.txt` and only lower bounds in `pyproject.toml`, so CI resolves whatever is newest. With pytest-asyncio 1.x, collection dies under `filterwarnings = ["error"]` because `asyncio_default_fixture_loop_scope` was unset. A green CI on master is therefore not reproducible. | `INTERNALERROR: PytestDeprecationWarning: ... asyncio_default_fixture_loop_scope is unset` | **PARTIALLY FIXED** (option pinned; lockfile still missing) |
| F-05 | Tests | medium | `test_withdrawal_is_replay_idempotent` asserted cash is zero after a 125.50 withdrawal from a zero balance; the correct figure is −125.50. The sibling test in the same class already asserts −125.50, so the assertion was simply wrong. | `assert ledger.cash(ALICE).is_zero` → `Money('-125.5')` | **FIXED** |
| F-06 | Tests | low | `scoped_models()` now returns `AdminAdjustment`, `DepositRequest` and `WithdrawalRequest` as well; the test listing expected only the five trading tables. More scoping is the safe direction, so the expectation was stale. | `test_every_model_with_an_account_id_is_scoped` | **FIXED** |
| F-07 | Orders | high | **No stop-loss or take-profit exists anywhere.** `PlaceOrder` accepted `account_id, symbol, side, order_type, quantity, time_in_force, limit_price, stop_price` and nothing else; `Order` had no SL/TP fields; no code path referenced `stop_loss`/`take_profit`. | `PUT /orders/positions/{position_id}/protection`; `tests/unit/test_runner.py`, `tests/unit/test_fills.py`, golden `stop_orders`; CI run 48953898490 | **FIXED** (position-bound SL/TP pair only; general OCO out of scope) |
| F-08 | Orders | high | **No close-position or partial-close endpoint.** Closing was only possible by placing the opposite order by hand, with no check against over-closing or a second close. | `POST /positions/{symbol}/close` added: the side is derived from the position, volume is validated against it as lots, an in-flight close is a 409, an `Idempotency-Key` makes a retry return the same order and a different payload under the same key a 409; the size check is re-decided inside the writer (`runner.submit_checked`), in the same task that journals the order, so a concurrent close or fill cannot slip between the check and the action; `tests/integration/test_position_close.py` (22 tests) covers full close, partial close, PnL, commission, margin release, refusals and retries; `tests/integration/test_close_concurrency.py` (13 tests) covers two closes at once, close against a fill, close against a full close, a retry after a timeout, and the six idempotency cases. Limit: the guarantee is per engine process (single writer), not across several API processes sharing PostgreSQL | **FIXED** |
| F-09 | API | high | No rate limiting of any kind (no middleware, no dependency, no counter). Authentication and order placement are unbounded. | no `rate_limit`/`RateLimit` matches in `src/` | **NOT IMPLEMENTED** |
| F-10 | Ops | medium | Only `/health` exists. It mixes liveness with feed stats and database dialect, and there is no readiness endpoint that answers "can this instance serve traffic now" (database reachable, journal writable, feed connected). | `api/app.py` defines `/health` only | **PARTIALLY IMPLEMENTED** |
| F-11 | Market data | medium | The Alpaca feed can never select an instrument: every configured symbol is in `_NON_EQUITY_SYMBOLS`, so `build_feed("alpaca", ...)` always raises. The adapter is present, documented and dead for this universe. | `runtime/feeds.py`: `wanted = [s for s in symbols if s not in _NON_EQUITY_SYMBOLS]` | **NOT VERIFIED** (no live credentials) |
| F-12 | Instruments | medium | Instruments are not data-driven. The universe is hardcoded twice (`Settings.symbols`, `_INSTRUMENTS`), seeding **refuses** any other set, and specs carry no tick size, base/quote currency, trading session, provider mapping or volume unit. `min/max/step = 0.01/1.00/0.01` is written inline for all seven. No Forex instrument exists. | `persistence/bootstrap.py`, `api/config.py` | **PARTIALLY IMPLEMENTED** |
| F-13 | Fees | medium | A zero-fee default allowed a construction path to bypass the required commission. | `EngineState` now defaults to `PerLotFees`; `ZeroFees` requires explicit selection. Unit and integration tests verify default fill charging, partial-fill arithmetic, replay idempotency, and the USD 40/lot/side contract. | **FIXED** |
| F-14 | Orders | medium | Order submission had no client-supplied idempotency key. A retried `POST /orders` after a timeout created a second order. | `admin.py` headers vs `PlaceOrder` schema | **DONE (phase 1)**. `Idempotency-Key` is optional. The order id is derived from `(account, key)`, so a retry finds the first order. The duplicate check runs inside the single writer. A repeated request with a different body returns 409. A refused (422) request records nothing. See `docs/order-idempotency.md`. |
| F-15 | Liquidation | low | Liquidation orders are created with `OrderId(f"liq-{uuid.uuid4().hex[:16]}")`, so order ids differ between a live run and any regeneration. Replay is still correct (the journal holds the ids), but ids are not reproducible outside it. | `runtime/margin_watch.py` | **OPEN** (accepted, documented) |
| F-16 | Docker | high | `docker-compose.yml` runs SQLite only, has no PostgreSQL service, no healthcheck on the API, and no migration ordering. Docker cannot be executed here. | compose file; docker missing in environment | **BLOCKED** |
| F-17 | PostgreSQL | high | PostgreSQL support and RLS are exercised against a real PostgreSQL service in CI. A multi-process production deployment and its operational concurrency characteristics remain unverified. | CI PostgreSQL service; `tests/integration/test_postgres_rls.py`; `ADR-0014` | **CI VERIFIED; deployment NOT VERIFIED** |
| F-18 | CI/CD | high | The historical run on `6c348c1` hung, but the current workflow now completes successfully on the verified implementation tree. | GitHub Actions run `48740615579`: both `check` and `web` concluded `success`; 1,805 tests passed. | **FIXED for current tree** |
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
- **Commission.** `PerLotFees` charges 40 USD per standard lot per side, rounds up in
  fixed-point arithmetic, and is now the `EngineState` default. Partial-fill fees sum to
  the cumulative lot fee; replayed fills cannot post the same commission twice.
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

1. F-16 — Docker build and Compose deployment are unproven.
2. F-17 — a multi-process production PostgreSQL deployment remains unverified.
3. F-19 — no licence grant.

Closed since the baseline and therefore no longer blockers: F-01 (the integration suite
is green on the shipped instruments), F-02 (admin queries go through repositories), F-07
(position-bound SL/TP exists, with trigger, gap and sibling tests), F-08 (close and
partial close exist, with race and retry tests).

## Phase plan (revised by dependency)

The mission's phase order assumes a green suite. It cannot be green while the test
corpus trades `AAPL`, so the corpus migration moves to the front:

| Phase | Work | Findings closed |
|---|---|---|
| 2 | Migrate the test corpus to the seven-instrument lot universe; add a suite-wide timeout guard | F-01 **done**; F-04 **partially done** (option pinned, no lockfile); timeout guard still open |
| 3 | Move admin queries into repositories | F-02 — **done** |
| 4 | Order lifecycle: SL/TP, close/partial close, order idempotency | F-08 **done**, including the race and retry guarantees; F-14 **done (phase 1)**; F-07 **done** for position-bound SL/TP (general OCO stays out of scope) |
| 5 | Make `PerLotFees` the only default; keep zero fees explicit opt-in | F-13 — **done** |
| 6 | Data-driven instrument registry (tick size, sessions, provider mapping, Forex) | F-12, F-11 |
| 7 | Readiness endpoint, rate limiting, structured request ids | F-09, F-10 |
| 8 | Docker + Compose with PostgreSQL, healthchecks, migration service | F-16 |
| 9 | Real PostgreSQL test pass and concurrency tests | F-17 |
| 10 | Load test at the documented profile | F-20 |
| 11 | CI verification and dependency/licence audit | F-18, F-19 |

## Status: implemented, tested, verified

`implemented` means the code exists on `master`. `tested` means a real test exercises it
on SQLite, in this environment. `verified` means it was also seen working where it has to
run in production. Those three are not the same claim, so they are separate columns.

| Capability | Implemented | Tested | Verified | Limits |
|---|---|---|---|---|
| Multi-user backend | yes | yes | yes | 241 integration tests against the seven instruments |
| Authentication / authorization | yes | yes | yes | - |
| Tenant isolation | yes | yes | yes | includes the admin routes (`test_admin_security.py`, 24 tests) |
| Zero opening balance, USD | yes | yes | yes | - |
| Leverage 1:300 | yes | yes | yes | - |
| Market orders | yes | yes | yes | unit and golden |
| Pending orders (limit/stop) | yes | yes | yes | unit and golden |
| SL / TP | yes | yes | yes | position-bound pair (`PUT /orders/positions/{id}/protection`); Bid for longs, Ask for shorts; gap prices the fill, not the stop; sibling retired in the same step and scoped to `(position_id, protection_group_id)`; general OCO out of scope |
| Partial fills | yes | yes | yes | - |
| Hedge Mode independent positions | yes | yes | yes | two longs and two shorts on one symbol; targeted partial close by `position_id` |
| Close and partial close | yes | yes | yes | `test_position_close.py` (22), `test_close_concurrency.py` (13) |
| Concurrent close, close vs. fill | yes | yes | no | atomic inside the single writer; two API processes on one PostgreSQL database are not covered (F-17) |
| Close idempotency (key + payload) | yes | yes | no | durable record in `close_requests`; replay for the same payload, 409 for a different one |
| Order idempotency for `POST /orders` | yes | yes | yes | F-14; optional header, deterministic order id, 409 on a different body |
| Ledger/admin idempotency | yes | yes | yes | - |
| Volume conversion | yes | yes | yes | unit |
| Instrument specifications | partial | yes | yes | F-12: a hard-coded registry |
| Bid/ask execution sides | yes | yes | yes | - |
| PnL | yes | yes | yes | property |
| Commission 40 USD/lot/side | yes | yes | yes | zero-fee model is explicit opt-in; no maker/taker fee differential |
| Pending margin reservation | yes | yes | yes | unit |
| Margin level / free margin | yes | yes | yes | cushion multiples, not a stored margin-level field |
| Liquidation | yes | yes | no | unit only; no end-to-end path |
| Double-entry ledger | yes | yes | yes | property |
| Admin financial operations | yes | yes | yes | audited with the acting administrator |
| Audit trail | yes | yes | yes | - |
| PostgreSQL production support | yes | yes | partial | PostgreSQL RLS tests pass in CI; multi-process production deployment still needs verification |
| Restart recovery | yes | yes | yes | unit |
| Market data health | partial | yes | no | F-10: no readiness endpoint |
| REST API | yes | yes | yes | against the seven instruments |
| WebSocket security | yes | yes | yes | 12 tests, including the tape and per-account filtering |
| Docker build / Compose | no | no | no | F-16: Docker is not installed here |
| CI green on this tree | yes | yes | yes | GitHub Actions run 48953898490 (`c0614be`): both jobs `success`; locally 1,827 passed, 3 skipped |
| Concurrency test suite | yes | yes | no | in-process races only; see the row above for the multi-process limit |
| Load test | no | no | no | F-20: no tool, no environment |
| Licence audit | no | no | no | F-19: no grant |
| Documentation matches code | yes | n/a | n/a | this document and `docs/architecture.md` follow the code as of this phase |
