# TEngine Full Rebuild Plan

## Purpose

Rebuild TEngine into a coherent, dependable, production-oriented **multi-tenant CFD demo broker**. This is a staged architectural and product rebuild, not a rewrite that discards working foundations. The accepted product contract remains binding: customers trade virtual capital against external executable Bid/Ask quotes; customer orders never match each other; no real-money custody, payment rails, or external broker routing.

## Non-negotiable invariants

1. Preserve deterministic, synchronous `EngineState.apply(event)` and the single-writer runtime boundary.
2. The append-only journal remains the source of truth; recovery must reproduce engine and ledger state exactly.
3. All financial arithmetic remains fixed-point/exact. No floats in execution, ledger, PnL, or risk decisions.
4. Only fresh executable Bid/Ask quotes may fill, value, trigger protection, or close positions. Trade prints and midpoint are informational only.
5. Long exits/marks use Bid; short exits/marks use Ask. Market Buy opens at Ask; Market Sell opens at Bid.
6. Hedge positions remain independently addressable. Every reduction identifies its target position and cannot exceed unreserved remaining quantity.
7. SL/TP/manual close alternatives must never double-consume a position. Partial fills, cancel/replace, reconnect, and restart must preserve protection correctly.
8. Tenant isolation fails closed at every API, query, websocket, admin, and background-task boundary.
9. Client applications display server-authoritative financial state; they do not independently calculate balances, margin, PnL, or execution outcomes.
10. No destructive database/journal reset, force-push, or master mutation as part of routine rebuild work.

## Workstreams and sequence

### 0 — Baseline and architecture inventory
- Record current master SHA, migrations, public API contracts, runtime wiring, feature flags, deployment topology, and CI commands.
- Classify code as active CFD path, compatibility/legacy, or test-only.
- Build a requirements-to-code-to-test traceability matrix.
- Identify all unfinished branches and recover useful changes without blindly merging stale branches.
- Deliverable: this plan plus an auditable baseline report. No production behavior changes in this phase.

### 1 — Trading lifecycle correctness (first implementation priority)
- Reconcile the unmerged manual-close/protection lifecycle work against current master.
- Specify state transitions for entry, partial fill, amend, cancel, manual reduce/close, SL, TP, stop-out, and restart.
- Enforce per-position close reservations and OCO/protection-group semantics atomically inside the single writer.
- Add adversarial tests: simultaneous close requests, quote capacity smaller than close size, repeated partial fills, cancel/fill races, stop gap, stale quote, duplicate idempotency key, crash/replay at every durable boundary.
- Verify ledger, position quantity, working-order leaves, and protection quantities remain mutually consistent.
- Update architecture and API docs alongside code.

### 2 — Broker risk and margin policy
- Define a broker-configurable policy: leverage, initial margin, maintenance/stop-out threshold, permitted instruments, max order size, max gross exposure, and account-level limits.
- Add pre-trade buying-power checks using fresh marks and exact calculations.
- Define whether pending orders reserve margin and implement one consistent reservation model.
- Make order acceptance/rejection durable and replay-safe; a refused order must never reappear after recovery.
- Define behavior for missing/stale marks, quote gaps, hedged exposure, fees, and partial fills.
- Stop Out must be configurable, deterministic, auditable, and execute only at fresh close-side quotes.
- Add boundary/property/integration tests and document demo-vs-real-broker semantics.

### 3 — Market data reliability
- Harden BiQuote negotiation, handshake, subscription, heartbeat, reconnect, backoff, and health reporting.
- Introduce explicit separation between arrival time and provider/event time before any historical backfill is added.
- Backfill historical ticks/candles into history-only storage; never let delayed history refresh live quote freshness or trigger executable fills.
- Deduplicate and order history deterministically; define gap windows and provider outage behavior.
- Add historical OHLC API and chart pagination while keeping live candles separate and correctly merged.
- Surface feed age, last successful tick, reconnect count, and history-gap status.
- Keep provider depth assumptions explicitly labelled as simulation capacity, never real liquidity.

### 4 — Ledger, account, and reporting integrity
- Trace every balance movement to append-only ledger postings and idempotent source events.
- Prove realised PnL, unrealised PnL, fees, cash, equity, used/free margin, and margin level against independent calculations.
- Ensure trade history aggregates complete position lifecycles, including partial entries/exits and fees.
- Add reconciliation diagnostics and repair/rebuild procedures for projections without editing journal history.
- Verify funding remains virtual and clearly labelled.

### 5 — API, identity, and tenant security
- Inventory every route, websocket message, admin action, export, and background job for tenant scope.
- Enforce authentication, authorization, idempotency, rate limits, payload limits, and safe error contracts.
- Add cross-tenant negative tests for REST, websocket subscriptions, trade history, account summaries, and admin operations.
- Ensure admin privileges and demo-credit adjustments are audited and cannot be invoked by ordinary users.
- Publish versioned API contracts and compatibility rules.

### 6 — Terminal and user experience
- Rebuild the customer terminal around the actual broker workflow: quote, order ticket, open positions, pending orders, protection editor, account valuation, and closed-trade history.
- Show quote freshness and execution-side prices clearly; disable unsafe actions when quotes are stale.
- Keep server authoritative state and reconcile optimistic UI changes with durable API/WebSocket events.
- Add responsive layouts and accessibility; mobile web first, native mobile only after API contracts stabilize.
- Rebuild the admin console around audited user, instrument, risk-policy, and virtual-credit operations.
- Remove or clearly quarantine exchange concepts that contradict the CFD demo-broker model.

### 7 — Operations, deployment, and resilience
- Define supported deployment topology and single-writer constraints for SQLite and PostgreSQL.
- Validate migrations, backup/restore, journal durability, startup readiness, shutdown, and recovery.
- Add structured logs, metrics, tracing/correlation IDs, feed health, queue depth, journal lag, and risk/ledger alerts.
- Run load, soak, crash, restore, and multi-tenant isolation tests at explicit acceptance targets.
- Document secrets, rotation, backups, restore drills, incident response, and rollout/rollback.
- Do not claim production readiness until operational acceptance criteria pass.

## Definition of done

A workstream is complete only when:
- implementation and API/data contracts are reviewed;
- unit, property, integration, recovery, and relevant frontend tests pass;
- documentation and migration/rollback notes are updated;
- CI passes on its PR head;
- no unexplained regression or unresolved high-severity review finding remains;
- merge is verified against the expected base SHA.

## Execution rules

- Work in small, reviewable feature branches based on current master.
- Do not merge the old `fix/manual-close-protection-lifecycle` branch wholesale; port behavior selectively and test it against current code.
- Do not add a second writer, silently switch market-data providers, or enable peer matching.
- Do not make schema-breaking changes without a migration, compatibility plan, and recovery test.
- Keep legacy options/exchange code out of the active CFD path unless an explicit product decision changes scope.
- For each completed workstream, report changed files, tests, CI run, risks, and the exact point at which commit/push or merge is appropriate.

## Immediate next actions

1. Complete the current-master baseline and map the stale protection branch's intent to current code.
2. Port the lifecycle behavior into this rebuild branch in isolated commits.
3. Run focused tests, then the complete backend and web CI suite; fix failures before opening a PR.
4. Start the configurable margin-policy work only after close/protection invariants are green.
