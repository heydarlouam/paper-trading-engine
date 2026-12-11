# Data and Simulation Caveats

Read this before trusting any number this system produces. Stating these limits
plainly is part of the point — a reviewer who sees them documented learns more about
the author than one who sees polished results with the caveats hidden.

## 1. Free market data is delayed or partial

| Source | What "free" actually means |
|---|---|
| Alpaca | Real-time but **IEX-only** — a small fraction of total US volume. Full SIP/CTA/UTP coverage is a paid tier. |
| Polygon (free) | 15-minute delayed, 5 REST calls/min. Infrastructure, not a live feed. |
| Finnhub (free) | 60 REST calls/min, WebSocket available, limited history. |
| yfinance | Unofficial and unsupported; delayed; can break without notice. |
| Binance / Coinbase | Genuinely free and real-time for public market data. The best free feed on this list. |
| Options (real-time) | Full OPRA data is paid. Free path is delayed chains with Greeks computed locally. |
| Forex (real-time) | No permanent free tier. Demo-account APIs or low-frequency rate APIs only. |

**Consequence:** fills are simulated against delayed or partial-volume prices. That is
acceptable for a paper engine provided it is disclosed and applied consistently — which
it is: the fill model marks to whatever the configured feed delivers, and the feed's
staleness is surfaced through the API rather than hidden.

## 2. Simulated fills systematically differ from live fills

Even a careful simulator ignores three things a real venue does not:

- **Queue position.** Against the *outside* market. Orders resting in this system's own
  book do hold a real FIFO position and are filled in strict price-time order (Phase 7,
  ADR-0013) — but liquidity arriving from a quote is still allocated without any model of
  where you would have stood in the venue's queue.
- **Market impact of your own order.** The market never reacts to you.
- **Real routing.** No venue selection, no rejects, no partial-venue fills.

The documented failure mode of naive simulators is showing **positive** slippage —
paper beating live — because they fill a limit order whenever price merely *touches*
it, ignoring the queue ahead of you. This engine biases pessimistic to counteract that:
market orders fill at the far side of the spread, limit orders require the market to
trade *through* the price, and every rounding decision goes against the trader
(`adverse_rounding`, ADR-0002).

Even so: **do not read backtest results here as a prediction of live performance.**

### 2a. The internal book is only as deep as its users

Phase 7 lets two accounts trade with each other, at the resting order's price and with no
slippage — because when the counterparty is a specific order for a specific size, there is
nothing left to estimate. That path is *less* pessimistic than the quote-driven one, and
deliberately so, but it applies only when a genuine counterparty existed.

Nothing seeds the book with synthetic liquidity. On a quiet deployment it is empty and
every fill comes from the outside quote stream under the pessimistic rules above. A demo
that shows crossing needs two accounts placing orders at each other, which is the honest
picture of a venue with two participants rather than a bug.

Two further gaps worth naming:

- **Pending buying power is derived from working orders.** The pre-trade risk gate
  includes the remaining quantity of working orders when calculating pending buying
  power, preventing several pending orders from each consuming the same available funds.
  This reservation is recomputed from the working-order set and reconstructed on
  recovery; it is not a separately persisted balance.
- **Unpriced market orders have no notional reservation yet.** A market order submitted
  before the engine has seen a quote, mark, or print has no defensible reference price.
  It can wait for market data, but its notional buying-power reservation cannot be
  calculated until a reference price is available.
- **Fees do not distinguish maker from taker.** Real venues pay for the liquidity a
  resting order provides. Here the only reward for resting is the price improvement the
  taker gives up, which understates how attractive making is.

## 3. Compliance features are simulations, not compliance

Reg-T margin (50% initial / 25% maintenance), the margin-call state machine, the
pattern-day-trader regime, and the pre-expiration risk check are implemented to
demonstrate understanding of how real brokers work. They are not regulatory compliance,
this is not a regulated product, and no real money is involved.

**One specific item needs verification.** The source document states that FINRA ended
the $25,000 pattern-day-trader minimum-equity requirement on 4 June 2026 via Regulatory
Notice 26-10, replacing it with an intraday-margin framework. That date falls after the
knowledge cutoff of the assistant that helped build this, so it is **unverified**.

**Update (phase 1):** the claim is now verified. FINRA Regulatory Notice 26-10 (published
20 April 2026) replaces the pattern-day-trader rule and the $25,000 minimum with intraday
margin standards under FINRA Rule 4210. The SEC approved the amendments on 14 April 2026;
they take effect on 4 June 2026, with an optional phase-in to 20 October 2027. Source:
https://www.finra.org/rules-guidance/notices/26-10

The engine's default is therefore `intraday_margin`. `legacy_pdt` and `unrestricted`
remain selectable as configuration. What is and is not implemented:

- **Order acceptance never uses the day-trade figure.** It uses overnight buying power,
  so the regime does not block any order. The regime changes only the reported
  `day_trade_buying_power`, and it changes that for pattern-day-trader-flagged accounts
  under $25,000 only.
