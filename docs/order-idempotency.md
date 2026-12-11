# Order idempotency (`POST /orders`)

Status: implemented in phase 1. Owner: the orders router and the engine's `_seen` index.

## Contract

- `Idempotency-Key` is an **optional** header, 8 to 96 characters. Requests without it behave
  as before: every request is a new order. Existing clients are unaffected.
- The UI keeps one key per unresolved order intent (`IntentBook` in
  `clients/web/src/lib/orderIntent.ts`), keyed by a fingerprint of the request:
  - A **network failure, timeout or 5xx** leaves the key in place. A retry of the same order
    reuses it, so the server answers from the first attempt.
  - A **success** clears the fingerprint. The next identical order is a new order and gets
    a new key.
  - A **definitive 4xx refusal** clears it, because the server confirms the request was not accepted.
  - A **503 `ORDER_PROJECTION_PENDING`** response keeps it: the Engine already accepted the order,
    but the database projection is not visible yet. Retry after the supplied `Retry-After` delay
    with the exact same key.
  - Changing the form and changing it back reuses the earlier key, because that attempt may
    have executed. The book is keyed by fingerprint, not by a single slot, for this reason.
  - A failure to refresh the views after a success does not leave the key pending, and is
    reported as "order placed, views not refreshed", not as a failed order.
- The key is scoped to the account. Two accounts using the same key get two orders.

| Situation | Response |
|---|---|
| First request with a key, accepted | `201` with the new order |
| Same key, same body, after the first was accepted | `201` with the **same** order; nothing executed again |
| Same key, different body (quantity, side, price, type, TIF, or position) | `409`: key already used for a different order |
| Same key, first attempt was refused (`422`) | The retry is evaluated afresh, because a refusal records nothing |
| Same key, first attempt was accepted but the order is now rejected by the engine | `422`: send the request with a new key |
| Two identical requests racing | Exactly one order. The loser replays the winner's order |
| Key from another account | `404` (the account is not visible to the caller) |
| Key shorter than 8 or longer than 96 characters | `422` at the edge |
| Engine accepted the order but its projection is not visible yet | `503 ORDER_PROJECTION_PENDING`, `Retry-After: 1`; retry with the same key |

Equal quantities written differently (`0.10` and `0.1`) are the same request.

## Mechanism, and why no table was added

The order id is derived from the account and the key:

    order_id = uuid5(NAMESPACE, f"{account_id}\x1f{key}").hex

A retry derives the same id. The handler then does one of two things:

1. **Stored order exists** (the id is in the `orders` table). The stored row is compared
   field by field with the request (`_same_request`). A match returns the stored order, a
   mismatch returns 409. Nothing is submitted to the engine.
2. **Not stored.** The order is submitted with `runner.submit_checked`. The precondition
   runs inside the single writer and asks `EngineState.knows_order(order_id)`. That method
   checks the engine's `_seen` index, which holds every id ever accepted, including orders
   that are now terminal. If the id is known, the writer refuses with the duplicate reason,
   journals nothing, and the handler replays the stored order.

Why this needs no migration and no new table:

- The record of "this key produced this order" is the order itself. Its id is the key's
  image, so the orders table already holds the mapping.
- The check that decides the race has to run in the writer, because a check in the handler
  can be passed by two requests at once. `submit_checked` is the mechanism that already
  does this for position close.
- `_seen` is rebuilt from the journal on restart, so a retry after a restart is still
  recognised.

Trade-off: the id reveals nothing about the request, so the stored row must be compared
on every replay. That is the reason `_same_request` exists.

## What a duplicate cannot do

A duplicate never reaches the engine's journal. So it cannot produce a second order, a
second fill, a second fee, a second ledger posting, or a second balance change. The fee
and ledger guarantees are the ones already in `docs/COMPREHENSIVE_ENGINE_AUDIT.md`; this
design adds that no duplicate enters them in the first place.

## Known limits

- **Replay reads the projection.** If the order is recorded by the engine but not yet
  visible to this request's session, the handler answers `503 ORDER_PROJECTION_PENDING`
  with `Retry-After: 1`. The UI retains the original key and retries it; the writer's durable
  duplicate check prevents a second submission.
- **Browser retry persistence is tab-scoped.** Unresolved intents are stored in `sessionStorage`,
  so a page refresh in the same tab retains the key. Closing the tab ends that session; if browser
  storage is unavailable, the key survives only while the page remains mounted.
- **Keys never expire.** A key used for an accepted order keeps returning that order. This
  is deliberate: the alternative is a retry that submits again.
- **The writer is single-process.** The guarantee above is the single writer in one
  process, which is how this engine runs. A multi-process deployment would need the
  duplicate check moved into the database. The primary key on `orders.id` already makes
  the derived id unique, so the database would refuse the second insert, but the handler
  would then need to map that error to a replay. That is out of scope for phase 1 and is
  noted here rather than assumed away.

## Tests

- `tests/unit/test_order_key_ids.py`: derivation is deterministic, separated, and shaped
  like every other order id.
- `tests/integration/test_order_idempotency.py`: replay, fill-then-retry (no second fill,
  fee, or cash change), conflict on a different body, equal quantities written differently,
  six racing requests producing one order, account scoping, refusals not being recorded,
  key length limits, and the optional header.
- `tests/integration/test_order_restart.py`:
  - after a restart, the engine knows every accepted id (rebuilt from the journal);
  - a retry with the same key after a restart returns the first order and adds nothing;
  - after a restart, with the projection absent, the **writer** refuses the duplicate and
    the handler answers 409 "still being recorded" (the durable path);
  - without a restart, an accepted order that is not yet visible answers 500 on the first
    request and 409 on the retry, and nothing is added.
- `clients/web/test/orderIntent.test.ts`: the key rules above, in the UI.

Known gap: the web project has no test runner in CI. The web logic tests run with
`node --test clients/web/test/*.test.ts` (Node 22.18+ runs TypeScript natively). They are
not yet wired into `npm run`.
