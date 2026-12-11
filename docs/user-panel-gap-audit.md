# User panel gap audit

Audit target: `feature/hedge-mode-exchange-core` at the Hedge Mode implementation checkpoint.

This audit distinguishes backend capability from actual trader-facing UI. A route being present does not mean the user can use it from the web panel.

## Findings

| Capability | Backend | Trader web panel | Finding |
|---|---|---|---|
| Deposit request | Implemented: `POST/GET /accounts/{account_id}/deposits` in the user financial router | Missing | Add a demo-funding request form and request history/status. |
| Withdrawal request | Implemented: `POST/GET /accounts/{account_id}/withdrawals` in the user financial router | Missing | Add a virtual-funds withdrawal request form and request history/status. |
| Admin deposit/withdrawal decisions | Implemented under `/admin/*` | Admin UI exists | Keep decisions admin-only; never call these routes from the trader panel. |
| Basic identity | `GET /auth/me` returns id, email, is_admin | No profile view | Display available identity data; add active status and account creation metadata only through an explicitly scoped profile response. |
| Profile details | User model currently stores email, password hash, role, active flag, and creation timestamp; it does not store a person's name, phone, address, or date of birth | Missing | Do not fabricate personal details. If those fields are desired, define optional fields, validation, migration, and update endpoint separately. |
| Account details | `GET /accounts` returns id, name, base currency, and mode | Account selector only when multiple accounts | Add a profile/account overview with account metadata and current account summary. |
| Balances and ledger | `GET /accounts/{id}/balances`, `/ledger` | Account panel shows a subset; ledger is not a dedicated user history view | Add a financial activity/ledger view with exact server-returned amounts. |
| Risk and metrics | `/accounts/{id}/risk`, `/metrics` | Typed API methods exist; no dedicated full view confirmed | Add account risk and performance sections, clearly distinguishing estimates/metrics from cash ledger. |
| Orders | Place, list, get, cancel APIs exist | List and cancel are present | No amend/edit API or event lifecycle exists. |
| Order edit | No user API, amend command/event, or safe engine transition found | Missing | Implement engine-native amendment for eligible working orders; preserve filled quantity and immutable execution history. |
| Position close | Symbol-addressed close endpoint exists | Close button exists | Must be migrated to position-id addressing as Hedge Mode becomes live; current UI is not yet Hedge-safe. |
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
- UI must show original size, filled size, remaining size and amended values; it must not imply that prior fills were changed.

## Hedge Mode dependency

The current user panel still models one position per symbol and closes by symbol. Do not ship a Hedge Mode UI by merely adding profile/funding pages around that old close flow. Position rows and close actions must use stable `position_id` once the Hedge Portfolio is integrated with Bookkeeper, persistence and risk.

## Release gate

Do not mark these capabilities complete until backend authorization/isolation tests, idempotency/concurrency tests, frontend typecheck/build, and end-to-end user/admin workflow tests pass. No trader-facing page may invoke administrator decision routes. All funding remains virtual/demo-only.
