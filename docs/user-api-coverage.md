# User web client API coverage

The FastAPI OpenAPI document at `/openapi.json` is the source of truth. The web client uses the same relative-origin API paths in Vite development and in the production bundle.

## User endpoints

| API | Web client |
|---|---|
| `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `GET /auth/me` | Implemented |
| `GET /accounts`, `GET /accounts/{id}/balances`, `GET /accounts/{id}/ledger` | Implemented |
| `GET /instruments`, `GET /positions`, `POST /positions/{position_id}/close` | Implemented; full-position close is available in the Positions blotter |
| `POST /orders`, `GET /orders`, `GET /orders/{id}`, `PATCH /orders/{id}`, `DELETE /orders/{id}`, `GET /orders/fills` | Implemented; working orders support event-sourced amendment, cancellation remains distinct from position close |
| `GET /market/quote/{symbol}`, `GET /market/book/{symbol}` | Implemented |
| `GET /accounts/{id}/risk`, `GET /accounts/{id}/metrics`, `GET /leaderboard` | Implemented |
| `GET /options/chain/{symbol}`, `GET /options/quote/{occ_symbol}`, `POST /options/implied-volatility` | Implemented in the typed API client |

The close action calls the position-addressed server endpoint. It does not submit a normal opposite-side order from the browser. The server derives the closing side and size from the exact position, rejects oversizing/concurrent duplicate closes, reserves pending close quantity per position, and submits a reduce-only market order through the single-writer engine. A legacy symbol path is accepted only when exactly one open leg exists for that symbol. The client sends an `Idempotency-Key`, asks for confirmation, and refreshes the server-owned portfolio projections after success.

## Deliberately not exposed as ordinary user actions

- `POST /market/quote` is a quote-injection/testing endpoint and may be restricted to administrators by deployment settings. The existing API helper is retained for controlled development/testing, not shown as a trader action.
- `/admin/*` routes remain administrator-only and are not part of the trader workflow.
- `/health` and `/ws` are operational/streaming interfaces; health is already polled by the terminal and the WebSocket is handled by the event-stream client.

## Trader UI coverage\n\n- Profile displays stored email, user ID, role, active status, registration timestamp, and account metadata. The user schema has no name, phone, postal address, or date of birth; the UI does not invent these values.\n- Demo deposit and withdrawal forms submit owner-scoped requests with an idempotency key. Request histories and administrator decision states are displayed. These are virtual-funds requests only.\n- Financial activity displays the account ledger with server-returned exact decimal amounts.\n- Working-order editing is exposed for MARKET, LIMIT, STOP, and STOP_LIMIT. The server validates lot size, current working state, filled quantity, and pre-trade risk; terminal orders remain immutable.\n\n## Backend capabilities not currently available to ordinary users

Authenticated user-facing demo funding endpoints already exist and are mounted through the financial-request router: `POST/GET /accounts/{account_id}/deposits` and `POST/GET /accounts/{account_id}/withdrawals`. They are account-owner scoped and create/list simulated requests; administrator approval/rejection remains under `/admin/*`. The web client exposes these user endpoints in the Profile & funds area. Never call administrator decision routes from the trader UI.

## Phase 1 contract changes

### `POST /orders`

- Accepts an optional `Idempotency-Key` header (8 to 96 characters). Without it, every
  request is a new order, as before. With it, a repeated request returns the first order and
  does not reach the engine again. A different body under the same key returns `409`.
  Details and the failure table: `docs/order-idempotency.md`.

### Risk responses: `margin_ratio_bps` is nullable

- `GET /accounts/{id}/risk` returns `margin_ratio_bps` as an integer, or `null` when the ratio
  is undefined (no exposure). Zero is a defined ratio, not a placeholder.
- The `account.valuation_updated` and `margin.status_changed` events carry the same nullable
  field. A payload that omits the field means "not stated" and leaves the previous value.
- **Consumers must accept `null`.** This is a contract change. The web client does.

### Risk responses: day-trading regime

- `regime` defaults to `intraday_margin`. It is reported as is. It does not change which
  orders are accepted.
- `day_trade_buying_power` is a **simulator figure**, labelled "Demo Intraday Buying Power"
  in the UI with a note that it is not the FINRA Rule 4210 intraday margin test. The field
  name is unchanged, so existing consumers keep working.

### Performance metrics

- `GET /accounts/{id}/metrics` is unchanged. The display rule is not: `sharpe`, `sortino` and
  `annualized_return` are shown as `—` when `is_significant` is false (fewer than 30 periods).
  Consumers that display these figures should apply the same rule. Observed figures
  (`total_return`, `max_drawdown`) are not gated.

### Web client

- Dashboard and User Center both format performance through `lib/performance.ts`, so they
  cannot disagree about a figure or about whether it is shown.
- The valuation fold is in `lib/valuation.ts`, tested without a socket.
