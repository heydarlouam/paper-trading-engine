# ADR-0017: Linear USD-settled perpetual contracts

**Status:** Accepted for product direction; parameter schedules remain configurable.

## Context

The engine already has a deterministic event-sourced execution core, a double-entry
ledger, independent Hedge Mode positions, quote-driven fills, account valuation, and a
margin-call/liquidation monitor. Those capabilities are a useful foundation, but they
do not by themselves make the product a Futures/Perpetual exchange.

The product is a virtual-funds trading venue. It must not simulate real-money custody,
payment rails, or trader-initiated cash deposits and withdrawals. Admin-issued demo
credits remain auditable test funding, not payment transactions.

The seven existing instruments are part of the product contract and must be preserved:
BTCUSD, ETHUSD, XAUUSD, XAGUSD, UKOIL, USOIL, and US30.

## Decision

Evolve the existing engine into a **linear, USD-settled perpetual paper exchange**.
Do not replace the synchronous engine core, event journal, matching engine, fixed-point
money, or double-entry ledger. Extend them through versioned domain events and
rebuildable projections.

### Contract and position model

- All seven instruments remain available under their existing symbols and contract-size
  definitions.
- Contract metadata must explicitly declare contract type, settlement/collateral
  currency, contract multiplier, tick size, quantity step, minimum/maximum quantity,
  maximum leverage, and margin/risk tier.
- The initial product contract is linear and USD-settled. Inverse contracts and
  multi-collateral portfolios are out of scope until separately approved.
- Hedge Mode remains the only position mode. Long and Short legs are independent;
  opening an opposite-side order never implicitly closes or nets a position.
- Orders retain MARKET, LIMIT, STOP, and STOP_LIMIT. A closing order must identify its
  position and be reduce-only. Protective orders remain position-bound.
- The UI and API must distinguish opening exposure from reducing exposure.

### Price model

The exchange must expose three distinct prices:

1. **Last Price**: the latest eligible trade print; used for chart/tape display and
   never treated as the sole risk price.
2. **Index Price**: a reference value derived from configured external market sources
   for an instrument. Its composition, source weights, freshness limits, and fallback
   policy are instrument configuration, not browser logic.
3. **Mark Price**: the server-calculated fair-value reference used for unrealised PnL,
   margin monitoring, liquidation checks, and displayed liquidation estimates.

A missing or stale Index/Mark Price must be surfaced explicitly. The engine must not
silently substitute Last Price or entry price and then present the result as a fresh
exchange mark. Any conservative fallback used for risk must be explicit, observable,
and tested.

### Margin model

- Support **Cross** and **Isolated** margin modes.
- Cross margin is account-level: eligible wallet equity and unrealised PnL support the
  account's cross positions, subject to the configured risk policy.
- Isolated margin is position-level: the position has an explicitly allocated margin
  balance, and its loss/liquidation calculation must not consume unrelated positions'
  isolated margin or silently borrow cross collateral.
- Leverage is a risk parameter bounded by instrument configuration and maintenance
  tiers. The existing fixed 1:300 policy is not assumed to be the final exchange policy.
- Initial margin, maintenance margin, available balance, used margin, unrealised PnL,
  margin ratio, and liquidation state are server-calculated fixed-point values.
- Liquidation price is a derived estimate for each open position. Cross liquidation
  estimates must state that other positions and account equity can move the actual
  trigger; isolated estimates use that position's isolated collateral and tier.
- Liquidation remains an ordinary journalled, reduce-only execution through the existing
  runner, matching and ledger path. No direct mutation of positions is allowed.

### Funding

- Funding is a first-class periodic settlement, not a display-only rate.
- Each instrument has an explicit configurable funding interval, next settlement time,
  rate limits, premium/index methodology, and enablement state. No interval or rate is
  guessed in application code.
- Funding calculations use the instrument's configured mark/notional convention,
  position direction, and a deterministic settlement timestamp supplied to the domain
  operation.
- A positive rate means Long pays Short; a negative rate means Short pays Long. The
  sign convention is part of the API and UI contract.
