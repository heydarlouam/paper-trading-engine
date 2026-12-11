# ADR-0013: A true matching engine, alongside the quote-driven model rather than instead of it

**Status:** Accepted · Phase 7

## Context

The architecture spec names the matching engine as the résumé centrepiece, and offers two
designs: a quote-driven fill simulator ("simplest, recommended for MVP") or a true
limit-order-book engine ("impressive extension") that matches aggressive orders against
resting liquidity with price-time priority and lets multiple paper users' orders match
*against each other*.

Phase 1 built the first. It is honest, well-tested, and pinned by seven golden fixtures.
It also has a structural limit that no amount of tuning fixes: **two users of this system
can sit on opposite sides of the same price forever and never trade.** Every fill comes
from the outside market, so the multi-tenancy the rest of the project is built around is
invisible in the one place it would be most interesting.

The obvious move is to replace the quote-driven model with a real book. That is the wrong
move, for a reason worth stating: with a handful of paper users there is almost never a
counterparty. A pure LOB would leave nearly every order unfilled, and the honest
simulation of retail fills that Phase 1 exists to provide would be gone — traded for a
book that is empty most of the time.

## Decision

### Two liquidity sources, composed, not substituted

The engine supports two independent liquidity sources. The internal book can cross an
arriving order against other users' resting orders at their price, with no slippage;
whatever remains can be filled from the **outside market** by `QuoteDrivenFillModel`.

The API deployment selects the matcher explicitly. `TENGINE_INTERNAL_MATCHING` defaults
to `0`, so a shared demo executes against outside-market liquidity and does not depend on
other demo users being online. Set it to `1` to opt into peer-to-peer matching.

`EngineState` itself also defaults to `NoCrossing`; callers outside the API must pass
`PriceTimeMatcher()` explicitly to enable internal matching. This keeps opt-in semantics
consistent across every construction path, not only the production API wiring.

An arriving order crosses the **internal book** first — other users' resting orders, at
their price, with no slippage. Whatever it cannot get there stays working and is filled
from the **outside market** by `QuoteDrivenFillModel` exactly as in Phase 1.

They are separate collaborators on `EngineState` rather than one merged model:

| | `engine/matching.py` | `engine/fills.py` |
|---|---|---|
| Counterparty | another user | the venue's displayed size |
| When | order arrival, and after a stop triggers | the next quote or print |
| Price | the resting order's limit | the far touch, plus slippage |
| Slippage | none | always adverse |

Keeping them apart is what let the change be additive. **Every pre-existing golden fixture
is byte-identical after this phase** — verified by regenerating them — because nothing in
the external path was touched. `NoCrossing` keeps Phase 1's behaviour selectable, so a
future diff in those files is attributable to one source or the other.

No slippage on an internal cross is not generosity. Slippage models the cost of consuming
liquidity whose far side you cannot see; here the far side is a specific order, for a
specific size, at a specific price. Charging for the estimate anyway would be inventing a
cost, which is the mirror image of the sin `engine/slippage.py` exists to prevent.

### The maker sets the price

A trade prints at the **resting** order's limit. Cross a bid of 101 into a resting ask of
100 and you pay 100.

This is how every real venue works, and the alternative is worse than merely unusual: if
the aggressor's price won, the printed price would depend on which of two orders happened
to arrive second, and the entire economic return to resting an order — price improvement
for the taker, priority for the maker — would vanish.

### Self-matches are skipped, and the walk continues

An account never trades with itself. A wash trade produces no economic change, two sets of
fees, two postings, and a volume figure that flatters whoever did it — and in a system
with a leaderboard, that is an exploit rather than a curiosity.

The chosen behaviour is *skip*: the taker passes over its own resting order and keeps
walking, which can mean trading **through** its own price and getting a worse fill. That
is the honest penalty, and it is what a real venue's self-match prevention does. The
alternative — cancelling one of the two orders — silently destroys an order the user
placed, which is a larger surprise than a worse fill.

The consequence is that a book can legitimately be left crossed *within one account*, and
the property test that asserts "no two accounts are left able to trade" excludes exactly
that pair for exactly this reason.

### An order with no price cap needs a reference price, and is collared against it

