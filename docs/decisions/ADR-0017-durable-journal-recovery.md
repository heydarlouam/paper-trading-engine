# ADR-0017: Durable journal acknowledgements and fail-stop recovery

## Status

Accepted; implementation and full CI verification are complete.

## Context

The event journal is the source of truth for engine and accounting state. A successful
request must not be acknowledged while its input exists only in a userspace buffer, and
the single writer must not continue trading after a durable transition has failed partway
through.

The live writer records an input before applying it, then records deterministic engine
outputs. A process can stop between those two writes. The input is durable, but a fill
output may not yet exist as a journal record. Replaying only the stored records restores
the engine state but can leave the accounting books behind.

## Decision

1. Application-created journals fsync each accepted input record by default. Generated
   output batches are flushed and fsynced once per batch. The setting
   `TENGINE_JOURNAL_SYNC_ON_APPEND=0` is an explicit opt-out for disposable benchmarks.
2. Any journal write, flush, or fsync failure poisons that journal instance. It refuses
   subsequent appends and reports itself as not ready; callers must reopen and recover.
3. During replay, apply each durable event to the engine and apply both the event and its
   deterministically regenerated outputs to the books. When the journal later contains
   the same output records, ledger fill idempotency makes those records harmless.
4. The single writer may continue after an error only if the journal sequence did not
   advance and the journal itself is healthy. Any failure after durable history moved
   stops the writer and rejects queued submissions. Restart/replay is the recovery path.
5. Keep the existing torn-tail policy: truncate only an incomplete final line. A complete
   malformed record remains a hard startup failure and is never silently discarded.
6. Before the API starts serving requests, compare the SQL read model with journal replay.
   If derived rows have drifted or are missing, rebuild the read model from the journal.
   Startup fails rather than serving a projection that could not be reconciled.

## Consequences

- A fill whose source market event was committed just before a crash is recovered into
  both the engine and accounting books, even if its output record was not appended.
- A successful application journal append has an fsync durability boundary by default.
  This costs I/O latency; batching output events limits redundant sync operations.
- A failed durable transition cannot be followed by more trades against partially
  advanced in-memory state. The service must restart and replay before accepting work.
- Startup verifies the SQL read model against the journal and repairs drift before
  serving traffic. This adds replay work to startup, but avoids exposing stale fills,
  balances, or positions after an interrupted projection transaction.
- This does not replace off-host journal backups, storage monitoring, or a tested
  disaster-recovery procedure for loss of the journal volume.
