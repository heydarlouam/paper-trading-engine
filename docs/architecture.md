# Architecture — CFD demo broker

This document describes the **active product path**, not every legacy subsystem still
present in the repository. The accepted product is a multi-tenant CFD demo broker:
customers trade virtual capital against external market quotes. It is not a peer-matching
exchange, and it does not move real money.

The binding product decision is [ADR-0018](decisions/ADR-0018-cfd-demo-broker-model.md).

## Product boundaries

- Market prices come from the external feed. BiQuote is the product's live quote source;
  the synthetic feed is for local development and deterministic tests. Other adapters
  remain in the repository as legacy integrations, not as the selected product source.
- Every order is simulated against executable external Bid/Ask quotes. Users never trade
  against another user's resting order.
- Account capital, credits, fills, PnL and history are virtual. There is no custody,
  payment processor, real deposit/withdrawal rail, or external broker routing.
- The active web client is under `clients/web/`. There is no mobile client in this
  repository yet.

## Runtime path

```text
BiQuote SignalR / synthetic test feed
              |
              v
      MarketDataPump
   validate + freshness gate
              |
              v
       EngineRunner
      single async writer
              |
              v
         EngineState
   orders + quote-driven fills
              |
        +-----+------+
        |            |
        v            v
   EventJournal   Bookkeeper
   append/replay  double-entry ledger
        |            |
        +------+-----+
               |
               v
      API + WebSocket + projections
               |
               v
    React chart / order ticket / account
```

`EngineState.apply(event)` is synchronous and deterministic. The async runner owns the
single-writer boundary, appends accepted events to the journal, applies them to the
engine and ledger, then publishes derived updates. SQLite is the local persistence
backend; PostgreSQL migrations and integration tests cover the server database path.
DuckDB is used for analytical market-data projections.

The runtime explicitly constructs a `NoCrossing` matcher. The legacy `PriceTimeMatcher`
implementation and its tests are not enabled in the CFD runtime. They must not be
presented as customer-facing liquidity or enabled for this product.

## Executable quote and fill rules

A two-sided quote is the only executable market input:

| Action | Executable side |
|---|---|
| Open Buy / close Short | Ask |
| Open Sell / close Long | Bid |
| Buy Limit | Ask at or below limit |
| Sell Limit | Bid at or above limit |
| Buy Stop trigger | Ask at or above stop |
| Sell Stop trigger | Bid at or below stop |

Stop-limit orders use the same quote-side trigger rules and then wait for their limit
condition. Protective SL/TP closes also use the executable close side: Bid for a Long,
Ask for a Short.

A manual market close submitted against a position with an active SL/TP pair joins that
pair's protection group as an alternative exit. Acceptance alone never cancels SL/TP.
The quote fill model allocates a given position/group to only one filled exit per quote:
a triggered stop retains its market-order arrival priority; otherwise the manual market
close takes priority over a marketable take-profit limit. An ineligible limit or an
unfilled FOK does not reserve the group. Partial fills resize every remaining group leg
to the open position quantity. A fully closed position retires the whole group. This
keeps protection live while a close waits for a quote without allowing the close and its
protective sibling to consume the same position twice.

Trade prints can update informational last-traded-price data, but **never fill or trigger
orders**. A print is not an executable Bid/Ask and does not prove that liquidity was
available at that price. Quote size caps simulated fills; adverse slippage is applied
according to the configured fill model. Participation impact is calculated against the
remaining displayed size at each allocation step, so later orders cannot reuse the
original quote capacity when calculating their execution penalty.

The CFD terminal does not render a depth ladder or tape. BiQuote provides Bid/Ask
prices only and no verified depth. The adapter supplies a configured displayed-size
assumption (currently 1,000,000 underlying units per side by default) because the fill
model requires finite capacity. It is converted to lots at the feed boundary. This is
demo execution capacity, not provider-reported volume, observed liquidity, or market
depth; it must never be labelled or exposed as such.

## Account and margin model

Customer-facing values are derived server-side from the ledger, positions and executable
close-side marks:

- **Balance** = opening funding + admin adjustments + realised PnL − fees − virtual
  withdrawals.
- **Floating PnL** marks each Long at Bid and each Short at Ask.
- **Equity** = Balance + Floating PnL.
- **Used Margin** = the configured initial-margin requirement on gross open exposure.
- **Free Margin** = Equity − Used Margin.
- **Margin Level** = Equity / Used Margin. It is `null` when Used Margin is zero; zero
  and undefined are not interchangeable.

Settlement cash is an internal ledger balance. It is not the customer-facing CFD
Balance: opening a position moves notional through settlement accounts but does not
change Balance. Realised PnL, fees and account-level virtual funding events do.

Commission is charged only on executed fills. The selected CFD model charges USD 40
per standard lot on each executed side; a 0.01-lot fill therefore costs USD 0.40.
Notional fee models receive the instrument's configured contract-size multiplier on
market, forced-close and internal-cross fill paths; per-unit fees remain per traded
unit/contract by design. Replay uses the same instrument multiplier mapping as the live
engine so projected fees and ledger postings remain reproducible.

### Current demo risk policy and limitations

The current demo implementation is intentionally permissive:

