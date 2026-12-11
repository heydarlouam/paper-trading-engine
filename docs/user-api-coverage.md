# User web client API coverage

The FastAPI OpenAPI document at `/openapi.json` is the source of truth. The web client uses the same relative-origin API paths in Vite development and in the production bundle.

## User endpoints

| API | Web client |
|---|---|
| `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `GET /auth/me` | Implemented |
| `GET /accounts`, `GET /accounts/{id}/balances`, `GET /accounts/{id}/ledger` | Implemented |
| `GET /instruments`, `GET /positions`, `POST /positions/{symbol}/close` | Implemented; full-position close is available in the Positions blotter |
| `POST /orders`, `GET /orders`, `GET /orders/{id}`, `DELETE /orders/{id}`, `GET /orders/fills` | Implemented; cancel remains distinct from closing a position |
| `GET /market/quote/{symbol}`, `GET /market/book/{symbol}` | Implemented |
| `GET /accounts/{id}/risk`, `GET /accounts/{id}/metrics`, `GET /leaderboard` | Implemented |
| `GET /options/chain/{symbol}`, `GET /options/quote/{occ_symbol}`, `POST /options/implied-volatility` | Implemented in the typed API client |

The close action calls the existing server-side close endpoint. It does not submit a normal opposite-side order from the browser. The server derives the closing side and size from the actual position, rejects oversizing/concurrent duplicate closes, and submits a market order through the single-writer engine. The client sends an `Idempotency-Key`, asks for confirmation, and refreshes the server-owned portfolio projections after success.

## Deliberately not exposed as ordinary user actions

- `POST /market/quote` is a quote-injection/testing endpoint and may be restricted to administrators by deployment settings. The existing API helper is retained for controlled development/testing, not shown as a trader action.
- `/admin/*` routes remain administrator-only and are not part of the trader workflow.
- `/health` and `/ws` are operational/streaming interfaces; health is already polled by the terminal and the WebSocket is handled by the event-stream client.

## Backend capabilities not currently available to ordinary users

Authenticated user-facing demo funding endpoints already exist and are mounted through the financial-request router: `POST/GET /accounts/{account_id}/deposits` and `POST/GET /accounts/{account_id}/withdrawals`. They are account-owner scoped and create/list simulated requests; administrator approval/rejection remains under `/admin/*`. The web client does not yet expose these user endpoints, so deposit/withdrawal forms and request history are still missing from the trader panel. Never call administrator decision routes from the trader UI.
