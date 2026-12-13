"""Append-only event journal with snapshots.

This file is the load-bearing one for three separate claims the project makes:

* **Event sourcing.** Engine state is derivable purely by replaying this journal, so
  the in-memory design is safe -- exactly the LMAX property. Nothing else in the
  system is the source of truth for engine state; the SQL tables are projections.
* **Audit trail.** Immutable, ordered, replayable. This *is* the compliance-flavoured
  artefact, not a separate feature.
* **Determinism.** Replaying a journal reconstructs byte-identical state, which is
  what makes the golden fill tests meaningful and what lets a bug be reproduced by
  copying the event sequence and replaying it in a debugger.

Format: JSON Lines. One record per line, canonically encoded (sorted keys, fixed
separators, money as decimal strings, never a float). Human-readable, greppable,
diffable, and trivially streamed -- worth more here than a binary format's speed.

Crash safety
------------
A process killed mid-write leaves a torn final line -- one with no terminating
newline. That record was never acknowledged to anyone, so on open the journal truncates
it and carries on. A *complete* line that fails to parse is different: that is real
corruption, records after it may be intact, and the journal refuses to open rather than
destroy committed audit data to make startup succeed.

Threading
---------
Not thread-safe by design. Exactly one writer exists -- the engine boundary task --
which is the same single-writer principle the engine core is built on. Appends are
plain buffered file writes (microseconds on an SSD), so they do not meaningfully
block the event loop.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import IO, Final, Self

from tengine.core.events import (
    Event,
    JsonValue,
    decode_event,
    dumps_canonical,
    encode_event,
)

__all__ = ["EventJournal", "JournalRecord", "SnapshotStore"]

_SNAPSHOT_PREFIX: Final = "snapshot-"
_SNAPSHOT_SUFFIX: Final = ".json"


@dataclass(frozen=True, slots=True)
class JournalRecord:
    """An event plus the sequence number the journal assigned it."""

    seq: int
    event: Event


class EventJournal:
    """Append-only JSONL journal. Assigns monotonic sequence numbers from 1."""

    __slots__ = ("_failed", "_handle", "_last_seq", "_sync_on_append", "path")

    def __init__(self, path: Path | str, *, sync_on_append: bool = False) -> None:
        """Open (creating if needed) and repair any torn trailing record.

        ``sync_on_append`` forces an fsync per record. Correct for a real deployment,
        materially slower, and unnecessary in tests -- so it is opt-in rather than
        silently defaulted either way.
        """
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._sync_on_append = sync_on_append
        self._failed = False
        self._last_seq = self._repair_and_scan()
        self._handle: IO[str] = self.path.open("a", encoding="utf-8", newline="\n")

    # ---- lifecycle ----------------------------------------------------------

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.close()

    @property
    def last_seq(self) -> int:
        """Sequence number of the most recent record; 0 if the journal is empty."""
        return self._last_seq

    def readiness(self) -> str | None:
        """Return why this journal cannot accept a write, or None when it can.

        A readiness probe must not append anything. A synthetic record would change
        ``last_seq``, and every consumer downstream treats the sequence as committed
        history -- a probe that writes is a probe that corrupts the thing it measures.

        So three facts are established without touching the contents:

        1. the open handle still exists and is not closed. A shutdown path that ran
           early leaves exactly this state, and the next append is where it surfaces;
        2. ``fstat`` succeeds on the descriptor, which the kernel refuses once it is
           no longer open;
        3. a second append-mode open of the same path succeeds. That is what catches a
           read-only mount, a revoked permission, or a parent directory that vanished --
           none of which the first handle notices until it writes.

        What it cannot prove is that the *filesystem* has room; only a real write does
        that, and this deliberately will not perform one. A full disk therefore still
        surfaces on the writer's next append, where it fails loudly and in the right
        place.
        """
        handle = self._handle
        if self._failed:
            return "journal is in a failed write state; reopen it after recovery"
        if handle.closed:
            return "journal handle is closed"
        try:
            os.fstat(handle.fileno())
        except (OSError, ValueError) as error:
            return f"journal handle is not usable: {type(error).__name__}"
        try:
            probe = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        except OSError as error:
            return f"journal path is not writable: {error.strerror or type(error).__name__}"
        os.close(probe)
        return None

    # ---- writing ------------------------------------------------------------

    @property
    def failed(self) -> bool:
        """Whether a write or durability operation failed and the journal must be reopened."""
        return self._failed

    def append(self, event: Event) -> JournalRecord:
        """Append one event and return it with its assigned sequence number."""
        if self._failed:
            raise RuntimeError("journal is in a failed write state; reopen it after recovery")
        seq = self._last_seq + 1
        record = encode_event(event)
        record["seq"] = seq

        try:
            self._handle.write(dumps_canonical(record) + "\n")
            self._handle.flush()
            if self._sync_on_append:
                os.fsync(self._handle.fileno())
        except Exception:
            # A failed write/fsync has an ambiguous commit outcome. Never reuse the
            # sequence number or accept more events in this process.
            self._failed = True
            raise

        self._last_seq = seq
        return JournalRecord(seq=seq, event=event)

    def append_all(self, events: list[Event]) -> list[JournalRecord]:
        """Append a batch and sync it once, preserving one durable batch boundary."""
        if self._failed:
            raise RuntimeError("journal is in a failed write state; reopen it after recovery")
        written: list[JournalRecord] = []
        try:
            for event in events:
                seq = self._last_seq + 1
                record = encode_event(event)
                record["seq"] = seq
                self._handle.write(dumps_canonical(record) + "\n")
                self._last_seq = seq
                written.append(JournalRecord(seq=seq, event=event))
            if written:
                self._handle.flush()
                if self._sync_on_append:
                    os.fsync(self._handle.fileno())
        except Exception:
            self._failed = True
            raise
        return written

    # ---- reading ------------------------------------------------------------

    def replay(self, from_seq: int = 1) -> Iterator[JournalRecord]:
        """Stream records with ``seq >= from_seq``, in order.

        Streams rather than materialising: a long-lived journal will not fit in memory,
        and replay is inherently sequential anyway.
        """
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    raw = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"corrupt journal record at {self.path}:{line_number}: {exc}"
                    ) from exc

                seq = raw.get("seq")
                if not isinstance(seq, int):
                    raise ValueError(f"journal record at {self.path}:{line_number} has no seq")
                if seq < from_seq:
                    continue
                yield JournalRecord(seq=seq, event=decode_event(raw))

    # ---- recovery -----------------------------------------------------------

    def _repair_and_scan(self) -> int:
        """Find the last intact record, repairing a torn tail if the process crashed.

        Two failure modes that look similar are treated very differently:

        * **Torn tail** -- a final line with no terminating newline. The process died
          mid-write, so that record was never acknowledged to anyone. Truncate it.
        * **Malformed complete record** -- a line that ends in a newline but does not
          parse. That is real corruption (bad disk, hand-editing), and records after it
          may be perfectly good. Refuse to open rather than truncate, because silently
          discarding committed audit records to make startup succeed is far worse than
          failing loudly.
        """
        if not self.path.exists():
            return 0

        last_seq = 0
        good_bytes = 0
        torn_tail = False

        with self.path.open("rb") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                if not raw_line.endswith(b"\n"):
                    torn_tail = True
                    break

                stripped = raw_line.strip()
                if stripped:
                    try:
                        record = json.loads(stripped)
                        seq = record["seq"]
                    except (json.JSONDecodeError, KeyError, TypeError) as exc:
                        raise ValueError(
                            f"corrupt journal record at {self.path}:{line_number}: {exc}; "
                            "refusing to truncate committed records -- inspect the file"
                        ) from exc
                    if not isinstance(seq, int) or seq <= last_seq:
                        raise ValueError(
                            f"corrupt journal record at {self.path}:{line_number}: "
                            f"sequence number {seq!r} is not monotonically increasing"
                        )
                    last_seq = seq
                good_bytes += len(raw_line)

        if torn_tail:
            with self.path.open("r+b") as handle:
                handle.truncate(good_bytes)

        return last_seq


class SnapshotStore:
    """Periodic state snapshots so recovery is not a full replay from seq 1.

    Recovery is: load the newest snapshot, then replay the journal from ``seq + 1``.
    Snapshots are an optimisation only -- deleting every snapshot must still yield the
    same final state, and a test asserts exactly that. If a snapshot could contain
    state not derivable from the journal, the event-sourcing claim would be false.

    Writes are atomic (temp file + ``os.replace``), so a crash mid-snapshot leaves the
    previous snapshot intact rather than a half-written one.
    """

    __slots__ = ("directory",)

    def __init__(self, directory: Path | str) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def save(self, seq: int, state: Mapping[str, JsonValue]) -> Path:
        """Write a snapshot valid as of ``seq``, atomically."""
        target = self.directory / f"{_SNAPSHOT_PREFIX}{seq:020d}{_SNAPSHOT_SUFFIX}"
        temporary = target.with_suffix(".tmp")

        payload = dumps_canonical({"seq": seq, "state": dict(state)})
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        return target

    def load_latest(self) -> tuple[int, dict[str, JsonValue]] | None:
        """Return ``(seq, state)`` from the newest snapshot, or ``None`` if there is none.

        Zero-padded filenames make lexical order equal numeric order, so this needs no
        parsing to sort. A corrupt newest snapshot falls back to the one before it --
        snapshots are disposable, so there is no reason to fail the whole startup.
        """
        candidates = sorted(
            self.directory.glob(f"{_SNAPSHOT_PREFIX}*{_SNAPSHOT_SUFFIX}"),
            reverse=True,
        )
        for candidate in candidates:
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                return int(raw["seq"]), dict(raw["state"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                continue
        return None

    def prune(self, keep: int = 3) -> int:
        """Delete all but the newest ``keep`` snapshots. Returns how many were removed."""
        if keep < 1:
            raise ValueError("must keep at least one snapshot")
        candidates = sorted(
            self.directory.glob(f"{_SNAPSHOT_PREFIX}*{_SNAPSHOT_SUFFIX}"),
            reverse=True,
        )
        removed = 0
        for stale in candidates[keep:]:
            stale.unlink(missing_ok=True)
            removed += 1
        return removed
