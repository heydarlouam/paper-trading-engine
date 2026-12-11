# ADR-0015: Independent hedge positions as the exchange account model

**Status:** Accepted · implemented; domain, integration, migration, and CI tests pass.

## Context

The current portfolio model is netted per `(account_id, instrument_id)`. The in-memory `PortfolioState` stores one signed quantity and one cost basis for that key, and the SQL `positions` projection uses the same two-column primary key. A buy and a sell on the same instrument therefore reduce, close, or flip one aggregate position.

This describes the pre-cutover model that motivated the ADR. The live Bookkeeper now
switches at the durable `HedgeModeActivated` event and applies all new fills to
independent position IDs.

The close API also identifies a position by symbol and account, derives the opposite side from that aggregate quantity, and prevents more than one working close for that aggregate. This is coherent netting behaviour, but it cannot represent simultaneous independent long and short positions.

The venue must operate as a virtual-funds exchange. It must not expose real-money deposits, withdrawals, custody, or payment rails as trader features. Existing admin-issued demo funding and the double-entry ledger remain auditable simulation mechanisms.

## Decision

Adopt **Hedge Mode** as the sole trader position model. There is no user-selectable Net/Hedge toggle.

### Position identity and lifecycle

- Every independently opened position has a stable, globally unique `position_id`.
- A fill that opens exposure creates a new position, even when the account already has positions in the same instrument or in the opposite direction.
- A position is identified by account, instrument, side, and its own ID; the authoritative identity is `position_id`.
- A position may be increased only when an order explicitly targets that position. Ordinary BUY/SELL orders open independent positions and never silently net against an opposite position.
- A close request targets `position_id`, derives the opposite side server-side, and cannot affect any other position.
- Partial closes reduce only the selected position. Full closes terminate it. A close larger than that position's remaining quantity is rejected.
- Working close quantity is reserved per position, not per symbol or account.
- Position history is retained. Closed positions are not deleted.

### Orders and execution

- MARKET, LIMIT, STOP, and STOP_LIMIT remain order types in one OMS and one matching engine.
- Multiple orders may coexist for the same account and symbol, including repeated BUY and SELL orders.
- Opening orders have no implicit position target. Closing orders carry an explicit target `position_id` and a reduce-only invariant.
- Triggering a pending order opens a new position unless it explicitly targets an existing position for reduction.
- Partial fills are attributed deterministically to the order and target position; a closing order may never reverse its target position.
- Internal price-time matching remains opt-in through `TENGINE_INTERNAL_MATCHING`; it changes only the liquidity source, never the position model. Hedge Mode is always active. `EngineState` defaults to `NoCrossing`, and callers must explicitly select `PriceTimeMatcher` to enable peer matching.

### Accounting and risk

- Fills and ledger entries remain append-only sources of truth; position rows remain rebuildable projections.
- Every fill, fee, realized PnL amount, and cost-basis release is attributed to the exact position it changes.
- Account equity and cash remain account-wide. Unrealized PnL, exposure, and maintenance are calculated per position and aggregated for account risk.
- Hedge legs are not silently netted for exposure or margin. Until an explicit, tested hedge-offset policy is approved, risk uses conservative gross exposure across open long and short legs.
- Insufficient buying power rejects an opening order before acceptance. A reduce-only close remains available when risk controls block new exposure.
- All amounts and quantities retain fixed-point arithmetic. The browser displays server-calculated values and never calculates financial truth.

### API and UI contract

- Position list responses include `position_id`, side, remaining quantity, entry/cost data, mark, unrealized PnL, realized PnL, fees, and lifecycle status.
- Close API is position-addressed (`POST /positions/{position_id}/close`). For backward compatibility, a symbol is accepted only when it resolves to exactly one open position; ambiguous symbols return `409` and require `position_id`.
- Open positions, pending orders, order history, fills, and closed-position history are distinct views backed by the same account and ledger.
- The order ticket permits repeated BUY/SELL submissions without replacing prior orders.
- The UI labels all funds as virtual/demo funds.

## Migration and compatibility

- Do not reinterpret existing netted position rows as multiple hedge positions.
- Existing fills and ledger entries remain unchanged and auditable.
- The migration deterministically carries one legacy position per `(account_id, instrument_id)` into a stable generated ID and direction from its signed quantity. Existing fills and ledger entries are not rewritten; the cutover event controls replay semantics.
- Existing historical closed trades cannot be reconstructed as independent positions from the current aggregate cache alone. They remain in immutable fill/ledger history; only the currently open net position is carried forward as one legacy hedge leg. Legacy working orders are cancelled at cutover because their old commands have no unambiguous reduce-only target.
- Added an expand migration with `hedge_positions` keyed by `position_id`, position IDs on orders/fills/close requests, and tenant RLS. The legacy `positions` table is retained as a compatibility projection; no historical orders, fills, or ledger rows are deleted.
- Journal event codec changes must remain replay-compatible. New event fields require explicit versioning or backward-compatible defaults and replay tests against pre-migration journals.

## Implementation progress

- [x] Add an isolated domain projection keyed by stable position identity, with separate
  long/short legs, per-opening-order accumulation, targeted reductions, and no-flip close
  guards.
- [x] Add domain tests for independent long/short legs, multiple same-side openings,
  partial fills, targeted close isolation, invalid close rejection, and closed-position
  retention.
- [x] Carry position identity through order commands, fills, journal replay, and SQL read
  projections; opening fills use order ID, reduce-only fills use the targeted position ID.
- [x] Migrate risk, gross exposure, margin requirements, and liquidation to per-position
  exposure.
- [x] Add position-addressed close API, position-specific pending-close reservations, and
  durable close idempotency keyed by position.
- [x] Migrate trader position list and close controls to stable position IDs.
- [x] Verify two independent longs and two independent shorts on one symbol, then partially
  close one by `position_id` without changing the other three positions.

The live Bookkeeper switches at a durable `HedgeModeActivated` journal event. Historical
journal events replay through the legacy netted projection; the cutover copies each
surviving net position into one stable `legacy:{account}:{instrument}` hedge leg. New
fills then use independent position IDs. The legacy projection remains as a
compatibility/read-only aggregate and is not used for new financial calculations.

## Acceptance invariants

1. One account can hold at least two longs and two shorts on the same instrument simultaneously.
2. Opening an opposite-side order never changes an existing position unless it explicitly targets that position.
3. Closing one position changes only that position; all other hedge legs are byte-for-byte unchanged.
4. Two concurrent close requests cannot close more than the selected position's remaining quantity.
5. Every fill maps to exactly one order and, when position-affecting, exactly one position.
6. Partial fills and partial closes preserve exact quantity, cost basis, fee, and realized-PnL reconciliation.
7. Account-wide ledger debits equal credits; cash/equity/risk reconcile with the sum of position valuations.
8. MARKET, LIMIT, STOP, and STOP_LIMIT all obey the same opening/closing semantics.
9. Tenant isolation and admin visibility remain intact.
10. Existing event journals and user histories remain readable; no physical deletion of historical orders, fills, or closed positions.

## Explicitly out of scope for this ADR

- Defining the precise semantics of the labels `CVD-safe` and `Classic`. They are not present as domain modes in the inspected engine source. They must be mapped to a documented execution/analytics distinction before either label is exposed as a user-selectable mode.
- Changing external market-data providers or inventing order-book depth not supplied by the feed.
- Real-money deposits, withdrawals, settlement, or custody.
