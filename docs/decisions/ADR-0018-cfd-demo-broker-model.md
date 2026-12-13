# ADR-0018: CFD Demo Broker Product Model

- **Status:** Accepted
- **Date:** 2026-12-13
- **Decision owners:** Product and engineering
- **Supersedes:** Exchange/peer-matching assumptions in ADR-0013, ADR-0015, and ADR-0017 where they conflict with this decision

## Context

The product is a self-hosted, multi-user **CFD demo broker**, with a workflow and user experience comparable to Trendo. It is not a cryptocurrency exchange, a securities venue, or a peer-to-peer paper market.

Market prices come from an external real-market data provider. Every account balance, credit, order, position, profit and loss amount is virtual. The product does not custody money, accept real deposits, process withdrawals, or claim to route orders to an external broker.

The current repository contains exchange-oriented capabilities (an internal matching book, public depth and tape, and perpetual/options concepts). Those capabilities must not define the product merely because they exist in the codebase.

## Decision

### 1. Product and counterparty model

- The platform acts as the sole demo broker/counterparty for every simulated trade.
- Users never trade against one another. There is no public order book, maker/taker relationship, peer matching, or user-to-user transfer of trade notional.
- Every execution is simulated against the external instrument quote and the platform's explicit execution policy.
- The system must clearly label accounts, balances, credits, and P&L as demo/virtual. No screen or API may imply that a demo credit is a cash deposit.

### 2. Market data and executable prices

- BiQuote is the currently selected primary market-data provider. Do not silently add a backup provider or switch sources.
- Preserve provider Bid and Ask separately, with provider timestamps where available, receive timestamps, connection state, and quote freshness.
- A Buy opens at Ask; a Sell opens at Bid. A long position is valued for liquidation at Bid; a short position is valued for liquidation at Ask. The spread is therefore reflected immediately in executable account equity and floating P&L.
- Last trade, quote midpoint, index, and mark/reference prices may be displayed as distinct informational values. They must not silently replace the executable side used for fills, close valuation, margin, or Stop Out.
- BiQuote currently supplies Bid/Ask but no verified depth. A configured synthetic fill-capacity assumption may be used for demo execution, but it must be named and documented as an execution-model assumption. It must never be exposed as observed market depth or provider liquidity.
- A stale, missing, crossed, or invalid quote must not be treated as a fresh executable price. Risk-increasing orders must be rejected or held according to an explicit freshness policy; risk monitoring must surface stale valuation and must not silently call stale cost a current market mark.

### 3. CFD order semantics

- Supported order types are Market, Limit, Stop, and Stop-Limit.
- Market Buy executes against Ask; Market Sell executes against Bid, plus only explicitly configured adverse slippage.
- Quote-driven pending-order triggers use the executable side: Buy Limit when Ask reaches or improves through the limit; Sell Limit when Bid reaches or improves through the limit; Buy Stop when Ask reaches the stop; Sell Stop when Bid reaches the stop. Stop-Limit becomes a limit order after its stop condition is triggered.
- SL/TP and manual close orders reduce the exact target position. A long closes by selling at Bid; a short closes by buying at Ask.
- Multiple independent long and short positions may coexist in Hedge Mode. Position identity, reduce-only checks, and protection ownership remain explicit.
- No fill may be created from another user's order. Public exchange depth, trade tape, maker/taker fees, and price-time-priority matching are not part of the customer trading experience.

### 4. Virtual account and risk model

- Maintain a double-entry, auditable virtual ledger. Virtual credits are issued by authorized demo administration or a clearly labelled demo-credit workflow.
- Account state must expose Balance, Equity, Used Margin, Free Margin, Floating P&L, and Margin Level with one documented set of formulas.
- Floating P&L and equity must use executable liquidation-side prices (Bid for longs, Ask for shorts), not midpoint valuation.
- Initial margin, maintenance margin, leverage, margin-call thresholds, and Stop Out rules are explicit configurable demo-broker policies, not claims of regulatory compliance.
- Stop Out closes positions through the same journalled execution path as user closes, using executable quotes and recording the reason. It must never manufacture a fill when the quote is stale or absent.
- All monetary and quantity arithmetic remains fixed-point/decimal and deterministic under replay.

### 5. Client experience

The web and mobile product should follow a broker-style CFD workflow:
- instrument selector and live Bid/Ask;
- Buy/Sell order ticket with Market and pending-order options;
- open positions with live P&L, SL/TP edit, and close;
- pending orders with edit and cancel;
- account summary (Balance, Equity, Used/Free Margin, Floating P&L, Margin Level);
- history and a simple profile;
- a separate admin console for users, demo credits, instrument/risk configuration, and audit history.

Do not present an exchange order book, public depth ladder, peer trade tape, maker/taker concepts, perpetual funding, or real-money deposit/withdrawal rails as product features. Remove or hide existing UI elements only after their API and test dependencies have been audited.

### 6. Scope exclusions

Unless a later ADR explicitly adds them, the product does not include:
- real-money deposits, withdrawals, custody, payments, or broker routing;
- user-to-user matching or a public order book;
- perpetual funding, exchange liquidation mechanics, options chains, or securities-specific Reg-T/PDT rules;
- watchlists, alerts, subscriptions, or other non-essential terminal features.

## Consequences and migration plan

This decision is the product source of truth. Existing event-sourced journal, fixed-point core, double-entry ledger, Hedge Mode position IDs, authentication, admin controls, and useful quote/risk infrastructure should be retained where their semantics are compatible.

Implementation proceeds in this order:

1. **Baseline and contracts:** restore CI to green; add deterministic tests for CFD quote-side execution and valuation.
2. **Execution:** make external Bid/Ask the only execution source; remove peer matching from runtime configuration and customer-facing API after compatibility review; replace trade-print-driven pending-order semantics with quote-side triggers.
3. **Accounting and risk:** implement liquidation-side floating P&L/equity; verify used/free margin and margin level formulas; enforce quote freshness; align Stop Out with the same executable pricing path.
4. **API and realtime:** publish the same canonical quote, account, position, order, and risk state to web/mobile.
5. **Clients:** reshape web and mobile around broker-style CFD flows; remove exchange-specific UI and misleading real-money language.
6. **Documentation and operations:** reconcile README, architecture, API contracts, deployment settings, and runbooks; complete full CI and deployment-readiness tests.

No destructive journal or database migration is permitted without a dedicated compatibility plan, backup strategy, and replay/migration tests.