- **The intraday margin test is not modelled.** FINRA's rule is an *intraday margin
  deficit*: after an IML-reducing transaction, the margin required must be compared with
  equity at that point, with the deficit satisfied within a deadline and a 90-day freeze
  for repeated failures. The engine has no IML, no intraday deficit tracking, and no
  freeze.
- **The 4x multiple under `intraday_margin` is a simulator approximation.** It is the
  old day-trade multiple, applied to every margin account as a display figure. It is not
  a figure the rule prescribes.

A faithful implementation of the intraday deficit test is a separate piece of work that
needs its own design decision.

In the UI the figure is labelled **Demo Intraday Buying Power**, with the note that it is not
the FINRA Rule 4210 intraday margin test. The API field name `day_trade_buying_power` is
unchanged. The label is the place a reader would otherwise infer compliance, so it states the
opposite.

Three further approximations in the Phase 4 risk work, stated rather than hidden:

- **Day trades are counted in UTC days, not exchange sessions.** A real session runs
  09:30–16:00 New York, so a trade at 21:00 UTC Monday and one at 02:00 UTC Tuesday are
  the same session but different days here. The five-day window is calendar rather than
  business days. Session calendars arrive with Phase 5.
- **A margin call is not sticky.** An account whose equity recovers is no longer called;
  real brokers often hold the call open until it is met in cash.
- **Settlement (T+1) is not modelled**, so cash from a sale is spendable immediately. For
  a paper account that is a timing difference, not a different answer.

## 3a. The adapter payload formats are documented, not captured

Phase 5's Binance and Alpaca decoders were written against each venue's published
documentation, and the formats were checked against those docs while building. **No frame
was ever captured from a live session in this environment**, and a venue can change a
field without announcing it.

Before relying on either adapter: capture a handful of real frames, paste them into
`tests/unit/test_wire.py`, and run it. The decoders are deliberately pure functions over
recorded payloads rather than logic inside a socket loop, precisely so that this check is
cheap and the failure is obvious.

Two venue quirks worth knowing, both disclosed rather than smoothed over:

- **A Binance quote's timestamp is arrival time at this process**, not exchange time. The
  spot `bookTicker` stream carries only an order-book update id. Trades do carry an
  exchange timestamp and use it, so the two are inconsistent by the venue's design.
- **Alpaca quote sizes are round lots** (hundreds), which the decoder multiplies out.

## 3b. Every option value here is theoretical

There is no options feed on any free tier, so nothing in this system has ever seen a
traded option price. Every number the options endpoints return is a **model output**
computed from a volatility the caller supplied and the last equity quote the engine saw.
The chain response repeats this in-band, in a `caveat` field, so a value cannot be lifted
out of the API without it.

What follows from that, stated rather than glossed:

- **There is no volatility surface.** A chain is priced from one flat volatility, so it
  has no skew and no term structure. Real chains have both, and the difference is largest
  exactly where it matters most — far out-of-the-money puts, which trade at materially
  higher implied volatility than an at-the-money option on the same name. A tail-risk
  position priced here is priced too cheaply.
- **The implied-volatility endpoint inverts our own model.** Feed it a price from the
  chain and it returns the volatility that chain was priced with. That is a round trip,
  not a measurement of what the market thinks.
- **Dividends are a continuous yield, not a schedule.** Early exercise of an American
  call is driven by discrete ex-dividend dates, so the timing of that decision is
  approximated even though its existence is modelled.
- **Assignment is simulated, and deliberately fair.** Real assignment arrives from the
  OCC through a clearing member with its own allocation policy. Here it is a seeded draw
  over contracts. It is reproducible, which real assignment is not.
- **Auto-exercise uses a $0.01 threshold**, matching the OCC's exercise-by-exception, but
  no exchange calendar is modelled: the contract's expiry is whatever instant the caller
  supplied, and there are no half-days, no holidays, and no 0DTE settlement mechanics.

`assess_expiration_risk` projects what an account will owe when a contract settles, which
is the check a broker runs on expiration afternoon. It is a projection over a *supplied*
spot, not a market-driven alert.

## 4. Throughput figures are not claims about this system

The LMAX numbers often quoted around this architecture — 6 million orders/sec on a
single thread for the business-logic processor, 25M+ messages/sec at sub-50ns for the
Disruptor ring buffer itself — describe purpose-built HFT infrastructure on tuned
hardware. They are two different measurements and should not be conflated with each
other, and neither is a target here.

The value of this design is in *demonstrating* the patterns — single-writer, event
sourcing, deterministic replay — not in achieving microsecond latency. A Python engine
is more than adequate for a handful of paper-trading users.

## 5. Scope

Equities, all four order types, risk, metrics, multi-tenancy, live crypto and equity
feeds, options through settlement, a true price-time-priority matching engine, and the web
dashboard are built. A polished system that works end to end is worth more than a
sprawling half-built one — and this file should be updated, not deleted, as each phase
lands.
