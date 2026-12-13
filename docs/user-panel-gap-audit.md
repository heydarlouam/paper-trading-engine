# Web UI audit — Phase 6

Status: implementation complete; CI and local acceptance are tracked separately.

This document records the current trader and administrator web surfaces. Backend calculations and authorization remain authoritative; the browser submits commands and renders server-owned projections.

## Trader terminal

| Capability | UI | Contract |
|---|---|---|
| Instrument selection | Header | Selects one of the instruments returned by the API. |
| Account selection | Header (when multiple accounts exist) | Switching accounts refreshes balances, positions, orders, fills, risk and metrics for that account only. Stale responses from a previously selected account are discarded. |
| Market / limit / stop / stop-limit | Order ticket | Sends exact decimal strings, selected time-in-force and an idempotency key. |
| Market data | Price chart, executable Bid/Ask context and feed freshness | External quote data only; no customer order book, depth ladder or peer trade tape. |
| Account summary | Account panel | Displays server balances, equity, buying power, maintenance, margin state and performance estimates. |
| Positions | Positions blotter | Displays independent Hedge Mode position IDs, signed quantity, mark, PnL and active SL/TP. |
| Full / partial close | Positions blotter | Sends the stable position ID; backend validates volume, reserves pending close volume and applies execution price and fees. |
| Stop loss / take profit | Positions blotter | Sets or clears protection for one exact position; backend validates direction and levels. |
| Working orders | Orders blotter | Shows fill/remaining quantities; amend and cancel actions are available only while the order is non-terminal. |
| Fills | Fills blotter | Append-only execution history; no edit/delete actions. |

## User Center

Available at /?user=1 after trader sign-in.

- Profile: email, user ID, role, active state and registration date.
- Account selector and account metadata.
- Demo deposit and withdrawal requests, including request status and administrator decision reason.
- Append-only financial ledger activity.
- Risk state, equity, maintenance, pending margin, buying power, margin ratio and stale-mark state.
- Performance figures with low-sample caveats.
- Financial request and ledger data refresh after funding events on the shared event stream.

The user model does not currently store name, phone, postal address or date of birth. Those fields are intentionally not shown or fabricated. All funding is virtual/demo-only; no payment provider or real-money transfer is involved.

## Administrator console

Available at /?admin=1.

- Separate administrator login and registration flow.
- Registration requires the server-side TENGINE_ADMIN_REGISTRATION_KEY; the key is not stored in the browser.
- The console verifies the signed-in user's administrator role before loading admin data.
- Overview: users, accounts, pending/processing funding requests and service health.
- User activation/suspension with a required reason.
- Demo deposit/withdrawal decisions. PROCESSING requests can resume approval; rejection is available only for PENDING.
- Virtual balance credit/debit through the backend financial ledger, with amount and reason.
- Queues and overview refresh on financial events. Ordinary order events do not trigger financial-history reloads.

Administrator decision endpoints are never called from the trader-facing User Center.

## Realtime and account isolation

- Order lifecycle events invalidate the trading portfolio and book.
- Funding events (funds.deposited, funds.withdrawn, funds.admin_adjusted) additionally increment the financial revision consumed by User Center and Admin.
- Portfolio requests include the currently selected account ID for positions, orders and fills, as they already do for balances, risk and metrics.
- A response started for a previously selected account cannot overwrite the current account's portfolio after a fast account switch.
- The backend tenant scope remains the security boundary; frontend filtering is not authorization.

## Explicitly out of scope

- Real-money deposits, withdrawals, payment gateways or wallet integrations.
- Editing personal identity fields that the user model does not store.
- Creating additional trading accounts from the web UI.
- Ordinary trader access to administrator decision or balance-adjustment routes.
- Option-chain discovery in the ordinary trader panel until product scope explicitly includes it.

## Local acceptance checklist

After pulling the final master commit and starting the synthetic-feed backend and Vite frontend:

1. Register/sign in as a trader; confirm the terminal, instrument selector, account summary and WebSocket status load.
2. Place one MARKET order and one LIMIT order; confirm fills/working orders and account values update.
3. Place STOP and STOP_LIMIT orders; edit a working order and cancel another.
4. Open opposing Hedge Mode positions in the same symbol; verify they remain separate rows/position IDs.
5. Set SL and TP on one position; verify the other position is unchanged. Clear one protection leg.
6. Partially close one position; verify only the requested quantity closes. Then close the remainder.
7. Open the User Center; submit a demo deposit and withdrawal and confirm both appear as pending.
8. Sign in separately as admin; approve a deposit, resume a PROCESSING request if available, reject a pending request, and apply a small demo balance adjustment.
9. Return to the trader User Center without manually refreshing; confirm funding status, ledger and balance update.
10. Switch accounts if more than one exists; confirm positions, orders, fills and account values belong only to the selected account.
11. Confirm an ordinary trader cannot open or invoke administrator operations.

A clean CI run is necessary but does not replace this local acceptance pass, especially for browser interactions, WebSocket refresh and the existing local database's migration state.
