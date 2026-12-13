# Market Data and Simulation Caveats

Read this before relying on any displayed price, fill, valuation, or performance figure.
This repository implements a **CFD demo broker**, not a live execution venue. All
balances, credits, positions, fees, fills, and P&L are virtual.

## 1. Selected market-data source

BiQuote is the selected primary feed for the CFD product. Its SignalR hub supplies
Bid and Ask prices, but does not supply verified order-book depth or quote sizes.
The adapter timestamps each tick with the local receive time because provider timestamps
are coarse and multiple updates may share the same second. The receive timestamp is the
engine's freshness clock; it must not be mistaken for an exchange event timestamp.

Other adapters (synthetic, Binance, and Alpaca) remain available for local development,
deterministic tests, and legacy adapter testing. They are not automatic backup sources.
The runtime must not silently switch away from BiQuote when it disconnects.

### 1a. Displayed size is a model assumption

The quote-driven fill model needs a finite quantity against which to cap simulated fills.
BiQuote does not provide that quantity. The adapter therefore supplies a configurable
`displayed_units` value, currently defaulting to **1,000,000 underlying units per side**.
The feed boundary converts those units into instrument lots using the active instrument's
contract size exactly once.

This number is an execution-capacity assumption, not provider-reported volume, measured
liquidity, a depth snapshot, or a promise that a live broker could fill that amount.
Any UI, API, report, or test output that displays it must identify it as modelled capacity.
It must never be described as observed market depth.

## 2. Quote freshness and invalid data

The default quote-freshness threshold is 30 seconds, configurable with
`TENGINE_STALENESS_SECONDS`. The market-data pump rejects events whose timestamps are
outside that window, including future-dated events. A rejected stale quote may still be
recorded in the optional market-data history for diagnostics, but it is not published to
the execution engine. A future-dated quote must not advance the freshness tracker.

Freshness is based on executable `MarketQuote` events, not `MarketTrade` prints. A trade
print cannot make a silent quote feed look healthy. The API health endpoint reports
symbols whose last accepted/observed quote has exceeded the freshness threshold.

A stale or missing quote is not executable. Opening orders may remain pending until an
executable quote arrives under the current CFD order policy. Position valuation reports
stale marks, and Stop Out waits for fresh executable close-side prices rather than
manufacturing a fill from an old quote.

## 3. Simulated execution is not live broker execution

Every fill is simulated against the external two-sided quote:

- Market Buy opens at Ask; Market Sell opens at Bid.
- A long position is valued and closed at Bid; a short position is valued and closed at
  Ask.
- Buy Limit and Sell Limit eligibility is evaluated against Ask and Bid respectively.
  Buy Stop and Sell Stop triggers also use their executable quote sides.
- Trade prints are informational. They never fill or trigger orders.
- Fill quantity is capped by the quote-side displayed capacity. For BiQuote that capacity
  is the explicit model assumption described above.
- Slippage is adverse under the configured fill model; the simulator does not model real
  venue routing, queue position, market impact, or the full liquidity available across
  venues.

A limit touch in this model does not prove that a live broker would have filled the same
order. Results are useful for deterministic product testing and user education, not as
predictions of live execution or trading performance.

## 4. Virtual account and risk policy

The platform does not custody money, accept real deposits, process real withdrawals, or
route orders to a broker. Demo credits and all account accounting are virtual and
auditable.

Margin, leverage, and Stop Out are explicit demo-broker policies, not regulatory rules.
The current Stop Out policy is triggered only below negative equity and closes positions
through the journalled execution path when fresh executable quotes are available. This
is not exchange liquidation, Reg-T, FINRA intraday margin, or any other regulatory
compliance implementation.

## 5. Historical data and chart limitations

The web chart plots the midpoint of executable Bid/Ask quotes received during the
current client session. Last-trade prints are displayed separately and do not contaminate
the quote series. It does not fabricate historical candles. Market history is written to
the columnar store only when `TENGINE_RECORD_MARKET_DATA=1`; historical bars are not
currently served as a chart backfill.

## 6. Throughput figures are not claims about this system

The LMAX figures sometimes quoted around event-driven architectures describe
purpose-built infrastructure on tuned hardware. They are not benchmarks or targets for
this Python demo engine. The value here is deterministic event processing, replay,
fixed-point accounting, and auditable state transitions—not high-frequency trading
latency.

## 7. Product scope

The accepted product is a multi-user CFD demo broker using external quotes and virtual
capital. It does not include customer-to-customer matching, public order-book depth,
peer trade tape, maker/taker fees, options chains, perpetual funding, securities-specific
Reg-T/PDT rules, real-money payment rails, custody, or external broker routing. See
[ADR-0018](decisions/ADR-0018-cfd-demo-broker-model.md) for the accepted contract.
