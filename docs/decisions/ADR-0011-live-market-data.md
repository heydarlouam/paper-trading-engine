# ADR-0011: Live market data

**Status:** Accepted · Phase 5

## Context

Phases 0–4 ran entirely on synthetic and replayed data. Phase 5 connects to real venues,
and the acceptance criterion is unusual in that it is about what *does not* change: the
same engine code path must run live and replay, unmodified.

That framing is the whole design. It is easy to build a live feed that works and a
backtest that works and have them quietly disagree, because they went through different
drivers. When they do, a strategy behaves differently in production for reasons nobody
can reproduce — and reproducing it is the one thing the event-sourced core was built for.

## Decision

### One pump, consuming `AsyncIterator[MarketEvent]`

There is no `if live:` anywhere in `runtime/feed.py`, and no second pump for the live
case. A synthetic generator, a recorded journal, and a Binance socket all become the same
iterator before the pump sees them; `paced()` is the single adapter that turns a finite
synchronous source into an async one.

Sharing only an *interface* would not have been enough. Two drivers behind one protocol
drift, and the drift shows up in production.

### Vendor payloads are decoded by pure functions

All parsing lives in `marketdata/wire.py` as functions from bytes to canonical events.
The connection machinery is separate and sits behind a `Transport` protocol.

That split is what makes any of this testable. Testing reconnection against a real venue
means the suite fails when Binance has an outage, which teaches everyone to ignore red
CI. Here the failures are scripted and happen in microseconds, and **no test in the suite
opens a socket**.

### `json.loads` is banned at the wire boundary

Alpaca sends prices as JSON *numbers* (`"bp": 87.66`); Binance sends *strings*
(`"b": "87.66"`). A bare `json.loads` turns the former into a Python float, and 87.66 is
stored as 87.65999999999999658939.

It is worth being precise about the danger, because the obvious framing overstates it:
`str()` on that float returns `'87.66'`, since CPython prints the shortest round-tripping
decimal, so a decoder that immediately stringifies would get the right answer *for this
value*. The real risks are narrower —

- any arithmetic before conversion loses it (`int(value * 10**9)` is the natural thing to
  write, and is wrong);
- correctness comes to depend on shortest-repr round-tripping, which is a real CPython
  property but a fragile thing to rest a money path on;
- and it puts a float inside a system whose architecture test bans them.

`loads_exact` passes `parse_float=str, parse_int=str`, which hands the raw text of each
number straight to `Price.parse`. One keyword argument, and the guarantee stops being
conditional. An architecture test fails the build if anything in `marketdata` calls
`json.loads` without both hooks.

### The float ban is applied precisely, not broadly

`marketdata` is deliberately **not** added to the blanket no-floats list. Backoff delays
are floats because they are *time*, and banning them would mean either an exemption list
or arithmetic in integer nanoseconds for a retry timer. The rule that matters there is
narrower — a float may exist, but it may never become a price — and that is what is
checked.

Adding the package to the coarse list would have been easier and would have taught the
next reader that the rule is "no floats in these folders" rather than "money is exact".

### Backoff is exponential with full jitter

An outage disconnects every client at once. Undelayed exponential backoff synchronises
them into a herd that arrives together at 1s, 2s, 4s and knocks the venue over again as
it recovers. Full jitter — a uniform draw from `[0, ceiling]` — spreads them out.

The retry counter resets on a successful **frame**, not a successful connect: a socket
that opens and immediately dies is still failing and should keep backing off.

### DuckDB alongside SQLite, not instead of it

SQLite holds transactional state; DuckDB holds market history. Scanning six months of
bars is a columnar workload, and doing it row-by-row is the kind of thing that works in
development and falls over on real data. Neither is a server — the whole deployment is
still files on a volume (ADR-0001).

Prices are stored as `BIGINT` scale-9 integers, not `DOUBLE`. A float column here would
be the easiest possible place to undo the fixed-point design, because charting code would
never notice.

Writes are idempotent on `(instrument_id, ts_ns)`. Backfill is the scarce resource on
every free tier — rate limits apply to REST, not WebSockets — so fetching the same window
twice must be free and harmless.

### Staleness is reported, not inferred

A feed does not usually fail loudly. It goes quiet: the socket stays open, no error is
raised, and the last quote sits there looking current while every valuation downstream
keeps using it.

`StalenessTracker` reports *age* against a threshold rather than claiming to detect
failure, because a thinly traded instrument at 3am is quiet for a legitimate reason and
nothing in the data distinguishes the two. `/health` surfaces which symbols are stale.

## Consequences

- **The suite runs with no network.** Every adapter test drives a scripted transport.
- **Free-tier limits are enforced locally.** Alpaca's 30-symbol cap is checked before the
  subscription is sent, because the venue's refusal arrives as an error frame afterwards
  — a confusing place to learn about a limit.
- **A Binance quote's timestamp is arrival time**, because the spot `bookTicker` stream
  carries no exchange timestamp, only an order-book update id. Trades do carry one and use
  it. That inconsistency is the venue's; it is disclosed rather than smoothed over.
- **A malformed frame is counted, not fatal.** One bad message must not take the feed
  down, but a silently dropped one is how a decoder bug goes unnoticed for a week, so the
  count reaches `/health`.

## What could not be verified

The **payload fixtures are written from published documentation, not captured from a live
session.** Formats were checked against the venues' current docs during this work, but a
venue can change a field without announcing it, and no request was ever made from this
environment.

Before trusting either adapter with anything that matters: capture a handful of real
frames, paste them into `tests/unit/test_wire.py`, and run it. If a shape has moved, that
is where it shows — which is the reason the decoders are pure functions over recorded
payloads rather than logic buried in a socket loop.

Free-tier *terms* — Alpaca's IEX-only feed, one connection, 30 symbols — are as
documented at the time of writing and are the kind of thing that changes. They are
recorded in `docs/data-caveats.md` alongside the rest.
