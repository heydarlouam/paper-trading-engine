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

The expiry decision must be driven by an explicit, journalled engine event and a runtime heartbeat, not by the arrival of another market tick. This ensures an illiquid or closed market cannot leave a DAY order working past midnight. On process restart, the first sweep must expire every already-due DAY order before it can be considered for execution.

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
- Duplicate market observations, replay, and retries must not produce duplicate close fills.

### Pending orders

- Limit triggers use the executable quote: Buy Limit when Ask is at/below limit; Sell Limit when Bid is at/above limit.
- Stop triggers use the executable quote: Buy Stop when Ask is at/above stop; Sell Stop when Bid is at/below stop.
- Triggered pending orders are re-screened against current account buying power before execution. If the order no longer passes, it is rejected and its pending reservation is released.
- Cancellation, rejection, expiry, and full fill all release the pending margin/cash reservation because reservations are derived from working orders only.
- Stop-limit orders trigger into a resting limit order and may remain unfilled; they are not converted into market orders.

## Verification requirements

Tests must cover both sides and all four pending types; exact threshold and one-tick-beyond behavior; spread-aware Bid/Ask selection; price gaps; insufficient margin at trigger; cancellation and expiry reservation release; UTC midnight boundaries; restart/replay around expiry; duplicate protective triggers; hedge positions on the same symbol; partial position closes; and competing SL/TP protections.

No database table or migration is required for this scope. The journal and existing order/position projections remain authoritative.
