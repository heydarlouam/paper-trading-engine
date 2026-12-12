# SL/TP and Pending Order Lifecycle

## Scope

This work is limited to:
- Position-bound automatic Stop Loss and Take Profit execution.
- Correct executable-side Bid/Ask handling and adverse gap execution.
- Exactly-once protective execution and safe handling of competing protections for the same position.
- Buy Limit, Sell Limit, Buy Stop, and Sell Stop pending-order lifecycle.
- Trigger-time margin revalidation, cancel/reject/expiry outcomes, and release of pending reservations.

General-purpose OCO is explicitly out of scope. A position's protective SL/TP pair may coordinate cancellation only as required to prevent the same position quantity from being closed twice.

## DAY expiry policy

A DAY order expires at **00:00:00 UTC on the first UTC calendar day boundary after its acceptance**. The rule is identical for every instrument and does not depend on exchange sessions, local timezone, or daylight-saving time.

The expiry decision is driven by an explicit, journalled engine event and an independent runtime heartbeat. The single-writer runner also sweeps due DAY orders before processing any later command or market event, so heartbeat scheduling cannot let an expired order fill. This ensures an illiquid or closed market cannot leave a DAY order working past midnight. On process restart, the first sweep must expire every already-due DAY order before it can be considered for execution.

## Execution rules

### Protective orders

- Every protective order is bound to one exact `position_id`; symbol-only targeting is forbidden.
- The protective side must reduce the target position (SELL for a long, BUY for a short).
- Protective quantity must not exceed the target's currently unreserved open quantity.
- Long-position SL triggers from Bid at or below SL; long TP is executable against Bid at or above TP.
- Short-position SL triggers from Ask at or above SL; short TP is executable against Ask at or below TP.
- A stop-market protection executes at the available executable quote after a gap; it must not pretend to fill at the stop price.
- A limit TP must never fill worse than its limit price.
- Once one protection closes/reduces the reserved quantity, competing protection for that same reserved quantity must be retired atomically before another fill can be applied.
- Duplicate or out-of-order market observations are ignored per instrument and event stream; the last quote/print deduplication key is snapshot-persisted so replay and restart cannot consume the same displayed liquidity twice.

### Position protection API

Use `PUT /orders/positions/{position_id}/protection` with decimal-string fields:

```json
{
  "stop_loss": "98.50",
  "take_profit": "105.00"
}
```

Either leg may be `null` or omitted to clear that leg; both null clears the pair. The API
uses the full currently open quantity and the opposite side for the exact target
`position_id`. It requires a live quote: long protection is validated against Bid and
short protection against Ask. Protection orders are GTC and are not DAY-expiring orders.

Both legs share one protection-group identity in the journal and engine snapshot. That
identity is scoped to its position: the pair is `(position_id, protection_group_id)`, so
a group id reused by another position never retires or resizes a sibling it does not own.
Their reservation is the maximum leg size, not the sum. When SL triggers, its TP sibling is
retired immediately; a partially filled TP instead reduces the SL quantity to the
remaining position size. When the position becomes flat, any remaining protection is
cancelled. A manual market close also retires the protection pair before the close is
admitted, preventing competing exits from over-closing the hedge leg. This is
position-protection coordination only, not a general OCO facility.

## Pending orders

- Limit triggers use the executable quote: Buy Limit when Ask is at/below limit; Sell Limit when Bid is at/above limit.
- Stop triggers use the executable quote: Buy Stop when Ask is at/above stop; Sell Stop when Bid is at/below stop.
- Triggered pending orders are re-screened against current account buying power before execution. If the order no longer passes, it is rejected and its pending reservation is released.
- Cancellation, rejection, expiry, and full fill all release the pending margin/cash reservation because reservations are derived from working orders only.
- Stop-limit orders trigger into a resting limit order and may remain unfilled; they are not converted into market orders.

## Verification requirements

Tests must cover both sides and all four pending types; exact threshold and one-tick-beyond behavior; spread-aware Bid/Ask selection; price gaps; insufficient margin at trigger; cancellation and expiry reservation release; UTC midnight boundaries; restart/replay around expiry; duplicate protective triggers; hedge positions on the same symbol; partial position closes; and competing SL/TP protections.

No database table or migration is required for this scope. The journal and existing order/position projections remain authoritative.