A market order is the one way a user of this system can be handed an arbitrary price by
another user, because the resting side chooses it. Rest an ask at 500 in a 100 market and
the next market buy pays 500.

Two rules close it, both borrowed from real market structure rather than invented:

1. **No reference, no cross.** If the engine has never seen a quote or a print for the
   instrument, it has no notion of fair value, so an uncapped order waits for the market
   instead of guessing. The reference is the quote mid, else the last print, else nothing.
2. **A collar.** With a reference, an uncapped order will not trade more than 5% through
   it — the market-order collars NYSE and Nasdaq apply, for the same reason. The band is
   rounded *down*, tightening the protection: rounding a safety rail outward to save a
   fill is the wrong instinct.

A related rule falls out of the same principle: **two uncapped orders never cross.** A
trade needs a price and the price has to come from an order. Pricing a market buy against
a market sell at the prevailing mid would be the engine executing a trade neither side
offered.

### IOC and FOK never provide liquidity

An order marked immediate-or-cancel is by definition not offering to stand behind a price.
It appears in the book at all only because this simulator observes the outside market at
discrete events, so a one-shot order waits there for its single attempt. Treating that
queueing artifact as a standing offer would let it fill after the moment it declared it
would not wait.

They are therefore excluded as makers — from the matcher, and from the depth ladder, which
would otherwise advertise liquidity nobody can take.

### The print is public; the two fills are not

A cross emits three events, in a fixed order: `TradeExecuted`, then the **maker's**
`OrderFilled`, then the taker's.

`TradeExecuted` carries no `account_id` and no order ids. That is load-bearing rather than
minimal: `api/ws.py` decides what to broadcast by exactly that test, so a trade record
holding either party would leak one account's activity to every listening socket the
moment it was published. A tape is public at every venue; who traded is not.

Nothing accounting-related reads it — the money moves through the two fills, posted by the
Phase 2 bookkeeper, which does not know they came from a cross. It exists for the chart,
the tape, and the audit trail.

Maker before taker is arbitrary but *fixed*, because a fixed order is what keeps the
journal byte-comparable between runs.

### Matching runs at arrival, and after a trigger — nowhere else

A submitted order crosses immediately. Beyond that, the only way a market event can leave
the internal book crossed is a **stop that becomes live**: external fills only remove
liquidity, and an arriving order was already crossed when it arrived. So the re-match is
applied to exactly the newly triggered orders, after the external fills, against the book
as it actually then stands rather than against a picture computed before it changed.

That is why there is no general "uncross the book" sweep. A sweep would be a loop over the
whole book on every market event whose termination condition is subtle in precisely the
case self-match prevention creates.

## Consequences

**Gained.** Multi-tenancy becomes visible: two accounts trade with each other, cash moves
from one to the other through one double-entry ledger, and a property test asserts across
200 random three-account sessions that the two cash movements are exactly equal and
opposite. Price-time priority, FIFO queues, self-match prevention, market-order collars
and a maker/taker price rule are all implemented rather than described. `GET /market/book`
exposes the depth ladder, without which a cross is indistinguishable from an ordinary
fill in a blotter.

**Given up.** No synthetic market-maker seeding the book from the live feed, so the
internal book is only as deep as the users make it — on a quiet demo it is empty, and
every fill comes from the quote path exactly as in Phase 1. No pro-rata allocation (price-
time only), no iceberg or hidden orders, no auctions, and no fee schedule that
distinguishes maker from taker, which is the main way a real venue pays for the liquidity
this design otherwise rewards only with price improvement.

**Risk reservation is enforced by the pre-trade gate.** Working orders are included
in the account's pending buying-power calculation, so multiple pending orders are not
screened independently against the same unreserved balance. The reservation is derived
from current working orders and is reconstructed during recovery; it is not a second
ledger balance. A market order that has no quote, mark, or print to price it still cannot
be assigned a notional reservation until a reference price is available, which remains
an explicit limitation documented in `docs/data-caveats.md`.

**Deferred.** A doubly-linked list per price level, so cancelling out of the middle of a
queue is O(1) rather than O(n), and a real sorted container in place of the `bisect`-
maintained price lists. Both are the right optimisations and neither is warranted at this
book size; `engine/book.py` has said so since Phase 1 and still does.
