"""The journal readiness probe: useful, non-destructive, and honest about failure.

The property that matters most is what the probe does **not** do. A readiness check that
appends a record changes ``last_seq``, and the sequence is committed history that replay
and every consumer depend on. So the first test asserts the sequence and the file
contents are identical before and after a probe, and the rest cover the three states the
probe must distinguish: healthy, closed, and not writable.
"""

from __future__ import annotations

import os
from pathlib import Path

from tengine.core.events import MarketQuote
from tengine.core.fixed import Price, Quantity
from tengine.core.journal import EventJournal


def _quote(ts_ns: int = 1) -> MarketQuote:
    return MarketQuote(
        ts_ns=ts_ns,
        instrument_id="BTCUSD",  # type: ignore[arg-type]
        bid=Price.parse("100"),
        ask=Price.parse("101"),
        bid_size=Quantity.parse("1"),
        ask_size=Quantity.parse("1"),
    )


def test_a_healthy_journal_reports_no_problem(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "events.jsonl")
    try:
        assert journal.readiness() is None
    finally:
        journal.close()


def test_the_probe_writes_nothing_and_does_not_move_the_sequence(tmp_path: Path) -> None:
    path = tmp_path / "events.jsonl"
    journal = EventJournal(path)
    try:
        journal.append(_quote())
        before_seq = journal.last_seq
        before_bytes = path.read_bytes()

        for _ in range(3):
            assert journal.readiness() is None

        assert journal.last_seq == before_seq
        assert path.read_bytes() == before_bytes
    finally:
        journal.close()


def test_a_closed_handle_is_reported_rather_than_raising(tmp_path: Path) -> None:
    journal = EventJournal(tmp_path / "events.jsonl")
    journal.close()

    problem = journal.readiness()
    assert problem is not None
    assert "closed" in problem


def test_an_unwritable_file_is_reported(tmp_path: Path) -> None:
    """A file this process may no longer write is the shape a revoked permission takes."""
    path = tmp_path / "events.jsonl"
    journal = EventJournal(path)
    try:
        os.chmod(path, 0o400)
        problem = journal.readiness()
    finally:
        os.chmod(path, 0o600)
        journal.close()

    assert problem is not None, "a file this process cannot write must not look ready"
    assert "not writable" in problem


def test_a_vanished_journal_path_is_reported(tmp_path: Path) -> None:
    """A directory removed underneath a running process is not recoverable in place."""
    directory = tmp_path / "journal"
    directory.mkdir()
    path = directory / "events.jsonl"
    journal = EventJournal(path)
    try:
        os.unlink(path)
        problem = journal.readiness()
    finally:
        journal.close()

    assert problem is not None, "a journal that cannot be reopened is not ready"
    assert "not writable" in problem


def test_the_journal_still_works_after_a_probe_failure(tmp_path: Path) -> None:
    """The probe must not leave the journal in a worse state than it found it."""
    path = tmp_path / "events.jsonl"
    journal = EventJournal(path)
    try:
        os.chmod(path, 0o400)
        assert journal.readiness() is not None
        os.chmod(path, 0o600)

        assert journal.readiness() is None
        journal.append(_quote(ts_ns=2))
        assert journal.last_seq == 1
    finally:
        os.chmod(path, 0o600)
        journal.close()
