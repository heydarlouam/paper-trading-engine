# ADR-0012: Options — pricing, settlement, and the float boundary

**Status:** Accepted · Phase 6

## Context

Options are the highest-signal work in this project for the roles it targets, and they
introduce the first genuine conflict with a rule the system has held since Phase 0: money
is fixed-point, and floats appear nowhere in the money path.

A Black-Scholes price cannot obey that rule. It is `exp`, `log`, `sqrt` and a normal CDF
over a volatility that is itself an estimate. There is no exact decimal being discarded,
and fixed-point arithmetic here would be both slower and *less* accurate than the floats
it replaced.

The second problem is structural. An exercise moves stock and cash, updates positions,
realises PnL, and can leave an account in margin deficit. If that needed its own posting
rules, options would have meant touching the ledger, the portfolio, and risk — the three
modules with the strongest correctness guarantees in the project.

## Decision

### Floats are correct in `options/`, and there is exactly one crossing back

`options/` is added to `MONEY_BOUNDARY` in the architecture tests rather than to
`MONEY_PATH`. Floats are permitted there because they are the right representation; what
is forbidden is a computed float silently becoming money.

The single sanctioned crossing is `Fixed.from_float`, added in this phase. It goes
through `Decimal(repr(value))` rather than `int(value * SCALE_FACTOR)`, and it names its
rounding at the call site. It is called once in the whole system: in
`api/routers/options.py`, where a model's estimate becomes a number a user will read as a
price. The architecture test is what keeps it the only one.

The API reinforces the distinction in its response shapes. Prices and strikes cross as
exact decimal strings like every other cash figure; Greeks cross as JSON numbers, because
they are dimensionless sensitivities and encoding them as exact decimals would assert a
precision they do not have.

### A settlement is a fill

`options/lifecycle.py` emits ordinary `OrderFilled` events. The bookkeeper posts them
without knowing they came from an expiry.

| Case | Option leg | Underlying leg |
|---|---|---|
| Expires worthless | close at **0** | — |
| Cash settled, ITM | close at **intrinsic** | — |
| Physical call exercised | close at **0** | buy `N × 100` at the strike |
| Physical put exercised | close at **0** | sell `N × 100` at the strike |

Closing at zero is what makes it work: a long releases its whole basis against no
proceeds and realises the premium as a loss, a short releases its liability and keeps the
premium as a gain. Cash settlement needs no special path at all — closing a position at
intrinsic value *is* paying out the intrinsic value.

This required two small changes rather than a parallel accounting path:

- `apply_fill` now accepts a price of zero. The arithmetic was already exactly right for
  it; only the guard was in the way, and nothing on the trading path can produce a zero
  because fills are struck against quotes.
- Posting skips zero-value entries, because an `Entry` must have exactly one non-zero
  side and a worthless expiry has no proceeds to record.

Whether an assigned short call *closes a long* or *opens a short* is decided by
`apply_fill`, which already answers exactly that question. So the covered and naked cases
fall out of the same leg with no branch.

**A separate `OptionSettled` event carries the narrative** — action, contracts, strike,
spot, and the ids of the fills that moved the money. The bookkeeper ignores it. This
mirrors a broker statement, which shows an assignment line *and* the resulting stock
trade, and it keeps the audit trail readable without giving the money two sources of
truth.

### Assignment is seeded from the event stream

The OCC allocates assignments randomly. Random here would break replay, so
`select_for_assignment` takes a seed derived from the expiry and the contract symbol —
arbitrary with respect to accounts, identical on every replay.

Selection is **by contract, not by account**: an account short fifty is fifty times more
likely to be drawn than one short a single contract. Drawing accounts uniformly is the
easy mistake and is unfair.

Every settlement id is derived, never generated, so re-running a settlement produces
byte-identical fill ids and the bookkeeper's idempotency check absorbs it.

### Options margin is a percentage of the underlying, not of the option

A flat percentage of an option's market value is absurd for a short: a far
out-of-the-money call is worth almost nothing and is not almost riskless. So the standard
formula applies, in `risk/options_margin.py`:

```
naked call:  premium + max(20% × underlying − out_of_the_money,  10% × underlying)
naked put:   premium + max(20% × underlying − out_of_the_money,  10% × strike)
```

The floor is the load-bearing part. Without it, out-of-the-money relief drives the
requirement to zero on precisely the position a gap opening destroys. The put floors on
the *strike* because its worst case — the stock at zero — is bounded by the strike.

Long options require nothing beyond the premium already paid; covered calls and
cash-secured puts require nothing at all.

### Delta and gamma are read off the lattice, not bumped

This started as a bug. Bumped finite differences returned gamma ≈ 1e-13 instead of 0.015,
and it broke no other test: the price stayed correct and convergence still looked perfect.

The cause is that between node crossings a CRR price is *exactly linear* in the spot —
scaling `S₀` scales every node, and the value is then a plain sum over whichever terminal
nodes are in the money. Curvature exists only where a node crosses the strike. A bump
smaller than the node spacing therefore produces a second difference of pure rounding
noise, and the problem gets **worse as the lattice gets finer**, because the spacing
shrinks.

Bumping harder only trades it for a different error — a bump straddling several nodes
measures average curvature rather than curvature at the money. The tree already holds the
answer: its step-2 slice recombines exactly (`u·d = 1`), giving three nodes around the
current spot. Theta comes from the same slice, where the middle node is today's spot two
steps later. Vega and rho are still bumped, where no such cancellation exists.

### Implied volatility refuses to answer when there is no answer

Newton on vega diverges where vega collapses, so the solver falls back to bisection
whenever a step would leave the bracket or vega drops below a threshold.

Beyond that, a price sitting *on* the no-arbitrage floor with no intrinsic value has **no
implied volatility** — every small volatility reproduces zero, and the function is flat.
The first implementation returned the initial guess and reported convergence, because the
price error genuinely was zero. That is the worst possible outcome: a fabricated 25%
entering a risk report, indistinguishable from a measured one. It now raises. An option
pinned at a *non-zero* floor is the determinate case and returns zero.

### Pricing runs in a worker thread

A 1,001-step lattice is roughly a million floating-point operations, and a chain is forty
of them. Inline in a coroutine that blocks the event loop for every other request, every
WebSocket push, and the engine's boundary task — with no error, just a server that
stutters. The options router uses `asyncio.to_thread`, which is safe precisely because
`options/` is pure and synchronous. A chain is priced as one batch in one hop, not forty.

## Consequences

**Gained.** Options ride on every mechanism built in Phases 0–5 without modification —
the OCC symbol is the `InstrumentId`, so the journal, ledger, position tracker, tenancy
predicate and risk snapshot all work unchanged. The short-call assignment case settles
correctly and the ledger balances through it. American pricing is available where
Black-Scholes is wrong, and the response reports the size of the gap rather than leaving
it assumed.

**Given up.** No volatility surface: a chain is priced from one supplied volatility, so
it has no skew or term structure, and real chains have both. No dividend *schedule*, only
a continuous yield — so early exercise around a discrete ex-dividend date is
approximated. No options feed on the free tier, so every value here is theoretical, which
`docs/data-caveats.md` states and every chain response repeats in-band.

**Deferred.** Portfolio-level Greeks aggregation, and margin offsets for spreads — a
vertical spread is currently margined as an outright short plus a long that relieves
nothing, which materially overstates the requirement. Both are additive.
