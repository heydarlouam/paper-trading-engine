# ADR-0006: Replay-first market data

**Status:** Accepted · Phase 0 (live adapters in Phase 5)

## Context

Free market data is available for every asset class on the roadmap. The question is not
cost — it is what the engine gets built *against*.

## Decision

The engine consumes a canonical `Tick`/`Quote`/`Trade`/`Bar` stream. A replay adapter
feeds it recorded or synthetic data; live adapters (Alpaca, Binance, Finnhub) feed the
same interface. Replay comes first; live wiring is a late, small, low-risk task.

## Consequences

- **A fill engine cannot be unit-tested against a live feed.** "Feed a fixed event
  sequence, assert exact fills" requires determinism. Building live-first means
  retrofitting determinism afterwards, which is the hard direction.
- **A backtester falls out for free.** An identical code path for backtest and live is
  NautilusTrader's headline design principle; here it is obtained by construction
  rather than engineered separately.
- **Practical, given IST.** US equities trade 19:00–01:30 local time (20:00–02:30 in
  northern winter). Live-first would confine manual testing to overnight. Crypto
  (Binance and Coinbase public streams, no account required) runs 24/7 and is
  therefore the most convenient first *live* feed, even though equities come first in
  the asset-class sequence.

## Free-tier notes that shape the design

Rate limits (5/min on Polygon's free tier, 60/min on Finnhub) apply to **REST**, not
WebSockets. A single WS connection carries hundreds of symbols with no per-message
quota, so live streaming is effectively unmetered while *historical backfill* is the
scarce resource — hence backfills are cached to DuckDB on first fetch and never
re-fetched.

Latency (50–300 ms from IST to US venues) is irrelevant and outside our control: this
is paper trading and never competes for queue position. Nothing should be designed
around it.

All provider terms are as-published and change frequently. Verify before depending on
one; the provider-adapter interface exists so that a tier change is an adapter swap
rather than a redesign.
