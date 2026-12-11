# ADR-0010: Risk, margin, and performance measurement

**Status:** Accepted · Phase 4

## Context

Phases 0–3 will let an account buy anything. There is no notion of affordability, no
consequence to leverage, and no way to compare one account's trading to another's. Phase
4 adds all three, and the interesting question is not *what* the rules are — Reg-T is
public — but where they live so that they can be trusted.

## Decision

### Risk is a pure function of a snapshot

Every calculation in `risk/` takes an `AccountSnapshot` and returns a number. Nothing
there reads the ledger, the portfolio, a clock, or a database; the snapshot is assembled
once at the boundary and passed in.

That indirection pays twice. A margin-call scenario becomes four constructed snapshots
rather than forty events through an engine, so the boundary cases that matter — a flipped
position, a hedged book, an account with no marks — are three lines each. And risk logic
cannot grow a dependency on the shape of the books, which is the thing most likely to
change underneath it.

### Long and short are never netted

A book long \$50k and short \$50k has zero *net* exposure and a very real margin
requirement. Netting them would report an account one adverse move from liquidation as
perfectly flat.

Shorts carry a higher maintenance rate — 0.20% against 0.17% — because a long can
only fall to zero while a short's loss is unbounded. These are the simulator's explicit
maintenance policy rates, not a claim that exchange or regulatory margin uses the same
percentages.

### The margin machine decides on the requirement, and reports the ratio

`HEALTHY → AT_RISK → MARGIN_CALL → LIQUIDATING`, with thresholds expressed as multiples
of the **maintenance requirement** rather than of exposure. That is how a real call
works: the question is not "how leveraged are you" in the abstract but "does your equity
still cover what you are required to keep", and the requirement already knows about
direction.

`margin_ratio` — equity over gross exposure — is computed and published because it is the
number a trader recognises, but nothing branches on it. Reporting a figure the user
understands while deciding on the one that is correct is worth the small duplication.

### The monitor is a heartbeat, not a hook on fills

An account can be liquidated by a price it never traded at. Nothing about its own
activity changes when the market moves against a position it already holds, so a check
driven by that account's fills would never fire — which is precisely the scenario a
margin call exists for.

Liquidating orders are submitted through the runner like any other order: journalled,
screened, filled, and posted by the same machinery. A forced close is therefore auditable
and reproducible on replay, and it fills on the next market event rather than at
submission, because it is an ordinary market order and the engine's rules do not bend
for it.

### A refused order is never journalled as a submission

When the pre-trade gate refuses, it journals a single self-contained `OrderRiskRejected`
and **no `OrderSubmitted` at all**.

The alternative — journal both — looks more complete and is quietly broken. On replay the
engine is handed the submission, has no risk logic of its own, and accepts it; the
rebuilt state would contain a working order that never existed. Re-running the gate
during recovery would fix that, but only by making replay depend on reconstructing risk
state in exactly the right order. Not journalling the submission gives the same property
for free.

The audit trail does not suffer: the refusal carries the order's terms, the reason, and
the buying power at the moment it was refused.

### `portfolio/metrics.py` is the one module allowed to use floats

Money must be exact because it counts indivisible units and errors accumulate. A Sharpe
ratio is a dimensionless statistic over inputs that are already estimates, and computing
a standard deviation in fixed point would need a fixed-point square root — both harder
and *less* accurate than the float it replaced.

The exemption is one named file with the reason written down, and it is paired with a
second rule the architecture test enforces separately: **no float may become money
again**. Floats in, ratios out, no path back. The one currency figure metrics produces —
peak-to-trough drawdown — is computed by subtracting two exact equity values, never by
multiplying a fraction.

### The pattern-day-trader rule is a configuration flag

The source material states that FINRA ended the \$25,000 minimum-equity requirement on
4 June 2026 via Regulatory Notice 26-10. That is after the knowledge cutoff of the
assistant that helped build this, so it is **unverified** — see `docs/data-caveats.md`.

Both readings are implemented as `DayTradingRegime`. The default was `LEGACY_PDT` when this
ADR was written, because the successor rule could not then be confirmed.

**Amendment (phase 1):** FINRA Regulatory Notice 26-10 confirmed the successor rule,
effective 4 June 2026. The default is now `INTRADAY_MARGIN`. The engine approximates that
standard and does not implement its intraday deficit test; see `docs/data-caveats.md`.
Order acceptance is unaffected by the regime, because it uses overnight buying power.

## Consequences

- **Every demo trading account uses MARGIN mode at fixed 1:300 leverage.** Leverage
  is not user-selectable; application settings reject CASH mode. Initial margin is exact
  notional divided by 300, rounded up in fixed-point arithmetic.
- **A called account may reduce risk but not add to it**, and "reduce" is computed
  carefully: selling when flat opens a short, and selling more than you hold flips the
  position, so neither counts. Getting this wrong permissively lets a called account dig
  deeper; getting it wrong strictly traps a trader in the position they are escaping,
  which is worse.
- **Commission is USD 40 per standard lot per side.** `EngineState` defaults to
  `PerLotFees`; a zero-fee model must be selected explicitly. Fees are calculated on
  actual fill quantity, so partial fills charge only executed lots and replay does not
  post the same fill commission twice.
- **Closing never requires buying power.** Refusing a close would be the opposite of risk
  control.
- **The equity curve lives in memory and a restart empties it**, so the leaderboard is
  briefly thin after a deploy. It is throttled to one sample a minute and capped at a
  fixed number of points, and `rebuild_from_journal` reconstructs it the way every other
  projection here is rebuilt. A table would make it durable at the cost of a migration
  and a write on every sweep — not a trade worth making for a figure that is already an
  approximation.
- **The leaderboard is deliberately cross-tenant**, because that is what a leaderboard is.
  It reads the in-memory books rather than the scoped repositories, so there is no tenant
  predicate to bypass, and other accounts appear under a hashed pseudonym rather than an
  id — a leaderboard has no reason to also be an account enumerator.
- **Everyone is ranked under the same risk policy.** The documented failure mode of a
  gamified simulator is that the top of the table is whoever took the most absurd
  position, because nothing stopped them.

## Known gaps

- **A margin call is not sticky.** An account whose equity recovers is no longer called.
  Real brokers often hold a call open until it is met in cash.
- **Day trades are counted in UTC days, not exchange sessions**, and the five-day window
  is calendar rather than business days. Session calendars arrive with the market-data
  work in Phase 5.
- **Settlement (T+1) is not modelled**, so cash buying power is available immediately
  after a sale. The effect on a paper account is a timing difference, not a different
  answer.
- **Liquidation closes whole positions, largest first.** It does not compute the minimum
  set of partial closes that would clear the deficiency, and so may close more than
  strictly necessary — erring, deliberately, on the side of solvency.
