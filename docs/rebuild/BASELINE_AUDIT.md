# Baseline Audit — 2026-12-14

## Scope and method

This audit reads the current `master` implementation and documentation. It is a baseline for the staged rebuild, not a production certification. The inspected areas include README/product contract, architecture and data caveats, risk policy/monitor, margin watcher, order and portfolio API routes, load-test guide, and environment example.

Baseline master observed: `ac59ccc24552f59504c25a79197b458690dad857`.

## Confirmed foundations to preserve

- Accepted product is a multi-tenant CFD demo broker, not a peer-matching exchange.
- Runtime is designed around a deterministic synchronous engine and a single async writer.
- Journal/replay and double-entry ledger are core integrity mechanisms.
- Bid/Ask execution semantics are documented and implemented as the executable market contract.
- Hedge positions have stable position identity; close APIs target positions and use idempotency keys.
- Risk policy is represented by fixed-point rates and maintenance-based margin states.
- Margin watcher defers forced close if any position mark is stale and rechecks quote/position state inside the writer.
- Read and order-write load-test harnesses exist, but documentation explicitly says they do not prove feed fanout, recovery, or production capacity.

## Findings requiring rebuild attention

### P0 — Documentation and runtime policy disagree

The README and `docs/data-caveats.md` describe Stop Out as occurring only when Equity becomes negative. The inspected `RiskPolicy`, `assess()`, and `MarginWatch` implement maintenance-requirement thresholds, including a configurable liquidation cushion (default 50% of maintenance requirement), with negative equity also liquidating. `docs/architecture.md` also contains wording that may not match the current code. This is a customer-facing financial contract discrepancy. Before changing behavior, establish one canonical policy, verify tests, then align all docs/API/UI copy to it.

### P0 — Environment example does not fully describe the selected feed

README and architecture identify BiQuote as the selected primary live feed and mention `TENGINE_FEED=biquote`; `.env.example` lists only `none | synthetic | binance | alpaca` and omits BiQuote-specific configuration. Operators following the example may not be able to configure the documented product feed correctly. Reconcile config parser, adapter requirements, example, deployment docs, and health reporting.

### P1 — Pre-trade risk contract needs an end-to-end audit

The README's honest limitations say new orders are not rejected by a pre-trade buying-power check and working orders do not reserve margin. The current risk policy and margin state machine exist, but that alone does not prove a complete order admission policy. Trace every order path (market, pending, amend, reduce-only close, admin/system orders) through RiskGate and verify risk-increasing vs risk-reducing classification, reservation accounting, replay behavior, and error semantics. Do not enable a gate until these are consistent.

### P1 — Close/protection lifecycle needs race and replay proof

The old `fix/manual-close-protection-lifecycle` branch is 10 commits ahead and 36 behind current master, so wholesale merge is unsafe. Its intended behavior covers protection-group alternatives and partial manual closes. Re-implement or selectively port against current master, with tests for simultaneous closes, partial fills, cancel/fill races, stop triggers, and crash recovery.

### P1 — Historical data gap remains

The data caveats state that the chart uses quotes from the current client session and does not serve historical chart backfill. The previously reviewed BiQuote adapter reconnects and resubscribes but does not restore missed historical intervals. Introduce a separate history-only pipeline with explicit event-time vs receive-time semantics; historical rows must never refresh live freshness or trigger fills.

### P1 — Production capacity is not established

The load-test guide provides useful initial thresholds for 1,000 read VUs and a separate order-write profile, but explicitly excludes feed fanout, process restart, in-flight financial recovery, and failover. No production capacity claim should be made until those profiles are executed on a representative isolated deployment and recorded.

## Immediate corrective sequence

1. Decide and document the canonical Stop Out policy from the actual intended product behavior; reconcile implementation, API output, README, architecture, data caveats, and UI labels.
2. Reconcile BiQuote config/docs and verify startup/readiness behavior with missing/invalid feed configuration.
3. Port protection lifecycle behavior to the rebuild branch and prove partial close, concurrency, and replay invariants.
4. Specify and implement pre-trade margin/reservation semantics, including pending-order amendments and risk-reducing exceptions.
5. Add history-only backfill and chart history without contaminating executable live quotes.
6. Add full operational acceptance evidence for restart, restore, feed recovery, tenant isolation, and load.

## Guardrails

- No changes to master during this rebuild.
- No deleting or resetting journal/database state.
- No blind merge of the stale protection branch.
- Every behavior change requires tests and matching docs.
- Green CI is necessary but not sufficient for production readiness.