- New orders are **not rejected by a pre-trade buying-power check**.
- Working orders do not reserve Used Margin.
- Margin states are based on Equity versus the maintenance requirement: at or above
  125% is `HEALTHY`; from 100% up to (but not including) 125% is `AT_RISK`; above
  50% and below 100% is `MARGIN_CALL`; at or below the configured 50% liquidation
  cushion is `LIQUIDATING`. Negative Equity always triggers liquidation, including
  when there is no remaining maintenance requirement.
- Forced closes are position-bound and validated inside the single writer against the
  exact live account, instrument, side and quantity. A stale snapshot cannot over-close
  or reverse a position; a close rejected because the quote or position changed is retried
  by the next stop-out sweep. Forced closes apply the configured adverse slippage at
  full-participation impact when depth is unknown, while still closing the full risk leg.
- If any open position lacks a fresh executable quote, the margin monitor defers the
  account's forced close. It never liquidates at a stale or fabricated price.
- The risk API and account valuation stream expose `stale_marks`; the web client warns
  when valuation uses last-known quotes.

These are explicit demo constraints, not a claim of parity with a regulated retail
broker. A production-like broker policy still needs an approved pre-trade margin rule
and a configurable Stop Out level.

## Market-data freshness

The feed pump rejects stale or future-dated market events before they reach the engine.
The staleness tracker observes executable quotes, not trade prints. A print therefore
cannot refresh the quote-freshness clock.

Portfolio valuation and Stop Out use the executable close side. If one leg in a hedged
account has no fresh quote, the margin monitor waits rather than closing only part of the
book at inconsistent prices. The API and WebSocket valuation payloads carry a stale-mark
flag so the client can distinguish last-known valuation from fresh executable pricing.

## Web client

The web terminal is a compact CFD workflow:

- instrument candlestick chart with selectable live aggregation intervals (1m through 1M) and current Bid/Ask; historical OHLC backfill is not yet exposed by the API, so candles are built only from the bounded live quote buffer;
- account overview with Balance, Equity, Floating PnL, Realised PnL, Used Margin, Free Margin and percentage Margin Level;
- Market / Limit / Stop / Stop-Limit order ticket;
- account Balance, Equity, Used Margin, Free Margin and Margin Level;
- open positions with an editor for remaining volume (reduce-only) and server-managed SL/TP protection, pending orders and trade history;
- User Center for profile and clearly labelled virtual demo-fund requests;
- Admin Console for account administration and virtual balance adjustments.

The web blotter keeps three execution-oriented views (open positions, working/terminal orders,
and individual fills) and adds a **Trade History** view. Trade History groups the append-only
fills by their stable `position_id`, so each Hedge Mode position appears as one completed
trade with one weighted-average Entry and one weighted-average Exit, regardless of partial
executions. The row shows the position's total entry size and server-authoritative net PnL.
Gross realised PnL comes from the persisted closed-position projection; fees are summed
across the position's complete fill history before net PnL is returned by the API. The
browser does not independently calculate financial results. Expanding a trade reveals
the underlying executions, while Orders and Fills remain available for operational
inspection and audit. Only a position with both entry and exit executions and an exactly
flat signed fill quantity is classified as completed. Fills without a `position_id` are
not guessed into a trade.

Depth Ladder and Tape are not rendered because the selected feed does not supply verified
depth or a public tape. The web client does not calculate financial values; it applies
server-provided decimal strings and valuation events.

## Core modules

| Concern | Location |
|---|---|
| Deterministic engine state | `src/tengine/engine/state.py` |
| Quote-only fill model | `src/tengine/engine/fills.py` |
| Runtime feed selection and pump | `src/tengine/runtime/feeds.py`, `feed.py` |
| Single-writer runner | `src/tengine/runtime/runner.py` |
| Quote freshness | `src/tengine/marketdata/staleness.py` |
| Bid/Ask valuation marks | `src/tengine/runtime/marks.py`, `src/tengine/portfolio/state.py` |
| Double-entry ledger | `src/tengine/ledger/` |
| Account snapshot and risk | `src/tengine/risk/snapshot.py`, `monitor.py` |
| Stop Out monitor | `src/tengine/runtime/margin_watch.py` |
| HTTP/WebSocket API | `src/tengine/api/` |
| Web client | `clients/web/src/` |

## Recovery and operational guarantees

The append-only event journal is the source for deterministic replay. Database and
analytical projections are rebuildable views, not substitutes for the event history.
Order and ledger writes use idempotency keys so retry/replay does not double-apply fills
or postings. If a failure occurs after an input reaches the journal, the writer stops
accepting work; startup replay recomputes deterministic outputs that were not yet
journalled and rebuilds projections from the journal. The test suite exercises both a
256-request concurrent submission burst and an injected failure between durable input
and derived-output append. Database migrations are additive; local journal and database
files must not be reset as a routine deployment step.

## Honest limitations

- Simulated fills are not equivalent to live venue execution.
- BiQuote does not provide verified depth; quote size must not be presented as a full
  order book.
- Pre-trade buying-power rejection and pending-order margin reservation are not active.
- Stop Out uses the maintenance-relative liquidation cushion described above; the threshold is policy-driven but is not yet a customer-configurable setting.
- The deterministic 256-request writer burst is a correctness stress test, not a throughput
  benchmark. No mobile client, 1,000-user load validation, or production readiness sign-off
  is claimed by a green CI run.
- Legacy exchange, options and perpetual-related code remains in the repository for
  historical/test compatibility; it is not part of the accepted CFD demo product.
