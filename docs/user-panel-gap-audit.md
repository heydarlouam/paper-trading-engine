# User panel gap audit

Audit target: `feature/hedge-mode-exchange-core` after user-center, event-sourced order amendment, and Hedge Mode runtime integration.

This audit distinguishes backend capability from actual trader-facing UI. A route being present does not mean the user can use it from the web panel.

## Findings

| Capability | Backend | Trader web panel | Finding |
|---|---|---|---|
| Deposit request | Implemented: `POST/GET /accounts/{account_id}/deposits` in the user financial router | Added | User Center submits virtual-funds requests and displays request status/history. |
| Withdrawal request | Implemented: `POST/GET /accounts/{account_id}/withdrawals` in the user financial router | Added | User Center submits virtual-funds requests and displays request status/history. |
| Admin deposit/withdrawal decisions | Implemented under `/admin/*` | Admin UI exists | Keep decisions admin-only; never call these routes from the trader panel. |
| Basic identity | `GET /auth/me` returns id, email, role, active status and creation timestamp | Added | Profile shows only fields stored by the user model. |
| Profile details | User model currently stores email, password hash, role, active flag, and creation timestamp; it does not store a person's name, phone, address, or date of birth | Missing | Do not fabricate personal details. If those fields are desired, define optional fields, validation, migration, and update endpoint separately. |
| Account details | `GET /accounts` returns id, name, base currency, and mode | Added | Profile shows account metadata; account-specific activity can be selected. |
| Balances and ledger | `GET /accounts/{id}/balances`, `/ledger` | Ledger view added; trading summary remains in terminal | Financial activity shows exact server-returned ledger amounts. |
| Risk and metrics | `/accounts/{id}/risk`, `/metrics` | Added in User Center | Risk state, buying power, maintenance, stale marks and performance statistics are displayed separately from the ledger. |
| Orders | Place, list, get, cancel and event-sourced amend APIs exist | List, edit and cancel are present | Amendments preserve identity/fills, enforce stale-snapshot checks and re-run risk. |
| Order edit | `PATCH /orders/{id}` plus `OrderAmendRequested` / `OrderAmended` / `OrderAmendRejected` | Added for all four order types | Only working orders; terminal immutable; filled quantity cannot be reduced; instrument lot and risk checks apply. Dedicated retry-idempotency and broader race tests remain release checks. |
| Position close | `POST /positions/{position_id}/close` with a single-position symbol compatibility fallback | Added | UI passes the stable position ID; ambiguous symbol closes are refused. Pending close volume is reserved per position. |
| Fills/history | `GET /orders/fills` exists | Fills tab exists | Keep append-only; do not edit/delete fills. |

## Important documentation correction

The older `docs/user-api-coverage.md` statement that the API has no trader-facing deposit/withdrawal request endpoints is stale. The user financial router is mounted in `api/app.py` and exposes both request and list endpoints. The missing piece is the trader web UI and typed client integration, not the backend request endpoints.

## Required trader-panel sections

1. **Overview** — account name, account ID, base currency, demo/margin mode, available balance/equity and risk summary.
2. **Profile** — email, user ID, role, account-active status and account creation date. Only show personal fields that are actually stored.
3. **Demo deposit** — submit amount and reason; show pending/approved/rejected state and administrator decision reason.
4. **Demo withdrawal** — submit amount and reason; show pending/processing/approved/rejected state and decision reason. Explain that this is a simulated request and not a payment or transfer.
5. **Financial activity** — append-only ledger history, deposits, withdrawals and admin adjustments visible to the account owner.
6. **Trading** — open positions, working orders, order history and fills. Add edit/amend only for orders whose lifecycle permits it.
7. **Risk and performance** — margin/risk state, buying power, maintenance requirement, PnL and performance metrics.
8. **Instrument/options discovery** — available instruments and option-chain tools should be exposed only where the product intends ordinary traders to use them.

## Order amendment safety contract

- Only working orders in amendable states may be edited; terminal orders are immutable.
- An amendment must be submitted to the single-writer engine as a first-class command/event, not by mutating the SQL projection.
- Preserve order ID and original creation timestamp; update the order's revision/update timestamp and append an auditable amendment event.
- A partially filled order may only amend its remaining quantity; requested total quantity must never be below already-filled quantity.
- Validate the new total/remaining quantity against instrument lot constraints and re-run pre-trade risk checks for any increase in exposure.
- Re-run matching/trigger logic safely when price fields change; preserve MARKET/LIMIT/STOP/STOP_LIMIT semantics and reject fields irrelevant to the selected type.
- Make retries idempotent and reject races with fills, cancels, or another amendment.

**Phase 1 status:** order placement now accepts an optional `Idempotency-Key`; see `docs/order-idempotency.md`. With an Idempotency-Key, a retry never reaches the engine twice. Races with fills, cancels and amendments are a separate question and are not claimed here.
- UI shows the current total, filled size and exact remaining size; the append-only amendment event preserves the prior terms, and the UI must never imply that prior fills were changed.

## Hedge Mode dependency

Hedge Mode is activated by a durable journal cutover. Bookkeeper accounting, independent SQL position projections, gross per-leg risk/liquidation, position-addressed close API, and trader position UI now use stable `position_id`. Legacy open positions are carried forward as one synthetic leg per account/instrument; legacy working orders are cancelled at cutover because they lack explicit reduce-only targets. Backend integration, migration, tenancy, margin-call, and property tests pass in CI; web typecheck and build pass. Local startup still requires applying migrations before launching against an existing database. Keep the PR unmerged until the user completes local smoke testing.

## Release gate

CI gate passed for backend lint/format/type-check, PostgreSQL RLS integration tests, the complete backend test suite, web typecheck, and web build. Remaining release checks are local smoke tests of migration/cutover, multi-leg Hedge Mode trading, order amendments, and the complete trader/admin funding workflow. Amendment commands are serialized and stale snapshots are rejected; duplicate retries are not promised to be idempotent. No trader-facing page may invoke administrator decision routes. All funding remains virtual/demo-only.


## Phase 1: risk presentation and placement (current)

- **Day-trading regime:** the default is `intraday_margin` (FINRA Notice 26-10). The engine
  approximates the rule and does not implement the intraday deficit test. Details in
  `docs/data-caveats.md`. The regime does not change order acceptance.
- **Margin ratio:** `margin_ratio_bps` is `null` when undefined (no exposure), in the risk
  API, the valuation and status events, and the UI, which shows `—`. Zero now means a
  defined ratio of zero.
- **Performance:** Sharpe, Sortino and annualised return show `—` when the sample is below
  30 periods, on both the dashboard and the User Center, through one helper
  (`gatedByThisSample`). Observed figures (total return, drawdown) are not gated. The
  numbers come from the same backend metrics endpoint in both places.
- **Idempotency:** see `docs/order-idempotency.md`.
- **Demo labelling:** both pages show "Demo Intraday Buying Power" with the FINRA disclaimer,
  and the regime label says "demo intraday · not FINRA 4210".
- **Buying power card:** shows overnight buying power on a margin account, which is the figure
  the pre-trade gate checks against. It previously showed cash with a title that said the gate
  used it, which was wrong.
- **Not done in phase 1:** Add to Position UI, partial close UI, SL/TP and OCO, and the
  intraday deficit test. Those belong to later phases. The backend SL/TP pair has since
  shipped (`PUT /orders/positions/{id}/protection`); the UI for it has not.
