# ADR-0002: Money as fixed-point int64 at scale 9

**Status:** Accepted · Phase 0

## Context

SQLite stores numbers as `INTEGER` or `REAL` (IEEE-754 float64). There is no decimal
type. Floats are disqualified for money: accumulated error over thousands of PnL
updates makes threshold logic misfire — a maintenance-margin check reading
`24999.9999` instead of `25000.00` and failing to trigger.

Python's `Decimal` is exact but carries per-operation context and rounding
configuration, is markedly slower, and still has to be encoded to be stored.

## Decision

Every monetary value is an **integer at scale 9** (nine decimal places), in distinct
types — `Money`, `Price`, `Quantity` — that deliberately do not mix.

Scale 9 covers crypto's 8dp and every equity and option price. Values are stored in
SQLite `INTEGER` (int64) columns through a `TypeDecorator`.

## Consequences

- **Exact by construction.** No rounding configuration to get wrong.
- **Overflow is a non-issue.** Python's ints are unbounded, so `price * quantity`
  (scale 18 before rescaling) can never overflow mid-calculation. Only values boxed
  into a `Fixed` are range-checked against int64.
- **Unit safety.** `Money + Price` raises rather than silently producing nonsense.
  Meaningful cross-unit operations are named explicitly: `Price.notional(qty)`,
  `Money.per_unit(qty)`.
- **Rounding is mandatory and explicit.** Every rescaling call site names its mode.
  There is one policy, `adverse_rounding`: fills round *against* the trader. This is
  the concrete form of "bias toward pessimistic fills" — the documented failure mode
  of naive simulators is fake *positive* slippage, from filling whenever price merely
  touches a level.
- Accounting averages (average cost) use `HALF_EVEN` instead, because an average has
  no counterparty to be adverse to.
- `Decimal` appears only at the JSON boundary. `float` appears nowhere in the money
  path, and CI enforces this.
