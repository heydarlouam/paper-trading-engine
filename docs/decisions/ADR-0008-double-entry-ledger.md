# ADR-0008: A real double-entry ledger

**Status:** Accepted · Phase 2

## Context

A paper-trading account needs to answer "how much cash do I have" and "what did I make".
The cheap way is a `balance` column and a `+=`. It works until the first crash between
writing a fill and updating the balance, or the first fill applied twice on replay, and
then money exists that was never deposited — with nothing in the record to say when it
appeared or how much.

The alternative is the one every accounting system has converged on for five hundred
years: record movements, never balances, and require every movement to conserve value.

## Decision

**Double-entry bookkeeping over seven accounts** — `CASH`, `SECURITIES`,
`SECURITIES_SOLD_SHORT`, `REALIZED_PNL`, `FEES`, `OPENING_BALANCE`,
`ADMIN_ADJUSTMENTS` — with these
properties:

1. **Transactions balance by construction.** `Transaction.__post_init__` rejects a
   posting whose debits and credits differ, so an unbalanced one cannot be built. A
   validation pass can be forgotten at a call site; a constructor cannot be bypassed.
2. **Entries are append-only.** Balances are a *cache* derived from them, and
   `recomputed_balances` exists so the cache can be proven right rather than trusted.
3. **Every posting carries an idempotency key** derived from its originating event, so
   a retry after a crash is a no-op rather than a doubling. Administrator credits and
   debits also retain actor, reason, direction, and request key in an append-only audit projection.
4. **Shorts are a liability, not a negative asset.** `SECURITIES_SOLD_SHORT` records an
   obligation to return borrowed stock. Netting it against `SECURITIES` would make a
   flat book and a fully-hedged one indistinguishable.
5. **Securities are held at cost**, never at market. Unrealised PnL is therefore derived
   from a mark rather than stored, and no revaluation entry is needed when a price moves.

**Positions store total cost basis, not average price.** This is the non-obvious one.
Buy one unit at \$0.02 and two at \$0.01: the average is \$0.04/3, which rounds to
0.013333333, and multiplying back by three gives 0.039999999 against the 0.04 that
actually left the account. Storing the total makes additions exact and closes exact by
subtraction, so the residue cannot accumulate and cannot arise at all on a full close.

## Consequences

- **The strongest correctness signal in the project.** A fill engine can be subtly wrong
  and still look plausible. A ledger that fails to balance is unambiguously broken, and
  it breaks on the first sequence that reaches the bad path.
- **Several numbers are checked by two independent derivations.** Realised PnL from
  postings against realised PnL from cost basis; cash from the ledger against cash
  recomputed from the fills; equity as `cash + market value` against
  `deposits + admin adjustments + realised − fees + unrealised`. Agreement between two routes is much
  stronger evidence than either number alone.
- **Exact equality, not tolerance.** Because positions store totals, ledger exposure
  (`SECURITIES − SECURITIES_SOLD_SHORT`) equals the portfolio's signed basis to the
  nanodollar, and the property tests assert `==`. With average-price storage every one of
  those assertions would need a fudge factor, and a fudge factor hides the bug it was
  introduced to tolerate.
- **A schema migration.** `positions.average_cost` became `positions.cost_basis`. The
  table is a cache derived from `fills`, so the migration empties it rather than
  converting.
- **The books do not enforce solvency.** Cash may go negative; the ledger records what
  happened. Refusing an unaffordable order is a *pre-trade* concern and arrives with
  buying power in Phase 4.

## The ordering bug this design made visible

Positions and postings cannot be computed independently: posting a fill needs the cost
basis as it stood *before* that fill. The `Bookkeeper` owns that ordering, and the first
implementation put the idempotency check only inside `LedgerState.post` — so replaying a
fill correctly skipped the posting but had *already* moved the position. The books stayed
right while the positions silently doubled, with nothing to indicate when the divergence
began.

The guard now runs before either projection is touched. It was caught by the
realised-PnL cross-check, which is precisely the kind of bug two independent derivations
exist to find, and it is why that check is a permanent property test rather than a
one-off assertion.