- Every settlement emits a versioned journal event and balanced double-entry ledger
  postings. It is idempotent by instrument and settlement timestamp, survives restart,
  and is reproducible by journal replay.
- Funding must be included in wallet/equity reconciliation and per-position/account
  realised PnL history. It must never be applied only in a frontend projection.
- Instruments with no validated funding configuration remain funding-disabled rather
  than receiving an invented rate or schedule.

### Wallet and accounting

- The trader-facing account exposes virtual wallet balance, available balance, used
  margin, initial margin, maintenance margin, unrealised PnL, realised trading PnL,
  fees, and cumulative funding paid/received.
- Ledger postings remain the accounting source of truth. Balance fields in API
  responses are projections derived from ledger, positions, marks, reservations, and
  funding events.
- Trading fees and funding are separate ledger categories and separate history rows.
- Admin demo-credit/debit operations remain audited with actor, reason, and idempotency.
  No real-money deposit, withdrawal, custody, or payment-provider flow is part of this
  product.

### API and UI

The API must provide server-derived contract metadata, Last/Index/Mark prices, funding
rate and next settlement, margin mode, leverage, position margin, liquidation estimate,
wallet summary, and order/position/funding history.

The trading screen must clearly present the selected contract, Long/Short action,
Cross/Isolated mode, leverage, order type, available balance, estimated initial margin,
Mark Price, Index Price, funding rate/countdown, open positions, and working orders.
The account panel must refresh from server valuation events; the browser must not
reimplement financial calculations.

The admin console must configure demo credits and contract/risk/funding parameters with
validation and an audit trail. Configuration changes must not rewrite historical
settlements or silently alter an existing position's recorded terms.

## Migration and compatibility

- Preserve the existing seven symbols, order/fill history, ledger history, Hedge Mode
  position identity, and event replay compatibility.
- New journal events require explicit versioning or backward-compatible decoding.
- Existing accounts and positions must be migrated with deterministic defaults and
  without fabricating funding history.
- Existing accounts may begin in Cross mode with their current margin policy during
  migration. Isolated mode must not be enabled until its allocation, release, and
  liquidation invariants are implemented and tested.
- Funding remains disabled for an instrument until its schedule and reference-price
  inputs are configured and validated.
- Existing admin demo balances remain virtual credits; legacy deposit/withdrawal
  request surfaces must be reviewed and relabelled or removed from trader UX so they
  cannot be mistaken for real payment rails.

## Delivery sequence

1. Contract metadata and this domain contract; reconcile docs with actual margin and
   reservation behaviour.
2. Independent Index/Mark price pipeline with freshness, source policy, replay, and
   stale-data tests.
3. Cross/Isolated margin accounting, per-position liquidation estimates, and tiered
   maintenance requirements.
4. Funding-rate calculation, deterministic settlement events, ledger postings, and
   replay/idempotency tests.
5. API projections and real-time account/position valuation for the full perpetual
   lifecycle.
6. Futures trading UI and admin configuration.
7. End-to-end, multi-account, restart/replay, failure-mode, and load acceptance.

A phase is complete only when its domain invariants, integration tests, API contract,
and user-facing behaviour agree. Documentation alone is not acceptance.

## Acceptance invariants

1. All seven existing instruments remain tradable with exact contract metadata.
2. Last, Index, and Mark Price are distinct fields with documented source and freshness.
3. Unrealised PnL and liquidation monitoring use Mark Price, never a browser estimate.
4. Cross and Isolated collateral are accounted for independently and cannot be mixed
   accidentally.
5. Long and Short positions remain independent under Hedge Mode.
6. Funding settlement is balanced, idempotent, replayable, and attributed to the
   positions/accounts that paid or received it.
7. Wallet, available balance, margin, fees, funding, realised PnL, and unrealised PnL
   reconcile against the ledger and open positions.
8. A reduce-only close or liquidation cannot reverse its target position.
9. Stale or missing reference prices are visible and cannot silently produce a false
   healthy margin state.
10. No trader-facing workflow represents virtual demo credits as real deposits or
    withdrawals.
